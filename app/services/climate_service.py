# app/services/climate_service.py

"""
Microclimate psychrometric calculations, derived ventilation/heating forecasts,
and in-memory cycle climate metrics cache.
"""

import asyncio
from contextlib import contextmanager
from datetime import datetime
import math
import sqlite3
from typing import Any, Dict, Generator, List, Optional, Tuple

from app.core.languages import t
from app.db import crud
from app.db.connection import get_db_connection

# In-memory cache of calculated climate metrics for the current polling cycle.
_cycle_climate_cache: Optional[Dict[str, Any]] = None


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


# --- On-demand & cycle-cached climate calculations ---


def _select_climate_sensors(
    sensors: List[Dict[str, Any]],
    heating_row: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[int], Optional[int], Optional[int]]:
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


def _settings_signature(sys_settings: Any) -> Tuple[float, float, float]:
    abs_tol = float(getattr(sys_settings, "absolute_humidity_tolerance", 0.5) or 0.5)
    target_rh = float(getattr(sys_settings, "target_rh", 60.0) or 60.0)
    min_humi = float(getattr(sys_settings, "minimum_humidity", 0.0) or 0.0)
    return abs_tol, target_rh, min_humi


def calculate_climate_metrics(
    sensor_data: Dict[str, Any],
    sys_settings: Any,
    sensors: Optional[List[Dict[str, Any]]] = None,
    row_id: Optional[int] = None,
    conn: Optional[sqlite3.Connection] = None,
    cache: bool = True,
    heating_row: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Calculate derived microclimate, ventilation, and heating simulation metrics."""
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

    abs_tolerance, target_rh, min_humidity = _settings_signature(sys_settings)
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

    indoor_ah_ref = a_humi if humi_id is not None else a_main
    indoor_rh_ref = h_humi if humi_id is not None else h_main
    indoor_temp_ref = t_humi if humi_id is not None else t_main
    humidity_diff = round(indoor_ah_ref - a_street, 2)

    if indoor_rh_ref < min_humidity:
        vent_status = False
        vent_time_val = 0
    elif humidity_diff >= abs_tolerance:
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

    resolved_row_id = row_id if row_id is not None else sensor_data.get("id")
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
    global _cycle_climate_cache
    _cycle_climate_cache = None


def get_cycle_climate_metrics(
    sensor_data: Optional[Dict[str, Any]] = None,
    sys_settings: Optional[Any] = None,
    sensors: Optional[List[Dict[str, Any]]] = None,
    conn: Optional[sqlite3.Connection] = None,
    heating_row: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    with _connection(conn) as c:
        if sensor_data is None:
            latest = crud.get_sync("table_sensor_data", conn=c)
            if not latest:
                return None
            sensor_data = latest[0]

        if sys_settings is None:
            s_rows = crud.get_sync("settings_table", pk=1, conn=c)
            if s_rows:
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
    return await asyncio.to_thread(
        get_cycle_climate_metrics,
        sensor_data,
        sys_settings,
        sensors,
        None,
        heating_row,
    )


def safe_diff(val1: Any, val2: Any) -> float:
    if val1 is not None and val2 is not None:
        try:
            return round(float(val1) - float(val2), 2)
        except (ValueError, TypeError):
            pass
    return 0.0


def get_time_difference_str(start_str: str, now_str: str) -> str:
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


MIN_POLL_INTERVAL_SECONDS = 60
POLL_TARGET_SECOND = 1


def calculate_poll_interval(
    interval_seconds: int,
    cycle_started_at: datetime,
    now: Optional[datetime] = None,
    min_interval_seconds: int = MIN_POLL_INTERVAL_SECONDS,
    target_second: int = POLL_TARGET_SECOND,
) -> float:
    """
    Calculate sleep duration (seconds) until the next BLE polling cycle.

    When interval_seconds aligns cleanly with a 60-minute hour (divides 3600s or
    is a multiple of 3600s, e.g. 60, 120, 300, 600, 900, 1800, 3600, 7200),
    aligns wakeup to the exact boundary plus target_second (default :03).
    Enforces a minimum pause of min_interval_seconds (default 60s) by advancing
    to the next aligned slot when the nearest one is too close.
    Otherwise falls back to max(min_interval_seconds, interval_seconds - elapsed).
    """
    cur = now if now is not None else datetime.now()
    min_pause = max(1, int(min_interval_seconds))
    try:
        interval = int(interval_seconds)
    except (TypeError, ValueError):
        interval = min_pause

    is_hour_aligned = (
        interval >= 60
        and interval % 60 == 0
        and (3600 % interval == 0 or interval % 3600 == 0)
    )
    if is_hour_aligned:
        sec_offset = max(0, min(59, int(target_second)))
        day_start = cur.replace(hour=0, minute=0, second=0, microsecond=0)
        sec_since_midnight = (cur - day_start).total_seconds()
        min_target_sec = sec_since_midnight + min_pause
        slot_index = math.ceil((min_target_sec - sec_offset) / interval)
        target_sec = slot_index * interval + sec_offset
        wait_seconds = target_sec - sec_since_midnight
        if wait_seconds < min_pause - 1e-6:
            wait_seconds += interval
        return round(max(float(min_pause), wait_seconds), 3)

    elapsed = max(0.0, (cur - cycle_started_at).total_seconds())
    return round(max(float(min_pause), interval - elapsed), 3)

