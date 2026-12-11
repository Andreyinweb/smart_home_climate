# app/routers/programmer_router.py

from datetime import datetime
import logging
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.core.config import settings
from app.core.db_settings import get_settings_db
from app.core.languages import t
import app.db.crud as db
from app.dependencies import (
    get_programmer,
    get_template_path,
    get_templates,
)
from app.services.climate_service import invalidate_climate_cache
from app.services.header_service import refresh_header
from app.services.programmer_service import Programmer, ShiftError

api_log = logging.getLogger("api_app.routers.programmer")

router = APIRouter(
    tags=["Programmer"],
)

TEMPORARILY_MODES = ("PROGRAMMER_TEMPORARILY_CONST", "PROGRAMMER_TEMPORARILY_WEEK")
CONST_MODES = ("PROGRAMMER_CONST", "PROGRAMMER_TEMPORARILY_CONST")
WEEK_MODES = ("PROGRAMMER_WEEK", "PROGRAMMER_TEMPORARILY_WEEK")


def _parse_float(val: Optional[str]) -> Optional[float]:
    """Safely parse HTML form float string or return None."""
    if val is None:
        return None
    val_str = val.strip()
    if not val_str:
        return None
    try:
        return float(val_str)
    except ValueError:
        return None


def _valid_week_mode(mode: Optional[str]) -> str:
    """Return valid week mode from settings or default to 'week'."""
    return mode if mode in settings.days_week_mode else "week"


def _settings_bounds(sys_settings: Any) -> Tuple[float, float, float, float]:
    """Return (temp_min, temp_max, humi_min, humi_max) from settings_table."""
    raw_t_min = getattr(sys_settings, "minimum_temperature", None)
    raw_t_max = getattr(sys_settings, "maximum_temperature", None)
    raw_h_min = getattr(sys_settings, "minimum_humidity", None)
    raw_h_max = getattr(sys_settings, "dangerous_humidity", None)

    temp_min = float(raw_t_min if raw_t_min is not None else settings.minimum_temperature)
    temp_max = float(raw_t_max if raw_t_max is not None else settings.maximum_temperature)
    humi_min = float(raw_h_min if raw_h_min is not None else settings.minimum_humidity)
    humi_max = float(raw_h_max if raw_h_max is not None else settings.dangerous_humidity)

    if temp_min > temp_max:
        temp_min, temp_max = temp_max, temp_min
    if humi_min > humi_max:
        humi_min, humi_max = humi_max, humi_min
    return temp_min, temp_max, humi_min, humi_max


def _parse_sensor_time(
    latest_sensor: Optional[Dict[str, Any]], temp_sensor_id: Optional[int]
) -> Tuple[str, str, Optional[float]]:
    """Return (localized weekday, HH:MM time, current temperature) from latest sensor row."""
    if not latest_sensor or not latest_sensor.get("timestamp"):
        return "—", "—", None

    ts_str = str(latest_sensor["timestamp"])
    current_dow, current_time = "—", "—"
    try:
        dt = datetime.strptime(ts_str[:19], "%Y-%m-%d %H:%M:%S")
        current_dow = t(f"day.{dt.weekday()}")
        current_time = dt.strftime("%H:%M")
    except ValueError:
        if len(ts_str) >= 16:
            current_time = ts_str[11:16]

    now_temp = (
        latest_sensor.get(f"temp_{temp_sensor_id}")
        if temp_sensor_id is not None
        else None
    )
    return current_dow, current_time, now_temp


@router.get("/programmer", response_class=HTMLResponse, summary="Programmer setup page")
async def get_programmer_page(
    request: Request,
    templates: Jinja2Templates = Depends(get_templates),
    programmer: Programmer = Depends(get_programmer),
) -> Any:
    """Render temperature and humidity programmer configuration page for the active sensors."""
    api_log.info("GET /programmer -> opening programmer page")
    sys_settings = await get_settings_db()
    website_return_time = getattr(sys_settings, "website_return_time", 60)
    programmer_mode = getattr(sys_settings, "programmer_mode", "PROGRAMMER_CONST")
    humidity_programmer = bool(getattr(sys_settings, "humidity_programmer", False))

    # Active sensors come from heating_table. A GET request does not write to the DB.
    temp_id, humi_id = await programmer.get_active_sensor_ids(persist=False)
    indoor_sensors = await programmer.load_indoor_sensors()
    main_temp_sensor = next(
        (s for s in indoor_sensors if temp_id is not None and int(s["id"]) == temp_id), None
    )
    main_humi_sensor = next(
        (s for s in indoor_sensors if humi_id is not None and int(s["id"]) == humi_id), None
    )

    main_sensor_id = int(main_temp_sensor["id"]) if main_temp_sensor else None
    main_sensor_name = str(main_temp_sensor["name"]) if main_temp_sensor else ""
    main_sensor_room = str(main_temp_sensor["room"]) if main_temp_sensor else "—"
    main_sensor_branch = main_temp_sensor["branch"] if main_temp_sensor else "—"

    humi_sensor_id = int(main_humi_sensor["id"]) if main_humi_sensor else None
    humi_sensor_room = str(main_humi_sensor["room"]) if main_humi_sensor else "—"
    humi_sensor_branch = main_humi_sensor["branch"] if main_humi_sensor else "—"

    try:
        rows_sensor = await db.get(
            "table_sensor_data",
            order_col="id",
            order_asc=False,
            limit=1,
            log_to_api=False,
        )
        latest_sensor = rows_sensor[0] if rows_sensor else None
    except Exception as e:
        api_log.error(f"Error reading table_sensor_data: {e}")
        latest_sensor = None

    current_dow, current_time, now_temperature = _parse_sensor_time(
        latest_sensor, main_sensor_id
    )

    try:
        latest_temp = await programmer.get_sensor_row(
            "programmer_temporarily", main_sensor_id
        )
    except Exception as e:
        api_log.error(f"Error reading programmer_temporarily: {e}")
        latest_temp = None

    temporarily_temp = 20.0
    temporarily_time = ""
    if latest_temp and latest_temp.get("temporarily") is not None:
        temporarily_temp = latest_temp["temporarily"]
    if latest_temp and latest_temp.get("temporarily_time"):
        temporarily_time = str(latest_temp["temporarily_time"])[11:16]

    try:
        latest_const = await programmer.get_sensor_row("programmer_const", main_sensor_id)
    except Exception as e:
        api_log.error(f"Error reading programmer_const: {e}")
        latest_const = None

    const_min, const_max = 18.0, 24.0
    if latest_const and latest_const.get("const_max") is not None:
        const_min = latest_const.get("const_min", 18.0)
        const_max = latest_const["const_max"]

    try:
        latest_humi_const = await programmer.get_sensor_row(
            "programmer_humidity_const", humi_sensor_id
        )
    except Exception as e:
        api_log.error(f"Error reading programmer_humidity_const: {e}")
        latest_humi_const = None

    temp_limit_min, temp_limit_max, humi_limit_min, humi_limit_max = _settings_bounds(
        sys_settings
    )
    humidity_min = humi_limit_min
    humidity_max = humi_limit_max
    if latest_humi_const:
        if latest_humi_const.get("humidity_min") is not None:
            humidity_min = float(latest_humi_const["humidity_min"])
        if latest_humi_const.get("humidity_max") is not None:
            humidity_max = float(latest_humi_const["humidity_max"])

    try:
        rows_heating = await db.get(
            "heating_table", pk=1, pk_col="id", log_to_api=False
        )
        heating_sys_row = rows_heating[0] if rows_heating else None
    except Exception as e:
        api_log.error(f"Error reading heating_table: {e}")
        heating_sys_row = None

    active_row_id = heating_sys_row.get("now_id") if heating_sys_row else None
    week_mode = _valid_week_mode(
        heating_sys_row.get("week_mode") if heating_sys_row else None
    )
    allowed_days = settings.days_week_mode.get(week_mode, ["Mo_Su"])

    week_records = (
        await db.get(
            table="programmer_week",
            where={"week_mode": week_mode, "name_id": main_sensor_id},
            log_to_api=False,
        )
        if main_sensor_id is not None
        else []
    )

    def record_sort_key(rec: Dict[str, Any]) -> Tuple[int, str, int]:
        day = rec.get("week_day", "")
        day_idx = allowed_days.index(day) if day in allowed_days else len(allowed_days)
        return (day_idx, str(rec.get("week_time", "")), int(rec.get("id", 0)))

    week_records.sort(key=record_sort_key)
    durations_map = Programmer.compute_week_durations(week_records, week_mode)
    for rec in week_records:
        rec["duration_str"] = durations_map.get(int(rec["id"]), "—")

    context = {
        "website_return_time": website_return_time,
        "current_dow": current_dow,
        "current_time": current_time,
        "now_temperature": now_temperature,
        "indoor_sensors": indoor_sensors,
        "main_sensor_id": main_sensor_id,
        "main_sensor_name": main_sensor_name,
        "main_sensor_room": main_sensor_room,
        "main_sensor_branch": main_sensor_branch,
        "humi_sensor_id": humi_sensor_id,
        "humi_sensor_room": humi_sensor_room,
        "humi_sensor_branch": humi_sensor_branch,
        "humidity_programmer": humidity_programmer,
        "humidity_min": humidity_min,
        "humidity_max": humidity_max,
        "temp_limit_min": temp_limit_min,
        "temp_limit_max": temp_limit_max,
        "humi_limit_min": humi_limit_min,
        "humi_limit_max": humi_limit_max,
        "temporarily_temp": temporarily_temp,
        "temporarily_time": temporarily_time,
        "const_min": const_min,
        "const_max": const_max,
        "flag_temporarily": programmer_mode in TEMPORARILY_MODES,
        "flag_const": programmer_mode in CONST_MODES,
        "flag_week": programmer_mode in WEEK_MODES,
        "programmer_mode": programmer_mode,
        "week_mode": week_mode,
        "week_records": week_records,
        "allowed_days": allowed_days,
        "week_modes_list": list(settings.days_week_mode.keys()),
        "week_days_list": allowed_days,
        "active_row_id": active_row_id,
    }

    return templates.TemplateResponse(
        request=request,
        name=get_template_path("programmer.html", request),
        context=context,
    )


@router.post("/api/programmer/update")
async def update_programmer(
    const_min: Optional[str] = Form(None),
    const_max: Optional[str] = Form(None),
    flag_const: Optional[str] = Form(None),
    temporarily_temp: Optional[str] = Form(None),
    temporarily_time: Optional[str] = Form(None),
    flag_temporarily: Optional[str] = Form(None),
    flag_week: Optional[str] = Form(None),
    week_ids: List[int] = Form([]),
    week_days: List[str] = Form([]),
    week_times: List[str] = Form([]),
    week_temps: List[str] = Form([]),
    programmer: Programmer = Depends(get_programmer),
):
    """Save thresholds, programmer mode flags, and weekly schedule rows (relinking next_id)."""
    is_flag_temporarily = bool(flag_temporarily)
    is_flag_const = bool(flag_const)
    is_flag_week = bool(flag_week)

    c_min = _parse_float(const_min)
    c_max = _parse_float(const_max)
    t_temp = _parse_float(temporarily_temp)
    t_time = temporarily_time.strip() if temporarily_time else ""

    sys_settings = await get_settings_db()
    temp_limit_min, temp_limit_max, _, _ = _settings_bounds(sys_settings)
    parsed_week_temps = [_parse_float(v) for v in week_temps]

    if is_flag_temporarily and is_flag_const:
        if not t_time or t_time in ("00:00", "0"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=t("prog.err_temp_time"),
            )

    if is_flag_temporarily and t_temp is not None:
        if not (temp_limit_min <= t_temp <= temp_limit_max):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=t(
                    "prog.err_temp_range",
                    min=f"{temp_limit_min:.1f}",
                    max=f"{temp_limit_max:.1f}",
                ),
            )

    if is_flag_const:
        if c_min is None or c_max is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=t("prog.err_const_required"),
            )
        if c_min >= c_max:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=t("prog.err_const_order"),
            )
        if not (temp_limit_min <= c_min <= temp_limit_max) or not (
            temp_limit_min <= c_max <= temp_limit_max
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=t(
                    "prog.err_temp_range",
                    min=f"{temp_limit_min:.1f}",
                    max=f"{temp_limit_max:.1f}",
                ),
            )

    if is_flag_week and not is_flag_temporarily:
        for wt in parsed_week_temps:
            if wt is not None and not (temp_limit_min <= wt <= temp_limit_max):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=t(
                        "prog.err_temp_range",
                        min=f"{temp_limit_min:.1f}",
                        max=f"{temp_limit_max:.1f}",
                    ),
                )

    # Whole save (const, weekly rows, mode flags, temporary mode, evaluate) runs
    # in one DB transaction; weekly days are sanitized inside the service.
    await programmer.save_all(
        const_min=c_min,
        const_max=c_max,
        temporarily=t_temp,
        temporarily_time=t_time,
        week_ids=week_ids,
        week_days=week_days,
        week_times=week_times,
        week_temps=parsed_week_temps,
        flag_temporarily=is_flag_temporarily,
        flag_const=is_flag_const,
        flag_week=is_flag_week,
    )
    await refresh_header()
    return RedirectResponse(url="/programmer", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/api/programmer/humidity/update")
async def update_programmer_humidity(
    humidity_min: Optional[str] = Form(None),
    humidity_max: Optional[str] = Form(None),
    humidity_programmer: Optional[str] = Form(None),
    programmer: Programmer = Depends(get_programmer),
):
    """Save humidity programmer enabled state and min/max limits into DB."""
    h_min = _parse_float(humidity_min)
    h_max = _parse_float(humidity_max)
    is_enabled = bool(humidity_programmer)

    if h_min is None or h_max is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=t("prog.err_humi_required"),
        )
    if h_min >= h_max:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=t("prog.err_humi_order"),
        )

    if is_enabled:
        sys_settings = await get_settings_db()
        _, _, humi_limit_min, humi_limit_max = _settings_bounds(sys_settings)
        if not (humi_limit_min <= h_min <= humi_limit_max) or not (
            humi_limit_min <= h_max <= humi_limit_max
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=t(
                    "prog.err_humi_range",
                    min=f"{humi_limit_min:.1f}",
                    max=f"{humi_limit_max:.1f}",
                ),
            )

    await programmer.save_programmer_humidity(
        humidity_min=h_min,
        humidity_max=h_max,
        humidity_programmer=is_enabled,
    )
    await refresh_header()
    return RedirectResponse(url="/programmer", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/api/programmer/sensor/temperature")
async def select_temperature_sensor(
    sensor_id: int = Form(...),
    programmer: Programmer = Depends(get_programmer),
):
    """Persist selected primary temperature sensor (role and heating_table pointer) and apply its program."""
    ok = await programmer.select_primary_sensor(sensor_id, "temperature")
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=t("prog.err_sensor_invalid"),
        )
    await programmer.evaluate()
    invalidate_climate_cache()
    await refresh_header()
    return RedirectResponse(url="/programmer", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/api/programmer/sensor/humidity")
async def select_humidity_sensor(
    sensor_id: int = Form(...),
    programmer: Programmer = Depends(get_programmer),
):
    """Persist selected primary humidity sensor (role and heating_table pointer) and apply its program."""
    ok = await programmer.select_primary_sensor(sensor_id, "humidity")
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=t("prog.err_sensor_invalid"),
        )
    await programmer.evaluate()
    invalidate_climate_cache()
    await refresh_header()
    return RedirectResponse(url="/programmer", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/api/programmer/week/mode")
async def switch_week_mode(
    week_mode: Optional[str] = Form(None),
    programmer: Programmer = Depends(get_programmer),
):
    """Switch active weekday mode in heating_table (id=1) and apply new thresholds."""
    await programmer.update_week_mode(_valid_week_mode(week_mode))
    await programmer.evaluate()
    await refresh_header()
    return RedirectResponse(url="/programmer", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/api/programmer/week/add")
async def add_programmer_week_row(
    programmer: Programmer = Depends(get_programmer),
):
    """Add a new schedule row to `programmer_week` for the active `week_mode`."""
    rows_heat = await db.get("heating_table", pk=1, pk_col="id", log_to_api=False)
    heat_row = rows_heat[0] if rows_heat else None
    mode = _valid_week_mode(heat_row.get("week_mode") if heat_row else None)
    day = settings.days_week_mode.get(mode, ["Mo_Su"])[0]
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    main_sensor_id, _ = await programmer.get_active_sensor_ids()
    if main_sensor_id is None:
        api_log.warning("Cannot add weekly row: no active temperature sensor.")
        return RedirectResponse(url="/programmer", status_code=status.HTTP_303_SEE_OTHER)

    sys_settings = await get_settings_db()
    temp_limit_min, temp_limit_max, _, _ = _settings_bounds(sys_settings)
    default_temp = round(min(temp_limit_max, max(temp_limit_min, 20.0)), 1)

    new_record = {
        "name_id": main_sensor_id,
        "week_mode": mode,
        "week_day": day,
        "week_time": "23:59",
        "week_temperature": default_temp,
        "updated_at": now_str,
    }

    await programmer.add_programmer_week_row(new_record)
    await programmer.evaluate()
    await refresh_header()
    return RedirectResponse(url="/programmer", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/api/programmer/week/shift/{row_id}")
async def shift_programmer_week(
    row_id: int,
    programmer: Programmer = Depends(get_programmer),
):
    """Shift the day group of the row so that this row starts now (whole hours)."""
    if row_id >= 1:
        try:
            await programmer.shift_week_group(row_id)
        except ShiftError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=t(exc.i18n_key),
            )
        await refresh_header()

    return RedirectResponse(url="/programmer", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/api/programmer/week/delete/{row_id}")
async def delete_programmer_week_row(
    row_id: int,
    programmer: Programmer = Depends(get_programmer),
):
    """Delete a schedule row from `programmer_week` by id (keeping at least 1 row per mode)."""
    if row_id >= 1:
        await programmer.delete_programmer_week_row(row_id)
        await programmer.evaluate()
        await refresh_header()

    return RedirectResponse(url="/programmer", status_code=status.HTTP_303_SEE_OTHER)
