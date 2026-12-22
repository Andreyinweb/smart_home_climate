# app/routers/gas_router.py

import logging
from typing import Any, Optional

from fastapi import APIRouter, Depends, Form, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from app.core.languages import t
from app.dependencies import get_template_path, get_templates
from app.schemas.gas_schema import GasUpdateInputSchema
from app.services.gas_service import GasEngineService

api_log = logging.getLogger("api_app.routers.gas_router")

router = APIRouter(tags=["Gas"])


@router.get("/gas", response_class=HTMLResponse, summary="Gas meter page")
@router.get("/gas/", response_class=HTMLResponse, include_in_schema=False)
async def get_gas_page(
    request: Request,
    templates: Jinja2Templates = Depends(get_templates),
    service: GasEngineService = Depends(),
) -> Any:
    """Render the gas summary cards, branch analytics, and meter reading form."""
    context = await service.get_gas_page_context()
    return templates.TemplateResponse(
        request=request,
        name=get_template_path("gas.html", request),
        context=context,
    )


@router.post("/api/gas/update", summary="Submit gas meter reading")
@router.post("/gas/add", include_in_schema=False)
@router.post("/gas/update", include_in_schema=False)
async def update_gas_meter(
    request: Request,
    gas_meter: Optional[float] = Form(None),
    value: Optional[float] = Form(None),
    coolant_temp: Optional[float] = Form(None),
    start_of_month_gas_meter: Optional[float] = Form(None),
    start_of_month_gas: Optional[float] = Form(None),
    start_gas: Optional[float] = Form(None),
    templates: Jinja2Templates = Depends(get_templates),
    service: GasEngineService = Depends(),
) -> Any:
    """Validate submitted gas readings and coolant temperature, recalculate metrics, and redirect to /gas."""
    actual_gas_meter = gas_meter if gas_meter is not None else value
    actual_start_gas = (
        start_of_month_gas_meter
        if start_of_month_gas_meter is not None
        else (start_of_month_gas if start_of_month_gas is not None else start_gas)
    )

    if actual_gas_meter is None:
        context = await service.get_gas_page_context(error=t("gas.err_missing_meter"))
        return templates.TemplateResponse(
            request=request,
            name=get_template_path("gas.html", request),
            context=context,
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    if coolant_temp is None or coolant_temp <= 0:
        context = await service.get_gas_page_context(
            error=t("gas.err_missing_coolant_temp")
        )
        return templates.TemplateResponse(
            request=request,
            name=get_template_path("gas.html", request),
            context=context,
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    try:
        input_dto = GasUpdateInputSchema(
            gas_meter=actual_gas_meter,
            coolant_temp=coolant_temp,
            start_of_month_gas_meter=actual_start_gas,
        )
        await service.update_gas_meter(input_dto)
        return RedirectResponse(url="/gas", status_code=status.HTTP_303_SEE_OTHER)

    except ValidationError as exc:
        api_log.warning("Gas input validation failed: %s", exc)
        context = await service.get_gas_page_context(error=t("gas.err_invalid_input"))
        return templates.TemplateResponse(
            request=request,
            name=get_template_path("gas.html", request),
            context=context,
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    except ValueError as exc:
        api_log.warning("Gas update rejected: %s", exc)
        context = await service.get_gas_page_context(error=str(exc))
        return templates.TemplateResponse(
            request=request,
            name=get_template_path("gas.html", request),
            context=context,
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    except Exception as exc:
        api_log.error("Unexpected error updating gas meter: %s", exc)
        context = await service.get_gas_page_context(error=t("err.500"))
        return templates.TemplateResponse(
            request=request,
            name=get_template_path("gas.html", request),
            context=context,
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


@router.get("/gas/table", response_class=HTMLResponse, summary="Gas data table")
async def get_gas_table_page(
    request: Request,
    templates: Jinja2Templates = Depends(get_templates),
    service: GasEngineService = Depends(),
) -> Any:
    """Render full latest record from gas_table and branch K_i breakdown."""
    context = await service.get_gas_table_context()
    return templates.TemplateResponse(
        request=request,
        name=get_template_path("gas_table.html", request),
        context=context,
    )


@router.post("/api/gas/sensor", summary="Select indoor sensor for gas calculations")
async def update_gas_sensor(
    gas_sensor_id: Optional[int] = Form(None),
    service: GasEngineService = Depends(),
) -> RedirectResponse:
    """Save settings_table.gas_sensor_id for future gas calculations and redirect to /gas/table."""
    if gas_sensor_id is not None and gas_sensor_id >= 2:
        try:
            updated = await service.set_gas_sensor(gas_sensor_id)
            if not updated:
                api_log.warning(
                    "Rejected gas_sensor_id=%s: sensor is missing or disabled.",
                    gas_sensor_id,
                )
        except ValidationError as exc:
            api_log.warning("POST /api/gas/sensor validation failed: %s", exc)
        except Exception as exc:
            api_log.error("Unexpected error saving gas_sensor_id: %s", exc)

    return RedirectResponse(url="/gas/table", status_code=status.HTTP_303_SEE_OTHER)

