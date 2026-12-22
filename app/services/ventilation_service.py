# app/services/ventilation_service.py

import asyncio
import logging
from typing import List, Optional

from app.core.db_settings import get_settings_db, update_settings
import app.db.crud as db
from app.schemas.settings_schema import SystemSettingsUpdate
from app.services.climate_service import get_cycle_climate_metrics_async
from app.services.heating_service import HeatingController
from app.services.programmer_service import Programmer

logger = logging.getLogger("climat_app.ventilation_controller")


class VentilationController:
    """
    Controls manual ventilation cycle state in ventilation_table.

    Provides async locking, programmer override snapshot/restore, polling interval
    reduction during ventilation, forced boiler stop on start, and cleanup of
    zero-length or stale open records.
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()

    @staticmethod
    async def is_active() -> bool:
        """Return True when the latest ventilation_table entry marks ventilation active."""
        try:
            rows = await db.get(
                "ventilation_table",
                order_col="id",
                order_asc=False,
                limit=1,
                log_to_api=False,
            )
            return bool(rows and rows[0].get("status_ventilation"))
        except Exception:
            return False

    @staticmethod
    async def cleanup_zero_or_stale(keep_active_id: Optional[int] = None) -> None:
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
            logger.info(
                f"[cleanup_zero_or_stale] Removed zero/stale ventilation rows: {bad_ids}"
            )

    async def start(
        self,
        heating_ctrl: HeatingController,
        programmer: Programmer,
        duration_hours: int = 2,
    ) -> Optional[bool]:
        """
        Start ventilation: drop programmer target to minimum_temperature + 1°C for duration_hours
        (to avoid conflicting with the heating service minimum temperature check),
        record start row in ventilation_table, force-stop heating, and shorten polling interval.

        Returns True if started, False if skipped, or None if another operation holds the lock.
        """
        if self._lock.locked():
            logger.warning("[start] Operation already in progress. Request rejected.")
            return None

        async with self._lock:
            latest_vent_rows = await db.get(
                "ventilation_table",
                order_col="id",
                order_asc=False,
                limit=1,
                log_to_api=False,
            )
            latest_vent = latest_vent_rows[0] if latest_vent_rows else None
            if latest_vent and latest_vent.get("status_ventilation"):
                logger.info("[start] Ventilation is already active. Start skipped.")
                return False

            latest_sensor_rows = await db.get(
                "table_sensor_data",
                order_col="id",
                order_asc=False,
                limit=1,
                log_to_api=False,
            )
            latest_sensor = latest_sensor_rows[0] if latest_sensor_rows else None
            if not latest_sensor or "id" not in latest_sensor:
                logger.warning(
                    "[start] No valid data in table_sensor_data. Ventilation start cancelled."
                )
                return False

            await self.cleanup_zero_or_stale(keep_active_id=None)

            sys_settings = await get_settings_db()
            min_temp = float(getattr(sys_settings, "minimum_temperature", 10.0) or 10.0)
            override_temp = min_temp + 1.0
            prog_snapshot = await programmer.start_ventilation_override(
                min_temp=override_temp,
                duration_hours=duration_hours,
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
            logger.info(
                f"[start] Ventilation started: sensor_id={latest_sensor['id']}, "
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
            return True

    async def stop(
        self,
        programmer: Programmer,
        reason: str = "manual",
    ) -> Optional[bool]:
        """
        Stop ventilation, delete zero-length cycle (stop_vent_plus <= 0) or close active row,
        restore previous programmer mode (if still inside override), restore polling interval,
        and clean up stale open rows.

        During shutdown (reason='shutdown'), waits for the lock instead of rejecting the call.
        Returns True if stopped, False if already inactive, or None if busy.
        """
        if reason != "shutdown" and self._lock.locked():
            logger.warning(
                f"[stop] Operation already in progress. Request rejected (reason={reason})."
            )
            return None

        async with self._lock:
            sys_settings = await get_settings_db()
            latest_vent_rows = await db.get(
                "ventilation_table",
                order_col="id",
                order_asc=False,
                limit=1,
                log_to_api=False,
            )
            latest_vent = latest_vent_rows[0] if latest_vent_rows else None

            if not (latest_vent and latest_vent.get("status_ventilation")):
                await self.cleanup_zero_or_stale(keep_active_id=None)
                logger.info(
                    f"[stop] Ventilation is already off (reason={reason}). Stop skipped."
                )
                return False

            latest_sensor_rows = await db.get(
                "table_sensor_data",
                order_col="id",
                order_asc=False,
                limit=1,
                log_to_api=False,
            )
            latest_sensor = latest_sensor_rows[0] if latest_sensor_rows else None
            current_sensor_id = (
                int(latest_sensor["id"])
                if (latest_sensor and "id" in latest_sensor)
                else int(latest_vent["id"])
            )
            stop_vent_plus = max(0, current_sensor_id - int(latest_vent["id"]))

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
                logger.info(
                    f"[stop] Removed zero-length ventilation record (stop_vent_plus=0, "
                    f"reason={reason}): id={latest_vent['id']}"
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
                logger.info(
                    f"[stop] Ventilation stopped (reason={reason}): "
                    f"start_id={latest_vent['id']}, stop_id={current_sensor_id}, "
                    f"diff={stop_vent_plus}"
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

            await self.cleanup_zero_or_stale(keep_active_id=None)
            return True
