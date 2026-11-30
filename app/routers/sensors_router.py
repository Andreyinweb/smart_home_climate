# app/routers/sensors_router.py

import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from app.core.db_settings import get_settings_db
from app.core.db_start_config import init_db_start_data
from app.core.languages import t
from app.db import crud
from app.db.connection import get_db_connection
from app.dependencies import get_template_path, get_templates
from app.schemas.sensor_schema import INDOOR_SENSOR_ROLES, SensorRecord, SensorRole
from app.services.header_service import refresh_header

api_log = logging.getLogger("api_app.routers.sensors")

router = APIRouter(
    tags=["Sensors"],
)

# Column definitions created dynamically in table_sensor_data for each sensor id.
SENSOR_DATA_COLUMN_TYPES: Dict[str, str] = {
    "temp": "REAL",
    "humi": "REAL",
    "a_humi": "REAL",
    "dp": "REAL",
    "voltage": "REAL",
    "sensor_or_calc": "BOOLEAN",
}


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _sensor_columns_for_id(sensor_id: int) -> Dict[str, str]:
    """Build column name -> SQL type mapping for a sensor id in table_sensor_data."""
    return {
        f"{prefix}_{sensor_id}": sql_type
        for prefix, sql_type in SENSOR_DATA_COLUMN_TYPES.items()
    }


def ensure_street_sensor_sync() -> None:
    """Insert default outdoor sensor (id=1, virtual, monitor) if name_sensor is empty."""
    rows = crud.get_sync("name_sensor", order_col="id", order_asc=True, limit=1)
    if rows:
        return

    now_str = _now_str()
    street_name = t("sensors.street_name")
    street_row = {
        "id": 1,
        "name": street_name,
        "mac": None,
        "room": None,
        "height": 0.0,
        "role": SensorRole.MONITOR.value,
        "is_real": False,
        "branch": 0,
        "sort_order": 1,
        "enabled": True,
        "updated_at": now_str,
    }
    crud.upsert_sync("name_sensor", [street_row], pk_col="id")
    api_log.info(f"Inserted default street sensor (id=1, name='{street_name}') into empty name_sensor table.")


async def has_configured_sensors() -> bool:
    """Return True if at least one sensor with id >= 2 exists in name_sensor."""
    rows = await crud.get("name_sensor", start=2, order_col="id", limit=1, log_to_api=True)
    return bool(rows)


def _draft_indoor_sensor(sensor_id: int = 2) -> Dict[str, Any]:
    """Return an unsaved default form structure for a new indoor sensor."""
    return {
        "id": sensor_id,
        "name": "",
        "mac": "",
        "room": "",
        "height": 0.0,
        "role": SensorRole.TEMPERATURE_HUMIDITY.value,
        "is_real": True,
        "branch": 0,
        "sort_order": sensor_id,
        "enabled": True,
        "is_new": True,
    }


async def _load_sensors_context(
    request: Request,
    error_message: Optional[str] = None,
) -> Dict[str, Any]:
    """Prepare template context for /sensors page."""
    ensure_street_sensor_sync()
    rows = await crud.get("name_sensor", order_col="sort_order", order_asc=True, log_to_api=True)
    rows.sort(key=lambda r: (r.get("sort_order", 0), r.get("id", 0)))

    street_sensor: Optional[Dict[str, Any]] = None
    indoor_sensors: List[Dict[str, Any]] = []
    max_id = 1

    for row in rows:
        item = dict(row)
        item["mac"] = item.get("mac") or ""
        item["room"] = item.get("room") or ""
        item["is_real"] = bool(item.get("is_real", 1))
        item["enabled"] = bool(item.get("enabled", 1))
        item["is_new"] = False
        max_id = max(max_id, int(item["id"]))
        if int(item["id"]) == 1:
            street_sensor = item
        else:
            indoor_sensors.append(item)

    if not indoor_sensors:
        indoor_sensors.append(_draft_indoor_sensor(2))
        max_id = max(max_id, 2)

    is_first_setup = not getattr(request.app.state, "sensors_ready", False)
    is_web = get_template_path("sensors.html", request).startswith("web/")
    if is_first_setup:
        base_template = "web/base_setup.html" if is_web else "legacy/base_setup.html"
        website_return_time = 0
    else:
        base_template = "web/base.html" if is_web else "legacy/base.html"
        sys_settings = await get_settings_db(log_to_api=True)
        website_return_time = getattr(sys_settings, "website_return_time", 0)

    return {
        "base_template": base_template,
        "is_first_setup": is_first_setup,
        "website_return_time": website_return_time,
        "street_sensor": street_sensor,
        "indoor_sensors": indoor_sensors,
        "empty_new_sensor": _draft_indoor_sensor(max_id + 1),
        "next_sensor_id": max_id + 1,
        "roles": list(INDOOR_SENSOR_ROLES),
        "error_message": error_message,
    }


@router.get("/sensors", response_class=HTMLResponse, summary="Sensors configuration page")
async def get_sensors_page(
    request: Request,
    templates: Jinja2Templates = Depends(get_templates),
) -> Any:
    """Render HTML page for configuring sensors in name_sensor."""
    api_log.info("GET /sensors -> open sensors configuration page")
    context = await _load_sensors_context(request)
    return templates.TemplateResponse(
        request=request,
        name=get_template_path("sensors.html", request),
        context=context,
    )


@router.post("/api/sensors/save")
async def save_sensors(
    request: Request,
    templates: Jinja2Templates = Depends(get_templates),
) -> Any:
    """
    Save street sensor (id=1) and indoor sensors (id >= 2) into name_sensor,
    create missing sensor columns in table_sensor_data, and complete first-start init.
    """
    form_data = await request.form()
    ensure_street_sensor_sync()

    existing_rows = await crud.get("name_sensor", order_col="id", order_asc=True, log_to_api=True)
    existing_by_id = {int(r["id"]): dict(r) for r in existing_rows}

    now_str = _now_str()
    records_to_save: List[SensorRecord] = []

    try:
        # 1. Street sensor (id=1): only is_real and mac can be changed.
        street_existing = existing_by_id.get(1, {})
        street_is_real = str(form_data.get("street_is_real", "0")).strip() in ("1", "true", "on")
        street_mac = form_data.get("street_mac") if street_is_real else None
        records_to_save.append(
            SensorRecord(
                id=1,
                name=t("sensors.street_name"),
                mac=street_mac,
                room=None,
                height=float(street_existing.get("height", 0.0) or 0.0),
                role=SensorRole.MONITOR,
                is_real=street_is_real,
                branch=int(street_existing.get("branch", 0) or 0),
                sort_order=int(street_existing.get("sort_order", 1) or 1),
                enabled=True,
                updated_at=now_str,
            )
        )

        # 2. Indoor sensors (id >= 2).
        raw_indices = form_data.getlist("row_index")
        next_new_id = max(existing_by_id.keys(), default=1) + 1
        seen_ids = {1}

        for idx in raw_indices:
            prefix = f"s_{idx}_"
            raw_id = str(form_data.get(f"{prefix}id", "")).strip()
            raw_name = str(form_data.get(f"{prefix}name", "")).strip()
            raw_mac = str(form_data.get(f"{prefix}mac", "")).strip()
            raw_room = str(form_data.get(f"{prefix}room", "")).strip()
            is_optional_blank = str(form_data.get(f"{prefix}optional", "0")).strip() == "1"

            # Legacy form includes an extra empty row at the bottom; skip if left untouched.
            if is_optional_blank and not raw_name and not raw_mac and not raw_room:
                continue

            if raw_id.isdigit() and int(raw_id) >= 2:
                sensor_id = int(raw_id)
                if sensor_id >= next_new_id:
                    next_new_id = sensor_id + 1
            else:
                sensor_id = next_new_id
                next_new_id += 1

            if sensor_id in seen_ids:
                sensor_id = next_new_id
                next_new_id += 1
            seen_ids.add(sensor_id)

            is_real = str(form_data.get(f"{prefix}is_real", "1")).strip() in ("1", "true", "on")
            raw_enabled = form_data.get(f"{prefix}enabled")
            enabled = True if sensor_id == 2 else str(raw_enabled or "").strip() in ("1", "true", "on")

            raw_height = str(form_data.get(f"{prefix}height", "0.0")).strip() or "0.0"
            raw_branch = str(form_data.get(f"{prefix}branch", "0")).strip() or "0"
            raw_sort = str(form_data.get(f"{prefix}sort_order", str(sensor_id))).strip() or str(sensor_id)
            raw_role = str(form_data.get(f"{prefix}role", SensorRole.TEMPERATURE_HUMIDITY.value)).strip()

            records_to_save.append(
                SensorRecord(
                    id=sensor_id,
                    name=raw_name,
                    mac=raw_mac if is_real else None,
                    room=raw_room,
                    height=float(raw_height),
                    role=SensorRole(raw_role),
                    is_real=is_real,
                    branch=int(raw_branch),
                    sort_order=int(raw_sort),
                    enabled=enabled,
                    updated_at=now_str,
                )
            )

        # Ensure any previously saved sensor (id > 2) omitted from client DOM is archived (enabled=0),
        # never dropped, so table_sensor_data history stays linked until midnight cleanup.
        for old_id, old_row in existing_by_id.items():
            if old_id not in seen_ids and old_id >= 2:
                archived = dict(old_row)
                archived["enabled"] = False if old_id > 2 else True
                archived["updated_at"] = now_str
                records_to_save.append(SensorRecord.model_validate(archived))

        indoor_count = sum(1 for r in records_to_save if r.id >= 2 and r.enabled)
        if indoor_count < 1:
            raise ValueError(t("sensors.err_min_one"))

    except (ValidationError, ValueError) as exc:
        api_log.warning(f"POST /api/sensors/save validation error: {exc}")
        context = await _load_sensors_context(request, error_message=str(exc))
        return templates.TemplateResponse(
            request=request,
            name=get_template_path("sensors.html", request),
            context=context,
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    rows_payload = [
        {**rec.model_dump(mode="json"), "role": rec.role.value}
        for rec in records_to_save
    ]

    with get_db_connection() as conn:
        crud.upsert_sync("name_sensor", rows_payload, pk_col="id", conn=conn, log_to_api=True)
        for rec in records_to_save:
            crud.add_columns_sync(
                "table_sensor_data",
                _sensor_columns_for_id(rec.id),
                conn=conn,
                log_to_api=True,
            )

    was_first_setup = not getattr(request.app.state, "sensors_ready", False)
    if was_first_setup:
        try:
            await init_db_start_data()
        except Exception as exc:
            api_log.error(f"Error running init_db_start_data after sensor setup: {exc}", exc_info=True)

        request.app.state.sensors_ready = True
        ready_event = getattr(request.app.state, "sensors_ready_event", None)
        if ready_event is not None:
            ready_event.set()

    try:
        await refresh_header()
    except Exception as exc:
        api_log.warning(f"Header refresh skipped/failed after sensor save: {exc}")

    return RedirectResponse(url="/sensors", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/api/sensors/{sensor_id}/disable")
async def disable_sensor(sensor_id: int) -> RedirectResponse:
    """
    Archive an existing sensor (id > 2) by setting enabled=0 without removing
    its row or table_sensor_data columns.
    """
    if sensor_id <= 2:
        api_log.warning(f"Rejected disable attempt for protected sensor id={sensor_id}")
        return RedirectResponse(url="/sensors", status_code=status.HTTP_303_SEE_OTHER)

    rows = await crud.get("name_sensor", pk=sensor_id, pk_col="id", log_to_api=True)
    if rows:
        row = dict(rows[0])
        row["enabled"] = False
        row["updated_at"] = _now_str()
        await crud.upsert("name_sensor", [row], pk_col="id", log_to_api=True)
        api_log.info(f"Sensor id={sensor_id} disabled (enabled=0).")

    return RedirectResponse(url="/sensors", status_code=status.HTTP_303_SEE_OTHER)
