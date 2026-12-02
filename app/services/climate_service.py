# app/services/climate_service.py

"""
Microclimate calculations, dynamic sensor restoration via sensor_links,
period statistics persistence in period_link_stats, and in-memory cycle
climate metrics caching (replacing the removed api_table).

Sensor restoration logic (build_sensor_record):
- A sensor reading is valid only when both temperature and humidity are present.
- Active sensors (enabled=1 in name_sensor) with is_real=1 and live BLE readings
  (and virtual #1 Street when site weather is supplied) are recorded directly.
- If an active sensor is virtual (is_real=0) or missed BLE polling, its links in
  sensor_links (target_sensor_id = id) are scanned in ascending priority order to
  pick the first source_sensor_id available in the current cycle.
- Temperature diff (target - source) and absolute humidity ratio (target / source)
  are estimated from historical real pairs and period_link_stats; if history is
  insufficient, link defaults (temp_offset, temp_gradient_per_m * height_diff,
  ah_ratio) are used. Restored temperature step is rate-limited against the
  previous table_sensor_data row.
- If no linked source sensor is available in the cycle, the previous
  table_sensor_data reading for that sensor is repeated with a warning log.

Note: DB restoration functions use synchronous sqlite3 calls (app.db.crud).
Call build_sensor_record via asyncio.to_thread from async contexts.
"""

import asyncio
import logging
import math
import sqlite3
import statistics
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Dict, Generator, List, NamedTuple, Optional, Set, Tuple

from app.core.languages import t
from app.db import crud
from app.db.connection import get_db_connection

work_log = logging.getLogger("climat_app.climate")


# --- Algorithm constants ---

STATE_REST = "rest"
STATE_VENT = "ventilation"
STATE_HEAT = "heating"
STATE_BOTH = "both"
STATE_TAIL = "tail"

MIN_PAIRS = 3  # minimum real pairs trusted for median/stats
FRESH_PAIR_MINUTES = 10  # fresh real pair age threshold
RECENT_PAIRS_MINUTES = 60  # window for same-state median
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

# Period tables: kind -> (table_name, status_col, stop_cycles_col).
_PERIOD_TABLES = {
    STATE_VENT: ("ventilation_table", "status_ventilation", "stop_vent_plus"),
    STATE_HEAT: ("history_of_heating", "status_heating", "stop_heat_plus"),
}

# In-memory cache of calculated climate metrics for the current polling cycle.
_cycle_climate_cache: Optional[Dict[str, Any]] = None


# --- Basic psychrometric calculations ---


def _abs_humi(temp: Optional[float], humi: Optional[float]) -> Optional[float]:
    """Calculate absolute humidity (g/m3), or return None if inputs are invalid."""
    if temp is None or humi is None:
        return None
    try:
        if temp < 0:
            a, b = 21.875, 265.5
        else:
            a, b = 17.67, 243.5
        es = 6.112 * math.exp((a * temp) / (temp + b))
        e = es * (humi / 100.0)
        return round((216.7 * e) / (temp + 273.15), 2)
    except (ValueError, ZeroDivisionError, OverflowError):
        return None


def _rel_humi(temp: Optional[float], ah: Optional[float]) -> Optional[float]:
    """Calculate relative humidity (%) from temperature and absolute humidity, or None."""
    if temp is None or ah is None or temp <= -273.15 or ah <= 0:
        return None
    try:
        if temp < 0:
            a, b = 21.875, 265.5
        else:
            a, b = 17.67, 243.5
        es = 6.112 * math.exp((a * temp) / (temp + b))
        if es == 0:
            return None
        e = (ah * (temp + 273.15)) / 216.7
        rh = (e / es) * 100.0
        return min(100.0, max(0.0, round(rh, 2)))
    except (ValueError, ZeroDivisionError, OverflowError):
        return None


def calculate_absolute_humidity(
    temp: Optional[float], humi: Optional[float]
) -> float:
    """Calculate absolute humidity (g/m3), returning 0.0 if calculation is not possible."""
    value = _abs_humi(temp, humi)
    return 0.0 if value is None else value


def calculate_dew_point(temp: Optional[float], humi: Optional[float]) -> float:
    """Calculate dew point temperature (C)."""
    if temp is None or humi is None or humi <= 0:
        return 0.0
    try:
        a = 17.27
        b = 237.7
        alpha = ((a * temp) / (b + temp)) + math.log(humi / 100.0)
        dp = (b * alpha) / (a - alpha)
        return round(dp, 2)
    except Exception:
        return 0.0


def calculate_relative_humidity(temp: Optional[float], ah: Optional[float]) -> float:
    """Calculate relative humidity (%) from absolute humidity, returning 0.0 on failure."""
    value = _rel_humi(temp, ah)
    return 0.0 if value is None else value


def calculating_temperature_from_humidity(
    temp: float, ah: float, target_rh: float
) -> Tuple[float, float]:
    """Estimate target heated temperature (C) and delta needed to reach target_rh."""
    temp_heated = round(temp, 1)
    delta = 0.0
    for _ in range(300):
        rh = calculate_relative_humidity(temp_heated, ah)
        if rh <= target_rh:
            break
        temp_heated += 0.1
        delta += 0.1
    return round(temp_heated, 1), round(delta, 1)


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
    """Minutes elapsed between two timestamps, or None if incomparable."""
    a, b = _to_dt(later), _to_dt(earlier)
    if a is None or b is None:
        return None
    try:
        return (a - b).total_seconds() / 60.0
    except TypeError:
        return None


def _age_minutes(now_ts: Any, ts: Any) -> float:
    """Age in minutes; returns +inf if timestamp cannot be parsed."""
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
    row: Dict[str, Any], target_id: int, source_id: int
) -> Optional[_Pair]:
    """Build a _Pair for (target_id, source_id) from a table_sensor_data row."""
    src_t = row.get(f"temp_{source_id}")
    tgt_t = row.get(f"temp_{target_id}")
    src_h = row.get(f"humi_{source_id}")
    tgt_h = row.get(f"humi_{target_id}")
    if src_t is None or tgt_t is None or src_h is None or tgt_h is None:
        return None

    ah_src = _abs_humi(src_t, src_h)
    ah_tgt = _abs_humi(tgt_t, tgt_h)
    ratio = None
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


def _load_periods(c: sqlite3.Connection) -> List[_Period]:
    """
    Load recent ventilation and heating periods.
    An open period (status=True) is closed right before the next period of the same kind
    if one exists, guarding against stale open flags after a crash/restart.
    """
    periods: List[_Period] = []
    for kind, (table, status_col, stop_col) in _PERIOD_TABLES.items():
        rows = crud.get_sync(table, limit=PERIODS_LIMIT, conn=c)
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


def _state_at(
    rec_id: int, periods: List[_Period]
) -> Tuple[str, int, Optional[_Period]]:
    """
    Determine system operating state at table_sensor_data id=rec_id.

    Returns:
        (state, tail_step, last_ended_period)
    """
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


def _load_pairs(
    c: sqlite3.Connection,
    target_id: int,
    source_id: int,
    periods: List[_Period],
) -> List[_Pair]:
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
        return []

    pairs: List[_Pair] = []
    for row in reversed(rows):
        pair = _pair_from_row(row, target_id, source_id)
        if pair is None:
            continue
        state, tail_step, _ = _state_at(pair.id, periods)
        pairs.append(pair._replace(state=state, tail_step=tail_step))
    return pairs


def _load_link_period_stats(
    c: sqlite3.Connection, link_id: int, period_kind: str
) -> List[Dict[str, Any]]:
    """Load recent closed period_link_stats rows for a given link and period kind."""
    rows = crud.get_sync(
        "period_link_stats",
        where={"link_id": link_id, "period_kind": period_kind},
        order_col="period_id",
        order_asc=False,
        limit=PERIODS_FOR_STATS * 3,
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
) -> _Choice:
    """Select temperature diff (target - source) and AH ratio (target / source) by priority."""
    same = [p for p in pairs if p.state == state]
    if same:
        last = same[-1]
        if _age_minutes(now_ts, last.ts) <= FRESH_PAIR_MINUTES:
            return _Choice(last.diff, last.ratio or fallback_ratio, "fresh_pair")
        recent = [p for p in same if _age_minutes(now_ts, p.ts) <= RECENT_PAIRS_MINUTES]
        recent = recent[-RECENT_PAIRS_MAX:]
        if len(recent) >= MIN_PAIRS:
            return _Choice(
                float(statistics.median([p.diff for p in recent])),
                _median_ratio(recent, fallback_ratio),
                "recent_pairs",
            )

    base = _rest_choice(pairs, now_ts, fallback_ratio) or _Choice(
        fallback_diff, fallback_ratio, "link_defaults"
    )
    link_id = int(link["id"])

    if state in (STATE_VENT, STATE_HEAT):
        stats_rows = _load_link_period_stats(c, link_id, state)
        if stats_rows:
            return _Choice(
                float(statistics.median([r["diff_median"] for r in stats_rows])),
                _median_or(
                    [r.get("ah_ratio_median") for r in stats_rows], fallback_ratio
                ),
                "period_stats",
            )
    elif state == STATE_TAIL and last_ended is not None:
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
            return _Choice(
                float(row["diff_end"]) + (base.diff - float(row["diff_end"])) * w,
                float(end_ratio) + (base.ratio - float(end_ratio)) * w,
                "tail_blend",
            )

    return base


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
    """Clamp temperature change relative to previous record within limit * steps."""
    if prev is None:
        return new
    max_delta = limit * max(1, steps)
    return min(max(new, prev - max_delta), prev + max_delta)


# --- Period link statistics calculation ---


def _compute_period_link_stats(
    c: sqlite3.Connection,
    kind: str,
    start: int,
    end: int,
    link: Dict[str, Any],
) -> Dict[str, Any]:
    """Compute statistics for a single sensor link over closed period [start, end]."""
    target_id = int(link["target_sensor_id"])
    source_id = int(link["source_sensor_id"])
    link_id = int(link["id"])

    where_flags = {
        f"sensor_or_calc_{target_id}": 1,
        f"sensor_or_calc_{source_id}": 1,
    }
    stats: Dict[str, Any] = {
        "period_kind": kind,
        "period_id": start,
        "link_id": link_id,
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
        return stats

    pairs = [
        p
        for p in (_pair_from_row(r, target_id, source_id) for r in rows)
        if p is not None
    ]
    stats["real_pairs"] = len(pairs)

    start_rows = crud.get_sync("table_sensor_data", pk=start, conn=c)
    if start_rows:
        start_pair = _pair_from_row(start_rows[0], target_id, source_id)
        if start_pair is not None:
            stats["start_diff"] = round(start_pair.diff, 2)

    if len(pairs) < MIN_PAIRS:
        return stats

    stats["diff_median"] = round(float(statistics.median([p.diff for p in pairs])), 2)
    stats["diff_end"] = round(pairs[-1].diff, 2)
    ratios = [p.ratio for p in pairs if p.ratio is not None]
    if ratios:
        stats["ah_ratio_median"] = round(float(statistics.median(ratios)), 3)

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
    if before:
        stats["diff_before"] = round(
            float(statistics.median([p.diff for p in before])), 2
        )

    return stats


def refresh_period_stats(
    conn: Optional[sqlite3.Connection] = None, limit: int = STATS_REFRESH_LIMIT
) -> int:
    """
    Lazily compute and persist period_link_stats rows for closed ventilation and heating
    periods that are missing statistics for any configured sensor_links entry.

    Returns:
        Number of period-link stats rows written.
    """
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

            existing_rows = crud.query_sync(
                "SELECT period_kind, period_id, link_id FROM period_link_stats;",
                conn=c,
            )
            existing_keys: Set[Tuple[str, int, int]] = {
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
                        if (kind, start, int(lk["id"])) not in existing_keys
                    ]
                    if not missing_links:
                        continue

                    for lk in missing_links:
                        stats = _compute_period_link_stats(c, kind, start, end, lk)
                        to_upsert.append(stats)
                        existing_keys.add((kind, start, int(lk["id"])))

                    periods_processed += 1
                    if periods_processed >= limit:
                        break

            if to_upsert:
                sql = (
                    "INSERT INTO period_link_stats "
                    "(period_kind, period_id, link_id, real_pairs, start_diff, "
                    "diff_before, diff_median, diff_end, ah_ratio_median) "
                    "VALUES (:period_kind, :period_id, :link_id, :real_pairs, :start_diff, "
                    ":diff_before, :diff_median, :diff_end, :ah_ratio_median) "
                    "ON CONFLICT(period_kind, period_id, link_id) DO UPDATE SET "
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


# --- Dynamic sensor record construction ---


def _has_valid_reading(entry: Optional[Dict[str, Any]]) -> bool:
    """Return True if raw reading contains both temperature and humidity."""
    return bool(
        entry
        and entry.get("temp") is not None
        and entry.get("humi") is not None
    )


def _write_sensor_fields(
    data: Dict[str, Any],
    sid: int,
    temp: Optional[float],
    humi: Optional[float],
    voltage: float,
    is_real_reading: bool,
) -> None:
    """Populate dynamic table_sensor_data columns for sensor id=sid."""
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


def _restore_sensor_from_link(
    c: sqlite3.Connection,
    target_sensor: Dict[str, Any],
    source_sensor: Dict[str, Any],
    link: Dict[str, Any],
    t_source: float,
    h_source: float,
    periods: List[_Period],
    prev: Optional[Dict[str, Any]],
    now_ts: Any,
) -> Tuple[float, Optional[float]]:
    """Restore target sensor temperature and humidity from a live/available source sensor."""
    target_id = int(target_sensor["id"])
    source_id = int(source_sensor["id"])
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

    if prev is None:
        choice = _Choice(fallback_diff, fallback_ratio, "link_defaults_no_history")
        state = STATE_REST
        limit: Optional[float] = None
    else:
        pairs = _load_pairs(c, target_id, source_id, periods)
        state, tail_step, last_ended = _state_at(int(prev["id"]) + 1, periods)
        choice = _choose_diff_for_link(
            c,
            link,
            pairs,
            state,
            tail_step,
            last_ended,
            now_ts,
            fallback_diff,
            fallback_ratio,
        )
        limit = _step_limits(pairs)[state]

    temp = t_source + choice.diff
    if prev is not None and limit is not None:
        minutes = _minutes_between(now_ts, prev.get("timestamp"))
        steps = (
            round(minutes / NOMINAL_STEP_MINUTES)
            if minutes is not None and minutes > 0
            else 1
        )
        temp = _limit_step(temp, prev.get(f"temp_{target_id}"), limit, steps)
    temp = round(temp, 2)

    humi: Optional[float] = None
    ah_source = _abs_humi(t_source, h_source)
    if ah_source is not None:
        ah_target = ah_source * choice.ratio
        humi = _rel_humi(temp, ah_target)
    if humi is None and prev is not None:
        humi = prev.get(f"humi_{target_id}")

    work_log.debug(
        f"Restored sensor '{target_name}' (#{target_id}) from '{source_name}' (#{source_id}): "
        f"state={state}, source={choice.source}, diff={choice.diff:.2f}, "
        f"ratio={choice.ratio:.3f}, temp={temp}, humi={humi}"
    )
    return temp, humi


def _fill_sensor_from_previous(
    data: Dict[str, Any],
    sensor: Dict[str, Any],
    prev: Optional[Dict[str, Any]],
) -> None:
    """Repeat previous table_sensor_data values for a sensor when no linked source is available."""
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
    """
    Build a row dictionary matching the dynamic table_sensor_data schema.

    Args:
        raw_sensor_data: Mapping {sensor_id: {"temp": float, "humi": float, "voltage": float, "sensor_or_calc": bool}}.
                         May include BLE readings and virtual #1 Street weather reading.
        timestamp: Cycle timestamp string (YYYY-MM-DD HH:MM:SS). Defaults to current time.
        conn: Optional external SQLite connection.

    Returns:
        Dictionary ready for crud.upsert("table_sensor_data", ...).
    """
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

        # Pass 1: record sensors with direct readings in this cycle.
        available_values: Dict[int, Tuple[float, float]] = {}
        missing_sensors: List[Dict[str, Any]] = []

        for sensor in sensors:
            sid = int(sensor["id"])
            is_real_sensor = bool(sensor.get("is_real", 1))
            entry = raw_sensor_data.get(sid)

            # Physical sensors (is_real=1) require live BLE values;
            # virtual #1 Street uses weather-site entry directly when supplied.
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

        # Pass 2: restore virtual or unresponsive sensors via sensor_links (supporting chains).
        if missing_sensors:
            refresh_period_stats(c)
            periods = _load_periods(c)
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
                    )
                    _write_sensor_fields(data, sid, t_restored, h_restored, 0.0, False)
                    if t_restored is not None and h_restored is not None:
                        available_values[sid] = (float(t_restored), float(h_restored))
                    progressed = True

                remaining = still_missing
                if not progressed:
                    break

            # Pass 3: fallback to previous table_sensor_data row if no source was available.
            for sensor in remaining:
                _fill_sensor_from_previous(data, sensor, prev)

    return data


# --- On-demand & cycle-cached climate calculations (replaces api_table) ---


def _select_climate_sensors(
    sensors: List[Dict[str, Any]],
    heating_row: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[int], Optional[int], Optional[int]]:
    """
    Pick (street_id, temp_id, humi_id) from active name_sensor rows,
    prioritizing heating_table.name_id_temp / name_id_humi with role fallback.
    """
    active = sorted(
        (s for s in sensors if bool(s.get("enabled", 1))),
        key=lambda r: (int(r.get("sort_order", 0) or 0), int(r["id"])),
    )
    indoor = [s for s in active if int(s["id"]) >= 2 and s.get("role") != "street"]
    indoor_by_id = {int(s["id"]): s for s in indoor}

    street_id: Optional[int] = None
    for s in active:
        if int(s["id"]) == 1 or s.get("role") == "street":
            street_id = int(s["id"])
            break

    temp_sensor: Optional[Dict[str, Any]] = None
    if heating_row and heating_row.get("name_id_temp") is not None:
        try:
            temp_sensor = indoor_by_id.get(int(heating_row["name_id_temp"]))
        except (TypeError, ValueError):
            temp_sensor = None

    if temp_sensor is None:
        temp_sensor = (
            next((s for s in indoor if s.get("role") == "temperature"), None)
            or next((s for s in indoor if s.get("role") == "temperature_humidity"), None)
            or next((s for s in indoor if int(s["id"]) == 2), None)
            or (indoor[0] if indoor else None)
        )

    humi_sensor: Optional[Dict[str, Any]] = None
    if heating_row and heating_row.get("name_id_humi") is not None:
        try:
            humi_sensor = indoor_by_id.get(int(heating_row["name_id_humi"]))
        except (TypeError, ValueError):
            humi_sensor = None

    if humi_sensor is None:
        humi_sensor = (
            next((s for s in indoor if s.get("role") == "humidity"), None)
            or next((s for s in indoor if s.get("role") == "temperature_humidity"), None)
            or temp_sensor
        )

    return (
        street_id,
        int(temp_sensor["id"]) if temp_sensor else None,
        int(humi_sensor["id"]) if humi_sensor else None,
    )


def _sensor_num(sensor_data: Dict[str, Any], prefix: str, sid: Optional[int]) -> float:
    if sid is None:
        return 0.0
    val = sensor_data.get(f"{prefix}_{sid}")
    try:
        return float(val) if val is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


def _settings_signature(sys_settings: Any) -> Tuple[float, float]:
    abs_tol = float(getattr(sys_settings, "absolute_humidity_tolerance", 0.5) or 0.5)
    target_rh = float(getattr(sys_settings, "target_rh", 60.0) or 60.0)
    return abs_tol, target_rh


def calculate_climate_metrics(
    sensor_data: Dict[str, Any],
    sys_settings: Any,
    sensors: Optional[List[Dict[str, Any]]] = None,
    row_id: Optional[int] = None,
    conn: Optional[sqlite3.Connection] = None,
    cache: bool = True,
    heating_row: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Calculate derived microclimate, ventilation, and heating simulation metrics
    for a sensor_data row and optionally cache them in memory for the current cycle.
    """
    global _cycle_climate_cache

    if sensors is None or heating_row is None:
        with _connection(conn) as c:
            if sensors is None:
                sensors = crud.get_sync(
                    "name_sensor", where={"enabled": 1}, order_col="sort_order", conn=c
                )
            if heating_row is None:
                h_rows = crud.get_sync("heating_table", pk=1, conn=c)
                heating_row = h_rows[0] if h_rows else {}

    abs_tolerance, target_rh = _settings_signature(sys_settings)
    street_id, temp_id, humi_id = _select_climate_sensors(
        sensors, heating_row=heating_row
    )

    s_temp = _sensor_num(sensor_data, "temp", street_id)
    s_humi = _sensor_num(sensor_data, "humi", street_id)
    a_street = _sensor_num(sensor_data, "a_humi", street_id) or calculate_absolute_humidity(
        s_temp, s_humi
    )

    t_main = _sensor_num(sensor_data, "temp", temp_id)
    h_main = _sensor_num(sensor_data, "humi", temp_id)
    a_main = _sensor_num(sensor_data, "a_humi", temp_id) or calculate_absolute_humidity(
        t_main, h_main
    )

    t_humi = _sensor_num(sensor_data, "temp", humi_id)
    h_humi = _sensor_num(sensor_data, "humi", humi_id)
    a_humi = _sensor_num(sensor_data, "a_humi", humi_id) or calculate_absolute_humidity(
        t_humi, h_humi
    )

    dp_by_sensor: Dict[int, float] = {}
    for s in sensors:
        sid = int(s["id"])
        dp_val = sensor_data.get(f"dp_{sid}")
        if dp_val is not None:
            dp_by_sensor[sid] = float(dp_val)
        else:
            dp_by_sensor[sid] = calculate_dew_point(
                _sensor_num(sensor_data, "temp", sid),
                _sensor_num(sensor_data, "humi", sid),
            )

    # Use humidity-role sensor AH (fallback to main temp sensor AH) vs outdoor AH.
    indoor_ah_ref = a_humi if humi_id is not None else a_main
    indoor_temp_ref = t_humi if humi_id is not None else t_main
    humidity_diff = round(indoor_ah_ref - a_street, 2)

    if humidity_diff >= abs_tolerance:
        vent_status = True
        temp_diff = abs(t_main - s_temp)
        vent_time_val = round(10.4 / math.sqrt(temp_diff)) if temp_diff > 0 else 0
    else:
        vent_status = False
        vent_time_val = 0

    sim_a_indoor_humi = a_street
    sim_temp_sensor_humi = calculate_relative_humidity(t_main, sim_a_indoor_humi)
    sim_humi_sensor_humi = calculate_relative_humidity(t_humi, sim_a_indoor_humi)

    if vent_status and sim_humi_sensor_humi > target_rh:
        humi_temp_heated, heating_delta = calculating_temperature_from_humidity(
            indoor_temp_ref, a_street, target_rh
        )
        heat_status = True
        temp_sensor_temp_heated = round(t_main + heating_delta, 1)
        temp_sensor_humi_heated = calculate_relative_humidity(
            temp_sensor_temp_heated, a_street
        )
        temp_sensor_a_humi_heated = a_street
        humi_sensor_humi_heated = calculate_relative_humidity(
            humi_temp_heated, a_street
        )
        humi_sensor_a_humi_heated = a_street
    elif not vent_status and h_humi > target_rh:
        humi_temp_heated, heating_delta = calculating_temperature_from_humidity(
            indoor_temp_ref, a_humi, target_rh
        )
        heat_status = True
        temp_sensor_temp_heated = round(t_main + heating_delta, 1)
        temp_sensor_humi_heated = calculate_relative_humidity(
            temp_sensor_temp_heated, a_main
        )
        temp_sensor_a_humi_heated = a_main
        humi_sensor_humi_heated = calculate_relative_humidity(
            humi_temp_heated, a_main
        )
        humi_sensor_a_humi_heated = a_main
    else:
        heat_status = False
        heating_delta = 0.0
        humi_temp_heated = t_humi
        temp_sensor_temp_heated = t_main
        temp_sensor_humi_heated = h_main
        temp_sensor_a_humi_heated = a_main
        humi_sensor_humi_heated = h_humi
        humi_sensor_a_humi_heated = a_humi

    climate_roles = ("temperature", "humidity", "temperature_humidity")
    vent_forecast_by_sensor: Dict[int, Dict[str, Any]] = {}
    heat_forecast_by_sensor: Dict[int, Dict[str, Any]] = {}
    for s in sensors:
        sid = int(s["id"])
        role = s.get("role")
        is_street = sid == street_id or role == "street"
        if not is_street and role not in climate_roles and sid not in (temp_id, humi_id):
            continue

        t_s = _sensor_num(sensor_data, "temp", sid)
        h_s = _sensor_num(sensor_data, "humi", sid)
        a_s = _sensor_num(sensor_data, "a_humi", sid) or calculate_absolute_humidity(
            t_s, h_s
        )
        if is_street:
            vent_forecast_by_sensor[sid] = {
                "temp": t_s,
                "humi": h_s,
                "a_humi": a_s,
            }
            heat_forecast_by_sensor[sid] = {
                "temp": t_s,
                "humi": h_s,
                "a_humi": a_s,
            }
        else:
            vent_forecast_by_sensor[sid] = {
                "temp": t_s,
                "humi": calculate_relative_humidity(t_s, a_street),
                "a_humi": a_street,
            }
            if heat_status:
                t_h = round(t_s + heating_delta, 1)
                a_h = a_street if vent_status else a_s
                rh_h = calculate_relative_humidity(t_h, a_h)
                heat_forecast_by_sensor[sid] = {
                    "temp": t_h,
                    "humi": rh_h,
                    "a_humi": a_h,
                }
            else:
                heat_forecast_by_sensor[sid] = {
                    "temp": t_s,
                    "humi": h_s,
                    "a_humi": a_s,
                }

    resolved_row_id = (
        row_id if row_id is not None else sensor_data.get("id")
    )
    metrics: Dict[str, Any] = {
        "row_id": resolved_row_id,
        "timestamp": sensor_data.get("timestamp"),
        "street_sensor_id": street_id,
        "temp_sensor_id": temp_id,
        "humi_sensor_id": humi_id,
        "dp_by_sensor": dp_by_sensor,
        "humidity_difference": humidity_diff,
        "vent_status": vent_status,
        "vent_time_val": vent_time_val,
        "sim_a_indoor_humi": sim_a_indoor_humi,
        "sim_temp_sensor_humi": sim_temp_sensor_humi,
        "sim_humi_sensor_humi": sim_humi_sensor_humi,
        "heating_delta": heating_delta,
        "heat_status": heat_status,
        "humi_temp_heated": humi_temp_heated,
        "temp_sensor_temp_heated": temp_sensor_temp_heated,
        "temp_sensor_humi_heated": temp_sensor_humi_heated,
        "temp_sensor_a_humi_heated": temp_sensor_a_humi_heated,
        "humi_sensor_humi_heated": humi_sensor_humi_heated,
        "humi_sensor_a_humi_heated": humi_sensor_a_humi_heated,
        "vent_forecast_by_sensor": vent_forecast_by_sensor,
        "heat_forecast_by_sensor": heat_forecast_by_sensor,
        "_settings_sig": (abs_tolerance, target_rh),
    }
    if cache:
        _cycle_climate_cache = dict(metrics)
    return dict(metrics)


def invalidate_climate_cache() -> None:
    """Clear the cached cycle climate calculations."""
    global _cycle_climate_cache
    _cycle_climate_cache = None


def get_cycle_climate_metrics(
    sensor_data: Optional[Dict[str, Any]] = None,
    sys_settings: Optional[Any] = None,
    sensors: Optional[List[Dict[str, Any]]] = None,
    conn: Optional[sqlite3.Connection] = None,
    heating_row: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Return cached climate calculations for the current polling cycle, or compute
    them on demand from the latest table_sensor_data row, heating_table, and settings_table.
    """
    with _connection(conn) as c:
        if sensor_data is None:
            latest = crud.get_sync("table_sensor_data", conn=c)
            if not latest:
                return None
            sensor_data = latest[0]

        if sys_settings is None:
            s_rows = crud.get_sync("settings_table", pk=1, conn=c)
            if s_rows:
                # Simple attribute container when called outside async settings loader.
                class _Cfg:
                    pass

                cfg = _Cfg()
                for k, v in s_rows[0].items():
                    setattr(cfg, k, v)
                sys_settings = cfg

        if sensors is None:
            sensors = crud.get_sync(
                "name_sensor", where={"enabled": 1}, order_col="sort_order", conn=c
            )
        if heating_row is None:
            h_rows = crud.get_sync("heating_table", pk=1, conn=c)
            heating_row = h_rows[0] if h_rows else {}

        row_id = sensor_data.get("id")
        ts = sensor_data.get("timestamp")
        sig = _settings_signature(sys_settings)
        _, active_temp_id, active_humi_id = _select_climate_sensors(
            sensors, heating_row=heating_row
        )

        if (
            _cycle_climate_cache is not None
            and _cycle_climate_cache.get("row_id") == row_id
            and _cycle_climate_cache.get("timestamp") == ts
            and _cycle_climate_cache.get("_settings_sig") == sig
            and _cycle_climate_cache.get("temp_sensor_id") == active_temp_id
            and _cycle_climate_cache.get("humi_sensor_id") == active_humi_id
        ):
            return dict(_cycle_climate_cache)

        return calculate_climate_metrics(
            sensor_data=sensor_data,
            sys_settings=sys_settings,
            sensors=sensors,
            row_id=row_id,
            conn=c,
            heating_row=heating_row,
        )


async def get_cycle_climate_metrics_async(
    sensor_data: Optional[Dict[str, Any]] = None,
    sys_settings: Optional[Any] = None,
    sensors: Optional[List[Dict[str, Any]]] = None,
    heating_row: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Async wrapper over get_cycle_climate_metrics for FastAPI routes and services."""
    return await asyncio.to_thread(
        get_cycle_climate_metrics,
        sensor_data,
        sys_settings,
        sensors,
        None,
        heating_row,
    )


def safe_diff(val1: Any, val2: Any) -> float:
    """Safely compute val1 - val2 rounded to 2 decimal places."""
    if val1 is not None and val2 is not None:
        try:
            return round(float(val1) - float(val2), 2)
        except (ValueError, TypeError):
            pass
    return 0.0


def get_time_difference_str(start_str: str, now_str: str) -> str:
    """Format elapsed time between two HH:MM strings."""
    try:
        t1 = datetime.strptime(start_str, "%H:%M")
        t2 = datetime.strptime(now_str, "%H:%M")
        diff = int((t2 - t1).total_seconds() // 60)
        if diff < 0:
            diff += 1440
        hours = diff // 60
        minutes = diff % 60
        return (
            t("unit.elapsed_hm", h=hours, m=minutes)
            if hours > 0
            else t("unit.elapsed_m", m=minutes)
        )
    except Exception:
        return "—"
    