# app/main.py

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
import logging
from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.core.config import AppEnv, settings
import app.services.logs_service as logs_service
import app.db.crud as db
from app.db.connection import get_db_connection
from app.dependencies import (
    get_heating_controller,
    get_programmer,
    get_ventilation_controller,
)
from app.core.db_start_config import init_db_start_data
from app.core.db_settings import get_settings_db
from app.routers import (
    dashboard_router,
    debug_router,
    gas_router,
    graphs_router,
    heating_router,
    programmer_router,
    sensor_links_router,
    sensor_manual_router,
    sensors_router,
    settings_router,
    ventilation_router,
    weather_router,
)
from app.routers.sensors_router import ensure_street_sensor_sync, has_configured_sensors

from app.services.ble_service import fetch_all_ble_sensors
from app.services.climate_service import (
    calculate_climate_metrics,
    calculate_poll_interval,
    invalidate_climate_cache,
)
from app.services.sensor_restore_service import (
    build_sensor_record,
    normalize_closed_sensor_gaps,
    run_daily_climate_maintenance,
)
from app.services.header_service import refresh_header
from app.services import weather_service
from app.services import backup_service
from app.error_handlers import register_error_handlers

SHUTDOWN_STOP_TIMEOUT = 10.0

_FIRST_START_ALLOWED_PATHS = ("/sensors", "/api/sensors/save", "/favicon.ico")


def _select_main_temp_sensor_id(sensors: list[dict]) -> int | None:
    indoor = [s for s in sensors if int(s["id"]) >= 2]
    chosen = (
        next((s for s in indoor if s.get("role") == "temperature"), None)
        or next((s for s in indoor if s.get("role") == "temperature_humidity"), None)
        or next((s for s in indoor if int(s["id"]) == 2), None)
        or (indoor[0] if indoor else None)
    )
    return int(chosen["id"]) if chosen else None


def _select_main_humi_sensor_id(
    sensors: list[dict], fallback_temp_id: int | None = None
) -> int | None:
    indoor = [s for s in sensors if int(s["id"]) >= 2]
    chosen = (
        next((s for s in indoor if s.get("role") == "humidity"), None)
        or next((s for s in indoor if s.get("role") == "temperature_humidity"), None)
    )
    if chosen is not None:
        return int(chosen["id"])
    return fallback_temp_id


@asynccontextmanager
async def lifespan(app: FastAPI):
    work_log = logging.getLogger("climat_app.main")
    work_log.info("-" * 80)

    heating_ctrl = get_heating_controller()
    programmer = get_programmer(heating_controller=heating_ctrl)
    ventilation_ctrl = get_ventilation_controller()

    ensure_street_sensor_sync()
    sensors_ready = await has_configured_sensors()
    app.state.sensors_ready = sensors_ready
    app.state.sensors_ready_event = asyncio.Event()

    if sensors_ready:
        app.state.sensors_ready_event.set()
        await init_db_start_data()
        await refresh_header()

        startup_message = (
            f"Starting Smart Home Climate API  app_env={settings.app_env.value}  "
            f"site_weather={settings.site_weather.value}"
        )
    else:
        startup_message = (
            f"Starting Smart Home Climate API in initial sensor setup mode  "
            f"app_env={settings.app_env.value}  site_weather={settings.site_weather.value}"
        )

    work_log.info(startup_message)
    print(startup_message)

    async def ble_polling_loop():
        await app.state.sensors_ready_event.wait()
        last_daily_calc_date: str | None = None

        while True:
            timestamp_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            try:
                sys_settings = await get_settings_db()
                latest = await db.get("table_sensor_data")
                now_id = (latest[0]["id"] + 1) if latest else 1
                logs_service.set_current_cycle_id(now_id)

                if settings.app_env == AppEnv.DEMO:
                    work_log.warning(
                        "[Cycle] Программа в демо режиме: датчики не считываются, реле котла не включается.",
                        extra={"i18n_key": "log.cycle_demo_mode"},
                    )

                active_sensors = await db.get(
                    "name_sensor",
                    where={"enabled": 1},
                    order_col="sort_order",
                    order_asc=True,
                )
                active_sensors.sort(
                    key=lambda r: (int(r.get("sort_order", 0) or 0), int(r["id"]))
                )

                work_log.info("[Cycle] Polling BLE sensors...")
                ble_data = {}
                poll_timeout = float(
                    getattr(
                        sys_settings,
                        "previous_interval_in_seconds",
                        settings.previous_interval_in_seconds,
                    )
                    or settings.previous_interval_in_seconds
                )
                try:
                    ble_data = await asyncio.wait_for(
                        fetch_all_ble_sensors(ble_data, sys_settings, sensors=active_sensors),
                        timeout=poll_timeout,
                    )
                except asyncio.TimeoutError:
                    pass

                has_physical_sensors = any(
                    bool(s.get("is_real", 0)) for s in active_sensors
                )
                street_sensor = next(
                    (
                        s
                        for s in active_sensors
                        if int(s["id"]) == 1 or s.get("role") == "street"
                    ),
                    None,
                )
                street_is_virtual = bool(
                    street_sensor and not bool(street_sensor.get("is_real", 1))
                )

                if ble_data or not has_physical_sensors:
                    raw_sensor_data = dict(ble_data)
                    weather_payload = None

                    if street_is_virtual:
                        street_reading = await weather_service.get_virtual_street_reading(
                            timestamp=timestamp_str
                        )
                        if street_reading:
                            weather_payload = street_reading.get("weather_payload")
                            raw_sensor_data[int(street_sensor["id"])] = street_reading

                    sensor_record = await asyncio.to_thread(
                        build_sensor_record, raw_sensor_data, timestamp_str
                    )
                    sensor_record["id"] = now_id
                    await db.upsert("table_sensor_data", [sensor_record])

                    await asyncio.to_thread(
                        normalize_closed_sensor_gaps,
                        now_id,
                        sensor_record,
                        active_sensors,
                    )

                    invalidate_climate_cache()
                    await asyncio.to_thread(
                        calculate_climate_metrics,
                        sensor_record,
                        sys_settings,
                        active_sensors,
                        now_id,
                    )

                    asyncio.create_task(
                        weather_service.record_site_weather(
                            timestamp=timestamp_str,
                            row_id=now_id,
                            weather_payload=weather_payload,
                        )
                    )

                    work_log.info(
                        f"[Cycle] Data ID={now_id} written to table_sensor_data."
                    )

                    temp_id = _select_main_temp_sensor_id(active_sensors)
                    humi_id = _select_main_humi_sensor_id(
                        active_sensors, fallback_temp_id=temp_id
                    )
                    main_temp = (
                        sensor_record.get(f"temp_{temp_id}")
                        if temp_id is not None
                        else None
                    )
                    main_humi = (
                        sensor_record.get(f"humi_{humi_id}")
                        if humi_id is not None
                        else None
                    )
                    humi_prog_enabled = bool(
                        getattr(sys_settings, "humidity_programmer", False)
                    )

                    try:
                        await programmer.evaluate()
                        if main_temp is not None:
                            await heating_ctrl.check_temperature(
                                main_temp,
                                humidity=main_humi,
                                humidity_programmer=humi_prog_enabled,
                            )
                        await heating_ctrl.min_max_temperature(
                            sensor_record, temp_sensor_id=temp_id
                        )
                    finally:
                        await refresh_header()
                else:
                    work_log.warning(
                        "[Cycle] No data received from BLE sensors.",
                        extra={"i18n_key": "log.cycle_no_ble_data"},
                    )

                await heating_ctrl.verification_relay()

                today_str = timestamp_str[:10]
                backup_interval = getattr(sys_settings, "backup_interval", "day")
                backup_max_count = getattr(
                    sys_settings, "backup_max_count", backup_service.MIN_BACKUPS
                )
                await backup_service.create_scheduled_backup_async(
                    settings.db_path,
                    settings.backup,
                    interval=backup_interval,
                    max_backups=backup_max_count,
                )

                if last_daily_calc_date != today_str:
                    await run_daily_climate_maintenance()
                    last_daily_calc_date = today_str

                if settings.app_env.value == "PREVIOUS":
                    work_log.warning(
                        "[Cycle] Running backup program copy. MODE: PREVIOUS",
                        extra={"i18n_key": "log.cycle_previous_mode"},
                    )

            except asyncio.TimeoutError:
                work_log.error(
                    "[Cycle] BLE sensor polling timed out.",
                    extra={"i18n_key": "log.cycle_ble_timeout"},
                )
            except asyncio.CancelledError:
                work_log.info("[Cycle] Stopped background BLE polling task.")
                break
            except Exception as e:
                work_log.error(
                    f"[Cycle] Error polling and processing data: {e}",
                    exc_info=True,
                    extra={
                        "i18n_key": "log.cycle_error",
                        "i18n_params": {"error": str(e)},
                    },
                )

            sys_settings = await get_settings_db()
            interval_settings = getattr(
                sys_settings, "interval_seconds", settings.interval_seconds
            )
            cycle_started_at = datetime.strptime(timestamp_str, "%Y-%m-%d %H:%M:%S")
            now_dt = datetime.now()
            interval = calculate_poll_interval(
                interval_settings,
                cycle_started_at=cycle_started_at,
                now=now_dt,
            )
            work_log.info(
                f"[Cycle] Waiting until {now_dt + timedelta(seconds=interval):%H:%M:%S} (next BLE poll). DB interval {interval_settings}"
            )
            await asyncio.sleep(interval)

    polling_task = asyncio.create_task(ble_polling_loop())

    yield

    work_log.info("Stopping Smart Home Climate API")
    polling_task.cancel()
    try:
        await polling_task
    except asyncio.CancelledError:
        pass

    try:
        work_log.info(
            "[Lifespan] Stopping ventilation via ventilation_ctrl.stop (reason=shutdown)..."
        )
        vent_stop_result = await asyncio.wait_for(
            ventilation_ctrl.stop(programmer=programmer, reason="shutdown"),
            timeout=SHUTDOWN_STOP_TIMEOUT,
        )
        work_log.info(
            f"[Lifespan] ventilation_ctrl.stop result: {vent_stop_result} "
            "(True=stopped, False=skipped, None=busy)"
        )
    except Exception as e:
        work_log.error(f"[Lifespan] Error during graceful ventilation shutdown: {e}")

    try:
        work_log.info(
            "[Lifespan] Stopping heating via heating_ctrl.stop (stop_forcibly=1)..."
        )
        stop_result = await asyncio.wait_for(
            heating_ctrl.stop(is_automation=False, stop_forcibly=1),
            timeout=SHUTDOWN_STOP_TIMEOUT,
        )
        work_log.info(
            f"[Lifespan] heating_ctrl.stop result: {stop_result} (True=stopped, False=skipped/failed, None=busy)"
        )
    except Exception as e:
        work_log.error(f"[Lifespan] Error during graceful heating shutdown: {e}")

    try:
        work_log.info("[Lifespan] Failsafe boiler relay turn off (stop_programm=1)...")
        await heating_ctrl.relay_turn_off(stop_programm=1)
    except Exception as e:
        work_log.error(f"[Lifespan] Error during failsafe relay turn off: {e}")

    shutdown_max_backups = backup_service.MIN_BACKUPS
    try:
        shutdown_settings = await get_settings_db()
        if shutdown_settings is not None:
            shutdown_max_backups = shutdown_settings.backup_max_count
    except Exception as e:
        work_log.error(f"[Lifespan] Failed to read backup settings on shutdown: {e}")

    await backup_service.create_backup_async(
        settings.db_path, settings.backup, max_backups=shutdown_max_backups
    )

    def _truncate_wal():
        try:
            with get_db_connection() as conn:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        except Exception as e:
            work_log.error(f"Error truncating WAL journal: {e}")

    await asyncio.to_thread(_truncate_wal)


app = FastAPI(
    title="Smart Home Climate API",
    description="Climate control server",
    lifespan=lifespan,
)


@app.middleware("http")
async def refresh_header_after_post(request: Request, call_next):
    response = await call_next(request)
    if (
        request.method == "POST"
        and request.url.path.startswith("/api/")
        and getattr(request.app.state, "sensors_ready", False)
    ):
        await refresh_header()
    return response


@app.middleware("http")
async def require_sensor_setup(request: Request, call_next):
    if not getattr(request.app.state, "sensors_ready", False):
        path = request.url.path
        if not (
            path in _FIRST_START_ALLOWED_PATHS
            or path.startswith("/static/")
            or path.startswith("/api/sensors/")
        ):
            return RedirectResponse(url="/sensors", status_code=303)
    return await call_next(request)


register_error_handlers(app)
app.mount("/static", StaticFiles(directory="static"), name="static")
app.include_router(dashboard_router.router)
app.include_router(ventilation_router.router)
app.include_router(gas_router.router)
app.include_router(graphs_router.router)
app.include_router(settings_router.router)
app.include_router(sensors_router.router)
app.include_router(sensor_links_router.router)
app.include_router(sensor_manual_router.router)
app.include_router(heating_router.router)
app.include_router(programmer_router.router)
app.include_router(weather_router.router)

if (
    settings.app_env == AppEnv.DEMO
    or settings.app_env == AppEnv.DEVELOPMENT
    or settings.app_env == AppEnv.PREVIOUS
    or settings.app_env == AppEnv.STAGING
):
    app.include_router(debug_router.router)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host=settings.server_host,
        port=settings.server_port,
        reload=False,
    )
