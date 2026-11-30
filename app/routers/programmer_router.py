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
from app.services.programmer_service import Programmer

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


async def _select_main_temp_sensor() -> Tuple[Optional[int], str]:
    """Select primary indoor temperature sensor (id, name) from active name_sensor rows."""
    sensors = await db.get(
        "name_sensor",
        where={"enabled": 1},
        order_col="sort_order",
        order_asc=True,
        log_to_api=False,
    )
    sensors.sort(key=lambda r: (int(r.get("sort_order", 0) or 0), int(r["id"])))
    indoor = [s for s in sensors if int(s["id"]) >= 2]
    chosen = (
        next((s for s in indoor if s.get("role") == "temperature"), None)
        or next((s for s in indoor if s.get("role") == "temperature_humidity"), None)
        or next((s for s in indoor if int(s["id"]) == 2), None)
        or (indoor[0] if indoor else None)
    )
    if not chosen:
        return None, ""
    return int(chosen["id"]), str(chosen.get("name") or "")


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
) -> Any:
    """Render temperature programmer configuration page."""
    api_log.info("GET /programmer -> opening programmer page")
    sys_settings = await get_settings_db()
    website_return_time = getattr(sys_settings, "website_return_time", 60)
    programmer_mode = getattr(sys_settings, "programmer_mode", "PROGRAMMER_CONST")

    main_sensor_id, main_sensor_name = await _select_main_temp_sensor()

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
        rows_temp = await db.get(
            "programmer_temporarily", pk=1, pk_col="id", log_to_api=False
        )
        latest_temp = rows_temp[0] if rows_temp else None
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
        rows_const = await db.get(
            "programmer_const", pk=1, pk_col="id", log_to_api=False
        )
        latest_const = rows_const[0] if rows_const else None
    except Exception as e:
        api_log.error(f"Error reading programmer_const: {e}")
        latest_const = None

    const_min, const_max = 18.0, 24.0
    if latest_const and latest_const.get("const_max") is not None:
        const_min = latest_const.get("const_min", 18.0)
        const_max = latest_const["const_max"]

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

    week_records = await db.get(
        table="programmer_week",
        where={"week_mode": week_mode},
        log_to_api=False,
    )

    def record_sort_key(rec: Dict[str, Any]) -> Tuple[int, str, int]:
        day = rec.get("week_day", "")
        day_idx = allowed_days.index(day) if day in allowed_days else len(allowed_days)
        return (day_idx, str(rec.get("week_time", "")), int(rec.get("id", 0)))

    week_records.sort(key=record_sort_key)

    grouped_records = [
        {
            "day": d,
            "day_label": t(f"wday.{d}"),
            "records": [r for r in week_records if r.get("week_day") == d],
        }
        for d in allowed_days
    ]
    other_recs = [r for r in week_records if r.get("week_day") not in allowed_days]
    if other_recs:
        grouped_records.append(
            {"day": "other", "day_label": t("prog.other_days"), "records": other_recs}
        )

    context = {
        "website_return_time": website_return_time,
        "current_dow": current_dow,
        "current_time": current_time,
        "now_temperature": now_temperature,
        "main_sensor_name": main_sensor_name,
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
        "grouped_records": grouped_records,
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

    if is_flag_temporarily and is_flag_const:
        if not t_time or t_time in ("00:00", "0"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=t("prog.err_temp_time"),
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

    if c_min is not None and c_max is not None:
        await programmer.save_programmer_const(c_min, c_max)

    if week_ids:
        parsed_temps = [_parse_float(v) for v in week_temps]

        rows_heat = await db.get("heating_table", pk=1, pk_col="id", log_to_api=False)
        heat_row = rows_heat[0] if rows_heat else None
        rows_mode = _valid_week_mode(heat_row.get("week_mode") if heat_row else None)
        allowed = settings.days_week_mode.get(rows_mode, ["Mo_Su"])

        if rows_mode == "week":
            sanitized_days = ["Mo_Su"] * len(week_ids)
        else:
            sanitized_days = [d if d in allowed else allowed[0] for d in week_days]

        await programmer.save_programmer_week(
            week_ids=week_ids,
            week_days=sanitized_days,
            week_times=week_times,
            week_temps=parsed_temps,
        )

    await programmer.update_programmer_mode(
        flag_temporarily=is_flag_temporarily,
        flag_const=is_flag_const,
        flag_week=is_flag_week,
    )

    if t_temp is not None:
        await programmer.save_programmer_temporarily(
            temporarily=t_temp,
            temporarily_time=t_time,
        )

    await programmer.evaluate()
    return RedirectResponse(url="/programmer", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/api/programmer/week/mode")
async def switch_week_mode(
    week_mode: Optional[str] = Form(None),
    programmer: Programmer = Depends(get_programmer),
):
    """Switch active weekday mode in heating_table (id=1) and apply new thresholds."""
    await programmer.update_week_mode(_valid_week_mode(week_mode))
    await programmer.evaluate()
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
    main_sensor_id, _ = await _select_main_temp_sensor()

    new_record = {
        "name_id": main_sensor_id,
        "week_mode": mode,
        "week_day": day,
        "week_time": "23:59",
        "week_temperature": 20.0,
        "updated_at": now_str,
    }

    await programmer.add_programmer_week_row(new_record)
    await programmer.evaluate()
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

    return RedirectResponse(url="/programmer", status_code=status.HTTP_303_SEE_OTHER)
