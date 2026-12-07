# app/routers/dashboard_router.py

import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from app.core.config import settings
from app.core.db_settings import get_settings_db
from app.core.languages import t
from app.db import crud as db
from app.dependencies import get_template_path, get_templates
from app.services import branch_service
from app.services.climate_service import get_cycle_climate_metrics_async

api_log = logging.getLogger("api_app.routers.dashboard_router")

_CLIMATE_ROLES = ("temperature", "humidity", "temperature_humidity")


async def _load_active_sensors() -> List[Dict[str, Any]]:
    """Load enabled sensors from name_sensor sorted by (sort_order, id)."""
    rows = await db.get(
        "name_sensor",
        where={"enabled": 1},
        order_col="sort_order",
        order_asc=True,
        log_to_api=False,
    )
    rows.sort(key=lambda r: (int(r.get("sort_order", 0) or 0), int(r["id"])))
    return [dict(r) for r in rows]


def _is_climate_display_sensor(sensor: Dict[str, Any], include_street: bool) -> bool:
    """Return True if sensor participates in forecast tables (excludes monitor)."""
    sid = int(sensor["id"])
    role = sensor.get("role")
    if sid == 1 or role == "street":
        return include_street
    return sid >= 2 and role in _CLIMATE_ROLES


router = APIRouter(
    tags=["Dashboard & Web UI"],
)


@router.get("/", response_class=HTMLResponse, summary="Main dashboard page")
async def get_index(
    request: Request,
    templates: Jinja2Templates = Depends(get_templates),
) -> Any:
    """Render main climate dashboard with dynamic active sensors, heating branches, and forecasts."""
    api_log.info("GET / -> opening main dashboard page")
    sys_settings = None

    try:
        sys_settings = await get_settings_db()
        website_return_time = getattr(sys_settings, "website_return_time", 60)
        target_rh = getattr(sys_settings, "target_rh", 60.0)
        abs_tolerance = getattr(sys_settings, "absolute_humidity_tolerance", 0.5)
        app_env = settings.app_env.value

        latest_sensor_rows = await db.get(
            "table_sensor_data",
            order_col="id",
            order_asc=False,
            limit=1,
            log_to_api=True,
        )
        latest_sensor = latest_sensor_rows[0] if latest_sensor_rows else None

        if not latest_sensor:
            api_log.warning("No sensor records available in table_sensor_data.")
            return templates.TemplateResponse(
                request=request,
                name=get_template_path("no_data.html", request),
                context={"website_return_time": website_return_time},
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        active_sensors = await _load_active_sensors()
        branches = await branch_service.list_branches()
        metrics = await get_cycle_climate_metrics_async(
            sensor_data=latest_sensor,
            sys_settings=sys_settings,
            sensors=active_sensors,
        )
        if not metrics:
            return templates.TemplateResponse(
                request=request,
                name=get_template_path("no_data.html", request),
                context={"website_return_time": website_return_time},
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        sensor_rows: List[Dict[str, Any]] = []
        battery_sensors: List[Dict[str, Any]] = []
        vent_forecast_rows: List[Dict[str, Any]] = []
        heat_forecast_rows: List[Dict[str, Any]] = []

        vent_forecast_map = metrics.get("vent_forecast_by_sensor", {})
        heat_forecast_map = metrics.get("heat_forecast_by_sensor", {})

        for s in active_sensors:
            sid = int(s["id"])
            is_real = bool(s.get("is_real", 1))
            row = {
                "id": sid,
                "name": s["name"],
                "role": s.get("role"),
                "is_real": is_real,
                "temp": latest_sensor.get(f"temp_{sid}"),
                "humi": latest_sensor.get(f"humi_{sid}"),
                "a_humi": latest_sensor.get(f"a_humi_{sid}"),
                "dp": latest_sensor.get(f"dp_{sid}"),
                "voltage": latest_sensor.get(f"voltage_{sid}"),
                "sensor_or_calc": latest_sensor.get(f"sensor_or_calc_{sid}"),
            }
            sensor_rows.append(row)

            if is_real:
                battery_sensors.append(
                    {"id": sid, "name": s["name"], "voltage": row["voltage"]}
                )

            if _is_climate_display_sensor(s, include_street=True):
                vf = vent_forecast_map.get(sid)
                if vf is not None:
                    vent_forecast_rows.append({"id": sid, "name": s["name"], **vf})
                hf = heat_forecast_map.get(sid)
                if hf is not None:
                    heat_forecast_rows.append({"id": sid, "name": s["name"], **hf})

        vent_status = bool(metrics.get("vent_status"))
        vent_time_val = metrics.get("vent_time_val") or 0
        humidity_difference = metrics.get("humidity_difference", 0.0)

        if vent_status and vent_time_val:
            msg_vent_status = t("common.yes_upper")
            vent_reason = t("dash.vent_time", min=vent_time_val)
        elif not vent_status:
            msg_vent_status = t("common.no_upper")
            vent_reason = t("dash.vent_low_ah", tol=abs_tolerance)
        else:
            msg_vent_status = t("common.no_upper")
            vent_reason = t("dash.vent_no_draft")

        if vent_status:
            vent_class = "badge-green"
            vent_display_class = ""
        else:
            vent_class = "badge-red"
            vent_display_class = "d-none"

        heat_status = bool(metrics.get("heat_status"))
        heating_delta = metrics.get("heating_delta", 0.0)

        if heat_status:
            msg_heat_status = t("common.yes_upper")
            heat_info = f"+{heating_delta} °C"
            heat_class = "badge-amber"
            heat_display_class = ""
        else:
            msg_heat_status = t("common.no_upper")
            heat_info = ""
            heat_class = "badge-gray"
            heat_display_class = "d-none"

        active_modes: List[str] = []
        try:
            latest_vent_rows = await db.get(
                "ventilation_table",
                order_col="id",
                order_asc=False,
                limit=1,
                log_to_api=False,
            )
            latest_vent = latest_vent_rows[0] if latest_vent_rows else None
            if latest_vent and latest_vent.get("status_ventilation"):
                active_modes.append(t("nav.ventilation"))
        except Exception:
            pass

        try:
            latest_heat_rows = await db.get(
                "heating_table",
                order_col="id",
                order_asc=False,
                limit=1,
                log_to_api=False,
            )
            latest_heat = latest_heat_rows[0] if latest_heat_rows else None
            if latest_heat and latest_heat.get("status_heating"):
                active_modes.append(t("nav.heating"))
        except Exception:
            pass

        context = {
            "website_return_time": website_return_time,
            "timestamp": latest_sensor.get("timestamp"),
            "max_rh": target_rh,
            "sensor_rows": sensor_rows,
            "battery_sensors": battery_sensors,
            "branches": branches,
            "vent_forecast_rows": vent_forecast_rows,
            "heat_forecast_rows": heat_forecast_rows,
            "vent_status": vent_status,
            "vent_time_val": vent_time_val,
            "humidity_difference": humidity_difference,
            "msg_vent_status": msg_vent_status,
            "vent_reason": vent_reason,
            "vent_class": vent_class,
            "vent_display_class": vent_display_class,
            "heat_status": heat_status,
            "heating_delta": heating_delta,
            "msg_heat_status": msg_heat_status,
            "heat_info": heat_info,
            "heat_class": heat_class,
            "heat_display_class": heat_display_class,
            "active_mode": ", ".join(active_modes) if active_modes else "",
            "app_env": app_env,
        }

        return templates.TemplateResponse(
            request=request,
            name=get_template_path("index.html", request),
            context=context,
        )

    except Exception as e:
        api_log.error(f"Error rendering main dashboard page: {e}", exc_info=True)
        return_time = (
            getattr(sys_settings, "website_return_time", 60) if sys_settings else 60
        )
        return templates.TemplateResponse(
            request=request,
            name=get_template_path("no_data.html", request),
            context={"website_return_time": return_time},
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )
