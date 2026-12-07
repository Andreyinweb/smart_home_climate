# app/routers/weather_router.py

import logging
from typing import Any, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from app.core.db_settings import update_settings as update_settings_db
from app.core.languages import t
from app.dependencies import get_template_path, get_templates
from app.schemas.settings_schema import SystemSettingsUpdate
from app.services.weather_service import (
    build_weather_page_payload,
    normalize_provider,
    provider_has_key,
)

api_log = logging.getLogger("api_app.routers.weather_router")

router = APIRouter(tags=["Weather"])


@router.get("/weather", response_class=HTMLResponse, summary="Weather forecast and history")
async def get_weather_page(
    request: Request,
    provider: Optional[str] = Query(None, description="View provider override"),
    period: Optional[str] = Query("24h", description="History preset: 24h, week, month, custom"),
    date_from: Optional[str] = Query(None, description="History start date YYYY-MM-DD"),
    date_to: Optional[str] = Query(None, description="History end date YYYY-MM-DD"),
    step: Optional[str] = Query(None, description="Aggregation step: 5m, 15m, 1h, 1d"),
    refresh: int = Query(0, description="Force refresh forecast cache"),
    saved: Optional[str] = Query(None),
    error: Optional[str] = Query(None),
    templates: Jinja2Templates = Depends(get_templates),
) -> Any:
    """Render interactive weather page with view selector, forecast, history, and cycle provider setting."""
    api_log.info(f"GET /weather -> provider={provider or 'cycle'} period={period} step={step}")

    payload = await build_weather_page_payload(
        view_provider=provider,
        period=period,
        date_from=date_from,
        date_to=date_to,
        step=step,
        force_refresh=bool(refresh),
    )

    banner_notice = t("weather.cycle_saved", provider=payload["cycle_provider"]) if saved == "1" else None
    banner_error = error or None

    # Omit website_return_time on interactive chart page so user zoom stays intact.
    return templates.TemplateResponse(
        request=request,
        name=get_template_path("weather.html", request),
        context={
            "payload": payload,
            "banner_notice": banner_notice,
            "banner_error": banner_error,
        },
    )


@router.get("/api/weather/data", summary="Weather forecast and history JSON payload")
async def get_weather_data_api(
    provider: Optional[str] = Query(None),
    period: Optional[str] = Query("24h"),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    step: Optional[str] = Query(None),
    refresh: int = Query(0),
) -> JSONResponse:
    """Return on-demand forecast, aligned 5m/aggregated history, and house climate insights."""
    payload = await build_weather_page_payload(
        view_provider=provider,
        period=period,
        date_from=date_from,
        date_to=date_to,
        step=step,
        force_refresh=bool(refresh),
    )
    return JSONResponse(content=payload, headers={"Cache-Control": "no-store"})


@router.post("/api/weather/set-cycle-provider")
async def set_cycle_weather_provider(request: Request) -> RedirectResponse:
    """Persist permanent weather provider used by the 5-minute polling cycle."""
    form_data = await request.form()
    raw_provider = str(form_data.get("site_weather") or "").strip().upper()
    provider_enum = normalize_provider(raw_provider)

    if provider_enum is None:
        msg = t("weather.err_unknown_provider", provider=raw_provider or "?")
        return RedirectResponse(
            url=f"/weather?error={quote(msg)}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    if not provider_has_key(provider_enum):
        msg = t("weather.err_no_key", provider=provider_enum.value)
        return RedirectResponse(
            url=f"/weather?error={quote(msg)}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    try:
        dto = SystemSettingsUpdate(site_weather=provider_enum.value)
        await update_settings_db(dto, log_to_api=True)
        api_log.info(f"Permanent cycle weather provider changed to {provider_enum.value}.")
    except ValidationError as exc:
        api_log.warning(f"POST /api/weather/set-cycle-provider validation failed: {exc}")
        return RedirectResponse(
            url=f"/weather?error={quote(str(exc))}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    return RedirectResponse(
        url="/weather?saved=1",
        status_code=status.HTTP_303_SEE_OTHER,
    )
