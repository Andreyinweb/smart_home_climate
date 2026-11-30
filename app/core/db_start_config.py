# app/core/db_start_config.py

from datetime import datetime, timedelta
import logging
from typing import Any, Dict, List, Optional, Set

from app.core.config import settings
from app.core.db_settings import sync_street_sensor_name
from app.core.languages import set_current_language
from app.db import crud

work_log = logging.getLogger("climat_app.db_start_config")

DAY_ABBR = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"]
DAY_INDEX = {name: idx for idx, name in enumerate(DAY_ABBR)}


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


async def _init_row_if_missing(
    table: str, data: Dict[str, Any], log_to_api: bool = False
) -> None:
    """Insert initial row id=1 into table if it does not exist yet."""
    if await crud.get(table, pk=1, log_to_api=log_to_api):
        work_log.info(f"[DB Init] Table '{table}' already has row id=1.")
        return

    work_log.info(f"[DB Init] Row id=1 not found in '{table}'. Seeding initial data...")
    if await crud.upsert(table, [data], pk_col="id", log_to_api=log_to_api) > 0:
        work_log.info(f"[DB Init] Initial seeding of '{table}' completed.")
    else:
        work_log.error(f"[DB Init] Failed to seed initial row in '{table}'.")


async def init_settings_table(log_to_api: bool = False) -> None:
    """
    Ensure settings_table row id=1 exists and has no NULL fields.
    Missing fields in an existing row are backfilled from config.settings.
    """
    rows = await crud.get("settings_table", pk=1, log_to_api=log_to_api)

    programmer_mode_val = (
        settings.programmer_mode.value
        if hasattr(settings.programmer_mode, "value")
        else settings.programmer_mode
    )

    default_data = {
        "id": 1,
        "timestamp": _now_str(),
        "interval_seconds": settings.interval_seconds,
        "previous_interval_in_seconds": settings.previous_interval_in_seconds,
        "max_retries": settings.max_retries,
        "website_return_time": settings.website_return_time,
        "absolute_humidity_tolerance": settings.absolute_humidity_tolerance,
        "minimum_humidity": settings.minimum_humidity,
        "target_rh": settings.target_rh,
        "dangerous_humidity": settings.dangerous_humidity,
        "price_gas": settings.price_gas,
        "hot_water_per_hour": settings.hot_water_per_hour,
        "minimum_temperature": settings.minimum_temperature,
        "target_temperature": settings.target_temperature,
        "maximum_temperature": settings.maximum_temperature,
        "hysteresis_temperature": settings.hysteresis_temperature,
        "programmer_mode": programmer_mode_val,
        "humidity_programmer": bool(settings.humidity_programmer),
        "language": settings.app_language,
    }

    if not rows:
        work_log.info(
            "[DB Init] Row id=1 not found in 'settings_table'. Seeding from config.settings..."
        )
        data, action_ok, action_err = default_data, "Initial seeding", "seeding"
    else:
        data = dict(rows[0])
        missing = [k for k in default_data if data.get(k) is None]
        if not missing:
            set_current_language(data.get("language"))
            await sync_street_sensor_name(data.get("language") or "", log_to_api=log_to_api)
            work_log.info(
                "[DB Init] Table 'settings_table' already has all settings populated (id=1)."
            )
            return
        work_log.info(
            "[DB Init] Found NULL fields in 'settings_table'. Backfilling from config.settings..."
        )
        data.update({k: default_data[k] for k in missing})
        data["timestamp"] = default_data["timestamp"]
        action_ok, action_err = "Backfill", "backfilling"

    if (
        await crud.upsert("settings_table", [data], pk_col="id", log_to_api=log_to_api)
        > 0
    ):
        set_current_language(data.get("language"))
        await sync_street_sensor_name(data.get("language") or "", log_to_api=log_to_api)
        work_log.info(f"[DB Init] {action_ok} of 'settings_table' completed.")
    else:
        work_log.error(f"[DB Init] Error while {action_err} 'settings_table'.")


async def init_programmer_const_table(log_to_api: bool = False) -> None:
    """Seed programmer_const (id=1) from config if missing."""
    half = settings.hysteresis_temperature / 2
    await _init_row_if_missing(
        "programmer_const",
        {
            "id": 1,
            "const_min": round(settings.target_temperature - half, 1),
            "const_max": round(settings.target_temperature + half, 1),
            "updated_at": _now_str(),
        },
        log_to_api,
    )


async def init_programmer_temporarily_table(log_to_api: bool = False) -> None:
    """Seed programmer_temporarily (id=1) from config if missing."""
    await _init_row_if_missing(
        "programmer_temporarily",
        {
            "id": 1,
            "temporarily": settings.target_temperature,
            "updated_at": _now_str(),
        },
        log_to_api,
    )


async def init_programmer_humidity_const_table(log_to_api: bool = False) -> None:
    """Seed programmer_humidity_const (id=1) from config if missing."""
    await _init_row_if_missing(
        "programmer_humidity_const",
        {
            "id": 1,
            "humidity_min": settings.minimum_humidity,
            "humidity_max": settings.dangerous_humidity,
            "updated_at": _now_str(),
        },
        log_to_api,
    )


async def init_heating_table(log_to_api: bool = False) -> None:
    """
    Ensure heating_table (id=1) exists and default humidity/week_mode fields are populated.
    """
    half = settings.hysteresis_temperature / 2
    now_str = _now_str()
    default_data = {
        "id": 1,
        "temperature_start": round(settings.target_temperature - half, 1),
        "temperature_stop": round(settings.target_temperature + half, 1),
        "status_heating": False,
        "week_mode": "week",
        "humidity_min": settings.minimum_humidity,
        "humidity_max": settings.dangerous_humidity,
        "updated_at": now_str,
    }

    rows = await crud.get("heating_table", pk=1, log_to_api=log_to_api)
    if not rows:
        await _init_row_if_missing("heating_table", default_data, log_to_api)
        return

    data = dict(rows[0])
    fill_keys = (
        "temperature_start",
        "temperature_stop",
        "status_heating",
        "week_mode",
        "humidity_min",
        "humidity_max",
    )
    missing = [k for k in fill_keys if data.get(k) is None]
    if not missing:
        work_log.info("[DB Init] Table 'heating_table' already initialized (id=1).")
        return

    data.update({k: default_data[k] for k in missing})
    data["updated_at"] = now_str
    if await crud.upsert("heating_table", [data], pk_col="id", log_to_api=log_to_api) > 0:
        work_log.info("[DB Init] Backfilled missing fields in 'heating_table' (id=1).")
    else:
        work_log.error("[DB Init] Failed to backfill 'heating_table' (id=1).")


def _parse_week_day(week_day: str) -> Set[int]:
    """
    Convert week_day string to a set of weekday indices (Mo=0 ... Su=6).
    Supports single days ('Mo') and ranges ('Mo_Fr', 'Sa_Su', 'Mo_Su', 'Sa_Mo').
    """
    try:
        if "_" in week_day:
            start, end = week_day.split("_", 1)
            i, j = DAY_INDEX[start], DAY_INDEX[end]
            if i <= j:
                return set(range(i, j + 1))
            return set(range(i, 7)) | set(range(0, j + 1))
        return {DAY_INDEX[week_day]}
    except KeyError:
        return set()


def _assign_week_next_ids(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Populate `next_id` on programmer_week rows per week_mode in canonical sequence."""
    by_mode: Dict[str, List[Dict[str, Any]]] = {}
    for rec in records:
        mode = str(rec.get("week_mode") or "week")
        by_mode.setdefault(mode, []).append(rec)

    updated: List[Dict[str, Any]] = []
    for mode, mode_rows in by_mode.items():
        allowed_days = settings.days_week_mode.get(mode, [])
        mode_rows.sort(
            key=lambda r: (
                allowed_days.index(r.get("week_day"))
                if r.get("week_day") in allowed_days
                else len(allowed_days),
                str(r.get("week_time", "")),
                int(r.get("id", 0)),
            )
        )
        n = len(mode_rows)
        for idx, row in enumerate(mode_rows):
            next_row = mode_rows[(idx + 1) % n]
            if row.get("next_id") != next_row["id"]:
                row["next_id"] = next_row["id"]
                updated.append(row)
    return updated


def _calc_heating_schedule_fields(
    rows: List[Dict[str, Any]],
    week_mode: str,
    now: datetime,
) -> Optional[Dict[str, Any]]:
    """
    Compute current weekly schedule state (week_mode, now_id, next_id, period_end)
    for heating_table (id=1) at timestamp `now`.
    """
    cycle_points = []

    for row in rows:
        if row.get("week_mode") != week_mode:
            continue

        try:
            row_time = datetime.strptime(row["week_time"], "%H:%M").time()
        except (KeyError, TypeError, ValueError):
            work_log.warning(
                f"[DB Init] Invalid week_time in programmer_week id={row.get('id')}: {row.get('week_time')}"
            )
            continue

        days = _parse_week_day(row.get("week_day", ""))
        if not days:
            work_log.warning(
                f"[DB Init] Invalid week_day in programmer_week id={row.get('id')}: {row.get('week_day')}"
            )
            continue

        for offset in range(-7, 8):
            day = now.date() + timedelta(days=offset)
            if day.weekday() in days:
                cycle_points.append((datetime.combine(day, row_time), row))

    if not cycle_points:
        return None

    cycle_points.sort(key=lambda point: (point[0], int(point[1].get("id", 0))))
    past = [point for point in cycle_points if point[0] <= now]
    future = [point for point in cycle_points if point[0] > now]

    if not past or not future:
        return None

    _, active_row = past[-1]
    next_start, next_row = future[0]

    return {
        "week_mode": week_mode,
        "now_id": active_row["id"],
        "next_id": next_row["id"],
        "period_end": next_start.strftime("%Y-%m-%d %H:%M:%S"),
        "updated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
    }


def _build_default_week_schedule(
    now_datetime_str: str,
    name_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Build initial programmer_week schedule rows starting at id=1 with prelinked next_id."""
    target = settings.target_temperature

    base_schedule = [
        {"id": 1, "week_time": "06:00", "week_temperature": float(target)},
        {"id": 2, "week_time": "10:00", "week_temperature": float(target - 2)},
        {"id": 3, "week_time": "14:00", "week_temperature": float(target)},
        {"id": 4, "week_time": "16:00", "week_temperature": float(target - 2)},
        {"id": 5, "week_time": "18:00", "week_temperature": float(target)},
        {"id": 6, "week_time": "22:00", "week_temperature": 19.0},
    ]

    sorted_schedule = sorted(base_schedule, key=lambda x: x["week_time"])

    records: List[Dict[str, Any]] = [
        {
            "id": item["id"],
            "next_id": None,
            "name_id": name_id,
            "week_mode": "week",
            "week_day": "Mo_Su",
            "week_time": item["week_time"],
            "week_temperature": item["week_temperature"],
            "updated_at": now_datetime_str,
        }
        for item in sorted_schedule
    ]

    # Use the first and last daily intervals as defaults for other week modes.
    two_elements = [sorted_schedule[0], sorted_schedule[-1]]
    next_row_id = sorted_schedule[-1]["id"]

    for week_mode_item, day_list in settings.days_week_mode.items():
        if week_mode_item == "week":
            continue
        for day_item in day_list:
            for item in two_elements:
                next_row_id += 1
                records.append(
                    {
                        "id": next_row_id,
                        "next_id": None,
                        "name_id": name_id,
                        "week_mode": week_mode_item,
                        "week_day": day_item,
                        "week_time": item["week_time"],
                        "week_temperature": item["week_temperature"],
                        "updated_at": now_datetime_str,
                    }
                )

    _assign_week_next_ids(records)
    return records


async def _resolve_default_temp_sensor_id(log_to_api: bool = False) -> Optional[int]:
    """Resolve primary indoor temperature sensor id from name_sensor."""
    sensors = await crud.get(
        "name_sensor",
        where={"enabled": 1},
        order_col="sort_order",
        order_asc=True,
        log_to_api=log_to_api,
    )
    sensors.sort(key=lambda r: (int(r.get("sort_order", 0) or 0), int(r["id"])))
    indoor = [s for s in sensors if int(s["id"]) >= 2]
    chosen = (
        next((s for s in indoor if s.get("role") == "temperature"), None)
        or next((s for s in indoor if s.get("role") == "temperature_humidity"), None)
        or next((s for s in indoor if int(s["id"]) == 2), None)
        or (indoor[0] if indoor else None)
    )
    return int(chosen["id"]) if chosen else None


async def init_programmer_week_table(log_to_api: bool = False) -> None:
    """
    Initialize programmer_week (starting at id=1 without a system row, with prelinked next_id)
    and update heating_table (id=1) with week_mode, now_id, next_id, and period_end.
    """
    now = datetime.now()
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")
    all_success = True

    schedule_rows = await crud.get(
        "programmer_week", start=1, order_col="id", order_asc=True, log_to_api=log_to_api
    )

    if not schedule_rows:
        work_log.info(
            "[DB Init] Table 'programmer_week' is empty. Seeding default schedule starting at id=1..."
        )
        main_sensor_id = await _resolve_default_temp_sensor_id(log_to_api=log_to_api)
        schedule_rows = _build_default_week_schedule(now_str, name_id=main_sensor_id)
        all_success = (
            await crud.upsert(
                "programmer_week", schedule_rows, pk_col="id", log_to_api=log_to_api
            )
            > 0
        )
    else:
        work_log.info(
            "[DB Init] Table 'programmer_week' already contains schedule rows. Checking links and active interval..."
        )
        schedule_rows = [dict(r) for r in schedule_rows]
        changed_links = _assign_week_next_ids(schedule_rows)
        if changed_links:
            for r in changed_links:
                r["updated_at"] = now_str
            await crud.upsert(
                "programmer_week", changed_links, pk_col="id", log_to_api=log_to_api
            )

    heating_rows = await crud.get("heating_table", pk=1, log_to_api=log_to_api)
    current_mode = heating_rows[0].get("week_mode") if heating_rows else None
    if current_mode not in settings.days_week_mode:
        current_mode = "week"

    schedule_state = _calc_heating_schedule_fields(schedule_rows, current_mode, now)
    if schedule_state is None:
        work_log.error(
            f"[DB Init] Could not resolve active programmer_week interval for mode '{current_mode}'."
        )
        return

    heating_update = {"id": 1, **schedule_state}
    if (
        await crud.upsert(
            "heating_table", [heating_update], pk_col="id", log_to_api=log_to_api
        )
        <= 0
    ):
        all_success = False

    if all_success:
        work_log.info(
            "[DB Init] Initialization of 'programmer_week' and 'heating_table' schedule state completed."
        )
    else:
        work_log.error(
            "[DB Init] Error initializing 'programmer_week' or updating 'heating_table'."
        )


async def init_db_start_data() -> None:
    """Single entry point to verify and seed startup data across all DB tables."""
    work_log.info("[DB Init] Starting database startup initialization...")
    await init_settings_table()
    await init_programmer_const_table()
    await init_programmer_temporarily_table()
    await init_programmer_humidity_const_table()
    await init_heating_table()
    await init_programmer_week_table()
    work_log.info("[DB Init] Database startup initialization completed.")
