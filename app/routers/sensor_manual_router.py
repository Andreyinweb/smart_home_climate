# app/routers/sensor_manual_router.py

import asyncio
import logging
from datetime import datetime
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from app.core.languages import t
from app.dependencies import get_template_path, get_templates
from app.routers.sensors_router import (
    build_sensors_shell_context,
    load_sensor_collections,
)
from app.schemas.sensor_schema import (
    INDOOR_SENSOR_ROLES,
    ManualSensorReadingInput,
    ManualSensorReadingUpdateInput,
    SensorRole,
    SensorTransferRequest,
)
from app.services import branch_service
from app.services.sensor_restore_service import (
    delete_manual_reading_sync,
    list_manual_readings_for_date_sync,
    record_manual_reading_sync,
    transfer_physical_sensor_sync,
    update_manual_reading_sync,
)
from app.services.header_service import refresh_header

api_log = logging.getLogger("api_app.routers.sensor_manual")

router = APIRouter(
    tags=["Sensor Manual & Transfer"],
)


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


def _manual_notices_from_query(request: Request) -> Dict[str, Optional[str]]:
    qp = request.query_params
    manual_notice: Optional[str] = None
    transfer_notice: Optional[str] = None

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

    if "transfer_old" in qp and "transfer_new" in qp:
        if qp["transfer_old"].isdigit() and qp["transfer_new"].isdigit():
            transfer_notice = t(
                "sensors.transfer_success",
                old_id=int(qp["transfer_old"]),
                new_id=int(qp["transfer_new"]),
            )

    return {
        "manual_notice_message": manual_notice,
        "transfer_notice_message": transfer_notice,
    }


async def _load_manual_context(
    request: Request,
    manual_error_message: Optional[str] = None,
    transfer_error_message: Optional[str] = None,
    manual_date: Optional[str] = None,
) -> Dict[str, Any]:
    shell = await build_sensors_shell_context(request, "sensor_manual.html")
    collections = await load_sensor_collections()
    branches = await branch_service.list_branches()

    selected_manual_date = _normalize_manual_date(
        manual_date or request.query_params.get("manual_date")
    )
    manual_readings = await asyncio.to_thread(
        list_manual_readings_for_date_sync, selected_manual_date
    )

    return {
        **shell,
        "physical_indoor_sensors": collections["physical_indoor_sensors"],
        "virtual_indoor_sensors": collections["virtual_indoor_sensors"],
        "branches": branches,
        "roles": list(INDOOR_SENSOR_ROLES),
        "manual_date": selected_manual_date,
        "manual_readings": manual_readings,
        "manual_error_message": manual_error_message,
        "transfer_error_message": transfer_error_message,
        **_manual_notices_from_query(request),
    }


@router.get(
    "/sensors/manual",
    response_class=HTMLResponse,
    summary="Manual sensor readings and physical sensor transfer page",
)
async def get_sensor_manual_page(
    request: Request,
    templates: Jinja2Templates = Depends(get_templates),
) -> Any:
    """Render HTML page for manual readings entry, daily editing, and sensor transfer."""
    api_log.info("GET /sensors/manual -> open manual readings & transfer page")
    context = await _load_manual_context(request)
    return templates.TemplateResponse(
        request=request,
        name=get_template_path("sensor_manual.html", request),
        context=context,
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

        dto = ManualSensorReadingInput(
            sensor_id=int(raw_sid),
            temp=float(raw_temp),
            humi=float(raw_humi) if raw_humi else None,
            timestamp=raw_ts or None,
        )
        res = await asyncio.to_thread(
            record_manual_reading_sync,
            sensor_id=dto.sensor_id,
            temp=dto.temp,
            humi=dto.humi,
            timestamp=dto.timestamp,
        )
    except (ValidationError, ValueError) as exc:
        api_log.warning(f"POST /api/sensors/manual-reading rejected: {exc}")
        context = await _load_manual_context(request, manual_error_message=str(exc))
        return templates.TemplateResponse(
            request=request,
            name=get_template_path("sensor_manual.html", request),
            context=context,
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    cal_flag = 1 if res.get("applied_calibration") else 0
    state_val = res.get("system_state", "rest")
    target_date = _normalize_manual_date(str(res.get("timestamp") or "")[:10])
    return RedirectResponse(
        url=(
            f"/sensors/manual?manual_date={target_date}"
            f"&manual={res['sensor_id']}&cal_applied={cal_flag}&state={state_val}#manualListSection"
        ),
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/api/sensors/manual-reading/{cycle_id}/{sensor_id}/update")
async def update_manual_reading(
    cycle_id: int,
    sensor_id: int,
    request: Request,
    templates: Jinja2Templates = Depends(get_templates),
) -> Any:
    """Update temp and optional humi of an existing manual reading keyed by (cycle_id, sensor_id)."""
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
            cycle_id=cycle_id,
            sensor_id=sensor_id,
            temp=dto.temp,
            humi=dto.humi,
        )
    except (ValidationError, ValueError) as exc:
        api_log.warning(
            f"POST /api/sensors/manual-reading/{cycle_id}/{sensor_id}/update rejected: {exc}"
        )
        context = await _load_manual_context(
            request, manual_error_message=str(exc), manual_date=target_date
        )
        return templates.TemplateResponse(
            request=request,
            name=get_template_path("sensor_manual.html", request),
            context=context,
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    return RedirectResponse(
        url=f"/sensors/manual?manual_date={target_date}&manual_updated={res['sensor_id']}#manualListSection",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/api/sensors/manual-reading/{cycle_id}/{sensor_id}/delete")
async def delete_manual_reading(
    cycle_id: int,
    sensor_id: int,
    request: Request,
    templates: Jinja2Templates = Depends(get_templates),
) -> Any:
    """Delete a manual reading marker, clear table_sensor_data cell, and recalculate if possible."""
    form_data = await request.form()
    target_date = _normalize_manual_date(form_data.get("manual_date"))

    try:
        res = await asyncio.to_thread(
            delete_manual_reading_sync, cycle_id=cycle_id, sensor_id=sensor_id
        )
    except ValueError as exc:
        api_log.warning(
            f"POST /api/sensors/manual-reading/{cycle_id}/{sensor_id}/delete rejected: {exc}"
        )
        context = await _load_manual_context(
            request, manual_error_message=str(exc), manual_date=target_date
        )
        return templates.TemplateResponse(
            request=request,
            name=get_template_path("sensor_manual.html", request),
            context=context,
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    return RedirectResponse(
        url=f"/sensors/manual?manual_date={target_date}&manual_deleted={res['sensor_id']}#manualListSection",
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
        context = await _load_manual_context(request, transfer_error_message=str(exc))
        return templates.TemplateResponse(
            request=request,
            name=get_template_path("sensor_manual.html", request),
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
            f"/sensors/manual?transfer_old={result['old_sensor_id']}"
            f"&transfer_new={result['new_sensor_id']}#transferSection"
        ),
        status_code=status.HTTP_303_SEE_OTHER,
    )
