# app/routers/sensor_links_router.py

import asyncio
import logging
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from app.core.languages import t
from app.db import crud
from app.db.connection import get_db_connection
from app.dependencies import get_template_path, get_templates
from app.routers.sensors_router import (
    build_sensors_shell_context,
    load_sensor_collections,
)
from app.schemas.sensor_schema import SensorLinkRecord, SensorLinkType
from app.services.climate_service import invalidate_climate_cache
from app.services.sensor_restore_service import (
    MIN_CALIBRATION_PAIRS,
    calibrate_sensor_links_sync,
)

api_log = logging.getLogger("api_app.routers.sensor_links")

router = APIRouter(
    tags=["Sensor Links"],
)


def _links_notice_from_query(request: Request) -> Optional[str]:
    qp = request.query_params
    if "cal" in qp:
        try:
            cal_cnt = int(qp["cal"])
            return (
                t("sensors.calibrate_done", count=cal_cnt)
                if cal_cnt > 0
                else t("sensors.calibrate_none", min_pairs=MIN_CALIBRATION_PAIRS)
            )
        except ValueError:
            return None
    return None


async def _load_links_context(
    request: Request,
    links_error_message: Optional[str] = None,
) -> Dict[str, Any]:
    shell = await build_sensors_shell_context(request, "sensor_links.html")
    collections = await load_sensor_collections()
    sensor_links = await crud.get(
        "sensor_links", start=1, order_col="id", order_asc=True, log_to_api=True
    )
    sensor_links.sort(
        key=lambda r: (int(r.get("priority", 1) or 1), int(r.get("id", 0) or 0))
    )

    return {
        **shell,
        "saved_sensors": collections["saved_sensors"],
        "sensor_links": sensor_links,
        "link_types": [lt.value for lt in SensorLinkType],
        "min_calibration_pairs": MIN_CALIBRATION_PAIRS,
        "links_error_message": links_error_message,
        "cal_notice_message": _links_notice_from_query(request),
    }


@router.get(
    "/sensors/links",
    response_class=HTMLResponse,
    summary="Sensor links and calibration page",
)
async def get_sensor_links_page(
    request: Request,
    templates: Jinja2Templates = Depends(get_templates),
) -> Any:
    """Render HTML page for managing sensor_links and auto-calibration."""
    api_log.info("GET /sensors/links -> open sensor links page")
    context = await _load_links_context(request)
    return templates.TemplateResponse(
        request=request,
        name=get_template_path("sensor_links.html", request),
        context=context,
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

            link_id = (
                int(raw_id)
                if raw_id.isdigit() and int(raw_id) in existing_link_ids
                else None
            )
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
        context = await _load_links_context(request, links_error_message=str(exc))
        return templates.TemplateResponse(
            request=request,
            name=get_template_path("sensor_links.html", request),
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
    return RedirectResponse(url="/sensors/links", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/api/sensors/links/calibrate")
async def calibrate_sensor_links() -> RedirectResponse:
    """Auto-calibrate sensor_links from accumulated live resting pairs."""
    updated = await asyncio.to_thread(calibrate_sensor_links_sync)
    return RedirectResponse(
        url=f"/sensors/links?cal={updated}",
        status_code=status.HTTP_303_SEE_OTHER,
    )
