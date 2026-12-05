# app/routers/heating_router.py

import logging
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.core.db_settings import get_settings_db
from app.core.languages import t
from app.db import crud as db
from app.dependencies import (
    get_heating_controller,
    get_template_path,
    get_templates,
)
from app.services import branch_service
from app.services.climate_service import (
    calculate_climate_metrics,
    get_time_difference_str,
    safe_diff,
)
from app.services.heating_service import HeatingController

api_log = logging.getLogger("api_app.routers.heating")

router = APIRouter(
    tags=["Heating"],
)

_CLIMATE_ROLES = ("temperature", "humidity", "temperature_humidity")


def _get_diff_class(
    val: Optional[float], threshold: float, pos_green: bool = True
) -> str:
    """Return CSS delta class based on threshold and direction."""
    if val is None:
        return "text-gray"
    if pos_green:
        if val > threshold:
            return "text-green"
        if val < -threshold:
            return "text-red"
    else:
        if val < -threshold:
            return "text-green"
        if val > threshold:
            return "text-red"
    return "text-gray"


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


def _is_climate_display_sensor(sensor: Dict[str, Any], include_street: bool) -> bool:
    """Return True if sensor participates in heating comparison tables (excludes monitor)."""
    sid = int(sensor["id"])
    role = sensor.get("role")
    if sid == 1 or role == "street":
        return include_street
    return sid >= 2 and role in _CLIMATE_ROLES


def _select_main_temp_sensor_id(
    sensors: List[Dict[str, Any]],
    heating_row: Optional[Dict[str, Any]] = None,
) -> Optional[int]:
    """Select primary indoor temperature sensor id (heating_table.name_id_temp -> role fallback)."""
    indoor = [s for s in sensors if int(s["id"]) >= 2 and s.get("role") != "street"]
    indoor_ids = {int(s["id"]) for s in indoor}

    if heating_row and heating_row.get("name_id_temp") is not None:
        try:
            cfg_temp_id = int(heating_row["name_id_temp"])
            if cfg_temp_id in indoor_ids:
                return cfg_temp_id
        except (TypeError, ValueError):
            pass

    chosen = (
        next((s for s in indoor if s.get("role") == "temperature"), None)
        or next((s for s in indoor if s.get("role") == "temperature_humidity"), None)
        or next((s for s in indoor if int(s["id"]) == 2), None)
        or (indoor[0] if indoor else None)
    )
    return int(chosen["id"]) if chosen else None


async def _load_heating_context(
    branch_error_message: Optional[str] = None,
) -> Tuple[Optional[Dict[str, Any]], int]:
    """Build context dict for /heating; returns (context, website_return_time) or (None, return_time) on no data."""
    sys_settings = await get_settings_db()
    website_return_time = getattr(sys_settings, "website_return_time", 60)

    latest_heating_rows = await db.get(
        "heating_table", order_col="id", order_asc=False, limit=1, log_to_api=False
    )
    latest_heating_table = latest_heating_rows[0] if latest_heating_rows else {}
    minimum_temperature = latest_heating_table.get("temperature_start")
    maximum_temperature = latest_heating_table.get("temperature_stop")

    latest_sensor_rows = await db.get(
        "table_sensor_data", order_col="id", order_asc=False, limit=1, log_to_api=False
    )
    latest_sensor = dict(latest_sensor_rows[0]) if latest_sensor_rows else None

    branches = await branch_service.list_branches()
    branch_has_stats = await branch_service.get_branch_stats_flags()

    if not latest_sensor:
        return None, website_return_time

    active_sensors = await _load_active_sensors()
    main_temp_id = _select_main_temp_sensor_id(
        active_sensors, heating_row=latest_heating_table
    )
    now_temperature = (
        latest_sensor.get(f"temp_{main_temp_id}")
        if main_temp_id is not None
        else None
    )

    latest_heat = None
    try:
        latest_heat_rows = await db.get(
            "history_of_heating",
            order_col="id",
            order_asc=False,
            limit=1,
            log_to_api=False,
        )
        latest_heat = latest_heat_rows[0] if latest_heat_rows else None
    except Exception:
        pass

    latest_heat_exists = latest_heat is not None
    heat_before: Optional[Dict[str, Any]] = None
    heat_after: Optional[Dict[str, Any]] = None

    if latest_heat and bool(latest_heating_table.get("status_heating")):
        heat_active = True
        heat_before = await _load_sensor_row_by_id(latest_heat.get("id"))
        heat_after = latest_sensor
        card_title = t("heat.card_cycle")
    elif latest_heat:
        heat_active = False
        heat_start_id = latest_heat.get("id")
        stop_heat_plus = latest_heat.get("stop_heat_plus") or 0
        heat_stop_id = (
            (heat_start_id + stop_heat_plus) if heat_start_id is not None else None
        )
        heat_before = await _load_sensor_row_by_id(heat_start_id)
        heat_after = await _load_sensor_row_by_id(heat_stop_id)
        start_label = heat_before.get("timestamp") if heat_before else "—"
        card_title = t("heat.card_history", ts=start_label)
    else:
        heat_active = False
        heat_after = latest_sensor
        card_title = t("heat.card_never")

    if (
        heat_before
        and heat_after
        and heat_before.get("timestamp")
        and heat_after.get("timestamp")
    ):
        heat_start_str = _hhmm(heat_before["timestamp"])
        heat_now_str = _hhmm(heat_after["timestamp"])
        heat_difference_time = get_time_difference_str(heat_start_str, heat_now_str)
    else:
        heat_start_str = (
            _hhmm(heat_before["timestamp"])
            if heat_before and heat_before.get("timestamp")
            else "—"
        )
        heat_now_str = (
            _hhmm(heat_after["timestamp"])
            if heat_after and heat_after.get("timestamp") and latest_heat_exists
            else "—"
        )
        heat_difference_time = "—"

    heat_comparison_rows: List[Dict[str, Any]] = []
    heat_initial_rows: List[Dict[str, Any]] = []

    for s in active_sensors:
        sid = int(s["id"])
        name = s["name"]
        if _is_climate_display_sensor(s, include_street=False):
            for suffix, unit_label, threshold, pos_green, dec in (
                ("temp", t("unit.temp_c"), 0.1, True, 1),
                ("humi", t("unit.rh_pct"), 0.5, False, 1),
                ("a_humi", t("unit.ah_gm3"), 0.1, False, 2),
            ):
                col = f"{suffix}_{sid}"
                before_val = heat_before.get(col) if heat_before else None
                now_val = heat_after.get(col) if heat_after else None
                diff_val = _diff_or_none(heat_after, heat_before, col)
                heat_comparison_rows.append(
                    {
                        "label": f"{name} {unit_label}",
                        "before": before_val,
                        "now": now_val,
                        "diff": diff_val,
                        "diff_class": _get_diff_class(
                            diff_val, threshold, pos_green=pos_green
                        ),
                        "decimals": dec,
                    }
                )

        if _is_climate_display_sensor(s, include_street=True):
            heat_initial_rows.append(
                {
                    "id": sid,
                    "name": name,
                    "sensor_or_calc": (
                        heat_before.get(f"sensor_or_calc_{sid}")
                        if heat_before
                        else None
                    ),
                    "temp": heat_before.get(f"temp_{sid}") if heat_before else None,
                    "humi": heat_before.get(f"humi_{sid}") if heat_before else None,
                    "a_humi": heat_before.get(f"a_humi_{sid}") if heat_before else None,
                    "dp": heat_before.get(f"dp_{sid}") if heat_before else None,
                }
            )

    before_humidity_difference = 0.0
    if heat_before:
        before_metrics = calculate_climate_metrics(
            sensor_data=heat_before,
            sys_settings=sys_settings,
            sensors=active_sensors,
            row_id=heat_before.get("id"),
            cache=False,
            heating_row=latest_heating_table,
        )
        before_humidity_difference = before_metrics.get("humidity_difference", 0.0)

    if heat_active:
        btn_start_class, btn_stop_class = "btn-disabled", "btn-stop"
        btn_start_disabled, btn_stop_disabled = "disabled", ""
    else:
        btn_start_class, btn_stop_class = "btn-start", "btn-disabled"
        btn_start_disabled, btn_stop_disabled = "", "disabled"

    branch_names_by_id = {int(b["id"]): b["name"] for b in branches}
    cycle_branch_ids = branch_service.parse_active_branches_json(
        latest_heat.get("active_branches") if latest_heat else None
    )
    cycle_branch_names = [
        branch_names_by_id.get(bid, f"#{bid}") for bid in sorted(cycle_branch_ids)
    ]

    return (
        {
            "website_return_time": website_return_time,
            "minimum_temperature": minimum_temperature,
            "now_temperature": now_temperature,
            "maximum_temperature": maximum_temperature,
            "btn_start_class": btn_start_class,
            "btn_stop_class": btn_stop_class,
            "btn_start_disabled": btn_start_disabled,
            "btn_stop_disabled": btn_stop_disabled,
            "heat_active": heat_active,
            "latest_heat_exists": latest_heat_exists,
            "card_title": card_title,
            "is_history_title": (not heat_active and latest_heat_exists),
            "heat_start_time": heat_start_str,
            "heat_now_time": heat_now_str,
            "heat_difference_time": heat_difference_time,
            "heat_comparison_rows": heat_comparison_rows,
            "heat_initial_rows": heat_initial_rows,
            "before_humidity_difference": before_humidity_difference,
            "branches": branches,
            "branch_has_stats": branch_has_stats,
            "branch_error_message": branch_error_message,
            "cycle_branch_names": cycle_branch_names,
        },
        website_return_time,
    )


@router.get("/heating", response_class=HTMLResponse, summary="Heating control page")
async def get_heating_page(
    request: Request,
    templates: Jinja2Templates = Depends(get_templates),
) -> Any:
    """Render manual heating control page with active cycle, latest cycle history, and branches."""
    api_log.info("GET /heating -> opening heating page")
    context, website_return_time = await _load_heating_context()
    if context is None:
        return templates.TemplateResponse(
            request=request,
            name=get_template_path("no_data.html", request),
            context={"website_return_time": website_return_time},
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    return templates.TemplateResponse(
        request=request,
        name=get_template_path("heating.html", request),
        context=context,
    )


@router.post("/api/heating/start")
async def start_heating(
    heating_ctrl: HeatingController = Depends(get_heating_controller),
):
    """Start heating cycle manually via HeatingController."""
    api_log.info("POST /api/heating/start -> manual heating start")
    await heating_ctrl.start(is_automation=False)
    return RedirectResponse(url="/heating", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/api/heating/stop")
async def stop_heating(
    heating_ctrl: HeatingController = Depends(get_heating_controller),
):
    """Force stop heating cycle manually via HeatingController."""
    api_log.info("POST /api/heating/stop -> manual heating stop")
    await heating_ctrl.stop(is_automation=False, stop_forcibly=1)
    return RedirectResponse(url="/heating", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/api/heating/branches/add")
async def add_heating_branch(
    request: Request,
    templates: Jinja2Templates = Depends(get_templates),
) -> Any:
    """Create a new dynamic heating branch."""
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
        context, website_return_time = await _load_heating_context(
            branch_error_message=str(exc)
        )
        if context is None:
            return templates.TemplateResponse(
                request=request,
                name=get_template_path("no_data.html", request),
                context={"website_return_time": website_return_time},
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return templates.TemplateResponse(
            request=request,
            name=get_template_path("heating.html", request),
            context=context,
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    return RedirectResponse(url="/heating", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/api/heating/branches/{branch_id}/toggle")
async def toggle_heating_branch(
    branch_id: int,
    request: Request,
    templates: Jinja2Templates = Depends(get_templates),
) -> Any:
    """Toggle a heating branch active/inactive state."""
    try:
        await branch_service.toggle_branch(branch_id)
    except ValueError as exc:
        context, website_return_time = await _load_heating_context(
            branch_error_message=str(exc)
        )
        if context is None:
            return RedirectResponse(url="/heating", status_code=status.HTTP_303_SEE_OTHER)
        return templates.TemplateResponse(
            request=request,
            name=get_template_path("heating.html", request),
            context=context,
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    return RedirectResponse(url="/heating#branchesToggle", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/api/heating/branches/{branch_id}/update")
async def update_heating_branch(
    branch_id: int,
    request: Request,
    templates: Jinja2Templates = Depends(get_templates),
) -> Any:
    """Update a heating branch name and heat weight."""
    form_data = await request.form()
    name = str(form_data.get("name", "")).strip()
    raw_weight = str(form_data.get("heat_weight", "1.0")).strip() or "1.0"
    try:
        weight = float(raw_weight)
        await branch_service.update_branch(
            branch_id, name=name, heat_weight=weight
        )
    except ValueError as exc:
        context, _ = await _load_heating_context(branch_error_message=str(exc))
        if context is None:
            return RedirectResponse(url="/heating", status_code=status.HTTP_303_SEE_OTHER)
        return templates.TemplateResponse(
            request=request,
            name=get_template_path("heating.html", request),
            context=context,
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    return RedirectResponse(url="/heating", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/api/heating/branches/{branch_id}/delete")
async def delete_heating_branch(
    branch_id: int,
    request: Request,
    templates: Jinja2Templates = Depends(get_templates),
) -> Any:
    """Delete a heating branch ONLY if no accumulated history/stats exist."""
    try:
        await branch_service.delete_branch(branch_id)
    except ValueError as exc:
        context, website_return_time = await _load_heating_context(
            branch_error_message=str(exc)
        )
        if context is None:
            return templates.TemplateResponse(
                request=request,
                name=get_template_path("no_data.html", request),
                context={"website_return_time": website_return_time},
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return templates.TemplateResponse(
            request=request,
            name=get_template_path("heating.html", request),
            context=context,
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    return RedirectResponse(url="/heating", status_code=status.HTTP_303_SEE_OTHER)
