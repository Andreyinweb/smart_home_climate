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
    get_relay_controller,
    get_heating_controller,
    get_programmer,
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
    sensors_router,
    settings_router,
)
from app.routers.sensors_router import ensure_street_sensor_sync, has_configured_sensors

from app.services.ble_service import fetch_all_ble_sensors
from app.services.climate_service import build_sensor_record, build_api_record
from app.services.header_service import refresh_header
from app.services import weather_service
from app.services import backup_service
from app.error_handlers import register_error_handlers

# Timeout for graceful heating shutdown on application exit (seconds).
SHUTDOWN_STOP_TIMEOUT = 10.0

_FIRST_START_ALLOWED_PATHS = ("/sensors", "/api/sensors/save", "/favicon.ico")


@asynccontextmanager
async def lifespan(app: FastAPI):
    work_log = logging.getLogger("climat_app.main")
    work_log.info("-" * 80)

    # Create controller singletons once for both the polling loop and shutdown handler.
    relay_ctrl = get_relay_controller()
    heating_ctrl = get_heating_controller(relay=relay_ctrl)
    programmer = get_programmer(heating_controller=heating_ctrl)

    # Ensure Street (id=1) exists if name_sensor is empty, then check for id >= 2.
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
        # Wait until at least one indoor sensor (id >= 2) is configured and start data initialized.
        await app.state.sensors_ready_event.wait()

        while True:
            try:
                timestamp_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

                sys_settings = await get_settings_db()
                latest = await db.get("table_sensor_data")
                now_id = (latest[0]["id"] + 1) if latest else 1
                logs_service.set_current_cycle_id(now_id)

                work_log.info("[Cycle] Polling BLE sensors...")
                ble_data = await asyncio.wait_for(
                    fetch_all_ble_sensors(sys_settings), timeout=180.0
                )

                if ble_data:
                    ble_data["timestamp"] = timestamp_str

                    if ble_data.get("street_temp") is None or not ble_data.get(
                        "sensor_or_calc_street", True
                    ):
                        c_temp, c_rh, c_flag = (
                            await weather_service.get_calculated_street_climate(
                                datetime.now().hour
                            )
                        )
                        ble_data["street_temp"] = c_temp
                        ble_data["street_humi"] = c_rh
                        ble_data["sensor_or_calc_street"] = c_flag

                    sensor_record = build_sensor_record(ble_data, sys_settings)
                    sensor_record["id"] = now_id
                    await db.upsert("table_sensor_data", [sensor_record])

                    api_record = build_api_record(sensor_record, now_id, sys_settings)
                    await db.upsert("api_table", [api_record])

                    asyncio.create_task(
                        weather_service.record_site_weather(timestamp_str, now_id)
                    )

                    work_log.info(
                        f"[Cycle] Data ID={now_id} written to table_sensor_data and api_table."
                    )

                    # Automatic heating control (errors propagate to the outer cycle handler).
                    # 1. Programmer evaluation
                    await programmer.evaluate()
                    # 2. Start/stop threshold check
                    await heating_ctrl.check_temperature(sensor_record["basement_temp"])
                    # 3. Safety min/max limits
                    await heating_ctrl.min_max_temperature(sensor_record)
                    # 4. Refresh header cache after programmer evaluation
                    await refresh_header()
                else:
                    work_log.warning("[Cycle] No data received from BLE sensors.")

                await relay_ctrl.verification_relay()

                coeff_rows = await db.get(
                    "hourly_coefficients_table",
                    pk=int(timestamp_str[11:13]),
                    pk_col="hour",
                )
                updated_at_str = coeff_rows[0].get("updated_at") if coeff_rows else None

                if not updated_at_str or not updated_at_str.startswith(
                    timestamp_str[:10]
                ):
                    await backup_service.create_backup_async(
                        settings.db_path,
                        settings.backup,
                        max_backups=100,
                        max_daily_backups=1,
                    )
                    if (
                        sys_settings.mode == "BASEMENT_STREET_FLOOR"
                        or sys_settings.mode == "BASEMENT_STREET"
                    ):
                        asyncio.create_task(
                            weather_service.calibrate_hourly_coefficients()
                        )

                if settings.app_env.value == "PREVIOUS":
                    work_log.warning(
                        "[Cycle] Running backup program copy. MODE: PREVIOUS"
                    )

            except asyncio.TimeoutError:
                work_log.error("[Cycle] BLE sensor polling timed out.")
            except asyncio.CancelledError:
                work_log.info("[Cycle] Stopped background BLE polling task.")
                break
            except Exception as e:
                work_log.error(
                    f"[Cycle] Error polling and processing data: {e}", exc_info=True
                )

            sys_settings = await get_settings_db()
            interval_settings = getattr(
                sys_settings, "interval_seconds", settings.interval_seconds
            )
            delta_time = round(
                (
                    datetime.now()
                    - datetime.strptime(timestamp_str, "%Y-%m-%d %H:%M:%S")
                ).total_seconds()
            )
            interval = (
                60
                if (interval_settings - delta_time) < 60
                else interval_settings - delta_time
            )
            work_log.info(
                f"[Cycle] Waiting until {datetime.now() + timedelta(seconds=interval):%H:%M:%S} (next BLE poll). DB interval {interval_settings}"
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

    # 1. Graceful heating shutdown (with DB and history logging).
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

    # 2. Failsafe: force relay off regardless of the result above.
    try:
        work_log.info("[Lifespan] Failsafe boiler relay turn off (stop_programm=1)...")
        await relay_ctrl.turn_off(stop_programm=1)
    except Exception as e:
        work_log.error(f"[Lifespan] Error during failsafe relay turn off: {e}")

    await backup_service.create_backup_async(
        settings.db_path, settings.backup, max_backups=100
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
    """Refresh header cache after POST requests to /api/* once sensors are configured."""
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
    """Redirect to /sensors on first start until at least one indoor sensor (id >= 2) exists."""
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
app.include_router(gas_router.router)
app.include_router(graphs_router.router)
app.include_router(settings_router.router)
app.include_router(sensors_router.router)
app.include_router(heating_router.router)
app.include_router(programmer_router.router)

if (
    settings.app_env == AppEnv.DEVELOPMENT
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
