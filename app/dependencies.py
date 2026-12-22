# app/dependencies.py

import os
from typing import Optional
from fastapi import Depends, Request
from fastapi.templating import Jinja2Templates

from app.core.languages import (
    get_current_language,
    get_language_label,
    get_language_options,
    t,
)
from app.services.heating_service import HeatingController
from app.services.programmer_service import Programmer
from app.services.ventilation_service import VentilationController
from app.services.logs_service import get_current_cycle_logs
from app.services.header_service import get_header_info

_templates = Jinja2Templates(directory="templates")
_templates.env.globals["get_cycle_logs"] = get_current_cycle_logs
_templates.env.globals["get_header_info"] = get_header_info
_templates.env.globals["t"] = t
_templates.env.globals["get_current_language"] = get_current_language
_templates.env.globals["get_language_label"] = get_language_label
_templates.env.globals["get_language_options"] = get_language_options
_heating_controller: Optional[HeatingController] = None
_ventilation_controller: Optional[VentilationController] = None


def get_templates() -> Jinja2Templates:
    """Return the configured Jinja2Templates instance."""
    return _templates


def get_template_path(template_name: str, request: Request) -> str:
    """Select 'web/' or 'legacy/' template path based on User-Agent and file availability."""
    user_agent = request.headers.get("user-agent", "").lower()
    legacy_keywords = [
        "smart-tv",
        "smarttv",
        "opera tv",
        "netcast",
        "viera",
        "tizen/2",
        "tizen/3",
        "web0s/1",
        "web0s/2",
    ]
    is_legacy_device = any(keyword in user_agent for keyword in legacy_keywords)
    web_template_file = os.path.join("templates", "web", template_name)

    if not is_legacy_device and os.path.exists(web_template_file):
        return f"web/{template_name}"

    return f"legacy/{template_name}"


def get_heating_controller() -> HeatingController:
    """Singleton provider for the heating & USB relay controller."""
    global _heating_controller
    if _heating_controller is None:
        _heating_controller = HeatingController()
    return _heating_controller


def get_ventilation_controller() -> VentilationController:
    """Singleton provider for the ventilation controller."""
    global _ventilation_controller
    if _ventilation_controller is None:
        _ventilation_controller = VentilationController()
    return _ventilation_controller


def get_programmer(
    heating_controller: HeatingController = Depends(get_heating_controller),
) -> Programmer:
    """Provider for the temperature programmer service."""
    return Programmer(heating_controller=heating_controller)
