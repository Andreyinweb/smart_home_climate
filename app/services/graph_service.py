# app/services/graph_service.py

import asyncio
from bisect import bisect_left
import calendar
from datetime import datetime, timedelta
import logging
import sqlite3
from typing import Any, Dict, Iterable, List, Optional, Tuple

from app.core.languages import t
from app.db import crud, queries
from app.db.connection import get_db_connection

api_log = logging.getLogger("api_app.services.graph")

_DATETIME_FORMAT = "%Y-%m-%d %H:%M:%S"
_DATE_FORMAT = "%Y-%m-%d"

GRAPH_TYPES = {
    "temperature",
    "humidity",
    "abs_humidity",
    "gas_monthly",
    "gas_interval",
}
GAS_GRAPH_TYPES = {"gas_monthly", "gas_interval"}
PERIOD_PRESETS = {"24h", "day", "week", "month"}

_SENSOR_PALETTE = (
    "#2ecc71",  # Street / primary accent
    "#3498db",
    "#e74c3c",
    "#9b59b6",
    "#f39c12",
    "#1abc9c",
    "#e84393",
    "#00b894",
)


def normalize_graph_type(raw_type: Optional[str]) -> str:
    """Normalize graph type string, preserving legacy 'gas' alias."""
    value = (raw_type or "temperature").strip().lower()
    if value == "gas":
        return "gas_monthly"
    if value in GRAPH_TYPES:
        return value
    return "temperature"


def parse_dt(value: Any) -> Optional[datetime]:
    """Parse standard SQLite datetime string or date string."""
    if isinstance(value, datetime):
        return value
    if not value:
        return None
    text = str(value).strip()
    for fmt in (_DATETIME_FORMAT, "%Y-%m-%d %H:%M", _DATE_FORMAT):
        try:
            return datetime.strptime(text[: len(fmt) + 2], fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text.replace("Z", ""))
    except ValueError:
        return None


def _parse_ymd(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.strptime(value.strip()[:10], _DATE_FORMAT)
    except ValueError:
        return None


def _parse_ym(value: Optional[str]) -> Optional[Tuple[int, int]]:
    if not value:
        return None
    try:
        dt = datetime.strptime(value.strip()[:7], "%Y-%m")
        return dt.year, dt.month
    except ValueError:
        return None


def get_table_columns_sync(conn: sqlite3.Connection, table: str) -> set[str]:
    """Return existing SQLite column names for a table."""
    rows = crud.query_sync(f"PRAGMA table_info({table});", conn=conn, log_to_api=True)
    return {str(row["name"]) for row in rows if row.get("name")}


def resolve_date_range(
    graph_type: str,
    *,
    period: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    target_date: Optional[str] = None,
    target_month: Optional[str] = None,
    latest_db_ts: Optional[str] = None,
) -> Dict[str, str]:
    """
    Resolve universal [start_ts, end_ts] bounds and normalized UI filter fields.

    Supports both legacy params (target_date/target_month) and modern arbitrary
    date_from/date_to or preset periods ('24h', 'day', 'week', 'month').
    """
    gtype = normalize_graph_type(graph_type)
    now = datetime.now()

    if target_date and (dt_day := _parse_ymd(target_date)) is not None:
        day_str = dt_day.strftime(_DATE_FORMAT)
        return {
            "period": "day" if day_str == now.strftime(_DATE_FORMAT) else "custom",
            "date_from": day_str,
            "date_to": day_str,
            "start_ts": f"{day_str} 00:00:00",
            "end_ts": f"{day_str} 23:59:59",
            "cache_suffix": day_str,
        }

    if target_month and (ym := _parse_ym(target_month)) is not None:
        year, month = ym
        last_day = calendar.monthrange(year, month)[1]
        d_from = f"{year:04d}-{month:02d}-01"
        d_to = f"{year:04d}-{month:02d}-{last_day:02d}"
        is_current = year == now.year and month == now.month
        return {
            "period": "month" if is_current else "custom",
            "date_from": d_from,
            "date_to": now.strftime(_DATE_FORMAT) if is_current else d_to,
            "start_ts": f"{d_from} 00:00:00",
            "end_ts": f"{d_to} 23:59:59",
            "cache_suffix": f"{year:04d}-{month:02d}",
        }

    d_from_dt = _parse_ymd(date_from)
    d_to_dt = _parse_ymd(date_to)
    if d_from_dt is not None or d_to_dt is not None:
        if d_from_dt is None and d_to_dt is not None:
            d_from_dt = d_to_dt.replace(day=1) if gtype in GAS_GRAPH_TYPES else d_to_dt
        elif d_to_dt is None and d_from_dt is not None:
            d_to_dt = now

        assert d_from_dt is not None and d_to_dt is not None
        if d_from_dt > d_to_dt:
            d_from_dt, d_to_dt = d_to_dt, d_from_dt

        d_from_str = d_from_dt.strftime(_DATE_FORMAT)
        d_to_str = d_to_dt.strftime(_DATE_FORMAT)
        preset = period if period in PERIOD_PRESETS else "custom"
        suffix = d_from_str if d_from_str == d_to_str else f"{d_from_str}_{d_to_str}"
        return {
            "period": preset,
            "date_from": d_from_str,
            "date_to": d_to_str,
            "start_ts": f"{d_from_str} 00:00:00",
            "end_ts": f"{d_to_str} 23:59:59",
            "cache_suffix": suffix,
        }

    preset = period if period in PERIOD_PRESETS else (
        "month" if gtype in GAS_GRAPH_TYPES else "24h"
    )

    if preset == "day":
        today_str = now.strftime(_DATE_FORMAT)
        return {
            "period": "day",
            "date_from": today_str,
            "date_to": today_str,
            "start_ts": f"{today_str} 00:00:00",
            "end_ts": f"{today_str} 23:59:59",
            "cache_suffix": f"day_{today_str}",
        }

    if preset == "week":
        start_dt = now - timedelta(days=6)
        d_from_str = start_dt.strftime(_DATE_FORMAT)
        d_to_str = now.strftime(_DATE_FORMAT)
        return {
            "period": "week",
            "date_from": d_from_str,
            "date_to": d_to_str,
            "start_ts": f"{d_from_str} 00:00:00",
            "end_ts": f"{d_to_str} 23:59:59",
            "cache_suffix": "week",
        }

    if preset == "month":
        d_from_str = now.strftime("%Y-%m-01")
        d_to_str = now.strftime(_DATE_FORMAT)
        return {
            "period": "month",
            "date_from": d_from_str,
            "date_to": d_to_str,
            "start_ts": f"{d_from_str} 00:00:00",
            "end_ts": f"{d_to_str} 23:59:59",
            "cache_suffix": now.strftime("%Y-%m"),
        }

    # Default '24h': rolling 24-hour window anchored to latest DB record when available.
    anchor = parse_dt(latest_db_ts) or now
    start_dt = anchor - timedelta(hours=24)
    return {
        "period": "24h",
        "date_from": start_dt.strftime(_DATE_FORMAT),
        "date_to": anchor.strftime(_DATE_FORMAT),
        "start_ts": start_dt.strftime(_DATETIME_FORMAT),
        "end_ts": anchor.strftime(_DATETIME_FORMAT),
        "cache_suffix": "24h",
    }


def _compute_period_bounds(
    rows: List[Dict[str, Any]],
    status_col: str,
    stop_col: str,
) -> List[Tuple[int, Optional[int]]]:
    """Build (start_id, end_id) bounds; end_id=None indicates an ongoing period."""
    bounds: List[Tuple[int, Optional[int]]] = []
    for i, row in enumerate(rows):
        start_id = row.get("id")
        if start_id is None or int(start_id) <= 0:
            continue
        start_val = int(start_id)
        if row.get(status_col):
            end_val: Optional[int] = (
                int(rows[i + 1]["id"]) - 1 if i + 1 < len(rows) else None
            )
        else:
            end_val = start_val + int(row.get(stop_col) or 0)
        bounds.append((start_val, end_val))
    return bounds


def extract_event_spans(
    conn: sqlite3.Connection,
    data_rows: List[Dict[str, Any]],
) -> Tuple[List[Tuple[str, str]], List[Tuple[str, str]], set[int]]:
    """
    Extract ventilation and heating [start_ts, end_ts] spans overlapping data_rows,
    plus event boundary IDs that must be preserved during downsampling.
    """
    if not data_rows:
        return [], [], set()

    all_ids: List[int] = []
    timestamps: List[str] = []
    for row in data_rows:
        rid = row.get("id")
        rts = row.get("timestamp")
        if rid is not None and rts:
            all_ids.append(int(rid))
            timestamps.append(str(rts))

    if not all_ids:
        return [], [], set()

    min_id, max_id = all_ids[0], all_ids[-1]
    boundary_ids: set[int] = set()

    def id_to_ts(target_id: Optional[int], *, is_end: bool = False) -> str:
        if target_id is None or target_id >= max_id:
            return timestamps[-1]
        if target_id <= min_id:
            return timestamps[0]
        pos = bisect_left(all_ids, target_id)
        if is_end and pos > 0 and all_ids[pos] > target_id:
            return timestamps[pos - 1]
        return timestamps[min(pos, len(timestamps) - 1)]

    def load_kind(sql: str, status_col: str, stop_col: str) -> List[Tuple[str, str]]:
        try:
            raw = crud.query_sync(sql, (max_id,), conn=conn, log_to_api=True)
        except sqlite3.OperationalError:
            return []
        spans: List[Tuple[str, str]] = []
        for s_id, e_id in _compute_period_bounds(raw, status_col, stop_col):
            if e_id is not None and e_id < min_id:
                continue
            if s_id > max_id:
                continue
            if min_id <= s_id <= max_id:
                boundary_ids.add(s_id)
            if e_id is not None and min_id <= e_id <= max_id:
                boundary_ids.add(e_id)
            t_start = id_to_ts(s_id, is_end=False)
            t_end = id_to_ts(e_id, is_end=True)
            if t_start < t_end:
                spans.append((t_start, t_end))
        return spans

    vent_spans = load_kind(queries.VENT_EVENTS_UP_TO, "status_ventilation", "stop_vent_plus")
    heat_spans = load_kind(queries.HEAT_EVENTS_UP_TO, "status_heating", "stop_heat_plus")
    return vent_spans, heat_spans, boundary_ids


def downsample_rows(
    data_rows: List[Dict[str, Any]],
    series_keys: Iterable[str],
    max_points: int = 550,
    boundary_ids: Optional[set[int]] = None,
) -> List[Dict[str, Any]]:
    """
    Lightweight O(N) bucket extrema downsampler.

    Always preserves the first/last points, event transition boundaries, and
    bucket min/max peaks across active numeric series evenly over the entire
    range while bounding total count to max_points.
    """
    total = len(data_rows)
    if total <= max_points or max_points < 4:
        return data_rows

    keys = [
        k
        for k in series_keys
        if any(row.get(k) is not None for row in data_rows)
    ]

    mandatory: set[int] = {0, total - 1}
    if boundary_ids:
        for idx, row in enumerate(data_rows):
            rid = row.get("id")
            if rid is not None and int(rid) in boundary_ids:
                mandatory.add(idx)

    if len(mandatory) >= max_points:
        kept = sorted(mandatory)
        step = (len(kept) - 1) / (max_points - 1)
        return [data_rows[kept[round(i * step)]] for i in range(max_points)]

    remaining_budget = max_points - len(mandatory)
    selected = set(mandatory)

    if keys:
        # Budget 2 extrema per active series per bucket so all buckets across [0, total)
        # are sampled evenly without exhausting max_points halfway through the range.
        points_per_bucket = max(2, 2 * len(keys))
        n_buckets = max(1, remaining_budget // points_per_bucket)
        bucket_size = total / n_buckets

        for b in range(n_buckets):
            start_i = int(b * bucket_size)
            end_i = min(total, int((b + 1) * bucket_size))
            if start_i >= end_i:
                continue

            for key in keys:
                min_idx: Optional[int] = None
                max_idx: Optional[int] = None
                min_val: Optional[float] = None
                max_val: Optional[float] = None
                for i in range(start_i, end_i):
                    val = data_rows[i].get(key)
                    if val is None:
                        continue
                    fval = float(val)
                    if min_val is None or fval < min_val:
                        min_val, min_idx = fval, i
                    if max_val is None or fval > max_val:
                        max_val, max_idx = fval, i
                if min_idx is not None:
                    selected.add(min_idx)
                if max_idx is not None:
                    selected.add(max_idx)

    # Evenly top up unused budget when sensors share peak timestamps or are sparse.
    if len(selected) < max_points:
        spare = max_points - len(selected)
        step = (total - 1) / (spare + 1)
        for j in range(1, spare + 1):
            if len(selected) >= max_points:
                break
            idx = round(j * step)
            if 0 <= idx < total:
                selected.add(idx)

    indices = sorted(selected)
    if len(indices) > max_points:
        opt = [i for i in indices if i not in mandatory]
        keep_opt = max(0, max_points - len(mandatory))
        if keep_opt == 0:
            kept = sorted(mandatory)
            step = (len(kept) - 1) / (max_points - 1)
            indices = [kept[round(i * step)] for i in range(max_points)]
        elif len(opt) > keep_opt:
            step = (len(opt) - 1) / (keep_opt - 1) if keep_opt > 1 else 0
            chosen_opt = (
                [opt[len(opt) // 2]]
                if keep_opt == 1
                else [opt[round(i * step)] for i in range(keep_opt)]
            )
            indices = sorted(mandatory | set(chosen_opt))

    return [data_rows[i] for i in indices]


def _resolve_climate_config_sync(
    conn: sqlite3.Connection,
    graph_type: str,
    *,
    legacy_mode: bool = False,
) -> Dict[str, Any]:
    """
    Resolve ordered climate sensor list, metric column prefix, unit, and
    lower/upper limits from heating_table.
    """
    sensors = crud.get_sync(
        "name_sensor",
        where={"enabled": 1},
        order_col="sort_order",
        order_asc=True,
        conn=conn,
        log_to_api=True,
    )
    sensors.sort(key=lambda r: (int(r.get("sort_order", 0) or 0), int(r["id"])))

    columns = get_table_columns_sync(conn, "table_sensor_data")
    heating_rows = crud.get_sync(
        "heating_table", pk=1, pk_col="id", conn=conn, log_to_api=True
    )
    heat_row = heating_rows[0] if heating_rows else {}

    if graph_type == "humidity":
        prefix, unit, decimals = "humi", "%", 1
        title = t("graphs.title_humi")
    elif graph_type == "abs_humidity":
        prefix, unit, decimals = "a_humi", t("unit.gm3"), 2
        title = t("graphs.title_abs_humi")
    else:
        prefix, unit, decimals = "temp", "°C", 1
        title = t("graphs.title_temp")

    # Determine responsible threshold sensor IDs and lower/upper dashed lines.
    temp_sensor_id = _pick_target_sensor_id(
        sensors, heat_row.get("name_id_temp"), ("temperature", "temperature_humidity")
    )
    humi_sensor_id = _pick_target_sensor_id(
        sensors, heat_row.get("name_id_humi"), ("humidity", "temperature_humidity"), fallback=temp_sensor_id
    )

    if legacy_mode:
        street = next((s for s in sensors if s.get("role") == "street"), None) or next(
            (s for s in sensors if int(s["id"]) == 1), None
        )
        wanted_ids: List[int] = []
        for candidate in (
            int(street["id"]) if street else None,
            temp_sensor_id,
            humi_sensor_id,
        ):
            if candidate is not None and candidate not in wanted_ids:
                wanted_ids.append(candidate)

        by_id = {int(s["id"]): s for s in sensors}
        chosen_sensors = [by_id[sid] for sid in wanted_ids if sid in by_id]
        if not chosen_sensors:
            chosen_sensors = sensors[:3]
    else:
        chosen_sensors = sensors

    # Keep only sensors whose column actually exists in table_sensor_data.
    active_sensors = [
        s for s in chosen_sensors if f"{prefix}_{int(s['id'])}" in columns
    ]

    min_limit: Optional[float] = None
    max_limit: Optional[float] = None
    limit_sensor_id: Optional[int] = None

    if graph_type == "temperature":
        limit_sensor_id = temp_sensor_id
        min_limit = _to_float_or_none(heat_row.get("temperature_start"))
        max_limit = _to_float_or_none(heat_row.get("temperature_stop"))
    elif graph_type == "humidity":
        limit_sensor_id = humi_sensor_id
        min_limit = _to_float_or_none(heat_row.get("humidity_min"))
        max_limit = _to_float_or_none(heat_row.get("humidity_max"))

    return {
        "prefix": prefix,
        "unit": unit,
        "decimals": decimals,
        "title": title,
        "sensors": active_sensors,
        "limit_sensor_id": limit_sensor_id,
        "min_limit": min_limit,
        "max_limit": max_limit,
    }


def _pick_target_sensor_id(
    sensors: List[Dict[str, Any]],
    configured_id: Any,
    preferred_roles: Tuple[str, ...],
    fallback: Optional[int] = None,
) -> Optional[int]:
    indoor = [s for s in sensors if int(s["id"]) >= 2]
    indoor_ids = {int(s["id"]) for s in indoor}
    if configured_id is not None:
        try:
            cid = int(configured_id)
            if cid in indoor_ids:
                return cid
        except (TypeError, ValueError):
            pass
    for role in preferred_roles:
        found = next((s for s in indoor if s.get("role") == role), None)
        if found is not None:
            return int(found["id"])
    if fallback is not None and fallback in indoor_ids:
        return fallback
    return int(indoor[0]["id"]) if indoor else None


def _to_float_or_none(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        return None


def _get_latest_timestamp_sync(conn: sqlite3.Connection, table: str) -> Optional[str]:
    sql = (
        queries.LATEST_GAS_TIMESTAMP
        if table == "gas_table"
        else queries.LATEST_SENSOR_TIMESTAMP
    )
    rows = crud.query_sync(sql, (), conn=conn, log_to_api=True)
    return str(rows[0]["timestamp"]) if rows and rows[0].get("timestamp") else None


def _load_graph_payload_sync(
    graph_type: str,
    period: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    target_date: Optional[str] = None,
    target_month: Optional[str] = None,
    max_points: int = 550,
    legacy_mode: bool = False,
) -> Dict[str, Any]:
    """Fetch, filter, downsample, and shape graph series for web JSON or legacy PNG."""
    gtype = normalize_graph_type(graph_type)
    is_gas = gtype in GAS_GRAPH_TYPES
    table_name = "gas_table" if is_gas else "table_sensor_data"

    with get_db_connection() as conn:
        latest_ts = _get_latest_timestamp_sync(conn, table_name)
        bounds = resolve_date_range(
            gtype,
            period=period,
            date_from=date_from,
            date_to=date_to,
            target_date=target_date,
            target_month=target_month,
            latest_db_ts=latest_ts,
        )

        if is_gas:
            raw_rows = crud.query_sync(
                queries.GAS_RECORDS_BY_RANGE,
                (bounds["start_ts"], bounds["end_ts"]),
                conn=conn,
                log_to_api=True,
            )
            total_points = len(raw_rows)
            if gtype == "gas_interval":
                title = t("graphs.title_gas_interval")
                metrics = [
                    {
                        "id": "gas_interval_hour",
                        "key": "gas_interval_hour",
                        "name": t("graphs.gas_interval_hour"),
                        "color": "#e67e22",
                        "unit": t("graphs.unit_m3h"),
                        "decimals": 3,
                    },
                    {
                        "id": "interval_coefficient_gas",
                        "key": "interval_coefficient_gas",
                        "name": t("graphs.interval_coefficient_gas"),
                        "color": "#2980b9",
                        "unit": "",
                        "decimals": 3,
                    },
                ]
            else:
                title = t("graphs.title_gas_monthly")
                metrics = [
                    {
                        "id": "gas_per_hour",
                        "key": "gas_per_hour",
                        "name": t("graphs.gas_per_hour"),
                        "color": "#e67e22",
                        "unit": t("graphs.unit_m3h"),
                        "decimals": 3,
                    },
                    {
                        "id": "coefficient_gas",
                        "key": "coefficient_gas",
                        "name": t("graphs.coefficient_gas"),
                        "color": "#2980b9",
                        "unit": "",
                        "decimals": 3,
                    },
                ]

            sampled = downsample_rows(
                raw_rows, [m["key"] for m in metrics], max_points=max_points
            )
            timestamps = [str(r["timestamp"]) for r in sampled if r.get("timestamp")]

            series_list: List[Dict[str, Any]] = []
            for m in metrics:
                key = m["key"]
                dec = m["decimals"]
                vals = [
                    round(float(r[key]), dec) if r.get(key) is not None else None
                    for r in sampled
                ]
                series_list.append(
                    {
                        "id": m["id"],
                        "name": m["name"],
                        "color": m["color"],
                        "unit": m["unit"],
                        "decimals": dec,
                        "min_limit": None,
                        "max_limit": None,
                        "values": vals,
                    }
                )

            extra_points: List[Dict[str, Any]] = []
            for r in sampled:
                if gtype == "gas_interval":
                    extra_points.append(
                        {
                            "gas_interval_day": r.get("gas_interval_day"),
                            "delta_T_interval": r.get("delta_T_interval"),
                            "gas_meter": r.get("gas_meter"),
                            "gas_difference": r.get("gas_difference"),
                        }
                    )
                else:
                    extra_points.append(
                        {
                            "gas_per_day": r.get("gas_per_day"),
                            "delta_T": r.get("delta_T"),
                            "gas_difference": r.get("gas_difference"),
                            "cost_of_gas": r.get("cost_of_gas"),
                            "gas_meter": r.get("gas_meter"),
                        }
                    )

            return {
                "graph_type": gtype,
                "title": title,
                "unit": "",
                "is_gas": True,
                "period": bounds["period"],
                "date_from": bounds["date_from"],
                "date_to": bounds["date_to"],
                "start_ts": bounds["start_ts"],
                "end_ts": bounds["end_ts"],
                "cache_suffix": bounds["cache_suffix"],
                "total_points": total_points,
                "rendered_points": len(sampled),
                "timestamps": timestamps,
                "series": series_list,
                "extra": extra_points,
                "vent_spans": [],
                "heat_spans": [],
            }

        cfg = _resolve_climate_config_sync(conn, gtype, legacy_mode=legacy_mode)
        sensors = cfg["sensors"]
        prefix = cfg["prefix"]
        unit = cfg["unit"]
        decimals = cfg["decimals"]

        if not sensors:
            return {
                "graph_type": gtype,
                "title": cfg["title"],
                "unit": unit,
                "is_gas": False,
                "period": bounds["period"],
                "date_from": bounds["date_from"],
                "date_to": bounds["date_to"],
                "start_ts": bounds["start_ts"],
                "end_ts": bounds["end_ts"],
                "cache_suffix": bounds["cache_suffix"],
                "total_points": 0,
                "rendered_points": 0,
                "timestamps": [],
                "series": [],
                "extra": [],
                "vent_spans": [],
                "heat_spans": [],
            }

        sensor_ids = [int(s["id"]) for s in sensors]
        sql = queries.build_sensor_graph_range_query(sensor_ids, prefix)
        raw_rows = crud.query_sync(
            sql,
            (bounds["start_ts"], bounds["end_ts"]),
            conn=conn,
            log_to_api=True,
        )
        total_points = len(raw_rows)

        vent_spans, heat_spans, boundary_ids = extract_event_spans(conn, raw_rows)
        series_keys = [f"{prefix}_{sid}" for sid in sensor_ids]
        sampled = downsample_rows(
            raw_rows,
            series_keys,
            max_points=max_points,
            boundary_ids=boundary_ids,
        )
        timestamps = [str(r["timestamp"]) for r in sampled if r.get("timestamp")]

        series_list = []
        for idx, sensor in enumerate(sensors):
            sid = int(sensor["id"])
            col = f"{prefix}_{sid}"
            is_limit_target = sid == cfg["limit_sensor_id"]
            vals = [
                round(float(r[col]), decimals) if r.get(col) is not None else None
                for r in sampled
            ]
            series_list.append(
                {
                    "id": str(sid),
                    "name": str(sensor.get("name") or f"#{sid}"),
                    "color": _SENSOR_PALETTE[idx % len(_SENSOR_PALETTE)],
                    "unit": unit,
                    "decimals": decimals,
                    "min_limit": cfg["min_limit"] if is_limit_target else None,
                    "max_limit": cfg["max_limit"] if is_limit_target else None,
                    "values": vals,
                }
            )

        return {
            "graph_type": gtype,
            "title": cfg["title"],
            "unit": unit,
            "is_gas": False,
            "period": bounds["period"],
            "date_from": bounds["date_from"],
            "date_to": bounds["date_to"],
            "start_ts": bounds["start_ts"],
            "end_ts": bounds["end_ts"],
            "cache_suffix": bounds["cache_suffix"],
            "total_points": total_points,
            "rendered_points": len(sampled),
            "timestamps": timestamps,
            "series": series_list,
            "extra": [],
            "vent_spans": [[s, e] for s, e in vent_spans],
            "heat_spans": [[s, e] for s, e in heat_spans],
        }


async def get_graph_payload(
    graph_type: str = "temperature",
    *,
    period: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    target_date: Optional[str] = None,
    target_month: Optional[str] = None,
    max_points: int = 550,
    legacy_mode: bool = False,
) -> Dict[str, Any]:
    """Async entrypoint returning JSON-ready chart payload."""
    return await asyncio.to_thread(
        _load_graph_payload_sync,
        graph_type,
        period,
        date_from,
        date_to,
        target_date,
        target_month,
        max_points,
        legacy_mode,
    )


async def get_initial_page_bounds(
    graph_type: str = "temperature",
    *,
    period: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    target_date: Optional[str] = None,
    target_month: Optional[str] = None,
) -> Dict[str, str]:
    """Resolve initial filter values for SSR rendering of /graphs."""
    gtype = normalize_graph_type(graph_type)
    table = "gas_table" if gtype in GAS_GRAPH_TYPES else "table_sensor_data"

    def _resolve() -> Dict[str, str]:
        with get_db_connection() as conn:
            latest_ts = _get_latest_timestamp_sync(conn, table)
        return resolve_date_range(
            gtype,
            period=period,
            date_from=date_from,
            date_to=date_to,
            target_date=target_date,
            target_month=target_month,
            latest_db_ts=latest_ts,
        )

    return await asyncio.to_thread(_resolve)
