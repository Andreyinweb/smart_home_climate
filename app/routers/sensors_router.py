# app/routers/sensors_router.py

import asyncio
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from app.core.db_settings import get_settings_db
from app.core.db_start_config import init_db_start_data
from app.core.languages import t
from app.db import crud, queries
from app.db.connection import get_db_connection
from app.dependencies import get_template_path, get_templates
from app.schemas.sensor_schema import (
    INDOOR_SENSOR_ROLES,
    ManualSensorReadingInput,
    ManualSensorReadingUpdateInput,
    SensorLinkRecord,
    SensorLinkType,
    SensorRecord,
    SensorRole,
    SensorTransferRequest,
)
from app.services import branch_service
from app.services.climate_service import (
    MIN_CALIBRATION_PAIRS,
    calibrate_sensor_links_sync,
    delete_manual_reading_sync,
    invalidate_climate_cache,
    record_manual_reading_sync,
    transfer_physical_sensor_sync,
    update_manual_reading_sync,
)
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


def _normalize_manual_date(raw: Optional[str]) -> str:
    """Validate YYYY-MM-DD date string or return today's date."""
    text = str(raw or "").strip()
    if len(text) == 10:
        try:
            datetime.strptime(text, "%Y-%m-%d")
            return text
        except ValueError:
            pass
    return datetime.now().strftime("%Y-%m-%d")


def _load_manual_readings_for_date_sync(date_str: str) -> List[Dict[str, Any]]:
    try:
        return crud.query_sync(queries.MANUAL_READINGS_BY_DATE, (f"{date_str}%",))
    except Exception:
        return []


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
    api_log.info(
        f"Inserted default street sensor (id=1, name='{street_name}') into empty name_sensor table."
    )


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
        "can_disable": False,
        "is_main_temp": sensor_id == 2,
        "is_main_humi": sensor_id == 2,
    }


def _pick_replacement_sensor_ids(
    enabled_indoor: List[Dict[str, Any]],
    current_temp_id: Optional[int],
    current_humi_id: Optional[int],
) -> Tuple[Optional[int], Optional[int]]:
    """Ensure active temp/humi sensor IDs refer to enabled indoor sensors."""
    valid_ids = {int(s["id"]) for s in enabled_indoor}

    new_temp_id = current_temp_id if current_temp_id in valid_ids else None
    if new_temp_id is None and enabled_indoor:
        chosen_t = (
            next((s for s in enabled_indoor if s.get("role") == "temperature"), None)
            or next(
                (s for s in enabled_indoor if s.get("role") == "temperature_humidity"),
                None,
            )
            or next((s for s in enabled_indoor if int(s["id"]) == 2), None)
            or enabled_indoor[0]
        )
        new_temp_id = int(chosen_t["id"])

    new_humi_id = current_humi_id if current_humi_id in valid_ids else None
    if new_humi_id is None and enabled_indoor:
        chosen_h = (
            next((s for s in enabled_indoor if s.get("role") == "humidity"), None)
            or next(
                (s for s in enabled_indoor if s.get("role") == "temperature_humidity"),
                None,
            )
        )
        new_humi_id = int(chosen_h["id"]) if chosen_h else new_temp_id

    return new_temp_id, new_humi_id


async def _sync_heating_sensors_after_save(
    enabled_indoor: List[Dict[str, Any]],
) -> None:
    """Reassign heating_table.name_id_temp / name_id_humi if an active sensor was disabled."""
    heat_rows = await crud.get("heating_table", pk=1, pk_col="id", log_to_api=True)
    if not heat_rows:
        return

    heat = dict(heat_rows[0])
    cur_t = int(heat["name_id_temp"]) if heat.get("name_id_temp") is not None else None
    cur_h = int(heat["name_id_humi"]) if heat.get("name_id_humi") is not None else None
    new_t, new_h = _pick_replacement_sensor_ids(enabled_indoor, cur_t, cur_h)

    if (new_t, new_h) != (cur_t, cur_h):
        await crud.upsert(
            "heating_table",
            [
                {
                    "id": 1,
                    "name_id_temp": new_t,
                    "name_id_humi": new_h,
                    "updated_at": _now_str(),
                }
            ],
            pk_col="id",
            log_to_api=True,
        )
        api_log.info(
            f"Updated heating_table active sensors after sensor change: temp={new_t}, humi={new_h}"
        )


def _notices_from_query(request: Request) -> Dict[str, Optional[str]]:
    """Build localized notice banners from safe redirect query parameters."""
    qp = request.query_params
    cal_notice: Optional[str] = None
    transfer_notice: Optional[str] = None
    manual_notice: Optional[str] = None

    if "cal" in qp:
        try:
            cal_cnt = int(qp["cal"])
            cal_notice = (
                t("sensors.calibrate_done", count=cal_cnt)
                if cal_cnt > 0
                else t("sensors.calibrate_none", min_pairs=MIN_CALIBRATION_PAIRS)
            )
        except ValueError:
            pass

    if "transfer_old" in qp and "transfer_new" in qp:
        if qp["transfer_old"].isdigit() and qp["transfer_new"].isdigit():
            transfer_notice = t(
                "sensors.transfer_success",
                old_id=int(qp["transfer_old"]),
                new_id=int(qp["transfer_new"]),
            )

    if "manual" in qp and qp["manual"].isdigit():
        sid = int(qp["manual"])
        base_msg = t("sensors.manual_saved", sensor_id=sid)
        cal_applied = qp.get("cal_applied") == "1"
        state_val = qp.get("state", "rest")
        detail = (
            t("sensors.manual_cal_applied")
            if cal_applied
            else t("sensors.manual_cal_skipped", state=state_val)
        )
        manual_notice = f"{base_msg} ({detail})"
    elif "manual_updated" in qp and qp["manual_updated"].isdigit():
        manual_notice = t(
            "sensors.manual_updated_notice", sensor_id=int(qp["manual_updated"])
        )
    elif "manual_deleted" in qp and qp["manual_deleted"].isdigit():
        manual_notice = t(
            "sensors.manual_deleted_notice", sensor_id=int(qp["manual_deleted"])
        )

    return {
        "cal_notice_message": cal_notice,
        "transfer_notice_message": transfer_notice,
        "manual_notice_message": manual_notice,
    }


async def _load_sensors_context(
    request: Request,
    error_message: Optional[str] = None,
    links_error_message: Optional[str] = None,
    transfer_error_message: Optional[str] = None,
    manual_error_message: Optional[str] = None,
    branch_error_message: Optional[str] = None,
    manual_date: Optional[str] = None,
) -> Dict[str, Any]:
    """Prepare template context for /sensors page."""
    await asyncio.to_thread(ensure_street_sensor_sync)
    rows = await crud.get(
        "name_sensor", start=1, order_col="id", order_asc=True, log_to_api=True
    )
    rows.sort(key=lambda r: (int(r.get("sort_order", 0) or 0), int(r["id"])))

    heat_rows = await crud.get("heating_table", pk=1, pk_col="id", log_to_api=True)
    heat = heat_rows[0] if heat_rows else {}
    active_temp_id = (
        int(heat["name_id_temp"]) if heat.get("name_id_temp") is not None else None
    )
    active_humi_id = (
        int(heat["name_id_humi"]) if heat.get("name_id_humi") is not None else None
    )

    street_sensor: Optional[Dict[str, Any]] = None
    indoor_sensors: List[Dict[str, Any]] = []
    saved_sensors: List[Dict[str, Any]] = []
    max_id = 1

    for row in rows:
        item = dict(row)
        item["id"] = int(item["id"])
        item["mac"] = item.get("mac") or ""
        item["room"] = item.get("room") or ""
        item["branch"] = int(item.get("branch", 0) or 0)
        item["is_real"] = bool(item.get("is_real", 1))
        item["enabled"] = bool(item.get("enabled", 1))
        item["is_new"] = False
        max_id = max(max_id, item["id"])
        saved_sensors.append(item)
        if item["id"] == 1:
            street_sensor = item
        else:
            indoor_sensors.append(item)

    if not indoor_sensors:
        indoor_sensors.append(_draft_indoor_sensor(2))
        max_id = max(max_id, 2)

    physical_indoor_count = sum(1 for s in indoor_sensors if s["is_real"])
    for s in indoor_sensors:
        sid = int(s["id"])
        s["can_disable"] = (
            sid > 2 or physical_indoor_count >= 2 or not s["enabled"]
        )
        s["is_main_temp"] = (
            sid == active_temp_id if active_temp_id is not None else sid == 2
        )
        s["is_main_humi"] = (
            sid == active_humi_id if active_humi_id is not None else sid == 2
        )

    physical_indoor_sensors = [
        s
        for s in indoor_sensors
        if not s["is_new"] and s["is_real"] and s["enabled"]
    ]
    virtual_indoor_sensors = [
        s
        for s in indoor_sensors
        if not s["is_new"] and not s["is_real"] and s["enabled"]
    ]

    sensor_links = await crud.get(
        "sensor_links", start=1, order_col="id", order_asc=True, log_to_api=True
    )
    sensor_links.sort(
        key=lambda r: (int(r.get("priority", 1) or 1), int(r.get("id", 0) or 0))
    )

    branches = await branch_service.list_branches()
    branch_has_stats = await branch_service.get_branch_stats_flags()
    selected_manual_date = _normalize_manual_date(
        manual_date or request.query_params.get("manual_date")
    )
    manual_readings = await asyncio.to_thread(
        _load_manual_readings_for_date_sync, selected_manual_date
    )

    is_first_setup = not getattr(request.app.state, "sensors_ready", False)
    is_web = get_template_path("sensors.html", request).startswith("web/")
    if is_first_setup:
        base_template = "web/base_setup.html" if is_web else "legacy/base_setup.html"
        website_return_time = 0
    else:
        base_template = "web/base.html" if is_web else "legacy/base.html"
        sys_settings = await get_settings_db(log_to_api=True)
        website_return_time = getattr(sys_settings, "website_return_time", 0)

    notices = _notices_from_query(request)

    return {
        "base_template": base_template,
        "is_first_setup": is_first_setup,
        "website_return_time": website_return_time,
        "street_sensor": street_sensor,
        "indoor_sensors": indoor_sensors,
        "saved_sensors": saved_sensors,
        "physical_indoor_sensors": physical_indoor_sensors,
        "virtual_indoor_sensors": virtual_indoor_sensors,
        "physical_indoor_count": physical_indoor_count,
        "active_temp_id": active_temp_id,
        "active_humi_id": active_humi_id,
        "sensor_links": sensor_links,
        "link_types": [lt.value for lt in SensorLinkType],
        "branches": branches,
        "branch_has_stats": branch_has_stats,
        "min_calibration_pairs": MIN_CALIBRATION_PAIRS,
        "manual_date": selected_manual_date,
        "manual_readings": manual_readings,
        "empty_new_sensor": _draft_indoor_sensor(max_id + 1),
        "next_sensor_id": max_id + 1,
        "roles": list(INDOOR_SENSOR_ROLES),
        "error_message": error_message,
        "links_error_message": links_error_message,
        "transfer_error_message": transfer_error_message,
        "manual_error_message": manual_error_message,
        "branch_error_message": branch_error_message,
        **notices,
    }


@router.get("/sensors", response_class=HTMLResponse, summary="Sensors configuration page")
async def get_sensors_page(
    request: Request,
    templates: Jinja2Templates = Depends(get_templates),
) -> Any:
    """Render HTML page for configuring sensors, links, transfer wizard, and manual readings."""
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
    create missing sensor columns in table_sensor_data, sync heating_table pointers,
    and complete first-start init.
    """
    form_data = await request.form()
    await asyncio.to_thread(ensure_street_sensor_sync)

    existing_rows = await crud.get(
        "name_sensor", start=1, order_col="id", order_asc=True, log_to_api=True
    )
    existing_by_id = {int(r["id"]): dict(r) for r in existing_rows}

    branches = await branch_service.list_branches()
    valid_branch_ids = {int(b["id"]) for b in branches}

    now_str = _now_str()
    records_to_save: List[SensorRecord] = []

    try:
        # 1. Street sensor (id=1): only is_real and mac can be changed.
        street_existing = existing_by_id.get(1, {})
        street_is_real = str(form_data.get("street_is_real", "0")).strip() in (
            "1",
            "true",
            "on",
        )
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
            is_optional_blank = (
                str(form_data.get(f"{prefix}optional", "0")).strip() == "1"
            )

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

            is_real = str(form_data.get(f"{prefix}is_real", "1")).strip() in (
                "1",
                "true",
                "on",
            )
            raw_enabled = form_data.get(f"{prefix}enabled")
            enabled = str(raw_enabled or "").strip() in ("1", "true", "on")

            raw_height = str(form_data.get(f"{prefix}height", "0.0")).strip() or "0.0"
            raw_branch = str(form_data.get(f"{prefix}branch", "0")).strip() or "0"
            branch_val = int(raw_branch) if raw_branch.isdigit() else 0
            if branch_val != 0 and branch_val not in valid_branch_ids:
                branch_val = 0

            raw_sort = (
                str(form_data.get(f"{prefix}sort_order", str(sensor_id))).strip()
                or str(sensor_id)
            )
            raw_role = str(
                form_data.get(f"{prefix}role", SensorRole.TEMPERATURE_HUMIDITY.value)
            ).strip()

            records_to_save.append(
                SensorRecord(
                    id=sensor_id,
                    name=raw_name,
                    mac=raw_mac if is_real else None,
                    room=raw_room,
                    height=float(raw_height),
                    role=SensorRole(raw_role),
                    is_real=is_real,
                    branch=branch_val,
                    sort_order=int(raw_sort),
                    enabled=enabled,
                    updated_at=now_str,
                )
            )

        for old_id, old_row in existing_by_id.items():
            if old_id not in seen_ids and old_id >= 2:
                archived = dict(old_row)
                archived["enabled"] = False
                archived["updated_at"] = now_str
                records_to_save.append(SensorRecord.model_validate(archived))

        indoor_enabled = [r for r in records_to_save if r.id >= 2 and r.enabled]
        if len(indoor_enabled) < 1:
            raise ValueError(t("sensors.err_min_one"))

        has_any_physical_indoor = any(
            r.id >= 2 and r.is_real for r in records_to_save
        )
        if has_any_physical_indoor and not any(r.is_real for r in indoor_enabled):
            raise ValueError(t("sensors.err_need_physical"))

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
        crud.upsert_sync(
            "name_sensor", rows_payload, pk_col="id", conn=conn, log_to_api=True
        )
        for rec in records_to_save:
            crud.add_columns_sync(
                "table_sensor_data",
                _sensor_columns_for_id(rec.id),
                conn=conn,
                log_to_api=True,
            )

    enabled_indoor_dicts = [
        {**rec.model_dump(mode="json"), "role": rec.role.value}
        for rec in sorted(records_to_save, key=lambda r: (r.sort_order, r.id))
        if rec.id >= 2 and rec.enabled
    ]
    await _sync_heating_sensors_after_save(enabled_indoor_dicts)
    invalidate_climate_cache()

    was_first_setup = not getattr(request.app.state, "sensors_ready", False)
    if was_first_setup:
        try:
            await init_db_start_data()
        except Exception as exc:
            api_log.error(
                f"Error running init_db_start_data after sensor setup: {exc}",
                exc_info=True,
            )

        request.app.state.sensors_ready = True
        ready_event = getattr(request.app.state, "sensors_ready_event", None)
        if ready_event is not None:
            ready_event.set()

    try:
        await refresh_header()
    except Exception as exc:
        api_log.warning(f"Header refresh skipped/failed after sensor save: {exc}")

    return RedirectResponse(url="/sensors", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/api/sensors/branches/add")
async def add_sensor_branch(
    request: Request,
    templates: Jinja2Templates = Depends(get_templates),
) -> Any:
    """Create a new dynamic heating branch from the /sensors page."""
    form_data = await request.form()
    name = str(form_data.get("name", "")).strip()
    raw_weight = str(form_data.get("heat_weight", "1.0")).strip() or "1.0"
    is_active = str(form_data.get("is_active", "1")).strip() in ("1", "true", "on")

    try:
        weight = float(raw_weight)
        await branch_service.create_branch(
            name=name, heat_weight=weight, is_active=is_active
        )
    except ValueError as exc:
        context = await _load_sensors_context(
            request, branch_error_message=str(exc)
        )
        return templates.TemplateResponse(
            request=request,
            name=get_template_path("sensors.html", request),
            context=context,
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    return RedirectResponse(
        url="/sensors#branchesSection", status_code=status.HTTP_303_SEE_OTHER
    )


@router.post("/api/sensors/branches/{branch_id}/update")
async def update_sensor_branch(
    branch_id: int,
    request: Request,
    templates: Jinja2Templates = Depends(get_templates),
) -> Any:
    """Update heating branch name and weight from the /sensors page."""
    form_data = await request.form()
    name = str(form_data.get("name", "")).strip()
    raw_weight = str(form_data.get("heat_weight", "1.0")).strip() or "1.0"

    try:
        weight = float(raw_weight)
        await branch_service.update_branch(
            branch_id, name=name, heat_weight=weight
        )
    except ValueError as exc:
        context = await _load_sensors_context(
            request, branch_error_message=str(exc)
        )
        return templates.TemplateResponse(
            request=request,
            name=get_template_path("sensors.html", request),
            context=context,
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    return RedirectResponse(
        url="/sensors#branchesSection", status_code=status.HTTP_303_SEE_OTHER
    )


@router.post("/api/sensors/branches/{branch_id}/delete")
async def delete_sensor_branch(
    branch_id: int,
    request: Request,
    templates: Jinja2Templates = Depends(get_templates),
) -> Any:
    """Delete a heating branch from /sensors ONLY if no accumulated stats exist."""
    try:
        await branch_service.delete_branch(branch_id)
    except ValueError as exc:
        context = await _load_sensors_context(
            request, branch_error_message=str(exc)
        )
        return templates.TemplateResponse(
            request=request,
            name=get_template_path("sensors.html", request),
            context=context,
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    return RedirectResponse(
        url="/sensors#branchesSection", status_code=status.HTTP_303_SEE_OTHER
    )


@router.post("/api/sensors/links/save")
async def save_sensor_links(
    request: Request,
    templates: Jinja2Templates = Depends(get_templates),
) -> Any:
    """Create, update, and delete sensor restoration links in sensor_links."""
    form_data = await request.form()

    existing_sensors = await crud.get(
        "name_sensor", start=1, order_col="id", order_asc=True, log_to_api=True
    )
    valid_sensor_ids = {int(s["id"]) for s in existing_sensors}

    existing_links = await crud.get(
        "sensor_links", start=1, order_col="id", order_asc=True, log_to_api=True
    )
    existing_link_ids = {int(lk["id"]) for lk in existing_links}

    raw_indices = form_data.getlist("link_row_index")
    links_to_save: List[SensorLinkRecord] = []
    seen_pairs: set[Tuple[int, int, str]] = set()

    try:
        for idx in raw_indices:
            prefix = f"l_{idx}_"
            raw_id = str(form_data.get(f"{prefix}id", "")).strip()
            raw_target = str(form_data.get(f"{prefix}target_sensor_id", "")).strip()
            raw_source = str(form_data.get(f"{prefix}source_sensor_id", "")).strip()
            raw_type = str(
                form_data.get(f"{prefix}link_type", SensorLinkType.FALLBACK.value)
            ).strip()
            raw_priority = str(form_data.get(f"{prefix}priority", "1")).strip() or "1"
            raw_offset = (
                str(form_data.get(f"{prefix}temp_offset", "0.0")).strip() or "0.0"
            )
            raw_gradient = (
                str(form_data.get(f"{prefix}temp_gradient_per_m", "0.0")).strip()
                or "0.0"
            )
            raw_ratio = str(form_data.get(f"{prefix}ah_ratio", "1.0")).strip() or "1.0"

            link_id = int(raw_id) if raw_id.isdigit() and int(raw_id) in existing_link_ids else None
            target_id = int(raw_target)
            source_id = int(raw_source)

            if target_id not in valid_sensor_ids or source_id not in valid_sensor_ids:
                raise ValueError(t("sensors.err_link_sensor_missing"))

            rec = SensorLinkRecord(
                id=link_id,
                target_sensor_id=target_id,
                source_sensor_id=source_id,
                link_type=SensorLinkType(raw_type),
                priority=int(raw_priority),
                temp_offset=float(raw_offset),
                temp_gradient_per_m=float(raw_gradient),
                ah_ratio=float(raw_ratio),
            )
            pair_key = (rec.target_sensor_id, rec.source_sensor_id, rec.link_type.value)
            if pair_key in seen_pairs:
                raise ValueError(t("sensors.err_link_duplicate"))
            seen_pairs.add(pair_key)
            links_to_save.append(rec)

    except (ValidationError, ValueError) as exc:
        api_log.warning(f"POST /api/sensors/links/save validation error: {exc}")
        context = await _load_sensors_context(request, links_error_message=str(exc))
        return templates.TemplateResponse(
            request=request,
            name=get_template_path("sensors.html", request),
            context=context,
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    kept_ids = {rec.id for rec in links_to_save if rec.id is not None}
    deleted_ids = sorted(existing_link_ids - kept_ids)

    update_payload = [
        {
            "id": rec.id,
            "target_sensor_id": rec.target_sensor_id,
            "source_sensor_id": rec.source_sensor_id,
            "link_type": rec.link_type.value,
            "temp_offset": rec.temp_offset,
            "temp_gradient_per_m": rec.temp_gradient_per_m,
            "ah_ratio": rec.ah_ratio,
            "priority": rec.priority,
        }
        for rec in links_to_save
        if rec.id is not None
    ]
    insert_payload = [
        {
            "target_sensor_id": rec.target_sensor_id,
            "source_sensor_id": rec.source_sensor_id,
            "link_type": rec.link_type.value,
            "temp_offset": rec.temp_offset,
            "temp_gradient_per_m": rec.temp_gradient_per_m,
            "ah_ratio": rec.ah_ratio,
            "priority": rec.priority,
        }
        for rec in links_to_save
        if rec.id is None
    ]

    with get_db_connection() as conn:
        if deleted_ids:
            crud.delete_sync(
                "sensor_links", pk=deleted_ids, pk_col="id", conn=conn, log_to_api=True
            )
        if update_payload:
            crud.upsert_sync(
                "sensor_links", update_payload, pk_col="id", conn=conn, log_to_api=True
            )
        if insert_payload:
            crud.query_sync(
                "INSERT INTO sensor_links "
                "(target_sensor_id, source_sensor_id, link_type, temp_offset, "
                "temp_gradient_per_m, ah_ratio, priority) "
                "VALUES (:target_sensor_id, :source_sensor_id, :link_type, :temp_offset, "
                ":temp_gradient_per_m, :ah_ratio, :priority);",
                insert_payload,
                conn=conn,
                log_to_api=True,
            )

    invalidate_climate_cache()
    return RedirectResponse(url="/sensors", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/api/sensors/links/calibrate")
async def calibrate_sensor_links() -> RedirectResponse:
    """Auto-calibrate sensor_links from accumulated live resting pairs."""
    updated = await asyncio.to_thread(calibrate_sensor_links_sync)
    return RedirectResponse(
        url=f"/sensors?cal={updated}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/api/sensors/transfer")
async def transfer_physical_sensor(
    request: Request,
    templates: Jinja2Templates = Depends(get_templates),
) -> Any:
    """Atomically move a physical BLE sensor to a new room and switch old spot to virtual."""
    form_data = await request.form()
    branches = await branch_service.list_branches()
    valid_branch_ids = {int(b["id"]) for b in branches}

    try:
        raw_old_id = str(form_data.get("old_sensor_id", "")).strip()
        if not raw_old_id.isdigit():
            raise ValueError(t("sensors.err_transfer_not_real"))

        raw_branch = str(form_data.get("new_branch", "0")).strip() or "0"
        new_branch = int(raw_branch) if raw_branch.isdigit() else 0
        if new_branch != 0 and new_branch not in valid_branch_ids:
            new_branch = 0

        req_dto = SensorTransferRequest(
            old_sensor_id=int(raw_old_id),
            new_name=str(form_data.get("new_name", "")).strip(),
            new_room=str(form_data.get("new_room", "")).strip() or None,
            new_mac=str(form_data.get("new_mac", "")).strip(),
            new_height=float(str(form_data.get("new_height", "0.0")).strip() or "0.0"),
            new_role=SensorRole(
                str(form_data.get("new_role", SensorRole.TEMPERATURE_HUMIDITY.value)).strip()
            ),
            new_branch=new_branch,
            link_as_virtual=str(form_data.get("link_as_virtual", "1")).strip()
            in ("1", "true", "on"),
            update_heating_pointers=str(
                form_data.get("update_heating_pointers", "1")
            ).strip()
            in ("1", "true", "on"),
        )

        result = await asyncio.to_thread(
            transfer_physical_sensor_sync,
            old_sensor_id=req_dto.old_sensor_id,
            new_name=req_dto.new_name,
            new_mac=req_dto.new_mac,
            new_room=req_dto.new_room,
            new_height=req_dto.new_height,
            new_role=req_dto.new_role.value,
            new_branch=req_dto.new_branch,
            link_as_virtual=req_dto.link_as_virtual,
            update_heating_pointers=req_dto.update_heating_pointers,
        )
    except (ValidationError, ValueError) as exc:
        api_log.warning(f"POST /api/sensors/transfer rejected: {exc}")
        context = await _load_sensors_context(
            request, transfer_error_message=str(exc)
        )
        return templates.TemplateResponse(
            request=request,
            name=get_template_path("sensors.html", request),
            context=context,
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    request.app.state.sensors_ready = True
    try:
        await refresh_header()
    except Exception:
        pass

    return RedirectResponse(
        url=(
            f"/sensors?transfer_old={result['old_sensor_id']}"
            f"&transfer_new={result['new_sensor_id']}"
        ),
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/api/sensors/manual-reading")
async def record_manual_reading(
    request: Request,
    templates: Jinja2Templates = Depends(get_templates),
) -> Any:
    """Save an authoritative manual reading from a non-BLE room thermometer/hygrometer."""
    form_data = await request.form()

    try:
        raw_sid = str(form_data.get("sensor_id", "")).strip()
        if not raw_sid.isdigit():
            raise ValueError(t("sensors.err_manual_not_virtual"))
        raw_temp = str(form_data.get("temp", "")).strip()
        if not raw_temp:
            raise ValueError(t("sensors.err_manual_invalid"))
        raw_humi = str(form_data.get("humi", "")).strip()
        raw_ts = str(form_data.get("timestamp", "")).strip()
        raw_notes = str(form_data.get("notes", "")).strip()

        dto = ManualSensorReadingInput(
            sensor_id=int(raw_sid),
            temp=float(raw_temp),
            humi=float(raw_humi) if raw_humi else None,
            timestamp=raw_ts or None,
            notes=raw_notes or None,
        )
        res = await asyncio.to_thread(
            record_manual_reading_sync,
            sensor_id=dto.sensor_id,
            temp=dto.temp,
            humi=dto.humi,
            timestamp=dto.timestamp,
            notes=dto.notes,
        )
    except (ValidationError, ValueError) as exc:
        api_log.warning(f"POST /api/sensors/manual-reading rejected: {exc}")
        context = await _load_sensors_context(
            request, manual_error_message=str(exc)
        )
        return templates.TemplateResponse(
            request=request,
            name=get_template_path("sensors.html", request),
            context=context,
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    cal_flag = 1 if res.get("applied_calibration") else 0
    state_val = res.get("system_state", "rest")
    target_date = _normalize_manual_date(str(res.get("timestamp") or "")[:10])
    return RedirectResponse(
        url=(
            f"/sensors?manual_date={target_date}"
            f"&manual={res['sensor_id']}&cal_applied={cal_flag}&state={state_val}#manualSection"
        ),
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/api/sensors/manual-reading/{reading_id}/update")
async def update_manual_reading(
    reading_id: int,
    request: Request,
    templates: Jinja2Templates = Depends(get_templates),
) -> Any:
    """Update temp and optional humi of an existing manual reading and linked table_sensor_data cell."""
    form_data = await request.form()
    target_date = _normalize_manual_date(form_data.get("manual_date"))

    try:
        raw_temp = str(form_data.get("temp", "")).strip()
        if not raw_temp:
            raise ValueError(t("sensors.err_manual_invalid"))
        raw_humi = str(form_data.get("humi", "")).strip()

        dto = ManualSensorReadingUpdateInput(
            temp=float(raw_temp),
            humi=float(raw_humi) if raw_humi else None,
        )
        res = await asyncio.to_thread(
            update_manual_reading_sync,
            reading_id=reading_id,
            temp=dto.temp,
            humi=dto.humi,
        )
    except (ValidationError, ValueError) as exc:
        api_log.warning(f"POST /api/sensors/manual-reading/{reading_id}/update rejected: {exc}")
        context = await _load_sensors_context(
            request, manual_error_message=str(exc), manual_date=target_date
        )
        return templates.TemplateResponse(
            request=request,
            name=get_template_path("sensors.html", request),
            context=context,
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    return RedirectResponse(
        url=f"/sensors?manual_date={target_date}&manual_updated={res['sensor_id']}#manualSection",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/api/sensors/manual-reading/{reading_id}/delete")
async def delete_manual_reading(
    reading_id: int,
    request: Request,
    templates: Jinja2Templates = Depends(get_templates),
) -> Any:
    """Delete a manual reading, clear its values in table_sensor_data, and recalculate if possible."""
    form_data = await request.form()
    target_date = _normalize_manual_date(form_data.get("manual_date"))

    try:
        res = await asyncio.to_thread(
            delete_manual_reading_sync, reading_id=reading_id
        )
    except ValueError as exc:
        api_log.warning(f"POST /api/sensors/manual-reading/{reading_id}/delete rejected: {exc}")
        context = await _load_sensors_context(
            request, manual_error_message=str(exc), manual_date=target_date
        )
        return templates.TemplateResponse(
            request=request,
            name=get_template_path("sensors.html", request),
            context=context,
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    return RedirectResponse(
        url=f"/sensors?manual_date={target_date}&manual_deleted={res['sensor_id']}#manualSection",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/api/sensors/{sensor_id}/disable")
async def disable_sensor(sensor_id: int) -> RedirectResponse:
    """
    Archive an indoor sensor (id >= 2) by setting enabled=0 without removing
    its row or table_sensor_data columns, as long as at least one valid indoor
    (and physical, if applicable) sensor remains active.
    """
    if sensor_id <= 1:
        api_log.warning(f"Rejected disable attempt for protected sensor id={sensor_id}")
        return RedirectResponse(url="/sensors", status_code=status.HTTP_303_SEE_OTHER)

    indoor_rows = await crud.get(
        "name_sensor", start=2, order_col="id", order_asc=True, log_to_api=True
    )
    remaining_enabled = [
        dict(r)
        for r in indoor_rows
        if int(r["id"]) != sensor_id and bool(r.get("enabled", 1))
    ]
    if not remaining_enabled:
        api_log.warning(
            f"Rejected disable attempt for last active indoor sensor id={sensor_id}"
        )
        return RedirectResponse(url="/sensors", status_code=status.HTTP_303_SEE_OTHER)

    if any(bool(r.get("is_real", 1)) for r in indoor_rows) and not any(
        bool(r.get("is_real", 1)) for r in remaining_enabled
    ):
        api_log.warning(
            f"Rejected disable attempt for last active physical sensor id={sensor_id}"
        )
        return RedirectResponse(url="/sensors", status_code=status.HTTP_303_SEE_OTHER)

    rows = await crud.get("name_sensor", pk=sensor_id, pk_col="id", log_to_api=True)
    if rows:
        row = dict(rows[0])
        row["enabled"] = False
        row["updated_at"] = _now_str()
        await crud.upsert("name_sensor", [row], pk_col="id", log_to_api=True)
        await _sync_heating_sensors_after_save(remaining_enabled)
        invalidate_climate_cache()
        try:
            await refresh_header()
        except Exception:
            pass
        api_log.info(f"Sensor id={sensor_id} disabled (enabled=0).")

    return RedirectResponse(url="/sensors", status_code=status.HTTP_303_SEE_OTHER)
