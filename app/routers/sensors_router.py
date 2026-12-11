# app/routers/sensors_router.py

import asyncio
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

# TODO: импорт AppEnv и settings для запуска режима демо — режим демо
from app.core.config import AppEnv, settings
from app.core.db_settings import get_settings_db
from app.core.db_start_config import init_db_start_data
from app.core.languages import t
from app.db import crud
from app.db.connection import get_db_connection
from app.dependencies import get_template_path, get_templates
from app.schemas.sensor_schema import (
    INDOOR_SENSOR_ROLES,
    SensorRecord,
    SensorRole,
)
from app.services import branch_service
from app.services.climate_service import invalidate_climate_cache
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


async def build_sensors_shell_context(
    request: Request, template_name: str = "sensors.html"
) -> Dict[str, Any]:
    """Return shared base_template, is_first_setup, and website_return_time for sensor pages."""
    is_first_setup = not getattr(request.app.state, "sensors_ready", False)
    is_web = get_template_path(template_name, request).startswith("web/")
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
        # TODO: передача флага режима демо в базовый стартовый шаблон — режим демо
        "is_demo_mode": settings.app_env == AppEnv.DEMO,
        "app_env": settings.app_env.value,
    }


async def load_sensor_collections() -> Dict[str, Any]:
    """Load normalized street, indoor, physical, and virtual sensor lists from name_sensor."""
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

    return {
        "street_sensor": street_sensor,
        "indoor_sensors": indoor_sensors,
        "saved_sensors": saved_sensors,
        "physical_indoor_sensors": physical_indoor_sensors,
        "virtual_indoor_sensors": virtual_indoor_sensors,
        "physical_indoor_count": physical_indoor_count,
        "active_temp_id": active_temp_id,
        "active_humi_id": active_humi_id,
        "max_id": max_id,
    }


async def _load_sensors_context(
    request: Request,
    error_message: Optional[str] = None,
    branch_error_message: Optional[str] = None,
) -> Dict[str, Any]:
    """Prepare template context for /sensors page (sensors + heating branches)."""
    shell = await build_sensors_shell_context(request, "sensors.html")
    collections = await load_sensor_collections()
    branches = await branch_service.list_branches()
    branch_has_stats = await branch_service.get_branch_stats_flags()
    max_id = collections.pop("max_id")

    return {
        **shell,
        **collections,
        "branches": branches,
        "branch_has_stats": branch_has_stats,
        "next_sensor_id": max_id + 1,
        "roles": list(INDOOR_SENSOR_ROLES),
        "error_message": error_message,
        "branch_error_message": branch_error_message,
    }


@router.get("/sensors", response_class=HTMLResponse, summary="Sensors and branches configuration page")
async def get_sensors_page(
    request: Request,
    templates: Jinja2Templates = Depends(get_templates),
) -> Any:
    """Render HTML page for configuring sensors and heating branches (also used on first setup)."""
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


# TODO: запуск режима демо со страницы первичной настройки — режим демо
@router.post("/api/sensors/demo")
async def start_demo_mode(request: Request) -> RedirectResponse:
    """Activate DEMO mode, create default demo indoor sensor if missing, and start polling."""
    settings.app_env = AppEnv.DEMO
    await asyncio.to_thread(ensure_street_sensor_sync)

    now_str = _now_str()
    existing_rows = await crud.get(
        "name_sensor", start=1, order_col="id", order_asc=True, log_to_api=True
    )
    existing_by_id = {int(r["id"]): dict(r) for r in existing_rows}

    indoor_enabled_rows = [
        dict(r) for r in existing_rows if int(r["id"]) >= 2 and bool(r.get("enabled", 1))
    ]
    records_to_upsert: List[SensorRecord] = []

    if not indoor_enabled_rows:
        existing_2 = existing_by_id.get(2)
        demo_sensor = SensorRecord(
            id=2,
            name=(existing_2.get("name") if existing_2 else None)
            or t("sensors.demo_sensor_name"),
            mac=(existing_2.get("mac") if existing_2 else None) or "00:00:00:00:00:02",
            room=(existing_2.get("room") if existing_2 else None)
            or t("sensors.demo_sensor_room"),
            height=float(existing_2.get("height", 1.5) or 1.5) if existing_2 else 1.5,
            role=SensorRole(
                existing_2.get("role", SensorRole.TEMPERATURE_HUMIDITY.value)
                if existing_2
                else SensorRole.TEMPERATURE_HUMIDITY.value
            ),
            is_real=True,
            branch=int(existing_2.get("branch", 0) or 0) if existing_2 else 0,
            sort_order=int(existing_2.get("sort_order", 2) or 2) if existing_2 else 2,
            enabled=True,
            updated_at=now_str,
        )
        records_to_upsert.append(demo_sensor)
        indoor_enabled_rows = [
            {**demo_sensor.model_dump(mode="json"), "role": demo_sensor.role.value}
        ]

    all_sensor_ids = sorted(
        {1, *[int(r["id"]) for r in existing_rows], *[r.id for r in records_to_upsert]}
    )
    with get_db_connection() as conn:
        if records_to_upsert:
            rows_payload = [
                {**rec.model_dump(mode="json"), "role": rec.role.value}
                for rec in records_to_upsert
            ]
            crud.upsert_sync(
                "name_sensor", rows_payload, pk_col="id", conn=conn, log_to_api=True
            )
        for sid in all_sensor_ids:
            crud.add_columns_sync(
                "table_sensor_data",
                _sensor_columns_for_id(sid),
                conn=conn,
                log_to_api=True,
            )

    await _sync_heating_sensors_after_save(indoor_enabled_rows)
    invalidate_climate_cache()

    try:
        await init_db_start_data()
    except Exception as exc:
        api_log.error(
            f"Error running init_db_start_data in demo setup: {exc}",
            exc_info=True,
        )

    request.app.state.sensors_ready = True
    ready_event = getattr(request.app.state, "sensors_ready_event", None)
    if ready_event is not None:
        ready_event.set()

    # Wait briefly for the first generated cycle row so '/' opens directly with demo data.
    has_data = False
    for _ in range(25):
        rows = await crud.get(
            "table_sensor_data", order_col="id", order_asc=False, limit=1, log_to_api=False
        )
        if rows:
            has_data = True
            break
        await asyncio.sleep(0.1)

    try:
        await refresh_header()
    except Exception as exc:
        api_log.warning(f"Header refresh skipped/failed after demo setup: {exc}")

    api_log.info("POST /api/sensors/demo -> Demo mode activated")
    target_url = "/" if has_data else "/sensors"
    return RedirectResponse(url=target_url, status_code=status.HTTP_303_SEE_OTHER)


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
