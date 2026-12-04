# app/services/header_service.py

import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from app.core.languages import t
from app.db import crud as db

work_log = logging.getLogger("climat_app.header_service")

_EMPTY = "—"


def _fmt_time(timestamp: Any) -> str:
    """Format '2026-11-13 01:40:33' -> '<localized weekday> 01:40:33', or return em-dash."""
    if not timestamp:
        return _EMPTY
    text = str(timestamp)
    try:
        weekday_idx = datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S").weekday()
        day = t(f"day.{weekday_idx}")
        return f"{day} {text[11:19]}"
    except ValueError:
        return text[11:19] or _EMPTY


# Header cache stores pre-formatted strings so templates perform minimal logic.
# floor_zone: "ok" | "warn" | "bad" | "critical" | "none" (missing data or thresholds).
_header: Dict[str, Any] = {
    "time": _EMPTY,
    "temp_sensor_id": None,
    "temp_sensor_name": _EMPTY,
    "t_min": _EMPTY,
    "t_now": _EMPTY,
    "t_max": _EMPTY,
    "t_street": _EMPTY,
    "h_street": _EMPTY,
    "humi_sensor_id": None,
    "humi_sensor_name": _EMPTY,
    "h_min": _EMPTY,
    "h_now": _EMPTY,
    "h_max": _EMPTY,
    "humidity_sensors": [],
    "extra_humidity_sensors": [],
    "h_primary": _EMPTY,
    "floor_zone": "none",
    "heating": False,
    "ventilation": False,
}


def _fmt(value: Any, suffix: str = "") -> str:
    """Format numeric value with one decimal place or return em-dash."""
    if value is None:
        return _EMPTY
    try:
        return f"{float(value):.1f}{suffix}"
    except (TypeError, ValueError):
        return _EMPTY


def _to_float(value: Any) -> Optional[float]:
    """Convert value to float or return None if missing/non-numeric."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _humidity_zone(
    humidity: Any, minimum: Any, target: Any, dangerous: Any
) -> str:
    """
    Determine humidity zone from system thresholds:
    - ok: below minimum_humidity
    - warn: [minimum_humidity, target_rh)
    - bad: [target_rh, dangerous_humidity]
    - critical: above dangerous_humidity
    - none: missing humidity or thresholds
    """
    h = _to_float(humidity)
    t_min = _to_float(minimum)
    t_target = _to_float(target)
    t_danger = _to_float(dangerous)
    if h is None or t_min is None or t_target is None or t_danger is None:
        return "none"
    if h < t_min:
        return "ok"
    if h < t_target:
        return "warn"
    if h <= t_danger:
        return "bad"
    return "critical"


async def _latest(table: str) -> Dict[str, Any]:
    """Return latest row from table or empty dict (swallows read errors)."""
    try:
        rows = await db.get(
            table, order_col="id", order_asc=False, limit=1, log_to_api=False
        )
        return dict(rows[0]) if rows else {}
    except Exception as e:
        work_log.debug(f"[Header] Failed to read {table}: {e}")
        return {}


async def _active_sensors() -> List[Dict[str, Any]]:
    """Return enabled sensors from name_sensor sorted by (sort_order, id)."""
    try:
        rows = await db.get(
            "name_sensor",
            where={"enabled": 1},
            order_col="sort_order",
            order_asc=True,
            log_to_api=False,
        )
        rows.sort(key=lambda r: (int(r.get("sort_order", 0) or 0), int(r["id"])))
        return [dict(r) for r in rows]
    except Exception as e:
        work_log.debug(f"[Header] Failed to read name_sensor: {e}")
        return []


async def _humidity_limits() -> Dict[str, Any]:
    """Read humidity thresholds from settings. Returns None values on failure."""
    try:
        # Local import prevents circular import during startup.
        from app.core.db_settings import get_settings_db

        sys_settings = await get_settings_db()
        return {
            "minimum": getattr(sys_settings, "minimum_humidity", None),
            "target": getattr(sys_settings, "target_rh", None),
            "dangerous": getattr(sys_settings, "dangerous_humidity", None),
        }
    except Exception as e:
        work_log.debug(f"[Header] Failed to read humidity limits: {e}")
        return {"minimum": None, "target": None, "dangerous": None}


def _pick_header_sensors(
    sensors: List[Dict[str, Any]],
    heat: Optional[Dict[str, Any]] = None,
) -> tuple[
    Optional[Dict[str, Any]],
    Optional[Dict[str, Any]],
    Optional[Dict[str, Any]],
    List[Dict[str, Any]],
]:
    """
    Select street sensor, active temperature sensor, primary humidity sensor,
    and list of humidity-role indoor sensors for header display.
    Prioritizes heating_table.name_id_temp / name_id_humi with role fallback.
    """
    street_sensor = next(
        (s for s in sensors if int(s["id"]) == 1 or s.get("role") == "street"),
        None,
    )
    indoor = [s for s in sensors if int(s["id"]) >= 2 and s.get("role") != "street"]
    indoor_by_id = {int(s["id"]): s for s in indoor}

    temp_sensor: Optional[Dict[str, Any]] = None
    if heat and heat.get("name_id_temp") is not None:
        try:
            temp_sensor = indoor_by_id.get(int(heat["name_id_temp"]))
        except (TypeError, ValueError):
            temp_sensor = None

    if temp_sensor is None:
        temp_sensor = (
            next((s for s in indoor if s.get("role") == "temperature"), None)
            or next((s for s in indoor if s.get("role") == "temperature_humidity"), None)
            or next((s for s in indoor if int(s["id"]) == 2), None)
            or (indoor[0] if indoor else None)
        )

    primary_humi_sensor: Optional[Dict[str, Any]] = None
    if heat and heat.get("name_id_humi") is not None:
        try:
            primary_humi_sensor = indoor_by_id.get(int(heat["name_id_humi"]))
        except (TypeError, ValueError):
            primary_humi_sensor = None

    if primary_humi_sensor is None:
        primary_humi_sensor = (
            next((s for s in indoor if s.get("role") == "humidity"), None)
            or next((s for s in indoor if s.get("role") == "temperature_humidity"), None)
            or temp_sensor
        )

    primary_humi_id = (
        int(primary_humi_sensor["id"]) if primary_humi_sensor is not None else None
    )
    humidity_sensors = [
        s
        for s in indoor
        if s.get("role") in ("humidity", "temperature_humidity")
        or (primary_humi_id is not None and int(s["id"]) == primary_humi_id)
    ]
    if not humidity_sensors and primary_humi_sensor is not None:
        humidity_sensors = [primary_humi_sensor]

    return street_sensor, temp_sensor, primary_humi_sensor, humidity_sensors


async def refresh_header() -> None:
    """Reload DB state and refresh the header cache without raising exceptions."""
    sensor_row = await _latest("table_sensor_data")
    heat = await _latest("heating_table")
    vent = await _latest("ventilation_table")
    limits = await _humidity_limits()
    sensors = await _active_sensors()

    street_sensor, temp_sensor, primary_humi_sensor, humi_list = _pick_header_sensors(
        sensors, heat=heat
    )

    street_id = int(street_sensor["id"]) if street_sensor else 1
    temp_id = int(temp_sensor["id"]) if temp_sensor else None
    temp_name = str(temp_sensor.get("name")) if temp_sensor else _EMPTY
    primary_humi_id = int(primary_humi_sensor["id"]) if primary_humi_sensor else None
    humi_name = str(primary_humi_sensor.get("name")) if primary_humi_sensor else _EMPTY

    t_now_raw = sensor_row.get(f"temp_{temp_id}") if temp_id is not None else None
    t_street_raw = sensor_row.get(f"temp_{street_id}")
    h_street_raw = sensor_row.get(f"humi_{street_id}")
    primary_humi_raw = (
        sensor_row.get(f"humi_{primary_humi_id}")
        if primary_humi_id is not None
        else None
    )
    primary_zone = _humidity_zone(
        primary_humi_raw,
        limits["minimum"],
        limits["target"],
        limits["dangerous"],
    )

    header_humidity_items: List[Dict[str, Any]] = []
    extra_humidity_items: List[Dict[str, Any]] = []
    for item in humi_list:
        sid = int(item["id"])
        raw_h = sensor_row.get(f"humi_{sid}")
        is_primary = primary_humi_id is not None and sid == primary_humi_id
        entry = {
            "id": sid,
            "name": str(item.get("name") or f"#{sid}"),
            "humi": _fmt(raw_h, "%"),
            "zone": primary_zone if is_primary else "none",
        }
        header_humidity_items.append(entry)
        if not is_primary:
            extra_humidity_items.append(entry)

    _header.update(
        {
            "time": _fmt_time(sensor_row.get("timestamp")),
            "temp_sensor_id": temp_id,
            "temp_sensor_name": temp_name,
            "t_min": _fmt(heat.get("temperature_start")),
            "t_now": _fmt(t_now_raw),
            "t_max": _fmt(heat.get("temperature_stop")),
            "t_street": _fmt(t_street_raw, " °C"),
            "h_street": _fmt(h_street_raw, "%"),
            "humi_sensor_id": primary_humi_id,
            "humi_sensor_name": humi_name,
            "h_min": _fmt(heat.get("humidity_min")),
            "h_now": _fmt(primary_humi_raw),
            "h_max": _fmt(heat.get("humidity_max")),
            "humidity_sensors": header_humidity_items,
            "extra_humidity_sensors": extra_humidity_items,
            "h_primary": _fmt(primary_humi_raw, "%"),
            "floor_zone": primary_zone,
            "heating": bool(heat.get("status_heating")),
            "ventilation": bool(vent.get("status_ventilation")),
        }
    )


def get_header_info() -> Dict[str, Any]:
    """Synchronously return a copy of the cached header data (registered as a Jinja global)."""
    return dict(_header)
