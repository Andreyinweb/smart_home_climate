# app/routers/dashboard_router.py

import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.core.config import settings
from app.core.db_settings import get_settings_db, update_settings
from app.core.languages import t
from app.db import crud as db
from app.dependencies import get_template_path, get_templates
from app.schemas.settings_schema import SystemSettingsUpdate
from app.services.climate_service import (
    calculate_climate_metrics,
    get_cycle_climate_metrics_async,
    get_time_difference_str,
    safe_diff,
)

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


async def _load_sensor_row_by_id(record_id: Optional[int]) -> Optional[Dict[str, Any]]:
    """Load a single table_sensor_data row by id, or return None."""
    if record_id is None:
        return None
    rows = await db.get(
        "table_sensor_data", pk=record_id, pk_col="id", log_to_api=False
    )
    return dict(rows[0]) if rows else None


def _hhmm(ts: Any) -> str:
    """Extract HH:MM from 'YYYY-MM-DD HH:MM:SS', or return original string."""
    s = str(ts)
    return s[11:16] if len(s) >= 16 else s


def _diff_or_none(
    after: Optional[Dict[str, Any]], before: Optional[Dict[str, Any]], key: str
) -> Optional[float]:
    """Compute after[key] - before[key], or None if either reading is missing."""
    if not after or not before:
        return None
    a, b = after.get(key), before.get(key)
    if a is None or b is None:
        return None
    return safe_diff(a, b)


def _vent_class(val: Optional[float], kind: str) -> str:
    """CSS delta class: blue for temperature changes, green for humidity drop."""
    if val is None:
        return "text-gray"
    if kind == "temp":
        return "text-blue" if abs(val) > 0.1 else "text-gray"
    threshold = 0.5 if kind == "rh" else 0.1
    if val < -threshold:
        return "text-green"
    if val > threshold:
        return "text-red"
    return "text-gray"


def _is_climate_display_sensor(sensor: Dict[str, Any], include_street: bool) -> bool:
    """Return True if sensor participates in ventilation/forecast tables (excludes monitor)."""
    sid = int(sensor["id"])
    role = sensor.get("role")
    if sid == 1 or role == "street":
        return include_street
    return sid >= 2 and role in _CLIMATE_ROLES


async def _cleanup_zero_or_stale_ventilation(
    keep_active_id: Optional[int] = None,
) -> None:
    """Remove closed zero-length cycles (stop_vent_plus <= 0) and stale unclosed rows."""
    recent_rows = await db.get(
        "ventilation_table",
        order_col="id",
        order_asc=False,
        limit=30,
        log_to_api=False,
    )
    bad_ids: List[int] = []
    for row in recent_rows:
        rid = row.get("id")
        if rid is None:
            continue
        stop_plus = int(row.get("stop_vent_plus") or 0)
        is_open = bool(row.get("status_ventilation"))
        if stop_plus <= 0 and (not is_open or int(rid) != keep_active_id):
            bad_ids.append(int(rid))

    if bad_ids:
        await db.delete(
            "ventilation_table",
            pk=bad_ids,
            pk_col="id",
            log_to_api=False,
        )
        api_log.info(f"Removed zero/stale ventilation rows: {bad_ids}")


router = APIRouter(
    tags=["Dashboard & Web UI"],
)


@router.get("/", response_class=HTMLResponse, summary="Main dashboard page")
async def get_index(
    request: Request,
    templates: Jinja2Templates = Depends(get_templates),
) -> Any:
    """Render main climate dashboard with dynamic active sensors and cycle forecasts."""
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

        # Build rows for ALL active sensors (enabled=1) for the main sensor list.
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


@router.get(
    "/ventilation", response_class=HTMLResponse, summary="Ventilation control page"
)
async def get_ventilation_page(
    request: Request,
    templates: Jinja2Templates = Depends(get_templates),
) -> Any:
    """Render manual ventilation control page with current cycle or latest history."""
    sys_settings = await get_settings_db()
    website_return_time = getattr(sys_settings, "website_return_time", 60)

    latest_sensor_rows = await db.get(
        "table_sensor_data", order_col="id", order_asc=False, limit=1, log_to_api=False
    )
    latest_sensor = dict(latest_sensor_rows[0]) if latest_sensor_rows else None

    if not latest_sensor:
        return templates.TemplateResponse(
            request=request,
            name=get_template_path("no_data.html", request),
            context={"website_return_time": website_return_time},
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    active_sensors = await _load_active_sensors()

    latest_vent = None
    try:
        latest_vent_rows = await db.get(
            "ventilation_table",
            order_col="id",
            order_asc=False,
            limit=1,
            log_to_api=False,
        )
        latest_vent = latest_vent_rows[0] if latest_vent_rows else None
    except Exception:
        pass

    latest_vent_exists = latest_vent is not None
    vent_before: Optional[Dict[str, Any]] = None
    vent_after: Optional[Dict[str, Any]] = None

    if latest_vent and latest_vent.get("status_ventilation"):
        # Active ventilation: compare start record against current cycle.
        vent_active = True
        vent_before = await _load_sensor_row_by_id(latest_vent.get("id"))
        vent_after = latest_sensor
        card_title = t("vent.card_cycle")
    elif latest_vent:
        # Stopped ventilation: show latest completed cycle history.
        vent_active = False
        start_id = latest_vent.get("id")
        stop_plus = latest_vent.get("stop_vent_plus") or 0
        stop_id = (start_id + stop_plus) if start_id is not None else None
        vent_before = await _load_sensor_row_by_id(start_id)
        vent_after = await _load_sensor_row_by_id(stop_id)
        start_label = vent_before.get("timestamp") if vent_before else "—"
        card_title = t("vent.card_history", ts=start_label)
    else:
        # Ventilation has never been started yet.
        vent_active = False
        vent_after = latest_sensor
        card_title = t("vent.card_never")

    if (
        vent_before
        and vent_after
        and vent_before.get("timestamp")
        and vent_after.get("timestamp")
    ):
        vent_start_str = _hhmm(vent_before["timestamp"])
        vent_now_str = _hhmm(vent_after["timestamp"])
        vent_difference_time = get_time_difference_str(vent_start_str, vent_now_str)
    else:
        vent_start_str = (
            _hhmm(vent_before["timestamp"])
            if vent_before and vent_before.get("timestamp")
            else "—"
        )
        vent_now_str = (
            _hhmm(vent_after["timestamp"])
            if vent_after and vent_after.get("timestamp") and latest_vent_exists
            else "—"
        )
        vent_difference_time = "—"

    # Only climate-role sensors (temperature / humidity / temperature_humidity) appear here.
    vent_comparison_rows: List[Dict[str, Any]] = []
    vent_initial_rows: List[Dict[str, Any]] = []

    for s in active_sensors:
        sid = int(s["id"])
        name = s["name"]
        if _is_climate_display_sensor(s, include_street=False):
            for suffix, unit_label, kind, dec in (
                ("temp", t("unit.temp_c"), "temp", 1),
                ("humi", t("unit.rh_pct"), "rh", 1),
                ("a_humi", t("unit.ah_gm3"), "ah", 2),
            ):
                col = f"{suffix}_{sid}"
                before_val = vent_before.get(col) if vent_before else None
                now_val = vent_after.get(col) if vent_after else None
                diff_val = _diff_or_none(vent_after, vent_before, col)
                vent_comparison_rows.append(
                    {
                        "label": f"{name} {unit_label}",
                        "before": before_val,
                        "now": now_val,
                        "diff": diff_val,
                        "diff_class": _vent_class(diff_val, kind),
                        "decimals": dec,
                    }
                )

        if _is_climate_display_sensor(s, include_street=True):
            vent_initial_rows.append(
                {
                    "id": sid,
                    "name": name,
                    "sensor_or_calc": (
                        vent_before.get(f"sensor_or_calc_{sid}")
                        if vent_before
                        else None
                    ),
                    "temp": vent_before.get(f"temp_{sid}") if vent_before else None,
                    "humi": vent_before.get(f"humi_{sid}") if vent_before else None,
                    "a_humi": vent_before.get(f"a_humi_{sid}") if vent_before else None,
                    "dp": vent_before.get(f"dp_{sid}") if vent_before else None,
                }
            )

    before_humidity_difference = 0.0
    if vent_before:
        before_metrics = calculate_climate_metrics(
            sensor_data=vent_before,
            sys_settings=sys_settings,
            sensors=active_sensors,
            row_id=vent_before.get("id"),
            cache=False,
        )
        before_humidity_difference = before_metrics.get("humidity_difference", 0.0)

    if vent_active:
        btn_start_class, btn_stop_class = "btn-disabled", "btn-stop"
        btn_start_disabled, btn_stop_disabled = "disabled", ""
    else:
        btn_start_class, btn_stop_class = "btn-start", "btn-disabled"
        btn_start_disabled, btn_stop_disabled = "", "disabled"

    context = {
        "website_return_time": website_return_time,
        "btn_start_class": btn_start_class,
        "btn_stop_class": btn_stop_class,
        "btn_start_disabled": btn_start_disabled,
        "btn_stop_disabled": btn_stop_disabled,
        "vent_active": vent_active,
        "latest_vent_exists": latest_vent_exists,
        "card_title": card_title,
        "is_history_title": (not vent_active and latest_vent_exists),
        "vent_start_time": vent_start_str,
        "vent_now_time": vent_now_str,
        "vent_difference_time": vent_difference_time,
        "vent_comparison_rows": vent_comparison_rows,
        "vent_initial_rows": vent_initial_rows,
        "before_humidity_difference": before_humidity_difference,
    }

    return templates.TemplateResponse(
        request=request,
        name=get_template_path("ventilation.html", request),
        context=context,
    )


@router.post("/api/ventilation/start")
async def start_ventilation():
    """Start manual ventilation and temporarily shorten polling interval."""
    sys_settings = await get_settings_db()
    latest_vent_rows = await db.get(
        "ventilation_table", order_col="id", order_asc=False, limit=1, log_to_api=False
    )
    latest_vent = latest_vent_rows[0] if latest_vent_rows else None

    if not (latest_vent and latest_vent.get("status_ventilation")):
        latest_sensor_rows = await db.get(
            "table_sensor_data",
            order_col="id",
            order_asc=False,
            limit=1,
            log_to_api=False,
        )
        latest_sensor = latest_sensor_rows[0] if latest_sensor_rows else None
        if latest_sensor:
            await _cleanup_zero_or_stale_ventilation(keep_active_id=None)
            data_to_write = {
                "id": latest_sensor["id"],
                "status_ventilation": True,
                "stop_vent_plus": 0,
            }
            await db.upsert(
                "ventilation_table", [data_to_write], pk_col="id", log_to_api=False
            )
            api_log.info(
                f"Ventilation started: sensor_id={latest_sensor['id']}"
            )

            metrics = await get_cycle_climate_metrics_async(
                sensor_data=latest_sensor, sys_settings=sys_settings
            )
            vent_time_val = (metrics or {}).get("vent_time_val") or 0
            reduced_interval = max(int(vent_time_val / 3 * 60), 60)
            dto = SystemSettingsUpdate(
                interval_seconds=reduced_interval,
                previous_interval_in_seconds=sys_settings.interval_seconds,
            )
            await update_settings(update_dto=dto)

    return RedirectResponse(url="/ventilation", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/api/ventilation/stop")
async def stop_ventilation():
    """Stop manual ventilation, delete zero-length cycle if <1 poll elapsed, and restore interval."""
    sys_settings = await get_settings_db()
    latest_vent_rows = await db.get(
        "ventilation_table", order_col="id", order_asc=False, limit=1, log_to_api=False
    )
    latest_vent = latest_vent_rows[0] if latest_vent_rows else None
    if latest_vent and latest_vent.get("status_ventilation"):
        latest_sensor_rows = await db.get(
            "table_sensor_data",
            order_col="id",
            order_asc=False,
            limit=1,
            log_to_api=False,
        )
        latest_sensor = latest_sensor_rows[0] if latest_sensor_rows else None
        stop_vent_plus = (
            max(0, int(latest_sensor["id"]) - int(latest_vent["id"]))
            if latest_sensor
            else 0
        )

        if stop_vent_plus <= 0:
            await db.delete(
                "ventilation_table",
                pk=latest_vent["id"],
                pk_col="id",
                log_to_api=False,
            )
            api_log.info(
                f"Removed ventilation record (stop_vent_plus=0): id={latest_vent['id']}"
            )
        else:
            data_to_write = {
                "id": latest_vent["id"],
                "status_ventilation": False,
                "stop_vent_plus": stop_vent_plus,
            }
            await db.upsert(
                "ventilation_table", [data_to_write], pk_col="id", log_to_api=False
            )
            api_log.info(
                f"Ventilation stopped: start_id={latest_vent['id']}, "
                f"stop_id={latest_sensor['id']}, diff={stop_vent_plus}"
            )

        prev_interval = getattr(sys_settings, "previous_interval_in_seconds", None)
        if prev_interval:
            dto = SystemSettingsUpdate(interval_seconds=prev_interval)
            await update_settings(update_dto=dto)

    await _cleanup_zero_or_stale_ventilation(keep_active_id=None)
    return RedirectResponse(url="/ventilation", status_code=status.HTTP_303_SEE_OTHER)

