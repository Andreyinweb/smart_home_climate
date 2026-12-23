# app/services/sensor_restore_service.py

"""
Branch-aware sensor restoration via sensor_links, period_link_stats calculation,
auto-calibration, physical sensor transfer, and manual thermometer/hygrometer readings.
"""

import asyncio
from bisect import bisect_right
from contextlib import contextmanager
from datetime import datetime
import json
import logging
import math
import sqlite3
import statistics
from typing import Any, Dict, Generator, List, NamedTuple, Optional, Set, Tuple

from app.core.languages import t
from app.db import crud, queries
from app.db.connection import get_db_connection
from app.services.branch_service import (
    get_active_branch_ids_sync,
    parse_active_branches_json,
)
from app.services.climate_service import (
    _abs_humi,
    _rel_humi,
    calculate_dew_point,
    invalidate_climate_cache,
)

work_log = logging.getLogger("climat_app.restore")


# --- Algorithm constants ---

STATE_REST = "rest"
STATE_VENT = "ventilation"
STATE_HEAT = "heating"
STATE_BOTH = "both"
STATE_TAIL = "tail"

BRANCH_BOTH_ON = "both_on"
BRANCH_SOURCE_ONLY = "source_only"
BRANCH_TARGET_ONLY = "target_only"
BRANCH_BOTH_OFF = "both_off"

MIN_PAIRS = 3  # minimum real pairs trusted for median/stats
MIN_CALIBRATION_PAIRS = 20  # minimum real resting pairs required for auto-calibration

FRESH_PAIR_MINUTES = 10  # fresh real pair age threshold
RECENT_PAIRS_MINUTES = 60  # window for full-weight same-state median
RECENT_BLEND_MINUTES = 180  # fade-out window from recent pairs to resting/base offset
RECENT_PAIRS_MAX = 6  # max pairs used in recent median
REST_WINDOW_MINUTES = 24 * 60  # resting-state median window
TAIL_RECORDS = 6  # post-period blending length (cycles)
HISTORY_LIMIT = 600  # max historical real pairs loaded (~2 days at 5 min)
PERIODS_LIMIT = 200  # max recent periods loaded per table
PERIODS_FOR_STATS = 5  # number of recent closed periods averaged
STATS_REFRESH_LIMIT = 20  # max periods calculated per refresh call
BEFORE_PAIRS = 6  # real pairs before period start for diff_before
NOMINAL_STEP_MINUTES = 5  # nominal polling interval
RATIO_MIN, RATIO_MAX = 0.5, 2.0  # allowed target/source AH ratio bounds
STEP_PERCENTILE = 95  # percentile of historical step deltas
STEP_MIN_SAMPLES = 20  # minimum step samples before using percentile
STEP_MIN_LIMIT = 0.3  # minimum allowed temperature step limit (C)
DEFAULT_STEP_LIMITS = {
    STATE_REST: 0.5,
    STATE_VENT: 1.5,
    STATE_HEAT: 1.5,
    STATE_BOTH: 2.0,
    STATE_TAIL: 1.0,
}
DEFAULT_HUMI_STEP_LIMITS = {
    STATE_REST: 2.0,
    STATE_VENT: 6.0,
    STATE_HEAT: 4.0,
    STATE_BOTH: 8.0,
    STATE_TAIL: 4.0,
}
MAX_GAP_NORMALIZE_MINUTES = 120.0  # max closed dropout gap duration (2 hours)
MAX_GAP_NORMALIZE_ROWS = 240  # safety cap on backward scan rows (~2h at 30s intervals)

# Period tables: kind -> (table_name, status_col, stop_cycles_col).
_PERIOD_TABLES = {
    STATE_VENT: ("ventilation_table", "status_ventilation", "stop_vent_plus"),
    STATE_HEAT: ("history_of_heating", "status_heating", "stop_heat_plus"),
}

_SENSOR_COLUMN_TYPES: Dict[str, str] = {
    "temp": "REAL",
    "humi": "REAL",
    "a_humi": "REAL",
    "dp": "REAL",
    "voltage": "REAL",
    "sensor_or_calc": "BOOLEAN",
}


# --- Internal restoration structures and helpers ---


class _Pair(NamedTuple):
    """Historical real sensor pair (source & target both sensor_or_calc=1)."""

    id: int
    ts: Any
    source_temp: float
    target_temp: float
    diff: float  # target_temp - source_temp
    ratio: Optional[float]  # a_target / a_source
    state: str = STATE_REST
    tail_step: int = 0
    branch_state: str = BRANCH_BOTH_ON


class _Period(NamedTuple):
    """Ventilation or heating period. end=None when still open."""

    id: int
    end: Optional[int]
    kind: str
    row: Dict[str, Any]


class _Choice(NamedTuple):
    """Selected temperature offset (target - source) and AH ratio (target / source)."""

    diff: float
    ratio: float
    source: str
    unheated_guard: bool = False


@contextmanager
def _connection(
    conn: Optional[sqlite3.Connection],
) -> Generator[sqlite3.Connection, None, None]:
    """Yield passed connection or open a managed connection."""
    if conn is not None:
        yield conn
    else:
        with get_db_connection() as own_conn:
            yield own_conn


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _to_dt(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def _minutes_between(later: Any, earlier: Any) -> Optional[float]:
    a, b = _to_dt(later), _to_dt(earlier)
    if a is None or b is None:
        return None
    try:
        return (a - b).total_seconds() / 60.0
    except TypeError:
        return None


def _age_minutes(now_ts: Any, ts: Any) -> float:
    minutes = _minutes_between(now_ts, ts)
    return float("inf") if minutes is None else minutes


def _median_or(values: List[Optional[float]], default: float) -> float:
    clean = [v for v in values if v is not None]
    return float(statistics.median(clean)) if clean else default


def _median_ratio(pairs: List[_Pair], default: float = 1.0) -> float:
    return _median_or([p.ratio for p in pairs], default)


def _percentile(values: List[float], pct: float) -> float:
    s = sorted(values)
    k = (len(s) - 1) * pct / 100.0
    lo, hi = int(math.floor(k)), int(math.ceil(k))
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def _pair_from_row(
    row: Dict[str, Any],
    target_id: int,
    source_id: int,
    require_humidity: bool = False,
) -> Optional[_Pair]:
    """
    Build a _Pair for (target_id, source_id) from a table_sensor_data row.
    Supports temperature-only pairs (ratio=None) unless require_humidity=True.
    """
    src_t = row.get(f"temp_{source_id}")
    tgt_t = row.get(f"temp_{target_id}")
    if src_t is None or tgt_t is None:
        return None

    src_h = row.get(f"humi_{source_id}")
    tgt_h = row.get(f"humi_{target_id}")
    if require_humidity and (src_h is None or tgt_h is None):
        return None

    ratio = None
    if src_h is not None and tgt_h is not None:
        ah_src = _abs_humi(float(src_t), float(src_h))
        ah_tgt = _abs_humi(float(tgt_t), float(tgt_h))
        if ah_src and ah_tgt:
            r = ah_tgt / ah_src
            if RATIO_MIN <= r <= RATIO_MAX:
                ratio = r

    return _Pair(
        row["id"],
        row.get("timestamp"),
        float(src_t),
        float(tgt_t),
        float(tgt_t) - float(src_t),
        ratio,
    )


def _load_periods(
    c: sqlite3.Connection, limit: Optional[int] = PERIODS_LIMIT
) -> List[_Period]:
    """Load recent ventilation and heating periods sorted chronologically."""
    periods: List[_Period] = []
    for kind, (table, status_col, stop_col) in _PERIOD_TABLES.items():
        try:
            rows = (
                crud.get_sync(table, limit=limit, conn=c)
                if limit is not None
                else crud.get_sync(table, start=1, order_col="id", order_asc=True, conn=c)
            )
        except sqlite3.OperationalError:
            continue
        rows = sorted(
            (r for r in rows if r.get("id") and r["id"] > 0), key=lambda r: r["id"]
        )
        for i, row in enumerate(rows):
            start = int(row["id"])
            if row.get(status_col):
                end = int(rows[i + 1]["id"]) - 1 if i + 1 < len(rows) else None
            else:
                end = start + int(row.get(stop_col) or 0)
            periods.append(_Period(start, end, kind, row))
    return periods


def _active_period(periods: List[_Period], kind: str, rec_id: int) -> Optional[_Period]:
    """Return the active (open or containing rec_id) period of the requested kind."""
    matched: Optional[_Period] = None
    for p in periods:
        if p.kind != kind or p.id > rec_id:
            continue
        if p.end is None or rec_id <= p.end:
            if matched is None or p.id > matched.id:
                matched = p
    return matched


def _state_at(
    rec_id: int, periods: List[_Period]
) -> Tuple[str, int, Optional[_Period]]:
    """Determine system operating state at table_sensor_data id=rec_id."""
    in_vent = in_heat = False
    last_ended: Optional[_Period] = None
    for p in periods:
        if p.id > rec_id:
            continue
        if p.end is None or rec_id <= p.end:
            if p.kind == STATE_VENT:
                in_vent = True
            else:
                in_heat = True
        elif last_ended is None or p.end > last_ended.end:
            last_ended = p
    if in_vent and in_heat:
        return STATE_BOTH, 0, None
    if in_vent:
        return STATE_VENT, 0, None
    if in_heat:
        return STATE_HEAT, 0, None
    if last_ended is not None:
        step = rec_id - last_ended.end
        if 1 <= step <= TAIL_RECORDS:
            return STATE_TAIL, step, last_ended
    return STATE_REST, 0, None


def _load_branch_history_map(
    c: sqlite3.Connection,
    start_id: Optional[int] = None,
    stop_id: Optional[int] = None,
) -> Dict[int, Tuple[Set[int], bool]]:
    """Load heating_branch_history switch events up to stop_id as {event_id: (active_branch_ids, heating_on)}."""
    try:
        conds: List[str] = []
        params: List[Any] = []
        if stop_id is not None:
            conds.append("id <= ?")
            params.append(int(stop_id))
        sql = "SELECT id, active_branches, heating_on FROM heating_branch_history"
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY id ASC;"
        rows = crud.query_sync(sql, tuple(params), conn=c)
        return {
            int(r["id"]): (
                parse_active_branches_json(r.get("active_branches")),
                bool(r.get("heating_on", 0)),
            )
            for r in rows
            if r.get("id") is not None
        }
    except sqlite3.OperationalError:
        return {}


def pair_branch_state(
    row_id: int,
    target_branch: int,
    source_branch: int,
    branch_history_by_id: Dict[int, Tuple[Set[int], bool]],
    fallback_active_branches: Set[int],
    fallback_heating_on: bool = True,
    sorted_history_ids: Optional[List[int]] = None,
) -> str:
    """
    Determine branch pairing state ('both_on', 'source_only', 'target_only', 'both_off')
    for a (target, source) sensor link at cycle row_id.
    """
    if branch_history_by_id:
        if row_id in branch_history_by_id:
            active_set = branch_history_by_id[int(row_id)][0]
        else:
            keys = (
                sorted_history_ids
                if sorted_history_ids is not None
                else sorted(branch_history_by_id.keys())
            )
            idx = bisect_right(keys, int(row_id)) - 1
            active_set = (
                branch_history_by_id[keys[idx]][0]
                if idx >= 0
                else fallback_active_branches
            )
    else:
        active_set = fallback_active_branches

    heating_on = bool(fallback_heating_on)
    t_on = heating_on and (target_branch <= 0 or target_branch in active_set)
    s_on = heating_on and (source_branch <= 0 or source_branch in active_set)

    if t_on and s_on:
        return BRANCH_BOTH_ON
    if s_on and not t_on:
        return BRANCH_SOURCE_ONLY
    if t_on and not s_on:
        return BRANCH_TARGET_ONLY
    return BRANCH_BOTH_OFF


def _resolve_branch_pairing(
    target_branch: int,
    source_branch: int,
    active_branches: Set[int],
    heating_on: bool,
) -> str:
    """Resolve current branch_state for (target_branch, source_branch) under active_branches."""
    t_on = heating_on and (target_branch <= 0 or target_branch in active_branches)
    s_on = heating_on and (source_branch <= 0 or source_branch in active_branches)
    if t_on and s_on:
        return BRANCH_BOTH_ON
    if s_on and not t_on:
        return BRANCH_SOURCE_ONLY
    if t_on and not s_on:
        return BRANCH_TARGET_ONLY
    return BRANCH_BOTH_OFF


def _load_pairs(
    c: sqlite3.Connection,
    target_id: int,
    source_id: int,
    periods: List[_Period],
    target_branch: int = 0,
    source_branch: int = 0,
    branch_history_by_id: Optional[Dict[int, Tuple[Set[int], bool]]] = None,
    fallback_active_branches: Optional[Set[int]] = None,
) -> Tuple[List[_Pair], Dict[int, Tuple[Set[int], bool]]]:
    """Load recent real pairs (oldest to newest) where both sensors were live."""
    where_flags = {
        f"sensor_or_calc_{target_id}": 1,
        f"sensor_or_calc_{source_id}": 1,
    }
    try:
        rows = crud.get_sync(
            "table_sensor_data",
            where=where_flags,
            order_asc=False,
            limit=HISTORY_LIMIT,
            conn=c,
        )
    except sqlite3.OperationalError:
        return [], {}

    if branch_history_by_id is None:
        max_id = max((int(r["id"]) for r in rows), default=None)
        branch_history_by_id = _load_branch_history_map(c, stop_id=max_id)
    if fallback_active_branches is None:
        fallback_active_branches = set(get_active_branch_ids_sync(conn=c))
    sorted_history_ids = sorted(branch_history_by_id.keys())

    pairs: List[_Pair] = []
    for row in reversed(rows):
        pair = _pair_from_row(row, target_id, source_id)
        if pair is None:
            continue
        state, tail_step, _ = _state_at(pair.id, periods)
        b_state = pair_branch_state(
            pair.id,
            target_branch,
            source_branch,
            branch_history_by_id,
            fallback_active_branches,
            fallback_heating_on=(state in (STATE_HEAT, STATE_BOTH)),
            sorted_history_ids=sorted_history_ids,
        )
        pairs.append(pair._replace(state=state, tail_step=tail_step, branch_state=b_state))
    return pairs, branch_history_by_id


def _load_link_period_stats(
    c: sqlite3.Connection,
    link_id: int,
    period_kind: str,
    branch_state: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Load recent closed period_link_stats rows for a given link and period kind.
    When branch_state is specified (for heating periods), matches ONLY that exact
    branch_state and NEVER falls back to another branch configuration.
    """
    where: Dict[str, Any] = {"link_id": link_id, "period_kind": period_kind}
    if branch_state is not None and period_kind == STATE_HEAT:
        where["branch_state"] = branch_state

    rows = crud.get_sync(
        "period_link_stats",
        where=where,
        order_col="period_id",
        order_asc=False,
        limit=PERIODS_FOR_STATS * 4,
        conn=c,
    )
    result: List[Dict[str, Any]] = []
    for row in rows:
        if (row.get("real_pairs") or 0) >= MIN_PAIRS and row.get(
            "diff_median"
        ) is not None:
            result.append(row)
            if len(result) >= PERIODS_FOR_STATS:
                break
    return result


def _rest_choice(
    pairs: List[_Pair], now_ts: Any, fallback_ratio: float
) -> Optional[_Choice]:
    rest = [
        p
        for p in pairs
        if p.state == STATE_REST and _age_minutes(now_ts, p.ts) <= REST_WINDOW_MINUTES
    ]
    if not rest:
        return None
    return _Choice(
        float(statistics.median([p.diff for p in rest])),
        _median_ratio(rest, fallback_ratio),
        "rest_24h",
    )


def _smooth_recent_choice(
    same: List[_Pair],
    base: _Choice,
    now_ts: Any,
    fallback_ratio: float,
) -> Optional[_Choice]:
    """
    Choose fresh/recent pair offset with a smooth linear fade toward `base`
    over (RECENT_PAIRS_MINUTES .. RECENT_BLEND_MINUTES) to avoid sudden drops
    when real pairs age out.
    """
    if not same:
        return None

    last = same[-1]
    age = _age_minutes(now_ts, last.ts)
    if age < 0:
        age = 0.0

    if age <= FRESH_PAIR_MINUTES:
        return _Choice(last.diff, last.ratio or fallback_ratio, "fresh_pair")

    if age <= RECENT_PAIRS_MINUTES:
        recent = [
            p for p in same if _age_minutes(now_ts, p.ts) <= RECENT_PAIRS_MINUTES
        ][-RECENT_PAIRS_MAX:]
        if len(recent) >= MIN_PAIRS:
            return _Choice(
                float(statistics.median([p.diff for p in recent])),
                _median_ratio(recent, fallback_ratio),
                "recent_pairs",
            )
        w = max(
            0.0,
            min(
                1.0,
                (RECENT_PAIRS_MINUTES - age)
                / max(1.0, RECENT_PAIRS_MINUTES - FRESH_PAIR_MINUTES),
            ),
        )
        last_ratio = last.ratio or fallback_ratio
        return _Choice(
            base.diff + (last.diff - base.diff) * w,
            base.ratio + (last_ratio - base.ratio) * w,
            "recent_blend",
        )

    if age <= RECENT_BLEND_MINUTES:
        anchor_pairs = [
            p
            for p in same
            if _age_minutes(last.ts, p.ts) <= RECENT_PAIRS_MINUTES
        ][-RECENT_PAIRS_MAX:]
        if not anchor_pairs:
            anchor_pairs = [last]
        anchor_diff = float(statistics.median([p.diff for p in anchor_pairs]))
        anchor_ratio = _median_ratio(anchor_pairs, fallback_ratio)
        w = max(
            0.0,
            min(
                1.0,
                (RECENT_BLEND_MINUTES - age)
                / max(1.0, RECENT_BLEND_MINUTES - RECENT_PAIRS_MINUTES),
            ),
        )
        return _Choice(
            base.diff + (anchor_diff - base.diff) * w,
            base.ratio + (anchor_ratio - base.ratio) * w,
            "recent_blend",
        )

    return None


def _choose_diff_for_link(
    c: sqlite3.Connection,
    link: Dict[str, Any],
    pairs: List[_Pair],
    state: str,
    tail_step: int,
    last_ended: Optional[_Period],
    now_ts: Any,
    fallback_diff: float,
    fallback_ratio: float,
    branch_state: str = BRANCH_BOTH_ON,
    ended_branch_state: Optional[str] = None,
    prev_diff: Optional[float] = None,
) -> Tuple[_Choice, str]:
    """
    Select temperature diff (target - source), AH ratio (target / source),
    and effective step-limit state strictly respecting heating branch states.
    """
    base = _rest_choice(pairs, now_ts, fallback_ratio) or _Choice(
        fallback_diff, fallback_ratio, "link_defaults"
    )
    link_id = int(link["id"])

    # 1. Both heating branches OFF: heating in other rooms must not disturb this link.
    if state == STATE_HEAT and branch_state == BRANCH_BOTH_OFF:
        rest_pairs = [p for p in pairs if p.state == STATE_REST]
        recent_choice = _smooth_recent_choice(rest_pairs, base, now_ts, fallback_ratio)
        if recent_choice is not None:
            return recent_choice._replace(source=f"{recent_choice.source}_branch_off"), STATE_REST
        return base._replace(source=f"{base.source}_branch_off"), STATE_REST

    if state == STATE_BOTH and branch_state == BRANCH_BOTH_OFF:
        vent_pairs = [p for p in pairs if p.state == STATE_VENT]
        recent_choice = _smooth_recent_choice(vent_pairs, base, now_ts, fallback_ratio)
        if recent_choice is not None:
            return recent_choice._replace(source=f"{recent_choice.source}_vent_branch_off"), STATE_VENT
        vent_stats = _load_link_period_stats(c, link_id, STATE_VENT)
        if vent_stats:
            return (
                _Choice(
                    float(statistics.median([r["diff_median"] for r in vent_stats])),
                    _median_or(
                        [r.get("ah_ratio_median") for r in vent_stats], fallback_ratio
                    ),
                    "period_stats_vent_branch_off",
                ),
                STATE_VENT,
            )
        return base._replace(source=f"{base.source}_vent_branch_off"), STATE_VENT

    # 2. Target branch OFF while source branch ON (source_only):
    # Strictly forbid falling back to both_on; if no exact source_only history exists,
    # enable unheated_guard so target does not copy source radiator warming.
    if state in (STATE_HEAT, STATE_BOTH) and branch_state == BRANCH_SOURCE_ONLY:
        same = [
            p
            for p in pairs
            if p.state == state and p.branch_state == BRANCH_SOURCE_ONLY
        ]
        recent_choice = _smooth_recent_choice(same, base, now_ts, fallback_ratio)
        if recent_choice is not None:
            return recent_choice, STATE_REST

        if state == STATE_HEAT:
            stats_rows = _load_link_period_stats(
                c, link_id, STATE_HEAT, branch_state=BRANCH_SOURCE_ONLY
            )
            if stats_rows:
                return (
                    _Choice(
                        float(statistics.median([r["diff_median"] for r in stats_rows])),
                        _median_or(
                            [r.get("ah_ratio_median") for r in stats_rows],
                            fallback_ratio,
                        ),
                        "period_stats_source_only",
                    ),
                    STATE_REST,
                )

        return (
            _Choice(
                base.diff,
                base.ratio,
                f"{base.source}_source_only_guard",
                unheated_guard=True,
            ),
            STATE_REST,
        )

    # 3. Target branch ON (both_on / target_only) or ventilation without heating.
    if state in (STATE_HEAT, STATE_BOTH):
        same = [
            p for p in pairs if p.state == state and p.branch_state == branch_state
        ]
    else:
        same = [p for p in pairs if p.state == state]

    recent_choice = _smooth_recent_choice(same, base, now_ts, fallback_ratio)
    if recent_choice is not None:
        return recent_choice, state

    if state in (STATE_VENT, STATE_HEAT):
        stats_rows = _load_link_period_stats(
            c,
            link_id,
            state,
            branch_state=branch_state if state == STATE_HEAT else None,
        )
        if stats_rows:
            return (
                _Choice(
                    float(statistics.median([r["diff_median"] for r in stats_rows])),
                    _median_or(
                        [r.get("ah_ratio_median") for r in stats_rows], fallback_ratio
                    ),
                    "period_stats",
                ),
                state,
            )

    # 4. Post-period TAIL state: respect the branch state of the ended period.
    if state == STATE_TAIL and last_ended is not None:
        if last_ended.kind == STATE_HEAT:
            effective_ended_branch = ended_branch_state or BRANCH_BOTH_OFF
            if effective_ended_branch == BRANCH_BOTH_OFF:
                return base._replace(source=f"{base.source}_tail_branch_off"), STATE_REST

            ended_rows = crud.get_sync(
                "period_link_stats",
                where={
                    "period_kind": STATE_HEAT,
                    "period_id": last_ended.id,
                    "link_id": link_id,
                    "branch_state": effective_ended_branch,
                },
                limit=1,
                conn=c,
            )
            row = ended_rows[0] if ended_rows else None
            if (
                row
                and (row.get("real_pairs") or 0) >= MIN_PAIRS
                and row.get("diff_end") is not None
            ):
                w = tail_step / TAIL_RECORDS
                end_ratio = row.get("ah_ratio_median") or base.ratio
                step_state = (
                    STATE_REST
                    if effective_ended_branch == BRANCH_SOURCE_ONLY
                    else STATE_TAIL
                )
                return (
                    _Choice(
                        float(row["diff_end"]) + (base.diff - float(row["diff_end"])) * w,
                        float(end_ratio) + (base.ratio - float(end_ratio)) * w,
                        f"tail_blend_{effective_ended_branch}",
                    ),
                    step_state,
                )

            if effective_ended_branch == BRANCH_SOURCE_ONLY:
                if prev_diff is not None:
                    w = tail_step / TAIL_RECORDS
                    return (
                        _Choice(
                            float(prev_diff) + (base.diff - float(prev_diff)) * w,
                            base.ratio,
                            "tail_blend_source_only_prev",
                        ),
                        STATE_REST,
                    )
                return base._replace(source=f"{base.source}_tail_source_only"), STATE_REST

            return base, STATE_TAIL

        ended_rows = crud.get_sync(
            "period_link_stats",
            where={
                "period_kind": last_ended.kind,
                "period_id": last_ended.id,
                "link_id": link_id,
            },
            limit=1,
            conn=c,
        )
        row = ended_rows[0] if ended_rows else None
        if (
            row
            and (row.get("real_pairs") or 0) >= MIN_PAIRS
            and row.get("diff_end") is not None
        ):
            w = tail_step / TAIL_RECORDS
            end_ratio = row.get("ah_ratio_median") or base.ratio
            return (
                _Choice(
                    float(row["diff_end"]) + (base.diff - float(row["diff_end"])) * w,
                    float(end_ratio) + (base.ratio - float(end_ratio)) * w,
                    "tail_blend",
                ),
                STATE_TAIL,
            )

    return base, state


def _step_limits(pairs: List[_Pair]) -> Dict[str, float]:
    """Compute per-state target temperature step limits from historical real steps."""
    steps: Dict[str, List[float]] = {s: [] for s in DEFAULT_STEP_LIMITS}
    for prev, cur in zip(pairs, pairs[1:]):
        if cur.id - prev.id != 1:
            continue
        steps[cur.state].append(abs(cur.target_temp - prev.target_temp))
    limits: Dict[str, float] = {}
    for state, default in DEFAULT_STEP_LIMITS.items():
        vals = steps[state]
        if len(vals) >= STEP_MIN_SAMPLES:
            limits[state] = max(_percentile(vals, STEP_PERCENTILE), STEP_MIN_LIMIT)
        else:
            limits[state] = default
    return limits


def _limit_step(new: float, prev: Optional[float], limit: float, steps: int) -> float:
    if prev is None:
        return new
    max_delta = limit * max(1, steps)
    return min(max(new, prev - max_delta), prev + max_delta)


# --- Period link statistics calculation (branch-aware) ---


def _compute_period_link_stats_rows(
    c: sqlite3.Connection,
    kind: str,
    start: int,
    end: int,
    link: Dict[str, Any],
    sensor_branches: Optional[Dict[int, int]] = None,
    branch_history_by_id: Optional[Dict[int, Tuple[Set[int], bool]]] = None,
    fallback_active_branches: Optional[Set[int]] = None,
) -> List[Dict[str, Any]]:
    """
    Compute branch-aware statistics rows for a single sensor link over closed period [start, end].
    For heating periods, groups pairs by branch_state ('both_on', 'source_only', 'target_only', 'both_off').
    For ventilation periods, records a single 'both_on' row.
    """
    target_id = int(link["target_sensor_id"])
    source_id = int(link["source_sensor_id"])
    link_id = int(link["id"])

    if sensor_branches is None:
        s_rows = crud.get_sync("name_sensor", start=1, conn=c)
        sensor_branches = {int(s["id"]): int(s.get("branch", 0) or 0) for s in s_rows}

    target_branch = sensor_branches.get(target_id, 0)
    source_branch = sensor_branches.get(source_id, 0)

    if kind == STATE_HEAT and branch_history_by_id is None:
        branch_history_by_id = _load_branch_history_map(c, start, end)
    if kind == STATE_HEAT and fallback_active_branches is None:
        fallback_active_branches = set(get_active_branch_ids_sync(conn=c))

    where_flags = {
        f"sensor_or_calc_{target_id}": 1,
        f"sensor_or_calc_{source_id}": 1,
    }

    def _empty_stat(b_state: str) -> Dict[str, Any]:
        return {
            "period_kind": kind,
            "period_id": start,
            "link_id": link_id,
            "branch_state": b_state,
            "real_pairs": 0,
            "start_diff": None,
            "diff_before": None,
            "diff_median": None,
            "diff_end": None,
            "ah_ratio_median": None,
        }

    try:
        rows = crud.get_sync(
            "table_sensor_data", where=where_flags, start=start, stop=end, conn=c
        )
    except sqlite3.OperationalError:
        return [_empty_stat(BRANCH_BOTH_ON)]

    start_rows = crud.get_sync("table_sensor_data", pk=start, conn=c)
    start_pair = (
        _pair_from_row(start_rows[0], target_id, source_id) if start_rows else None
    )

    before_rows = crud.get_sync(
        "table_sensor_data",
        where=where_flags,
        stop=start - 1,
        order_asc=False,
        limit=BEFORE_PAIRS * 3,
        conn=c,
    )
    before = [
        p
        for p in (_pair_from_row(r, target_id, source_id) for r in before_rows)
        if p is not None
    ][:BEFORE_PAIRS]
    diff_before_val = (
        round(float(statistics.median([p.diff for p in before])), 2) if before else None
    )

    sorted_hist_ids = (
        sorted(branch_history_by_id.keys()) if branch_history_by_id else None
    )
    grouped_pairs: Dict[str, List[_Pair]] = {}
    for r in rows:
        pair = _pair_from_row(r, target_id, source_id)
        if pair is None:
            continue
        if kind == STATE_HEAT:
            b_state = pair_branch_state(
                int(r["id"]),
                target_branch,
                source_branch,
                branch_history_by_id or {},
                fallback_active_branches or set(),
                fallback_heating_on=True,
                sorted_history_ids=sorted_hist_ids,
            )
        else:
            b_state = BRANCH_BOTH_ON
        grouped_pairs.setdefault(b_state, []).append(pair)

    if not grouped_pairs:
        st = _empty_stat(BRANCH_BOTH_ON)
        if start_pair is not None:
            st["start_diff"] = round(start_pair.diff, 2)
        return [st]

    results: List[Dict[str, Any]] = []
    for b_state, pairs in grouped_pairs.items():
        st = _empty_stat(b_state)
        st["real_pairs"] = len(pairs)
        if start_pair is not None:
            st["start_diff"] = round(start_pair.diff, 2)
        if len(pairs) >= MIN_PAIRS:
            st["diff_median"] = round(float(statistics.median([p.diff for p in pairs])), 2)
            st["diff_end"] = round(pairs[-1].diff, 2)
            ratios = [p.ratio for p in pairs if p.ratio is not None]
            if ratios:
                st["ah_ratio_median"] = round(float(statistics.median(ratios)), 3)
            st["diff_before"] = diff_before_val
        results.append(st)

    return results


def _compute_period_link_stats(
    c: sqlite3.Connection,
    kind: str,
    start: int,
    end: int,
    link: Dict[str, Any],
) -> Dict[str, Any]:
    """Single-row compatibility helper returning primary branch_state stats."""
    rows = _compute_period_link_stats_rows(c, kind, start, end, link)
    for r in rows:
        if r.get("branch_state") == BRANCH_BOTH_ON:
            return r
    return rows[0]


def refresh_period_stats(
    conn: Optional[sqlite3.Connection] = None, limit: int = STATS_REFRESH_LIMIT
) -> int:
    """Lazily compute and persist branch-aware period_link_stats rows for closed periods."""
    done = 0
    try:
        with _connection(conn) as c:
            links = crud.get_sync(
                "sensor_links", start=1, order_col="id", order_asc=True, conn=c
            )
            if not links:
                return 0

            last = crud.get_sync("table_sensor_data", conn=c)
            last_id = int(last[0]["id"]) if last else 0
            if last_id <= 0:
                return 0

            s_rows = crud.get_sync("name_sensor", start=1, conn=c)
            sensor_branches = {
                int(s["id"]): int(s.get("branch", 0) or 0) for s in s_rows
            }
            active_branches_set = set(get_active_branch_ids_sync(conn=c))

            existing_rows = crud.query_sync(
                "SELECT period_kind, period_id, link_id FROM period_link_stats;",
                conn=c,
            )
            existing_triples: Set[Tuple[str, int, int]] = {
                (r["period_kind"], int(r["period_id"]), int(r["link_id"]))
                for r in existing_rows
            }

            to_upsert: List[Dict[str, Any]] = []
            for kind, (table, status_col, stop_col) in _PERIOD_TABLES.items():
                closed_rows = crud.get_sync(
                    table,
                    where={status_col: 0},
                    order_asc=False,
                    limit=PERIODS_LIMIT,
                    conn=c,
                )
                periods_processed = 0
                for row in closed_rows:
                    start = int(row["id"])
                    if start <= 0:
                        continue
                    end = start + int(row.get(stop_col) or 0)
                    if end > last_id:
                        continue

                    missing_links = [
                        lk
                        for lk in links
                        if (kind, start, int(lk["id"])) not in existing_triples
                    ]
                    if not missing_links:
                        continue

                    b_hist = (
                        _load_branch_history_map(c, start, end)
                        if kind == STATE_HEAT
                        else {}
                    )
                    for lk in missing_links:
                        stats_rows = _compute_period_link_stats_rows(
                            c,
                            kind,
                            start,
                            end,
                            lk,
                            sensor_branches=sensor_branches,
                            branch_history_by_id=b_hist,
                            fallback_active_branches=active_branches_set,
                        )
                        to_upsert.extend(stats_rows)
                        existing_triples.add((kind, start, int(lk["id"])))

                    periods_processed += 1
                    if periods_processed >= limit:
                        break

            if to_upsert:
                sql = (
                    "INSERT INTO period_link_stats "
                    "(period_kind, period_id, link_id, branch_state, real_pairs, start_diff, "
                    "diff_before, diff_median, diff_end, ah_ratio_median) "
                    "VALUES (:period_kind, :period_id, :link_id, :branch_state, :real_pairs, :start_diff, "
                    ":diff_before, :diff_median, :diff_end, :ah_ratio_median) "
                    "ON CONFLICT(period_kind, period_id, link_id, branch_state) DO UPDATE SET "
                    "real_pairs = excluded.real_pairs, "
                    "start_diff = excluded.start_diff, "
                    "diff_before = excluded.diff_before, "
                    "diff_median = excluded.diff_median, "
                    "diff_end = excluded.diff_end, "
                    "ah_ratio_median = excluded.ah_ratio_median;"
                )
                crud.query_sync(sql, to_upsert, conn=c)
                done = len(to_upsert)
    except sqlite3.OperationalError as exc:
        work_log.warning(
            f"Period link stats refresh skipped/failed: {exc}",
            extra={
                "i18n_key": "log.period_stats_failed",
                "i18n_params": {"error": str(exc)},
            },
        )
        return 0
    return done


# --- Auto-calibration & Physical Sensor Transfer Wizard ---


def _collect_rest_real_pairs_for_link(
    c: sqlite3.Connection,
    target_id: int,
    source_id: int,
    periods: List[_Period],
    max_rows: int = HISTORY_LIMIT * 4,
) -> List[_Pair]:
    """Load real resting-state pairs (sensor_or_calc=1 on both sides) for calibration."""
    t_id = int(target_id)
    s_id = int(source_id)
    if t_id < 1 or s_id < 1:
        return []
    try:
        rows = crud.query_sync(
            f"SELECT id, timestamp, "
            f"temp_{t_id}, humi_{t_id}, temp_{s_id}, humi_{s_id} "
            f"FROM table_sensor_data "
            f"WHERE sensor_or_calc_{t_id} = 1 AND sensor_or_calc_{s_id} = 1 "
            f"ORDER BY id DESC LIMIT ?;",
            (int(max_rows),),
            conn=c,
        )
    except sqlite3.OperationalError:
        return []

    rest_pairs: List[_Pair] = []
    for r in reversed(rows):
        pair = _pair_from_row(r, target_id, source_id)
        if pair is None:
            continue
        state, _, _ = _state_at(pair.id, periods)
        if state == STATE_REST:
            rest_pairs.append(pair)
    return rest_pairs


def get_calibration_readiness_sync(
    conn: Optional[sqlite3.Connection] = None,
    min_pairs: int = MIN_CALIBRATION_PAIRS,
) -> Dict[int, Dict[str, Any]]:
    """Return {link_id: {'rest_pairs': int, 'ready': bool, 'min_pairs': int, 'need': int}}."""
    with _connection(conn) as c:
        try:
            links = crud.get_sync("sensor_links", start=1, order_col="id", conn=c)
        except sqlite3.OperationalError:
            return {}
        if not links:
            return {}
        periods = _load_periods(c, limit=2000)
        result: Dict[int, Dict[str, Any]] = {}
        for lk in links:
            lid = int(lk["id"])
            rest_pairs = _collect_rest_real_pairs_for_link(
                c,
                int(lk["target_sensor_id"]),
                int(lk["source_sensor_id"]),
                periods,
            )
            cnt = len(rest_pairs)
            result[lid] = {
                "rest_pairs": cnt,
                "ready": cnt >= min_pairs,
                "min_pairs": min_pairs,
                "need": max(0, min_pairs - cnt),
            }
        return result


def calibrate_sensor_links_sync(
    conn: Optional[sqlite3.Connection] = None,
    link_id: Optional[int] = None,
    min_pairs: int = MIN_CALIBRATION_PAIRS,
) -> int:
    """
    Auto-calibrate sensor_links from historical live resting pairs.
    Sets temp_offset, resets temp_gradient_per_m=0.0, updates ah_ratio when valid,
    and records auto_calibrated_at and calibration_pairs.
    """
    with _connection(conn) as c:
        if link_id is not None:
            links = crud.get_sync("sensor_links", pk=link_id, pk_col="id", conn=c)
        else:
            links = crud.get_sync(
                "sensor_links", start=1, order_col="id", order_asc=True, conn=c
            )
        if not links:
            return 0

        periods = _load_periods(c, limit=2000)
        now_str = _now_str()
        updated = 0

        for lk in links:
            lid = int(lk["id"])
            rest_pairs = _collect_rest_real_pairs_for_link(
                c,
                int(lk["target_sensor_id"]),
                int(lk["source_sensor_id"]),
                periods,
            )
            if len(rest_pairs) < min_pairs:
                continue

            new_offset = round(float(statistics.median([p.diff for p in rest_pairs])), 3)
            ratios = [p.ratio for p in rest_pairs if p.ratio is not None]
            new_ratio = (
                round(
                    min(RATIO_MAX, max(RATIO_MIN, float(statistics.median(ratios)))),
                    3,
                )
                if ratios
                else float(lk.get("ah_ratio") or 1.0)
            )

            patch = {
                "id": lid,
                "temp_offset": new_offset,
                "temp_gradient_per_m": 0.0,
                "ah_ratio": new_ratio,
                "auto_calibrated_at": now_str,
                "calibration_pairs": len(rest_pairs),
            }
            crud.update_sync("sensor_links", [patch], pk_col="id", conn=c)
            updated += 1
            work_log.info(
                f"Auto-calibrated link #{lid}: offset={new_offset:.2f}°C, ah_ratio={new_ratio:.3f} ({len(rest_pairs)} pairs).",
                extra={
                    "i18n_key": "log.auto_calibrated",
                    "i18n_params": {
                        "id": lid,
                        "offset": new_offset,
                        "ratio": new_ratio,
                        "pairs": len(rest_pairs),
                    },
                },
            )

        if updated > 0:
            invalidate_climate_cache()
        return updated


def run_daily_climate_maintenance_sync(
    conn: Optional[sqlite3.Connection] = None,
) -> Dict[str, int]:
    """
    Run heavy climate restoration maintenance once at startup and daily after 00:00:
      1. Pre-compute period_link_stats for closed heating/ventilation periods.
      2. Auto-calibrate sensor_links (temp_offset and ah_ratio) from live rest pairs.
    """
    with _connection(conn) as c:
        stats_updated = refresh_period_stats(conn=c, limit=PERIODS_LIMIT)
        calibrated_links = calibrate_sensor_links_sync(conn=c)
        if stats_updated > 0 or calibrated_links > 0:
            work_log.info(
                f"Daily climate maintenance completed: period_stats={stats_updated}, calibrated_links={calibrated_links}."
            )
        return {
            "period_stats": stats_updated,
            "calibrated_links": calibrated_links,
        }


async def run_daily_climate_maintenance() -> Dict[str, int]:
    """Async wrapper for daily climate restoration maintenance."""
    return await asyncio.to_thread(run_daily_climate_maintenance_sync)


def transfer_physical_sensor_sync(
    *,
    old_sensor_id: int,
    new_name: str,
    new_mac: str,
    new_room: Optional[str] = None,
    new_height: float = 0.0,
    new_role: str = "temperature_humidity",
    new_branch: int = 0,
    link_as_virtual: bool = True,
    update_heating_pointers: bool = True,
    conn: Optional[sqlite3.Connection] = None,
) -> Dict[str, Any]:
    """
    Atomically transfer a physical BLE sensor to a new room:
      1. Auto-calibrate existing links referencing old_sensor_id (if enough rest pairs).
      2. Create new physical sensor entry (new_id) in name_sensor + dynamic columns in table_sensor_data.
      3. Switch old_sensor_id to virtual (is_real=0, mac=NULL) preserving its ID and history.
      4. Optionally create a 'virtual' link old_sensor_id <- new_id.
      5. Optionally move heating_table.name_id_temp / name_id_humi from old_sensor_id to new_id.
    """
    with _connection(conn) as c:
        if old_sensor_id < 2:
            raise ValueError(t("sensors.err_transfer_not_real"))

        old_rows = crud.get_sync("name_sensor", pk=old_sensor_id, pk_col="id", conn=c)
        if not old_rows:
            raise ValueError(t("sensors.err_transfer_not_real"))
        old_sensor = dict(old_rows[0])
        if not bool(old_sensor.get("is_real", 1)):
            raise ValueError(t("sensors.err_transfer_not_real"))

        now_str = _now_str()

        existing_links = crud.get_sync(
            "sensor_links",
            where={"target_sensor_id": old_sensor_id},
            order_col="priority",
            order_asc=True,
            conn=c,
        )
        calibrated_count = 0
        for lk in existing_links:
            calibrated_count += calibrate_sensor_links_sync(
                conn=c, link_id=int(lk["id"]), min_pairs=MIN_CALIBRATION_PAIRS
            )

        all_sensors = crud.get_sync("name_sensor", start=1, order_col="id", conn=c)
        new_id = max((int(s["id"]) for s in all_sensors), default=1) + 1

        new_sensor_row = {
            "id": new_id,
            "name": str(new_name).strip(),
            "mac": str(new_mac).strip().replace("-", ":").upper(),
            "room": str(new_room).strip() if new_room and str(new_room).strip() else None,
            "height": float(new_height or 0.0),
            "role": str(new_role or "temperature_humidity"),
            "is_real": True,
            "branch": int(new_branch or 0),
            "sort_order": new_id,
            "enabled": True,
            "updated_at": now_str,
        }
        crud.upsert_sync("name_sensor", [new_sensor_row], pk_col="id", conn=c)

        new_cols = {
            f"{prefix}_{new_id}": sql_type
            for prefix, sql_type in _SENSOR_COLUMN_TYPES.items()
        }
        crud.add_columns_sync("table_sensor_data", new_cols, conn=c)

        old_sensor["is_real"] = False
        old_sensor["mac"] = None
        old_sensor["updated_at"] = now_str
        crud.upsert_sync("name_sensor", [old_sensor], pk_col="id", conn=c)

        if link_as_virtual:
            already = crud.get_sync(
                "sensor_links",
                where={
                    "target_sensor_id": old_sensor_id,
                    "source_sensor_id": new_id,
                    "link_type": "virtual",
                },
                conn=c,
            )
            if not already:
                max_prio = max(
                    (int(lk.get("priority", 1) or 1) for lk in existing_links),
                    default=0,
                )
                crud.query_sync(
                    "INSERT INTO sensor_links "
                    "(target_sensor_id, source_sensor_id, link_type, temp_offset, "
                    "temp_gradient_per_m, ah_ratio, priority) "
                    "VALUES (?, ?, 'virtual', 0.0, 0.0, 1.0, ?);",
                    (old_sensor_id, new_id, max_prio + 1),
                    conn=c,
                )

        if update_heating_pointers:
            h_rows = crud.get_sync("heating_table", pk=1, pk_col="id", conn=c)
            if h_rows:
                h_patch: Dict[str, Any] = {"id": 1}
                if h_rows[0].get("name_id_temp") == old_sensor_id:
                    h_patch["name_id_temp"] = new_id
                if h_rows[0].get("name_id_humi") == old_sensor_id:
                    h_patch["name_id_humi"] = new_id
                if len(h_patch) > 1:
                    h_patch["updated_at"] = now_str
                    crud.update_sync("heating_table", [h_patch], pk_col="id", conn=c)

        invalidate_climate_cache()
        work_log.info(
            f"Transferred physical sensor #{old_sensor_id} -> virtual, created physical #{new_id}.",
            extra={
                "i18n_key": "log.sensor_transferred",
                "i18n_params": {"old_id": old_sensor_id, "new_id": new_id},
            },
        )
        return {
            "old_sensor_id": old_sensor_id,
            "new_sensor_id": new_id,
            "calibrated_links": calibrated_count,
        }


# --- Manual Non-BLE Thermometer & Hygrometer Readings ---


def _parse_manual_sensor_ids(raw: Any) -> List[int]:
    """Parse JSON sensor_ids array from manual_sensor_readings row into ordered unique ints >= 2."""
    if raw is None:
        return []
    parsed: Any = raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            return []
    if not isinstance(parsed, (list, tuple)):
        return []
    result: List[int] = []
    seen: Set[int] = set()
    for item in parsed:
        try:
            sid = int(item)
        except (TypeError, ValueError):
            continue
        if sid >= 2 and sid not in seen:
            seen.add(sid)
            result.append(sid)
    return result


def _has_manual_reading_at_cycle(
    c: sqlite3.Connection, sensor_id: int, cycle_id: int
) -> bool:
    """Return True if manual_sensor_readings marks sensor_id as manually entered at cycle_id."""
    try:
        rows = crud.query_sync(
            "SELECT sensor_ids FROM manual_sensor_readings WHERE id = ? LIMIT 1;",
            (int(cycle_id),),
            conn=c,
        )
        if not rows:
            return False
        return int(sensor_id) in _parse_manual_sensor_ids(rows[0].get("sensor_ids"))
    except sqlite3.OperationalError:
        return False


def _add_manual_sensor_to_cycle(
    c: sqlite3.Connection, cycle_id: int, sensor_id: int
) -> None:
    """Attach sensor_id to manual_sensor_readings(id=cycle_id), creating the row if needed."""
    cid = int(cycle_id)
    sid = int(sensor_id)
    rows = crud.query_sync(
        "SELECT sensor_ids FROM manual_sensor_readings WHERE id = ? LIMIT 1;",
        (cid,),
        conn=c,
    )
    if rows:
        sids = _parse_manual_sensor_ids(rows[0].get("sensor_ids"))
        if sid not in sids:
            sids.append(sid)
            crud.query_sync(
                "UPDATE manual_sensor_readings SET sensor_ids = ? WHERE id = ?;",
                (json.dumps(sids), cid),
                conn=c,
            )
    else:
        crud.query_sync(
            "INSERT INTO manual_sensor_readings (id, sensor_ids) VALUES (?, ?);",
            (cid, json.dumps([sid])),
            conn=c,
        )


def _remove_manual_sensor_from_cycle(
    c: sqlite3.Connection, cycle_id: int, sensor_id: int
) -> bool:
    """Detach sensor_id from manual_sensor_readings(id=cycle_id); deletes row if empty."""
    cid = int(cycle_id)
    sid = int(sensor_id)
    rows = crud.query_sync(
        "SELECT sensor_ids FROM manual_sensor_readings WHERE id = ? LIMIT 1;",
        (cid,),
        conn=c,
    )
    if not rows:
        return False
    sids = _parse_manual_sensor_ids(rows[0].get("sensor_ids"))
    if sid not in sids:
        return False
    remaining = [x for x in sids if x != sid]
    if remaining:
        crud.query_sync(
            "UPDATE manual_sensor_readings SET sensor_ids = ? WHERE id = ?;",
            (json.dumps(remaining), cid),
            conn=c,
        )
    else:
        crud.query_sync(
            "DELETE FROM manual_sensor_readings WHERE id = ?;",
            (cid,),
            conn=c,
        )
    return True


def _apply_manual_values_to_cycle_row(
    c: sqlite3.Connection,
    cycle_row: Dict[str, Any],
    sensor_id: int,
    temp_val: float,
    humi_val: Optional[float],
) -> Dict[str, Any]:
    """
    Write an authoritative manual reading into table_sensor_data for virtual sensor_id
    with sensor_or_calc_<id> = 1. Physical sensors (is_real=1) are never touched.
    """
    cycle_id = int(cycle_row["id"])
    sid = int(sensor_id)

    if humi_val is not None:
        humi_to_write: Optional[float] = round(float(humi_val), 2)
        a_humi_to_write: Optional[float] = _abs_humi(temp_val, humi_to_write)
        dp_to_write: Optional[float] = calculate_dew_point(temp_val, humi_to_write)
    else:
        existing_ah = cycle_row.get(f"a_humi_{sid}")
        if existing_ah is not None:
            try:
                ah_num = float(existing_ah)
            except (TypeError, ValueError):
                ah_num = 0.0
        else:
            ah_num = 0.0

        if ah_num > 0.0:
            a_humi_to_write = round(ah_num, 2)
            humi_to_write = _rel_humi(temp_val, a_humi_to_write)
            dp_to_write = (
                calculate_dew_point(temp_val, humi_to_write)
                if humi_to_write is not None
                else None
            )
        else:
            humi_to_write = None
            a_humi_to_write = None
            dp_to_write = None

    patch: Dict[str, Any] = {
        "id": cycle_id,
        f"temp_{sid}": round(float(temp_val), 2),
        f"humi_{sid}": humi_to_write,
        f"a_humi_{sid}": a_humi_to_write,
        f"dp_{sid}": dp_to_write,
        f"voltage_{sid}": 0.0,
        f"sensor_or_calc_{sid}": True,
    }
    crud.update_sync("table_sensor_data", [patch], pk_col="id", conn=c)
    updated = dict(cycle_row)
    updated.update(patch)
    return updated


def _clear_virtual_sensor_in_cycle_row(
    c: sqlite3.Connection, cycle_row: Dict[str, Any], sensor_id: int
) -> Dict[str, Any]:
    """Delete manual/calculated values for virtual sensor_id at cycle_row (set NULL, sensor_or_calc=0)."""
    cycle_id = int(cycle_row["id"])
    sid = int(sensor_id)
    patch: Dict[str, Any] = {
        "id": cycle_id,
        f"temp_{sid}": None,
        f"humi_{sid}": None,
        f"a_humi_{sid}": None,
        f"dp_{sid}": None,
        f"voltage_{sid}": 0.0,
        f"sensor_or_calc_{sid}": False,
    }
    crud.update_sync("table_sensor_data", [patch], pk_col="id", conn=c)
    updated = dict(cycle_row)
    updated.update(patch)
    return updated


def _recalculate_single_virtual_sensor_in_row(
    c: sqlite3.Connection,
    cycle_row: Dict[str, Any],
    target_sensor: Dict[str, Any],
    sensor_by_id: Dict[int, Dict[str, Any]],
    links_by_target: Dict[int, List[Dict[str, Any]]],
    periods: List[_Period],
    prev: Optional[Dict[str, Any]],
    now_dt: datetime,
) -> Dict[str, Any]:
    """
    Recompute one virtual sensor (is_real=0) in cycle_row from its sensor_links,
    leaving physical sensors untouched. Clears to NULL if no link source is available.
    """
    sid = int(target_sensor["id"])
    if sid < 2 or bool(target_sensor.get("is_real", 1)):
        return cycle_row

    chosen_link: Optional[Dict[str, Any]] = None
    for lk in links_by_target.get(sid, []):
        src_id = int(lk["source_sensor_id"])
        if src_id in sensor_by_id and cycle_row.get(f"temp_{src_id}") is not None:
            chosen_link = lk
            break

    if chosen_link is None:
        return _clear_virtual_sensor_in_cycle_row(c, cycle_row, sid)

    src_id = int(chosen_link["source_sensor_id"])
    t_src = float(cycle_row[f"temp_{src_id}"])
    raw_h = cycle_row.get(f"humi_{src_id}")
    h_src = float(raw_h) if raw_h is not None else None

    t_restored, h_restored = _restore_sensor_from_link(
        c,
        target_sensor,
        sensor_by_id[src_id],
        chosen_link,
        t_src,
        h_src,
        periods,
        prev,
        now_dt,
    )
    patch: Dict[str, Any] = {
        "id": int(cycle_row["id"]),
        f"temp_{sid}": round(float(t_restored), 2) if t_restored is not None else None,
        f"humi_{sid}": round(float(h_restored), 2) if h_restored is not None else None,
        f"a_humi_{sid}": _abs_humi(t_restored, h_restored),
        f"dp_{sid}": (
            calculate_dew_point(t_restored, h_restored)
            if t_restored is not None and h_restored is not None
            else None
        ),
        f"voltage_{sid}": 0.0,
        f"sensor_or_calc_{sid}": False,
    }
    crud.update_sync("table_sensor_data", [patch], pk_col="id", conn=c)
    updated = dict(cycle_row)
    updated.update(patch)
    return updated


def _propagate_virtual_recalculation(
    c: sqlite3.Connection,
    cycle_id: int,
    seed_sensor_id: int,
    recalculate_seed: bool = False,
) -> None:
    """
    Recalculate virtual sensor (if recalculate_seed=True) and any downstream virtual
    sensors linked to seed_sensor_id in table_sensor_data(id=cycle_id).
    Never modifies physical sensors (is_real=1) or sensors that have their own manual reading at cycle_id.
    """
    row_list = crud.get_sync("table_sensor_data", pk=cycle_id, conn=c)
    if not row_list:
        return
    cycle_row = dict(row_list[0])

    sensors = crud.get_sync("name_sensor", start=1, order_col="id", conn=c)
    sensor_by_id = {int(s["id"]): dict(s) for s in sensors}
    link_rows = crud.get_sync("sensor_links", start=1, order_col="id", conn=c)
    link_rows.sort(key=lambda r: (int(r.get("priority", 1) or 1), int(r["id"])))
    links_by_target: Dict[int, List[Dict[str, Any]]] = {}
    dependents_by_source: Dict[int, List[int]] = {}
    for lk in link_rows:
        tid = int(lk["target_sensor_id"])
        sid = int(lk["source_sensor_id"])
        links_by_target.setdefault(tid, []).append(lk)
        dependents_by_source.setdefault(sid, []).append(tid)

    prev_rows = crud.query_sync(
        "SELECT * FROM table_sensor_data WHERE id < ? ORDER BY id DESC LIMIT 1;",
        (int(cycle_id),),
        conn=c,
    )
    prev = dict(prev_rows[0]) if prev_rows else None
    periods = _load_periods(c)
    now_dt = _to_dt(cycle_row.get("timestamp")) or datetime.now()

    if recalculate_seed:
        seed_sensor = sensor_by_id.get(int(seed_sensor_id))
        if (
            seed_sensor
            and int(seed_sensor_id) >= 2
            and not bool(seed_sensor.get("is_real", 1))
            and not _has_manual_reading_at_cycle(c, seed_sensor_id, cycle_id)
        ):
            cycle_row = _recalculate_single_virtual_sensor_in_row(
                c, cycle_row, seed_sensor, sensor_by_id, links_by_target, periods, prev, now_dt
            )

    queue: List[int] = list(dependents_by_source.get(int(seed_sensor_id), []))
    visited: Set[int] = {int(seed_sensor_id)}
    while queue:
        dep_id = queue.pop(0)
        if dep_id in visited:
            continue
        visited.add(dep_id)
        dep_sensor = sensor_by_id.get(dep_id)
        if (
            not dep_sensor
            or dep_id < 2
            or bool(dep_sensor.get("is_real", 1))
            or _has_manual_reading_at_cycle(c, dep_id, cycle_id)
        ):
            continue
        cycle_row = _recalculate_single_virtual_sensor_in_row(
            c, cycle_row, dep_sensor, sensor_by_id, links_by_target, periods, prev, now_dt
        )
        for nxt in dependents_by_source.get(dep_id, []):
            if nxt not in visited:
                queue.append(nxt)


def _apply_direct_manual_calibration(
    c: sqlite3.Connection,
    sensor_id: int,
    cycle_row: Dict[str, Any],
    temp_val: float,
    a_humi_val: Optional[float],
    now_str: str,
    increment_pairs: bool = True,
) -> bool:
    """
    Update matching sensor_links directly (100% of measured difference, NO smoothing)
    using the authoritative manual reading when system_state is 'rest'.
    """
    links = crud.get_sync(
        "sensor_links",
        where={"target_sensor_id": int(sensor_id)},
        order_col="priority",
        order_asc=True,
        conn=c,
    )
    applied = False
    for lk in links:
        src_id = int(lk["source_sensor_id"])
        src_t = cycle_row.get(f"temp_{src_id}")
        if src_t is None:
            continue

        new_offset = round(float(temp_val) - float(src_t), 3)
        new_ratio = float(lk.get("ah_ratio") or 1.0)
        if a_humi_val is not None and cycle_row.get(f"humi_{src_id}") is not None:
            src_ah = _abs_humi(float(src_t), float(cycle_row[f"humi_{src_id}"]))
            if src_ah and src_ah > 0:
                measured_ratio = float(a_humi_val) / src_ah
                if RATIO_MIN <= measured_ratio <= RATIO_MAX:
                    new_ratio = round(measured_ratio, 3)

        cur_pairs = int(lk.get("calibration_pairs") or 0)
        new_pairs = max(1, cur_pairs + 1) if increment_pairs else max(1, cur_pairs)

        crud.update_sync(
            "sensor_links",
            [
                {
                    "id": int(lk["id"]),
                    "temp_offset": new_offset,
                    "temp_gradient_per_m": 0.0,
                    "ah_ratio": new_ratio,
                    "auto_calibrated_at": now_str,
                    "calibration_pairs": new_pairs,
                }
            ],
            pk_col="id",
            conn=c,
        )
        applied = True
    return applied


def _recompute_links_after_manual_delete(
    c: sqlite3.Connection, sensor_id: int
) -> None:
    """
    Re-fit links targeting sensor_id from remaining live/manual resting pairs in
    table_sensor_data (min_pairs=1), or reset link defaults if no pairs remain.
    """
    links = crud.get_sync(
        "sensor_links",
        where={"target_sensor_id": int(sensor_id)},
        order_col="priority",
        order_asc=True,
        conn=c,
    )
    if not links:
        return

    periods = _load_periods(c, limit=2000)
    now_str = _now_str()
    for lk in links:
        lid = int(lk["id"])
        rest_pairs = _collect_rest_real_pairs_for_link(
            c, int(lk["target_sensor_id"]), int(lk["source_sensor_id"]), periods
        )
        if rest_pairs:
            new_offset = round(float(statistics.median([p.diff for p in rest_pairs])), 3)
            ratios = [p.ratio for p in rest_pairs if p.ratio is not None]
            new_ratio = (
                round(
                    min(RATIO_MAX, max(RATIO_MIN, float(statistics.median(ratios)))),
                    3,
                )
                if ratios
                else 1.0
            )
            patch = {
                "id": lid,
                "temp_offset": new_offset,
                "temp_gradient_per_m": 0.0,
                "ah_ratio": new_ratio,
                "auto_calibrated_at": now_str,
                "calibration_pairs": len(rest_pairs),
            }
        else:
            patch = {
                "id": lid,
                "temp_offset": 0.0,
                "temp_gradient_per_m": 0.0,
                "ah_ratio": 1.0,
                "auto_calibrated_at": None,
                "calibration_pairs": 0,
            }
        crud.update_sync("sensor_links", [patch], pk_col="id", conn=c)


def list_manual_readings_for_date_sync(
    date_str: str,
    conn: Optional[sqlite3.Connection] = None,
) -> List[Dict[str, Any]]:
    """
    Load manual readings for YYYY-MM-DD by joining manual_sensor_readings (id + sensor_ids)
    with table_sensor_data on id and unpacking per-sensor values.
    """
    with _connection(conn) as c:
        try:
            rows = crud.query_sync(
                queries.MANUAL_READINGS_BY_DATE, (f"{date_str}%",), conn=c
            )
        except sqlite3.Error:
            return []

        if not rows:
            return []

        sensors = crud.get_sync("name_sensor", start=1, order_col="id", conn=c)
        sensor_by_id = {int(s["id"]): dict(s) for s in sensors}
        periods = _load_periods(c)

        result: List[Dict[str, Any]] = []
        for row in rows:
            cid = int(row["cycle_id"])
            state, _, _ = _state_at(cid, periods)
            for sid in _parse_manual_sensor_ids(row.get("sensor_ids")):
                s_info = sensor_by_id.get(sid, {})
                result.append(
                    {
                        "cycle_id": cid,
                        "sensor_id": sid,
                        "sensor_name": s_info.get("name") or "",
                        "sensor_room": s_info.get("room") or "",
                        "timestamp": row.get("timestamp"),
                        "temp": row.get(f"temp_{sid}"),
                        "humi": row.get(f"humi_{sid}"),
                        "a_humi": row.get(f"a_humi_{sid}"),
                        "system_state": state,
                    }
                )
        return result


def record_manual_reading_sync(
    *,
    sensor_id: int,
    temp: float,
    humi: Optional[float] = None,
    timestamp: Optional[str] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> Dict[str, Any]:
    """
    Record an authoritative manual reading from a non-BLE thermometer/hygrometer for a virtual sensor.

    Writes measured values into table_sensor_data with sensor_or_calc_<id>=1, marks sensor_id
    in manual_sensor_readings under that cycle's id, recalculates dependent virtual sensors
    (never touching physical sensors), and directly calibrates matching sensor_links in 'rest'.
    """
    with _connection(conn) as c:
        if sensor_id < 2:
            raise ValueError(t("sensors.err_manual_not_virtual"))
        s_rows = crud.get_sync("name_sensor", pk=sensor_id, pk_col="id", conn=c)
        if not s_rows or bool(s_rows[0].get("is_real", 1)):
            raise ValueError(t("sensors.err_manual_not_virtual"))

        temp_val = round(float(temp), 2)
        humi_val = round(float(humi), 2) if humi is not None else None
        a_humi_val = _abs_humi(temp_val, humi_val) if humi_val is not None else None

        now_str = _now_str()
        clean_ts = str(timestamp).strip() if timestamp and str(timestamp).strip() else None

        cycle_row: Optional[Dict[str, Any]] = None
        if clean_ts:
            cand_rows = crud.query_sync(
                "SELECT * FROM table_sensor_data WHERE timestamp <= ? ORDER BY timestamp DESC, id DESC LIMIT 1;",
                (clean_ts,),
                conn=c,
            )
            if cand_rows:
                cycle_row = dict(cand_rows[0])
        if cycle_row is None:
            latest_rows = crud.get_sync("table_sensor_data", limit=1, conn=c)
            cycle_row = dict(latest_rows[0]) if latest_rows else None

        if cycle_row is None or not cycle_row.get("id"):
            raise ValueError(t("sensors.err_manual_no_cycle"))

        cycle_id = int(cycle_row["id"])
        record_ts = str(cycle_row.get("timestamp") or now_str)

        periods = _load_periods(c)
        system_state, _, _ = _state_at(cycle_id, periods)

        updated_cycle = _apply_manual_values_to_cycle_row(
            c, cycle_row, sensor_id, temp_val, humi_val
        )
        _add_manual_sensor_to_cycle(c, cycle_id, sensor_id)

        applied_calibration = False
        if system_state == STATE_REST:
            applied_calibration = _apply_direct_manual_calibration(
                c,
                sensor_id,
                updated_cycle,
                temp_val,
                a_humi_val,
                now_str,
                increment_pairs=True,
            )
        _propagate_virtual_recalculation(
            c, cycle_id, seed_sensor_id=sensor_id, recalculate_seed=False
        )

        invalidate_climate_cache()

        work_log.info(
            f"Manual reading saved for sensor #{sensor_id}: T={temp_val}°C (state={system_state}, calibrated={applied_calibration}).",
            extra={
                "i18n_key": "log.manual_reading_recorded",
                "i18n_params": {
                    "id": sensor_id,
                    "temp": temp_val,
                    "state": system_state,
                    "applied": applied_calibration,
                },
            },
        )
        return {
            "sensor_id": sensor_id,
            "cycle_id": cycle_id,
            "timestamp": record_ts,
            "temp": temp_val,
            "humi": humi_val,
            "a_humi": a_humi_val,
            "system_state": system_state,
            "applied_calibration": applied_calibration,
        }


def update_manual_reading_sync(
    *,
    cycle_id: int,
    sensor_id: int,
    temp: float,
    humi: Optional[float] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> Dict[str, Any]:
    """
    Edit temperature and optional humidity of an existing manual reading keyed by (cycle_id, sensor_id),
    updating table_sensor_data (sensor_or_calc=1), downstream virtual sensors, and direct resting link offsets.
    """
    with _connection(conn) as c:
        cid = int(cycle_id)
        sid = int(sensor_id)
        if not _has_manual_reading_at_cycle(c, sid, cid):
            raise ValueError(t("sensors.err_manual_not_found", id=f"{cid}/{sid}"))

        s_rows = crud.get_sync("name_sensor", pk=sid, pk_col="id", conn=c)
        if not s_rows or bool(s_rows[0].get("is_real", 1)) or sid < 2:
            raise ValueError(t("sensors.err_manual_not_virtual"))

        c_rows = crud.get_sync("table_sensor_data", pk=cid, conn=c)
        if not c_rows:
            raise ValueError(t("sensors.err_manual_not_found", id=f"{cid}/{sid}"))

        cycle_row = dict(c_rows[0])
        temp_val = round(float(temp), 2)
        humi_val = round(float(humi), 2) if humi is not None else None
        a_humi_val = _abs_humi(temp_val, humi_val) if humi_val is not None else None
        now_str = _now_str()

        periods = _load_periods(c)
        system_state, _, _ = _state_at(cid, periods)

        updated_cycle = _apply_manual_values_to_cycle_row(
            c, cycle_row, sid, temp_val, humi_val
        )
        if system_state == STATE_REST:
            _apply_direct_manual_calibration(
                c,
                sid,
                updated_cycle,
                temp_val,
                a_humi_val,
                now_str,
                increment_pairs=False,
            )
        _propagate_virtual_recalculation(
            c, cid, seed_sensor_id=sid, recalculate_seed=False
        )

        invalidate_climate_cache()
        work_log.info(
            f"Updated manual reading #{cid} for sensor #{sid}: T={temp_val}°C.",
            extra={
                "i18n_key": "log.manual_reading_updated",
                "i18n_params": {"id": cid, "sensor_id": sid, "temp": temp_val},
            },
        )
        return {
            "cycle_id": cid,
            "sensor_id": sid,
            "timestamp": cycle_row.get("timestamp"),
            "temp": temp_val,
            "humi": humi_val,
        }


def delete_manual_reading_sync(
    *,
    cycle_id: int,
    sensor_id: int,
    conn: Optional[sqlite3.Connection] = None,
) -> Dict[str, Any]:
    """
    Delete a manual reading marker (cycle_id, sensor_id) from manual_sensor_readings,
    clear its values in table_sensor_data (if virtual), re-fit links if needed, and
    recalculate the affected virtual sensor (and dependent virtual sensors) if possible.
    """
    with _connection(conn) as c:
        cid = int(cycle_id)
        sid = int(sensor_id)
        if not _remove_manual_sensor_from_cycle(c, cid, sid):
            raise ValueError(t("sensors.err_manual_not_found", id=f"{cid}/{sid}"))

        s_rows = crud.get_sync("name_sensor", pk=sid, pk_col="id", conn=c)
        is_virtual = bool(s_rows and not bool(s_rows[0].get("is_real", 1)) and sid >= 2)

        c_rows = crud.get_sync("table_sensor_data", pk=cid, conn=c)
        record_ts = str(c_rows[0].get("timestamp")) if c_rows else None

        if c_rows and is_virtual:
            cycle_row = dict(c_rows[0])
            periods = _load_periods(c)
            system_state, _, _ = _state_at(cid, periods)

            _clear_virtual_sensor_in_cycle_row(c, cycle_row, sid)
            if system_state == STATE_REST:
                _recompute_links_after_manual_delete(c, sid)
            _propagate_virtual_recalculation(
                c, cid, seed_sensor_id=sid, recalculate_seed=True
            )
        elif is_virtual:
            _recompute_links_after_manual_delete(c, sid)

        invalidate_climate_cache()
        work_log.info(
            f"Deleted manual reading #{cid} for sensor #{sid}.",
            extra={
                "i18n_key": "log.manual_reading_deleted",
                "i18n_params": {"id": cid, "sensor_id": sid},
            },
        )
        return {
            "cycle_id": cid,
            "sensor_id": sid,
            "timestamp": record_ts,
        }


# --- Dynamic sensor record construction ---


def _has_valid_reading(entry: Optional[Dict[str, Any]]) -> bool:
    return bool(
        entry and entry.get("temp") is not None and entry.get("humi") is not None
    )


def _write_sensor_fields(
    data: Dict[str, Any],
    sid: int,
    temp: Optional[float],
    humi: Optional[float],
    voltage: float,
    is_real_reading: bool,
) -> None:
    t_val = round(float(temp), 2) if temp is not None else None
    h_val = round(float(humi), 2) if humi is not None else None
    data[f"temp_{sid}"] = t_val
    data[f"humi_{sid}"] = h_val
    data[f"a_humi_{sid}"] = _abs_humi(t_val, h_val)
    data[f"dp_{sid}"] = (
        calculate_dew_point(t_val, h_val)
        if t_val is not None and h_val is not None
        else None
    )
    data[f"voltage_{sid}"] = round(float(voltage or 0.0), 3)
    data[f"sensor_or_calc_{sid}"] = bool(is_real_reading)


def _load_pre_heat_source_temp(
    c: sqlite3.Connection,
    source_id: int,
    active_heat_period: Optional[_Period],
) -> Optional[float]:
    """Load source sensor temperature right before active_heat_period started."""
    if active_heat_period is None:
        return None
    col = f"temp_{int(source_id)}"
    try:
        rows = crud.query_sync(
            f"SELECT {col} AS src_t FROM table_sensor_data "
            f"WHERE id < ? AND {col} IS NOT NULL ORDER BY id DESC LIMIT 1;",
            (int(active_heat_period.id),),
            conn=c,
        )
        if rows and rows[0].get("src_t") is not None:
            return float(rows[0]["src_t"])
    except sqlite3.OperationalError:
        return None
    return None


def _restore_sensor_from_link(
    c: sqlite3.Connection,
    target_sensor: Dict[str, Any],
    source_sensor: Dict[str, Any],
    link: Dict[str, Any],
    t_source: float,
    h_source: Optional[float],
    periods: List[_Period],
    prev: Optional[Dict[str, Any]],
    now_ts: Any,
    active_branches: Optional[Set[int]] = None,
) -> Tuple[float, Optional[float]]:
    """Restore target sensor temperature and humidity from a live/available source sensor."""
    target_id = int(target_sensor["id"])
    source_id = int(source_sensor["id"])
    target_branch = int(target_sensor.get("branch", 0) or 0)
    source_branch = int(source_sensor.get("branch", 0) or 0)
    target_name = str(target_sensor.get("name") or f"id={target_id}")
    source_name = str(source_sensor.get("name") or f"id={source_id}")

    height_diff = float(target_sensor.get("height") or 0.0) - float(
        source_sensor.get("height") or 0.0
    )
    fallback_diff = float(link.get("temp_offset") or 0.0) + float(
        link.get("temp_gradient_per_m") or 0.0
    ) * height_diff
    raw_ratio = float(link.get("ah_ratio") or 1.0)
    fallback_ratio = raw_ratio if raw_ratio > 0 else 1.0

    if active_branches is None:
        active_branches = set(get_active_branch_ids_sync(conn=c))

    prev_target_raw = prev.get(f"temp_{target_id}") if prev is not None else None
    prev_target_temp = float(prev_target_raw) if prev_target_raw is not None else None
    prev_target_humi_raw = prev.get(f"humi_{target_id}") if prev is not None else None
    prev_target_humi = (
        float(prev_target_humi_raw) if prev_target_humi_raw is not None else None
    )

    if prev is None:
        choice = _Choice(fallback_diff, fallback_ratio, "link_defaults_no_history")
        state = STATE_REST
        current_branch_state = BRANCH_BOTH_OFF
        limit: Optional[float] = None
        humi_limit: Optional[float] = None
        effective_t_source = t_source
    else:
        next_id = int(prev["id"]) + 1
        state, tail_step, last_ended = _state_at(next_id, periods)

        heating_now = state in (STATE_HEAT, STATE_BOTH)
        current_branch_state = _resolve_branch_pairing(
            target_branch, source_branch, active_branches, heating_now
        )

        pairs, branch_history_by_id = _load_pairs(
            c,
            target_id,
            source_id,
            periods,
            target_branch=target_branch,
            source_branch=source_branch,
            fallback_active_branches=active_branches,
        )

        ended_branch_state: Optional[str] = None
        if state == STATE_TAIL and last_ended is not None and last_ended.kind == STATE_HEAT:
            end_id = int(last_ended.end) if last_ended.end is not None else next_id
            ended_branch_state = pair_branch_state(
                end_id,
                target_branch,
                source_branch,
                branch_history_by_id,
                active_branches,
                fallback_heating_on=True,
            )

        prev_diff: Optional[float] = (
            prev_target_temp - t_source if prev_target_temp is not None else None
        )

        choice, limit_state = _choose_diff_for_link(
            c,
            link,
            pairs,
            state,
            tail_step,
            last_ended,
            now_ts,
            fallback_diff,
            fallback_ratio,
            branch_state=current_branch_state,
            ended_branch_state=ended_branch_state,
            prev_diff=prev_diff,
        )
        limit = _step_limits(pairs)[limit_state]
        humi_limit = DEFAULT_HUMI_STEP_LIMITS.get(
            limit_state, DEFAULT_HUMI_STEP_LIMITS[STATE_REST]
        )

        effective_t_source = t_source
        if choice.unheated_guard:
            active_heat = _active_period(periods, STATE_HEAT, next_id)
            pre_heat_src = _load_pre_heat_source_temp(c, source_id, active_heat)
            if pre_heat_src is not None:
                effective_t_source = min(t_source, pre_heat_src)
            elif prev.get(f"temp_{source_id}") is not None:
                effective_t_source = min(t_source, float(prev[f"temp_{source_id}"]))

    temp = effective_t_source + choice.diff
    if choice.unheated_guard and prev_target_temp is not None and temp > prev_target_temp:
        # Target branch is OFF while source heats up: never heat target above its pre-heat level.
        temp = prev_target_temp

    steps = 1
    if prev is not None:
        minutes = _minutes_between(now_ts, prev.get("timestamp"))
        steps = (
            round(minutes / NOMINAL_STEP_MINUTES)
            if minutes is not None and minutes > 0
            else 1
        )
        if limit is not None:
            temp = _limit_step(temp, prev_target_temp, limit, steps)
    temp = round(temp, 2)

    humi: Optional[float] = None
    ah_source = _abs_humi(t_source, h_source)
    if ah_source is not None:
        ah_target = ah_source * choice.ratio
        humi = _rel_humi(temp, ah_target)
    if humi is not None and prev is not None and humi_limit is not None:
        humi = _limit_step(float(humi), prev_target_humi, humi_limit, steps)
        humi = round(min(100.0, max(0.0, humi)), 2)
    if humi is None and prev is not None:
        humi = prev.get(f"humi_{target_id}")

    work_log.debug(
        f"Restored sensor '{target_name}' (#{target_id}, branch={target_branch}) from "
        f"'{source_name}' (#{source_id}, branch={source_branch}): "
        f"state={state}, branch_state={current_branch_state}, strategy={choice.source}, "
        f"diff={choice.diff:.2f}, ratio={choice.ratio:.3f}, temp={temp}, humi={humi}"
    )
    return temp, humi


def _fill_sensor_from_previous(
    data: Dict[str, Any],
    sensor: Dict[str, Any],
    prev: Optional[Dict[str, Any]],
) -> None:
    sid = int(sensor["id"])
    name = str(sensor.get("name") or f"id={sid}")
    if prev is not None:
        temp = prev.get(f"temp_{sid}")
        humi = prev.get(f"humi_{sid}")
        _write_sensor_fields(data, sid, temp, humi, 0.0, False)
        work_log.warning(
            f"Sensor '{name}' (#{sid}) unavailable and no linked source responded: repeated previous record.",
            extra={
                "i18n_key": "log.sensor_repeated_prev",
                "i18n_params": {"name": name, "id": sid},
            },
        )
    else:
        _write_sensor_fields(data, sid, None, None, 0.0, False)
        work_log.warning(
            f"Sensor '{name}' (#{sid}) unavailable with no linked source and no history: recorded NULL.",
            extra={
                "i18n_key": "log.sensor_null_history",
                "i18n_params": {"name": name, "id": sid},
            },
        )


def build_sensor_record(
    raw_sensor_data: Dict[int, Dict[str, Any]],
    timestamp: Optional[str] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> Dict[str, Any]:
    """Build a row dictionary matching the dynamic table_sensor_data schema."""
    ts_str = timestamp or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    now_dt = _to_dt(ts_str) or datetime.now()

    data: Dict[str, Any] = {"timestamp": ts_str}

    with _connection(conn) as c:
        sensors = crud.get_sync(
            "name_sensor",
            where={"enabled": 1},
            order_col="sort_order",
            order_asc=True,
            conn=c,
        )
        sensors = sorted(
            sensors, key=lambda r: (int(r.get("sort_order", 0) or 0), int(r["id"]))
        )
        sensor_by_id: Dict[int, Dict[str, Any]] = {int(s["id"]): s for s in sensors}

        link_rows = crud.get_sync(
            "sensor_links", start=1, order_col="id", order_asc=True, conn=c
        )
        link_rows.sort(key=lambda r: (int(r.get("priority", 1) or 1), int(r["id"])))
        links_by_target: Dict[int, List[Dict[str, Any]]] = {}
        for lk in link_rows:
            links_by_target.setdefault(int(lk["target_sensor_id"]), []).append(lk)

        last_rows = crud.get_sync("table_sensor_data", conn=c)
        prev = last_rows[0] if last_rows else None

        available_values: Dict[int, Tuple[float, float]] = {}
        missing_sensors: List[Dict[str, Any]] = []

        for sensor in sensors:
            sid = int(sensor["id"])
            is_real_sensor = bool(sensor.get("is_real", 1))
            entry = raw_sensor_data.get(sid)

            can_use_direct = _has_valid_reading(entry) and (
                is_real_sensor or sid == 1
            )
            if can_use_direct and entry is not None:
                is_real_flag = bool(entry.get("sensor_or_calc", is_real_sensor))
                _write_sensor_fields(
                    data,
                    sid,
                    entry["temp"],
                    entry["humi"],
                    float(entry.get("voltage", 0.0) or 0.0),
                    is_real_flag,
                )
                available_values[sid] = (float(entry["temp"]), float(entry["humi"]))
            else:
                missing_sensors.append(sensor)

        if missing_sensors:
            refresh_period_stats(c)
            periods = _load_periods(c)
            active_branches = set(get_active_branch_ids_sync(conn=c))
            remaining = list(missing_sensors)

            while remaining:
                progressed = False
                still_missing: List[Dict[str, Any]] = []
                for sensor in remaining:
                    sid = int(sensor["id"])
                    chosen_link: Optional[Dict[str, Any]] = None
                    for lk in links_by_target.get(sid, []):
                        src_id = int(lk["source_sensor_id"])
                        if src_id in available_values and src_id in sensor_by_id:
                            chosen_link = lk
                            break

                    if chosen_link is None:
                        still_missing.append(sensor)
                        continue

                    src_id = int(chosen_link["source_sensor_id"])
                    t_src, h_src = available_values[src_id]
                    t_restored, h_restored = _restore_sensor_from_link(
                        c,
                        sensor,
                        sensor_by_id[src_id],
                        chosen_link,
                        t_src,
                        h_src,
                        periods,
                        prev,
                        now_dt,
                        active_branches=active_branches,
                    )
                    _write_sensor_fields(data, sid, t_restored, h_restored, 0.0, False)
                    if t_restored is not None and h_restored is not None:
                        available_values[sid] = (float(t_restored), float(h_restored))
                    progressed = True

                remaining = still_missing
                if not progressed:
                    break

            for sensor in remaining:
                _fill_sensor_from_previous(data, sensor, prev)

    return data


def _has_gap_mode_or_branch_transition(
    c: sqlite3.Connection,
    start_id: int,
    gap_rows: List[Dict[str, Any]],
    end_id: int,
    periods: List[_Period],
) -> bool:
    """Return True if heating/ventilation state or active branches changed inside the gap."""
    check_ids = [start_id] + [int(r["id"]) for r in gap_rows] + [end_id]
    states = [_state_at(rid, periods)[0] for rid in check_ids]
    if len(set(states)) > 1:
        return True
    if any(st in (STATE_HEAT, STATE_BOTH) for st in states):
        try:
            branch_ev = crud.query_sync(
                "SELECT id FROM heating_branch_history "
                "WHERE id > ? AND id <= ? LIMIT 1;",
                (start_id, end_id),
                conn=c,
            )
            if branch_ev:
                return True
        except sqlite3.OperationalError:
            pass
    return False


def _compute_normalized_gap_values(
    start_dt: datetime,
    end_dt: datetime,
    t0: float,
    h0: float,
    t1: float,
    h1: float,
    gap_rows: List[Dict[str, Any]],
    sid: int,
    use_bridge: bool,
) -> List[Tuple[int, float, float, Optional[float], Optional[float]]]:
    """
    Compute corrected (row_id, temp, humi, a_humi, dp) tuples for calculated gap rows.

    Without mode transitions, interpolates temp and absolute humidity (AH) linearly by
    time and derives relative humidity (RH) and dew point. With a transition inside the
    gap, preserves the calculated curve shape while linearly anchoring its endpoints to
    the real readings before and after the gap (bridge correction).
    """
    total_seconds = (end_dt - start_dt).total_seconds()
    n = len(gap_rows)
    ah0 = _abs_humi(t0, h0)
    ah1 = _abs_humi(t1, h1)
    if total_seconds <= 0 or n == 0 or ah0 is None or ah1 is None:
        return []

    alphas: List[float] = []
    for idx, row in enumerate(gap_rows):
        g_dt = _to_dt(row.get("timestamp"))
        if g_dt is not None:
            a = (g_dt - start_dt).total_seconds() / total_seconds
        else:
            a = (idx + 1) / (n + 1)
        alphas.append(min(1.0, max(0.0, a)))

    raw_t: List[Optional[float]] = []
    raw_ah: List[Optional[float]] = []
    can_bridge = use_bridge
    for row in gap_rows:
        rt = row.get(f"temp_{sid}")
        rh = row.get(f"humi_{sid}")
        if rt is None or rh is None:
            raw_t.append(None)
            raw_ah.append(None)
            can_bridge = False
        else:
            tf = float(rt)
            rah = _abs_humi(tf, float(rh))
            raw_t.append(tf)
            raw_ah.append(rah)
            if rah is None:
                can_bridge = False

    results: List[Tuple[int, float, float, Optional[float], Optional[float]]] = []
    if can_bridge:
        a_left = alphas[0]
        a_right = alphas[-1]
        a_span = a_right - a_left
        err_t_left = float(raw_t[0]) - (t0 + a_left * (t1 - t0))
        err_t_right = float(raw_t[-1]) - (t0 + a_right * (t1 - t0))
        err_ah_left = float(raw_ah[0]) - (ah0 + a_left * (ah1 - ah0))
        err_ah_right = float(raw_ah[-1]) - (ah0 + a_right * (ah1 - ah0))

        for row, a, rt, rah in zip(gap_rows, alphas, raw_t, raw_ah):
            frac = (a - a_left) / a_span if a_span > 1e-9 else 0.0
            err_t = err_t_left + frac * (err_t_right - err_t_left)
            err_ah = err_ah_left + frac * (err_ah_right - err_ah_left)
            new_t = round(float(rt) - err_t, 2)
            new_ah_est = max(0.01, float(rah) - err_ah)
            new_h = _rel_humi(new_t, new_ah_est)
            if new_h is None:
                new_h = round(h0 + a * (h1 - h0), 2)
            new_h = round(min(100.0, max(0.0, float(new_h))), 2)
            new_ah = _abs_humi(new_t, new_h)
            new_dp = calculate_dew_point(new_t, new_h)
            results.append((int(row["id"]), new_t, new_h, new_ah, new_dp))
    else:
        for row, a in zip(gap_rows, alphas):
            new_t = round(t0 + a * (t1 - t0), 2)
            new_ah_est = max(0.01, ah0 + a * (ah1 - ah0))
            new_h = _rel_humi(new_t, new_ah_est)
            if new_h is None:
                new_h = round(h0 + a * (h1 - h0), 2)
            new_h = round(min(100.0, max(0.0, float(new_h))), 2)
            new_ah = _abs_humi(new_t, new_h)
            new_dp = calculate_dew_point(new_t, new_h)
            results.append((int(row["id"]), new_t, new_h, new_ah, new_dp))

    return results


def normalize_closed_sensor_gaps(
    record_id: int,
    sensor_record: Dict[str, Any],
    sensors: Optional[List[Dict[str, Any]]] = None,
    conn: Optional[sqlite3.Connection] = None,
    max_gap_minutes: float = MAX_GAP_NORMALIZE_MINUTES,
    max_scan_rows: int = MAX_GAP_NORMALIZE_ROWS,
) -> int:
    """
    Retroactively normalize contiguous calculated rows when a real sensor reading returns.

    Never alters rows where sensor_or_calc_{id} is True (real physical readings).
    Applies only to gaps with duration <= max_gap_minutes (default 2 hours) bounded by
    valid real readings on both ends. Returns total number of updated rows.
    """
    end_dt = _to_dt(sensor_record.get("timestamp"))
    if end_dt is None:
        return 0

    with _connection(conn) as c:
        if sensors is None:
            sensors = crud.get_sync(
                "name_sensor",
                where={"enabled": 1},
                order_col="sort_order",
                order_asc=True,
                conn=c,
            )

        existing_cols = {
            str(r["name"])
            for r in crud.query_sync("PRAGMA table_info(table_sensor_data);", conn=c)
            if r.get("name")
        }
        candidate_sensors: List[Dict[str, Any]] = []
        for s in sensors:
            sid = int(s["id"])
            if not bool(s.get("is_real", 1)):
                continue
            if not bool(sensor_record.get(f"sensor_or_calc_{sid}")):
                continue
            if (
                sensor_record.get(f"temp_{sid}") is None
                or sensor_record.get(f"humi_{sid}") is None
            ):
                continue
            required = (
                f"temp_{sid}",
                f"humi_{sid}",
                f"a_humi_{sid}",
                f"dp_{sid}",
                f"sensor_or_calc_{sid}",
            )
            if all(col in existing_cols for col in required):
                candidate_sensors.append(s)

        if not candidate_sensors:
            return 0

        # Quick check on the immediately previous row before loading full scan window.
        prev_one_rows = crud.query_sync(
            "SELECT * FROM table_sensor_data WHERE id < ? ORDER BY id DESC LIMIT 1;",
            (int(record_id),),
            conn=c,
        )
        if not prev_one_rows:
            return 0
        prev_one = prev_one_rows[0]
        recovering_sensors = [
            s
            for s in candidate_sensors
            if not bool(prev_one.get(f"sensor_or_calc_{int(s['id'])}"))
        ]
        if not recovering_sensors:
            return 0

        prior_rows = crud.query_sync(
            "SELECT * FROM table_sensor_data WHERE id < ? ORDER BY id DESC LIMIT ?;",
            (int(record_id), int(max(1, max_scan_rows))),
            conn=c,
        )
        if not prior_rows:
            return 0

        periods = _load_periods(c)
        total_updated = 0
        max_gap_seconds = max(0.0, float(max_gap_minutes) * 60.0)

        for sensor in recovering_sensors:
            sid = int(sensor["id"])
            name = str(sensor.get("name") or f"id={sid}")
            gap_desc: List[Dict[str, Any]] = []
            start_row: Optional[Dict[str, Any]] = None

            for row in prior_rows:
                if bool(row.get(f"sensor_or_calc_{sid}")):
                    if (
                        row.get(f"temp_{sid}") is not None
                        and row.get(f"humi_{sid}") is not None
                    ):
                        start_row = row
                    break
                gap_desc.append(row)

            if not gap_desc or start_row is None:
                continue

            start_dt = _to_dt(start_row.get("timestamp"))
            if start_dt is None or end_dt <= start_dt:
                continue

            if (end_dt - start_dt).total_seconds() > max_gap_seconds:
                work_log.debug(
                    f"Skipped retroactive gap normalization for '{name}' (#{sid}): "
                    f"gap duration exceeds {max_gap_minutes:.0f} min."
                )
                continue

            gap_rows = list(reversed(gap_desc))
            start_id = int(start_row["id"])
            use_bridge = _has_gap_mode_or_branch_transition(
                c, start_id, gap_rows, int(record_id), periods
            )

            updates = _compute_normalized_gap_values(
                start_dt=start_dt,
                end_dt=end_dt,
                t0=float(start_row[f"temp_{sid}"]),
                h0=float(start_row[f"humi_{sid}"]),
                t1=float(sensor_record[f"temp_{sid}"]),
                h1=float(sensor_record[f"humi_{sid}"]),
                gap_rows=gap_rows,
                sid=sid,
                use_bridge=use_bridge,
            )
            if not updates:
                continue

            sql = (
                f"UPDATE table_sensor_data "
                f"SET temp_{sid} = ?, humi_{sid} = ?, a_humi_{sid} = ?, dp_{sid} = ? "
                f"WHERE id = ? AND COALESCE(sensor_or_calc_{sid}, 0) = 0;"
            )
            params = [(t_v, h_v, ah_v, dp_v, rid) for rid, t_v, h_v, ah_v, dp_v in updates]
            c.executemany(sql, params)
            total_updated += len(params)

            mode_label = "bridge" if use_bridge else "linear_temp_ah"
            work_log.info(
                f"Normalized {len(params)} calculated row(s) for sensor '{name}' (#{sid}) "
                f"using {mode_label} [{start_row.get('timestamp')} .. {sensor_record.get('timestamp')}]."
            )

        return total_updated

