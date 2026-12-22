# app/core/db_start_config.py

from datetime import datetime, timedelta
import logging
from typing import Any, Dict, List, Optional, Set, Tuple

from app.core.config import settings
from app.core.db_settings import sync_street_sensor_name
from app.core.languages import set_current_language
from app.db import crud

work_log = logging.getLogger("climat_app.db_start_config")

DAY_ABBR = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"]
DAY_INDEX = {name: idx for idx, name in enumerate(DAY_ABBR)}


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


async def _load_enabled_indoor_sensors(log_to_api: bool = False) -> List[Dict[str, Any]]:
    """Load enabled indoor sensors (id >= 2, excluding street) sorted by (sort_order, id)."""
    sensors = await crud.get(
        "name_sensor",
        where={"enabled": 1},
        order_col="sort_order",
        order_asc=True,
        log_to_api=log_to_api,
    )
    sensors.sort(key=lambda r: (int(r.get("sort_order", 0) or 0), int(r["id"])))
    return [
        s for s in sensors if int(s["id"]) >= 2 and s.get("role") != "street"
    ]


async def _resolve_default_temp_sensor_id(log_to_api: bool = False) -> Optional[int]:
    """Resolve primary indoor temperature sensor id from name_sensor."""
    indoor = await _load_enabled_indoor_sensors(log_to_api=log_to_api)
    chosen = (
        next((s for s in indoor if s.get("role") == "temperature"), None)
        or next((s for s in indoor if s.get("role") == "temperature_humidity"), None)
        or next((s for s in indoor if int(s["id"]) == 2), None)
        or (indoor[0] if indoor else None)
    )
    return int(chosen["id"]) if chosen else None


async def _resolve_default_humi_sensor_id(
    fallback_temp_id: Optional[int] = None,
    log_to_api: bool = False,
) -> Optional[int]:
    """Resolve primary indoor humidity sensor id from name_sensor."""
    indoor = await _load_enabled_indoor_sensors(log_to_api=log_to_api)
    chosen = (
        next((s for s in indoor if s.get("role") == "humidity"), None)
        or next((s for s in indoor if s.get("role") == "temperature_humidity"), None)
    )
    if chosen is not None:
        return int(chosen["id"])
    if fallback_temp_id is not None and any(
        int(s["id"]) == fallback_temp_id for s in indoor
    ):
        return fallback_temp_id
    fallback = next((s for s in indoor if int(s["id"]) == 2), None) or (
        indoor[0] if indoor else None
    )
    return int(fallback["id"]) if fallback else None


async def _resolve_active_sensor_ids(
    log_to_api: bool = False,
) -> Tuple[Optional[int], Optional[int]]:
    """
    Resolve active (name_id_temp, name_id_humi) from heating_table (id=1),
    falling back to enabled indoor sensor roles when missing or disabled.
    """
    indoor = await _load_enabled_indoor_sensors(log_to_api=log_to_api)
    valid_ids = {int(s["id"]) for s in indoor}

    heating_rows = await crud.get("heating_table", pk=1, log_to_api=log_to_api)
    heat_row = heating_rows[0] if heating_rows else {}

    raw_t = heat_row.get("name_id_temp")
    raw_h = heat_row.get("name_id_humi")
    cur_t = int(raw_t) if raw_t is not None else None
    cur_h = int(raw_h) if raw_h is not None else None

    temp_id = (
        cur_t
        if cur_t in valid_ids
        else await _resolve_default_temp_sensor_id(log_to_api=log_to_api)
    )
    humi_id = (
        cur_h
        if cur_h in valid_ids
        else await _resolve_default_humi_sensor_id(
            fallback_temp_id=temp_id, log_to_api=log_to_api
        )
    )
    return temp_id, humi_id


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
    await crud.add_columns(
        "settings_table",
        {
            "site_weather": "TEXT DEFAULT 'MET_NO'",
            "connection_timeout": "REAL DEFAULT 15.0",
            "gas_sensor_id": "INTEGER",
            "backup_interval": "TEXT DEFAULT 'day'",
            "backup_max_count": "INTEGER DEFAULT 5",
        },
        log_to_api=log_to_api,
    )
    rows = await crud.get("settings_table", pk=1, log_to_api=log_to_api)

    indoor_sensors = await _load_enabled_indoor_sensors(log_to_api=log_to_api)
    valid_indoor_ids = {int(s["id"]) for s in indoor_sensors}
    default_gas_sensor_id = (
        int(indoor_sensors[0]["id"]) if indoor_sensors else None
    )

    programmer_mode_val = (
        settings.programmer_mode.value
        if hasattr(settings.programmer_mode, "value")
        else settings.programmer_mode
    )
    site_weather_val = (
        settings.site_weather.value
        if hasattr(settings.site_weather, "value")
        else str(settings.site_weather)
    )

    default_data = {
        "id": 1,
        "timestamp": _now_str(),
        "interval_seconds": settings.interval_seconds,
        "previous_interval_in_seconds": settings.previous_interval_in_seconds,
        "max_retries": settings.max_retries,
        "connection_timeout": settings.connection_timeout,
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
        "site_weather": site_weather_val,
        "gas_sensor_id": default_gas_sensor_id,
        "backup_interval": "day",
        "backup_max_count": 5,
    }

    if not rows:
        work_log.info(
            "[DB Init] Row id=1 not found in 'settings_table'. Seeding from config.settings..."
        )
        data, action_ok, action_err = default_data, "Initial seeding", "seeding"
    else:
        data = dict(rows[0])
        missing = [
            k
            for k in default_data
            if data.get(k) is None and default_data[k] is not None
        ]

        raw_gas_id = data.get("gas_sensor_id")
        if default_gas_sensor_id is not None and raw_gas_id is not None:
            try:
                cur_gas_id = int(raw_gas_id)
            except (TypeError, ValueError):
                cur_gas_id = None
            if cur_gas_id not in valid_indoor_ids and "gas_sensor_id" not in missing:
                missing.append("gas_sensor_id")

        raw_interval = str(data.get("backup_interval") or "").strip().lower()
        if raw_interval not in ("cycle", "hour", "day") and "backup_interval" not in missing:
            missing.append("backup_interval")

        raw_max_count = data.get("backup_max_count")
        try:
            cur_max_count = int(raw_max_count) if raw_max_count is not None else 0
        except (TypeError, ValueError):
            cur_max_count = 0
        if cur_max_count < 5 and "backup_max_count" not in missing:
            missing.append("backup_max_count")

        if not missing:
            set_current_language(data.get("language"))
            _sync_runtime_weather_provider(data.get("site_weather"))
            await sync_street_sensor_name(data.get("language") or "", log_to_api=log_to_api)
            work_log.info(
                "[DB Init] Table 'settings_table' already has all settings populated (id=1)."
            )
            return
        work_log.info(
            "[DB Init] Found missing or invalid fields in 'settings_table'. Backfilling defaults..."
        )
        data.update({k: default_data[k] for k in missing})
        data["timestamp"] = default_data["timestamp"]
        action_ok, action_err = "Backfill", "backfilling"

    if (
        await crud.upsert("settings_table", [data], pk_col="id", log_to_api=log_to_api)
        > 0
    ):
        set_current_language(data.get("language"))
        _sync_runtime_weather_provider(data.get("site_weather"))
        await sync_street_sensor_name(data.get("language") or "", log_to_api=log_to_api)
        work_log.info(f"[DB Init] {action_ok} of 'settings_table' completed.")
    else:
        work_log.error(f"[DB Init] Error while {action_err} 'settings_table'.")


def _sync_runtime_weather_provider(raw_provider: Any) -> None:
    """Keep config.settings.site_weather aligned with settings_table if valid."""
    from app.core.config import WeatherProvider

    val = str(raw_provider or "").strip().upper()
    if val in {p.value for p in WeatherProvider}:
        settings.site_weather = WeatherProvider(val)


async def init_programmer_const_table(log_to_api: bool = False) -> None:
    """Seed programmer_const (id=1) from config if missing and ensure name_id is set."""
    temp_id, _ = await _resolve_active_sensor_ids(log_to_api=log_to_api)
    rows = await crud.get("programmer_const", pk=1, log_to_api=log_to_api)
    if rows:
        if rows[0].get("name_id") is None and temp_id is not None:
            await crud.update(
                "programmer_const",
                [{"id": 1, "name_id": temp_id, "updated_at": _now_str()}],
                pk_col="id",
                log_to_api=log_to_api,
            )
            work_log.info(
                f"[DB Init] Backfilled name_id={temp_id} in 'programmer_const' (id=1)."
            )
        else:
            work_log.info("[DB Init] Table 'programmer_const' already has row id=1.")
        return

    half = settings.hysteresis_temperature / 2
    await _init_row_if_missing(
        "programmer_const",
        {
            "id": 1,
            "name_id": temp_id,
            "const_min": round(settings.target_temperature - half, 1),
            "const_max": round(settings.target_temperature + half, 1),
            "updated_at": _now_str(),
        },
        log_to_api,
    )


async def init_programmer_temporarily_table(log_to_api: bool = False) -> None:
    """Seed programmer_temporarily (id=1) from config if missing and ensure name_id is set."""
    temp_id, _ = await _resolve_active_sensor_ids(log_to_api=log_to_api)
    rows = await crud.get("programmer_temporarily", pk=1, log_to_api=log_to_api)
    if rows:
        if rows[0].get("name_id") is None and temp_id is not None:
            await crud.update(
                "programmer_temporarily",
                [{"id": 1, "name_id": temp_id, "updated_at": _now_str()}],
                pk_col="id",
                log_to_api=log_to_api,
            )
            work_log.info(
                f"[DB Init] Backfilled name_id={temp_id} in 'programmer_temporarily' (id=1)."
            )
        else:
            work_log.info(
                "[DB Init] Table 'programmer_temporarily' already has row id=1."
            )
        return

    await _init_row_if_missing(
        "programmer_temporarily",
        {
            "id": 1,
            "name_id": temp_id,
            "temporarily": settings.target_temperature,
            "updated_at": _now_str(),
        },
        log_to_api,
    )


async def init_programmer_humidity_const_table(log_to_api: bool = False) -> None:
    """Seed programmer_humidity_const (id=1) from config if missing and ensure name_id is set."""
    _, humi_id = await _resolve_active_sensor_ids(log_to_api=log_to_api)
    rows = await crud.get("programmer_humidity_const", pk=1, log_to_api=log_to_api)
    if rows:
        if rows[0].get("name_id") is None and humi_id is not None:
            await crud.update(
                "programmer_humidity_const",
                [{"id": 1, "name_id": humi_id, "updated_at": _now_str()}],
                pk_col="id",
                log_to_api=log_to_api,
            )
            work_log.info(
                f"[DB Init] Backfilled name_id={humi_id} in 'programmer_humidity_const' (id=1)."
            )
        else:
            work_log.info(
                "[DB Init] Table 'programmer_humidity_const' already has row id=1."
            )
        return

    await _init_row_if_missing(
        "programmer_humidity_const",
        {
            "id": 1,
            "name_id": humi_id,
            "humidity_min": settings.minimum_humidity,
            "humidity_max": settings.dangerous_humidity,
            "updated_at": _now_str(),
        },
        log_to_api,
    )


async def init_heating_table(log_to_api: bool = False) -> None:
    """
    Ensure heating_table (id=1) exists and active sensor pointers,
    temperature/humidity thresholds, and week_mode are populated.
    """
    half = settings.hysteresis_temperature / 2
    now_str = _now_str()
    indoor = await _load_enabled_indoor_sensors(log_to_api=log_to_api)
    valid_ids = {int(s["id"]) for s in indoor}
    default_temp_id = await _resolve_default_temp_sensor_id(log_to_api=log_to_api)
    default_humi_id = await _resolve_default_humi_sensor_id(
        fallback_temp_id=default_temp_id, log_to_api=log_to_api
    )

    default_data = {
        "id": 1,
        "name_id_temp": default_temp_id,
        "name_id_humi": default_humi_id,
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
        "name_id_temp",
        "name_id_humi",
        "temperature_start",
        "temperature_stop",
        "status_heating",
        "week_mode",
        "humidity_min",
        "humidity_max",
    )
    missing = [k for k in fill_keys if data.get(k) is None]

    if (
        data.get("name_id_temp") is not None
        and int(data["name_id_temp"]) not in valid_ids
        and default_temp_id is not None
        and "name_id_temp" not in missing
    ):
        missing.append("name_id_temp")
    if (
        data.get("name_id_humi") is not None
        and int(data["name_id_humi"]) not in valid_ids
        and default_humi_id is not None
        and "name_id_humi" not in missing
    ):
        missing.append("name_id_humi")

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


async def init_programmer_week_table(log_to_api: bool = False) -> None:
    """
    Initialize programmer_week (starting at id=1 without a system row, with prelinked next_id)
    and update heating_table (id=1) with week_mode, now_id, next_id, and period_end.
    """
    now = datetime.now()
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")
    all_success = True

    main_sensor_id, _ = await _resolve_active_sensor_ids(log_to_api=log_to_api)

    schedule_rows = await crud.get(
        "programmer_week", start=1, order_col="id", order_asc=True, log_to_api=log_to_api
    )

    if not schedule_rows:
        work_log.info(
            "[DB Init] Table 'programmer_week' is empty. Seeding default schedule starting at id=1..."
        )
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
        if main_sensor_id is not None:
            missing_name = [
                {
                    "id": r["id"],
                    "name_id": main_sensor_id,
                    "updated_at": now_str,
                }
                for r in schedule_rows
                if r.get("name_id") is None
            ]
            if missing_name:
                await crud.update(
                    "programmer_week", missing_name, pk_col="id", log_to_api=log_to_api
                )
                for r in schedule_rows:
                    if r.get("name_id") is None:
                        r["name_id"] = main_sensor_id

            sensor_rows = [
                r for r in schedule_rows if r.get("name_id") == main_sensor_id
            ]
            if not sensor_rows:
                next_start_id = max(int(r["id"]) for r in schedule_rows) + 1
                new_rows = _build_default_week_schedule(
                    now_str, name_id=main_sensor_id
                )
                for offset, nr in enumerate(new_rows):
                    nr["id"] = next_start_id + offset
                _assign_week_next_ids(new_rows)
                await crud.upsert(
                    "programmer_week", new_rows, pk_col="id", log_to_api=log_to_api
                )
                sensor_rows = new_rows
            schedule_rows = sensor_rows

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
    await init_heating_table()
    await init_programmer_const_table()
    await init_programmer_temporarily_table()
    await init_programmer_humidity_const_table()
    await init_programmer_week_table()
    work_log.info("[DB Init] Database startup initialization completed.")
    