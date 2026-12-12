# app/routers/ventilation_router.py

import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.core.db_settings import get_settings_db, update_settings
from app.core.languages import t
from app.db import crud as db
from app.dependencies import (
    get_heating_controller,
    get_programmer,
    get_template_path,
    get_templates,
)
from app.schemas.settings_schema import SystemSettingsUpdate
from app.services.climate_service import (
    get_cycle_climate_metrics_async,
    get_time_difference_str,
    safe_diff,
)
from app.services.header_service import refresh_header
from app.services.heating_service import HeatingController
from app.services.programmer_service import Programmer

api_log = logging.getLogger("api_app.routers.ventilation")

router = APIRouter(tags=["Ventilation"])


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


def _is_street_sensor(sensor: Dict[str, Any]) -> bool:
    """Return True if sensor represents outdoor/street readings."""
    return int(sensor["id"]) == 1 or sensor.get("role") == "street"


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
        vent_active = True
        vent_before = await _load_sensor_row_by_id(latest_vent.get("id"))
        vent_after = latest_sensor
        card_title = t("vent.card_cycle")
    elif latest_vent:
        vent_active = False
        start_id = latest_vent.get("id")
        stop_plus = latest_vent.get("stop_vent_plus") or 0
        stop_id = (start_id + stop_plus) if start_id is not None else None
        vent_before = await _load_sensor_row_by_id(start_id)
        vent_after = await _load_sensor_row_by_id(stop_id)
        start_label = vent_before.get("timestamp") if vent_before else "—"
        card_title = t("vent.card_history", ts=start_label)
    else:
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

    ordered_sensors = sorted(
        active_sensors,
        key=lambda s: (
            0 if _is_street_sensor(s) else 1,
            int(s.get("sort_order", 0) or 0),
            int(s["id"]),
        ),
    )

    vent_sensor_rows: List[Dict[str, Any]] = []

    for s in ordered_sensors:
        sid = int(s["id"])
        t_col, h_col, ah_col = f"temp_{sid}", f"humi_{sid}", f"a_humi_{sid}"

        t_before = vent_before.get(t_col) if vent_before else None
        h_before = vent_before.get(h_col) if vent_before else None
        ah_before = vent_before.get(ah_col) if vent_before else None

        t_now = vent_after.get(t_col) if vent_after else None
        h_now = vent_after.get(h_col) if vent_after else None
        ah_now = vent_after.get(ah_col) if vent_after else None

        t_diff = _diff_or_none(vent_after, vent_before, t_col)
        h_diff = _diff_or_none(vent_after, vent_before, h_col)
        ah_diff = _diff_or_none(vent_after, vent_before, ah_col)

        vent_sensor_rows.append(
            {
                "id": sid,
                "name": s["name"],
                "sensor_or_calc": (
                    vent_after.get(f"sensor_or_calc_{sid}") if vent_after else None
                ),
                "start": {
                    "temp": t_before,
                    "humi": h_before,
                    "a_humi": ah_before,
                },
                "now": {
                    "temp": t_now,
                    "humi": h_now,
                    "a_humi": ah_now,
                },
                "diff": {
                    "temp": t_diff,
                    "temp_class": _vent_class(t_diff, "temp"),
                    "humi": h_diff,
                    "humi_class": _vent_class(h_diff, "rh"),
                    "a_humi": ah_diff,
                    "a_humi_class": _vent_class(ah_diff, "ah"),
                },
            }
        )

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
        "vent_sensor_rows": vent_sensor_rows,
    }

    return templates.TemplateResponse(
        request=request,
        name=get_template_path("ventilation.html", request),
        context=context,
    )


@router.post("/api/ventilation/start")
async def start_ventilation(
    heating_ctrl: HeatingController = Depends(get_heating_controller),
    programmer: Programmer = Depends(get_programmer),
):
    """
    Start manual ventilation: temporarily drop programmer target to minimum_temperature
    for 2 hours (saving prior mode in ventilation_table), stop boiler immediately,
    and temporarily shorten polling interval.
    """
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

            min_temp = float(getattr(sys_settings, "minimum_temperature", 10.0) or 10.0)
            prog_snapshot = await programmer.start_ventilation_override(
                min_temp=min_temp, duration_hours=2
            )

            data_to_write = {
                "id": latest_sensor["id"],
                "status_ventilation": True,
                "stop_vent_plus": 0,
                **prog_snapshot,
            }
            await db.upsert(
                "ventilation_table", [data_to_write], pk_col="id", log_to_api=False
            )
            api_log.info(
                f"Ventilation started: sensor_id={latest_sensor['id']}, "
                f"prev_mode={prog_snapshot.get('prev_programmer_mode')}"
            )

            await heating_ctrl.stop(is_automation=True, stop_forcibly=1)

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
            await refresh_header()

    return RedirectResponse(url="/ventilation", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/api/ventilation/stop")
async def stop_ventilation(
    programmer: Programmer = Depends(get_programmer),
):
    """
    Stop manual ventilation, restore previous programmer mode (if still inside 2h override),
    delete zero-length cycle if <1 poll elapsed, and restore polling interval.
    """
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

        prev_mode = latest_vent.get("prev_programmer_mode")
        prev_temp = latest_vent.get("prev_temporarily")
        prev_time = latest_vent.get("prev_temporarily_time")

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

        await programmer.restore_after_ventilation(
            prev_mode=prev_mode,
            prev_temporarily=prev_temp,
            prev_temporarily_time=prev_time,
        )

        prev_interval = getattr(sys_settings, "previous_interval_in_seconds", None)
        if prev_interval:
            dto = SystemSettingsUpdate(interval_seconds=prev_interval)
            await update_settings(update_dto=dto)
        await refresh_header()

    await _cleanup_zero_or_stale_ventilation(keep_active_id=None)
    return RedirectResponse(url="/ventilation", status_code=status.HTTP_303_SEE_OTHER)
# app/routers/ventilation_router.py

import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.core.db_settings import get_settings_db, update_settings
from app.core.languages import t
from app.db import crud as db
from app.dependencies import (
    get_heating_controller,
    get_programmer,
    get_template_path,
    get_templates,
)
from app.schemas.settings_schema import SystemSettingsUpdate
from app.services.climate_service import (
    get_cycle_climate_metrics_async,
    get_time_difference_str,
    safe_diff,
)
from app.services.header_service import refresh_header
from app.services.heating_service import HeatingController
from app.services.programmer_service import Programmer

api_log = logging.getLogger("api_app.routers.ventilation")

router = APIRouter(tags=["Ventilation"])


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


def _is_street_sensor(sensor: Dict[str, Any]) -> bool:
    """Return True if sensor represents outdoor/street readings."""
    return int(sensor["id"]) == 1 or sensor.get("role") == "street"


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
        vent_active = True
        vent_before = await _load_sensor_row_by_id(latest_vent.get("id"))
        vent_after = latest_sensor
        card_title = t("vent.card_cycle")
    elif latest_vent:
        vent_active = False
        start_id = latest_vent.get("id")
        stop_plus = latest_vent.get("stop_vent_plus") or 0
        stop_id = (start_id + stop_plus) if start_id is not None else None
        vent_before = await _load_sensor_row_by_id(start_id)
        vent_after = await _load_sensor_row_by_id(stop_id)
        start_label = vent_before.get("timestamp") if vent_before else "—"
        card_title = t("vent.card_history", ts=start_label)
    else:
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

    ordered_sensors = sorted(
        active_sensors,
        key=lambda s: (
            0 if _is_street_sensor(s) else 1,
            int(s.get("sort_order", 0) or 0),
            int(s["id"]),
        ),
    )

    vent_sensor_rows: List[Dict[str, Any]] = []

    for s in ordered_sensors:
        sid = int(s["id"])
        t_col, h_col, ah_col = f"temp_{sid}", f"humi_{sid}", f"a_humi_{sid}"

        t_before = vent_before.get(t_col) if vent_before else None
        h_before = vent_before.get(h_col) if vent_before else None
        ah_before = vent_before.get(ah_col) if vent_before else None

        t_now = vent_after.get(t_col) if vent_after else None
        h_now = vent_after.get(h_col) if vent_after else None
        ah_now = vent_after.get(ah_col) if vent_after else None

        t_diff = _diff_or_none(vent_after, vent_before, t_col)
        h_diff = _diff_or_none(vent_after, vent_before, h_col)
        ah_diff = _diff_or_none(vent_after, vent_before, ah_col)

        vent_sensor_rows.append(
            {
                "id": sid,
                "name": s["name"],
                "sensor_or_calc": (
                    vent_after.get(f"sensor_or_calc_{sid}") if vent_after else None
                ),
                "start": {
                    "temp": t_before,
                    "humi": h_before,
                    "a_humi": ah_before,
                },
                "now": {
                    "temp": t_now,
                    "humi": h_now,
                    "a_humi": ah_now,
                },
                "diff": {
                    "temp": t_diff,
                    "temp_class": _vent_class(t_diff, "temp"),
                    "humi": h_diff,
                    "humi_class": _vent_class(h_diff, "rh"),
                    "a_humi": ah_diff,
                    "a_humi_class": _vent_class(ah_diff, "ah"),
                },
            }
        )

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
        "vent_sensor_rows": vent_sensor_rows,
    }

    return templates.TemplateResponse(
        request=request,
        name=get_template_path("ventilation.html", request),
        context=context,
    )


@router.post("/api/ventilation/start")
async def start_ventilation(
    heating_ctrl: HeatingController = Depends(get_heating_controller),
    programmer: Programmer = Depends(get_programmer),
):
    """
    Start manual ventilation: temporarily drop programmer target to minimum_temperature
    for 2 hours (saving prior mode in ventilation_table), stop boiler immediately,
    and temporarily shorten polling interval.
    """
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

            min_temp = float(getattr(sys_settings, "minimum_temperature", 10.0) or 10.0)
            prog_snapshot = await programmer.start_ventilation_override(
                min_temp=min_temp, duration_hours=2
            )

            data_to_write = {
                "id": latest_sensor["id"],
                "status_ventilation": True,
                "stop_vent_plus": 0,
                **prog_snapshot,
            }
            await db.upsert(
                "ventilation_table", [data_to_write], pk_col="id", log_to_api=False
            )
            api_log.info(
                f"Ventilation started: sensor_id={latest_sensor['id']}, "
                f"prev_mode={prog_snapshot.get('prev_programmer_mode')}"
            )

            await heating_ctrl.stop(is_automation=True, stop_forcibly=1)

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
            await refresh_header()

    return RedirectResponse(url="/ventilation", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/api/ventilation/stop")
async def stop_ventilation(
    programmer: Programmer = Depends(get_programmer),
):
    """
    Stop manual ventilation, restore previous programmer mode (if still inside 2h override),
    delete zero-length cycle if <1 poll elapsed, and restore polling interval.
    """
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

        prev_mode = latest_vent.get("prev_programmer_mode")
        prev_temp = latest_vent.get("prev_temporarily")
        prev_time = latest_vent.get("prev_temporarily_time")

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

        await programmer.restore_after_ventilation(
            prev_mode=prev_mode,
            prev_temporarily=prev_temp,
            prev_temporarily_time=prev_time,
        )

        prev_interval = getattr(sys_settings, "previous_interval_in_seconds", None)
        if prev_interval:
            dto = SystemSettingsUpdate(interval_seconds=prev_interval)
            await update_settings(update_dto=dto)
        await refresh_header()

    await _cleanup_zero_or_stale_ventilation(keep_active_id=None)
    return RedirectResponse(url="/ventilation", status_code=status.HTTP_303_SEE_OTHER)
