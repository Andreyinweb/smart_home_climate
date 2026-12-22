# app/routers/settings_router.py

import logging
from typing import Any, Dict

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from app.core.config import ProgrammerMode, settings as config_settings
from app.core.db_settings import get_settings_db, update_settings as update_settings_db
from app.core.languages import (
    SUPPORTED_LANGUAGES,
    get_language_options,
    normalize_language,
    set_current_language,
)
from app.dependencies import get_template_path, get_templates
from app.schemas.settings_schema import SystemSettingsUpdate

api_log = logging.getLogger("api_app.routers.settings")

router = APIRouter(
    tags=["Settings"],
)


def _fallback_settings_dict() -> Dict[str, Any]:
    """Return default settings dictionary from config when settings_table is empty."""
    programmer_mode_val = (
        config_settings.programmer_mode.value
        if hasattr(config_settings.programmer_mode, "value")
        else str(config_settings.programmer_mode)
    )
    return {
        "id": 1,
        "timestamp": "—",
        "interval_seconds": config_settings.interval_seconds,
        "previous_interval_in_seconds": config_settings.previous_interval_in_seconds,
        "max_retries": config_settings.max_retries,
        "connection_timeout": config_settings.connection_timeout,
        "website_return_time": config_settings.website_return_time,
        "absolute_humidity_tolerance": config_settings.absolute_humidity_tolerance,
        "minimum_humidity": config_settings.minimum_humidity,
        "target_rh": config_settings.target_rh,
        "dangerous_humidity": config_settings.dangerous_humidity,
        "price_gas": config_settings.price_gas,
        "hot_water_per_hour": config_settings.hot_water_per_hour,
        "minimum_temperature": config_settings.minimum_temperature,
        "target_temperature": config_settings.target_temperature,
        "maximum_temperature": config_settings.maximum_temperature,
        "hysteresis_temperature": config_settings.hysteresis_temperature,
        "programmer_mode": programmer_mode_val,
        "humidity_programmer": config_settings.humidity_programmer,
        "language": config_settings.app_language,
        "site_weather": (
            config_settings.site_weather.value
            if hasattr(config_settings.site_weather, "value")
            else str(config_settings.site_weather)
        ),
        "gas_sensor_id": None,
        "backup_interval": "day",
        "backup_max_count": 5,
    }


@router.get("/settings", response_class=HTMLResponse, summary="Settings page")
async def get_settings_page(
    request: Request,
    templates: Jinja2Templates = Depends(get_templates),
) -> Any:
    """Render HTML page for viewing and editing system settings."""
    api_log.info("GET /settings -> open settings page")

    sys_settings = await get_settings_db(log_to_api=True)
    settings_dict = (
        sys_settings.model_dump()
        if sys_settings is not None
        else _fallback_settings_dict()
    )

    context = {
        "programmer_modes": [mode.value for mode in ProgrammerMode],
        "supported_languages": list(SUPPORTED_LANGUAGES),
        "language_options": get_language_options(),
        "backup_intervals": ["cycle", "hour", "day"],
        **settings_dict,
    }

    return templates.TemplateResponse(
        request=request,
        name=get_template_path("settings.html", request),
        context=context,
    )


@router.post("/api/settings/update")
async def update_settings(
    request: Request,
) -> RedirectResponse:
    """Process settings form submission and redirect back to /settings."""
    form_data = await request.form()

    def parse_optional(key: str, type_func: type) -> Any:
        val = form_data.get(key)
        if val is None or not str(val).strip():
            return None
        try:
            return type_func(str(val).strip())
        except ValueError:
            return None

    payload: Dict[str, Any] = {}

    int_fields = (
        "interval_seconds",
        "max_retries",
        "website_return_time",
        "backup_max_count",
    )
    for field in int_fields:
        parsed = parse_optional(field, int)
        if parsed is not None:
            payload[field] = parsed

    float_fields = (
        "connection_timeout",
        "absolute_humidity_tolerance",
        "minimum_humidity",
        "target_rh",
        "dangerous_humidity",
        "minimum_temperature",
        "target_temperature",
        "maximum_temperature",
        "hysteresis_temperature",
        "price_gas",
        "hot_water_per_hour",
    )
    for field in float_fields:
        parsed = parse_optional(field, float)
        if parsed is not None:
            payload[field] = parsed

    programmer_mode = parse_optional("programmer_mode", str)
    if programmer_mode is not None:
        payload["programmer_mode"] = programmer_mode

    raw_humidity_prog = form_data.get("humidity_programmer")
    payload["humidity_programmer"] = str(raw_humidity_prog or "").strip().lower() in (
        "1",
        "true",
        "on",
        "yes",
    )

    raw_language = form_data.get("language")
    if raw_language is not None and str(raw_language).strip():
        payload["language"] = normalize_language(str(raw_language))

    raw_backup_interval = form_data.get("backup_interval")
    if raw_backup_interval is not None and str(raw_backup_interval).strip():
        payload["backup_interval"] = str(raw_backup_interval).strip().lower()

    try:
        dto = SystemSettingsUpdate(**payload)
        await update_settings_db(dto, log_to_api=True)
    except ValidationError as exc:
        api_log.warning(f"POST /api/settings/update validation failed: {exc}")

    return RedirectResponse(url="/settings", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/api/language")
async def switch_language(request: Request) -> RedirectResponse:
    """Switch active UI language in settings_table and redirect back to the current page."""
    form_data = await request.form()
    lang_code = normalize_language(str(form_data.get("language") or ""))
    next_url = str(form_data.get("next") or "/").strip()
    if not next_url.startswith("/") or next_url.startswith("//"):
        next_url = "/"

    set_current_language(lang_code)
    try:
        dto = SystemSettingsUpdate(language=lang_code)
        await update_settings_db(dto, log_to_api=True)
    except ValidationError as exc:
        api_log.warning(f"POST /api/language validation failed: {exc}")

    return RedirectResponse(url=next_url, status_code=status.HTTP_303_SEE_OTHER)
