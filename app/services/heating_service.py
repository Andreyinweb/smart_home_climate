# app/services/heating_service.py

import asyncio
from datetime import datetime
import logging
import shutil
import subprocess
from typing import Any, Dict, List, Optional

# TODO: импорт AppEnv для заглушки реле в режиме демо — режим демо
from app.core.config import AppEnv, settings
from app.core.db_settings import get_settings_db
import app.db.crud as db
from app.services.branch_service import get_active_branches_json_sync

logger = logging.getLogger("climat_app.heating_controller")


class RelayError(Exception):
    """Base exception for boiler relay control."""


class RelayDependencyError(RelayError):
    """Raised when the system 'usbrelay' utility is missing."""


class RelayConfigError(RelayError):
    """Raised when relay configuration is invalid or missing."""


class RelayExecutionError(RelayError):
    """Raised when a 'usbrelay' command fails or times out."""


class RelayParseError(RelayError):
    """Raised when 'usbrelay' output cannot be parsed."""


class HeatingController:
    """
    Controls boiler heating logic and physical USB relay state via 'usbrelay'.

    Provides async locking, NO/NC inversion, USB retry handling, minimum on/off
    short-cycling protection via relay_table, and DB-vs-hardware synchronization.
    """

    def __init__(
        self,
        relay_id: Optional[str] = None,
        inverted: Optional[bool] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> None:
        # TODO: пропуск проверки usbrelay и инициализация заглушки реле — режим демо
        if not self._is_demo_mode():
            self._check_dependency()
        self.relay_id: str = (relay_id or settings.relay_id or "").strip()
        if not self.relay_id and not self._is_demo_mode():
            raise RelayConfigError(
                "Relay identifier (RELAY_ID) is not configured in settings or environment."
            )

        self.inverted: bool = settings.relay_inverted if inverted is None else inverted
        self.timeout: float = settings.relay_timeout if timeout is None else timeout
        self.max_retries: int = (
            settings.relay_max_retries if max_retries is None else max_retries
        )
        self._lock = asyncio.Lock()
        # TODO: состояние заглушки реле в памяти для режима демо — режим демо
        self._demo_relay_state: bool = False

    # TODO: проверка режима демо для реле отопления — режим демо
    @staticmethod
    def _is_demo_mode() -> bool:
        return settings.app_env == AppEnv.DEMO

    @staticmethod
    def _check_dependency() -> None:
        if shutil.which("usbrelay") is None:
            raise RelayDependencyError(
                "Utility 'usbrelay' was not found in system PATH. "
                "Install it with: sudo apt install usbrelay"
            )

    def _to_physical(self, state: bool) -> int:
        return (0 if state else 1) if self.inverted else (1 if state else 0)

    def _to_logical(self, physical_val: int) -> bool:
        return physical_val == 0 if self.inverted else physical_val == 1

    def _exec_usbrelay_sync(self, args: list[str]) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["usbrelay", *args],
            capture_output=True,
            text=True,
            timeout=self.timeout,
            check=False,
        )

    async def get_relay_state(self) -> bool:
        # TODO: заглушка чтения состояния реле отопления — режим демо
        if self._is_demo_mode():
            return self._demo_relay_state

        try:
            result = await asyncio.to_thread(self._exec_usbrelay_sync, [])
        except subprocess.TimeoutExpired as e:
            logger.error(
                f"[get_relay_state] Relay read timed out (timeout={self.timeout}s)."
            )
            raise RelayExecutionError(f"Relay read timed out: {e}") from e
        except Exception as e:
            logger.error(f"[get_relay_state] Error running usbrelay: {e}")
            raise RelayExecutionError(f"Error calling usbrelay: {e}") from e

        if result.returncode != 0:
            raise RelayExecutionError(
                f"'usbrelay' exited with code {result.returncode}: {result.stderr.strip()}"
            )

        stdout_str = result.stdout.strip()
        target_prefix = f"{self.relay_id}="
        for raw_line in stdout_str.splitlines():
            line = raw_line.strip()
            if line.startswith(target_prefix):
                val_str = line[len(target_prefix) :].strip()
                if val_str in ("0", "1"):
                    return self._to_logical(int(val_str))
                raise RelayParseError(
                    f"Invalid relay value in line '{line}'. Expected 0 or 1."
                )

        raise RelayParseError(
            f"Relay ID '{self.relay_id}' not found in usbrelay output:\n{stdout_str}"
        )

    async def set_relay_state(self, state: bool) -> bool:
        # TODO: заглушка переключения реле котла для отопления — режим демо
        if self._is_demo_mode():
            self._demo_relay_state = bool(state)
            logger.info(
                f"[set_relay_state] [DEMO] Boiler relay stub: state={self._demo_relay_state} (relay not switched)."
            )
            return True

        physical_val = self._to_physical(state)
        arg = f"{self.relay_id}={physical_val}"
        last_exc: Optional[Exception] = None

        for attempt in range(1, self.max_retries + 1):
            try:
                logger.debug(
                    f"[set_relay_state] Attempt {attempt}/{self.max_retries}: "
                    f"state={state} (physical={physical_val})"
                )
                result = await asyncio.to_thread(self._exec_usbrelay_sync, [arg])
                if result.returncode == 0:
                    actual_state = await self.get_relay_state()
                    if actual_state == state:
                        logger.info(
                            f"[set_relay_state] Relay '{self.relay_id}' set to {state}."
                        )
                        return True
                    logger.warning(
                        f"[set_relay_state] Attempt {attempt}: sent state={state}, "
                        f"physical readback returned {actual_state}."
                    )
                else:
                    logger.warning(
                        f"[set_relay_state] Attempt {attempt}: usbrelay exited with code "
                        f"{result.returncode}: {result.stderr.strip()}"
                    )
            except (
                subprocess.TimeoutExpired,
                RelayExecutionError,
                RelayParseError,
            ) as e:
                last_exc = e
                logger.warning(
                    f"[set_relay_state] USB failure on attempt {attempt}/{self.max_retries}: {e}"
                )

            if attempt < self.max_retries:
                await asyncio.sleep(0.5 * attempt)

        msg = (
            f"Failed to set relay '{self.relay_id}' to state={state} "
            f"after {self.max_retries} attempts."
        )
        logger.error(f"[set_relay_state] {msg}")
        if last_exc:
            raise RelayExecutionError(msg) from last_exc
        raise RelayExecutionError(msg)

    async def _relay_turn_on(self, min_off_interval: int = 180) -> bool:
        rows = await db.get("relay_table", pk=1, pk_col="id", log_to_api=False)
        record = rows[0] if rows else None
        now = datetime.now()
        now_str = now.strftime("%Y-%m-%d %H:%M:%S")

        if record and record.get("timestamp_stop"):
            try:
                last_stop = datetime.strptime(
                    record["timestamp_stop"], "%Y-%m-%d %H:%M:%S"
                )
                elapsed = (now - last_stop).total_seconds()
                if elapsed < min_off_interval:
                    remaining = int(min_off_interval - elapsed)
                    logger.warning(
                        f"[_relay_turn_on] Turn-on blocked: {int(elapsed)}s elapsed "
                        f"(min off {min_off_interval}s, retry in {remaining}s).",
                        extra={
                            "i18n_key": "log.relay_cooldown_on",
                            "i18n_params": {
                                "elapsed": int(elapsed),
                                "min_sec": min_off_interval,
                                "remaining": remaining,
                            },
                        },
                    )
                    return False
            except ValueError as e:
                logger.error(
                    f"[_relay_turn_on] Invalid timestamp_stop format "
                    f"'{record.get('timestamp_stop')}': {e}"
                )

        if await self.set_relay_state(True):
            relay_data = {
                "id": 1,
                "timestamp_start": now_str,
                "timestamp_stop": record.get("timestamp_stop") if record else None,
            }
            await db.upsert("relay_table", [relay_data], pk_col="id", log_to_api=False)
            logger.info(
                f"[_relay_turn_on] Recorded start in relay_table (id=1): timestamp_start={now_str}"
            )
            return True
        return False

    async def relay_turn_off(
        self, stop_programm: int = 0, min_on_interval: int = 180
    ) -> bool:
        now = datetime.now()
        now_str = now.strftime("%Y-%m-%d %H:%M:%S")
        rows = await db.get("relay_table", pk=1, pk_col="id", log_to_api=False)
        record = rows[0] if rows else None

        if stop_programm == 0 and record and record.get("timestamp_start"):
            try:
                last_start = datetime.strptime(
                    record["timestamp_start"], "%Y-%m-%d %H:%M:%S"
                )
                elapsed = (now - last_start).total_seconds()
                if elapsed < min_on_interval:
                    remaining = int(min_on_interval - elapsed)
                    logger.warning(
                        f"[relay_turn_off] Turn-off blocked: {int(elapsed)}s elapsed "
                        f"(min on {min_on_interval}s, retry in {remaining}s).",
                        extra={
                            "i18n_key": "log.relay_cooldown_off",
                            "i18n_params": {
                                "elapsed": int(elapsed),
                                "min_sec": min_on_interval,
                                "remaining": remaining,
                            },
                        },
                    )
                    return False
            except ValueError as e:
                logger.error(
                    f"[relay_turn_off] Invalid timestamp_start format "
                    f"'{record.get('timestamp_start')}': {e}"
                )

        success = await self.set_relay_state(False)
        if success or stop_programm != 0:
            relay_data = {
                "id": 1,
                "timestamp_start": record.get("timestamp_start") if record else None,
                "timestamp_stop": now_str,
            }
            await db.upsert("relay_table", [relay_data], pk_col="id", log_to_api=False)
            logger.info(
                f"[relay_turn_off] Recorded stop in relay_table (id=1): "
                f"timestamp_stop={now_str} (stop_programm={stop_programm})"
            )
            return True
        return False

    async def verification_relay(self) -> None:
        async with self._lock:
            try:
                rows = await db.get(
                    "heating_table",
                    order_col="id",
                    order_asc=False,
                    limit=1,
                    log_to_api=False,
                )
                latest_heat = rows[0] if rows else None
                target_status = (
                    bool(latest_heat.get("status_heating")) if latest_heat else False
                )

                actual_state = await self.get_relay_state()
                if actual_state != target_status:
                    logger.warning(
                        f"[verification_relay] Relay mismatch: DB status_heating={target_status}, "
                        f"physical relay={actual_state}. Synchronizing...",
                        extra={
                            "i18n_key": "log.relay_mismatch",
                            "i18n_params": {
                                "db_state": target_status,
                                "actual_state": actual_state,
                            },
                        },
                    )
                    if target_status:
                        await self._relay_turn_on()
                        if await self.get_relay_state():
                            logger.info(
                                f"[verification_relay] Relay synchronized to status_heating={target_status}."
                            )
                    else:
                        await self.relay_turn_off()
                        if not await self.get_relay_state():
                            logger.info(
                                f"[verification_relay] Relay synchronized to status_heating={target_status}."
                            )
            except Exception as e:
                logger.error(
                    f"[verification_relay] Error verifying boiler relay state: {e}",
                    extra={
                        "i18n_key": "log.relay_verify_error",
                        "i18n_params": {"error": str(e)},
                    },
                )

    @staticmethod
    async def _resolve_main_temp_sensor_id() -> Optional[int]:
        sensors = await db.get(
            "name_sensor",
            where={"enabled": 1},
            order_col="sort_order",
            order_asc=True,
            log_to_api=False,
        )
        sensors.sort(key=lambda r: (int(r.get("sort_order", 0) or 0), int(r["id"])))
        indoor = [s for s in sensors if int(s["id"]) >= 2]
        chosen = (
            next((s for s in indoor if s.get("role") == "temperature"), None)
            or next(
                (s for s in indoor if s.get("role") == "temperature_humidity"), None
            )
            or next((s for s in indoor if int(s["id"]) == 2), None)
            or (indoor[0] if indoor else None)
        )
        return int(chosen["id"]) if chosen else None

    @staticmethod
    async def _is_ventilation_active() -> bool:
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
    async def _cleanup_zero_or_stale_history(
        keep_active_id: Optional[int] = None,
    ) -> None:
        recent_rows = await db.get(
            "history_of_heating",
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
            stop_plus = int(row.get("stop_heat_plus") or 0)
            is_open = bool(row.get("status_heating"))
            if stop_plus <= 0 and (not is_open or int(rid) != keep_active_id):
                bad_ids.append(int(rid))

        if bad_ids:
            await db.delete(
                "history_of_heating",
                pk=bad_ids,
                pk_col="id",
                log_to_api=False,
            )
            logger.info(
                f"[_cleanup_zero_or_stale_history] Removed zero/stale heating rows: {bad_ids}"
            )

    async def start(self, is_automation: bool = False) -> Optional[bool]:
        """Start heating cycle (manual or automatic) and record active branches."""
        if self._lock.locked():
            logger.warning(
                "[start] Operation already in progress. Request rejected.",
                extra={"i18n_key": "log.heat_busy"},
            )
            return None

        async with self._lock:
            rows_heating = await db.get(
                "heating_table",
                order_col="id",
                order_asc=False,
                limit=1,
                log_to_api=False,
            )
            latest_on = rows_heating[0] if rows_heating else None
            if latest_on and bool(latest_on.get("status_heating")):
                logger.info("[start] Heating is already running. Start skipped.")
                return False

            rows_sensor = await db.get(
                "table_sensor_data",
                order_col="id",
                order_asc=False,
                limit=1,
                log_to_api=False,
            )
            latest_sensor = rows_sensor[0] if rows_sensor else None
            if not latest_sensor or "id" not in latest_sensor:
                logger.warning(
                    "[start] No valid data in table_sensor_data. Heating start cancelled.",
                    extra={"i18n_key": "log.heat_no_sensor_data"},
                )
                return False

            turn_on_ok = await self._relay_turn_on()
            relay_state = await self.get_relay_state()
            if not turn_on_ok or not relay_state:
                logger.error(
                    "[start] Relay turn-on failed or blocked: turn_on=%s, get_relay_state=%s. DB write cancelled.",
                    turn_on_ok,
                    relay_state,
                    extra={"i18n_key": "log.heat_relay_on_failed"},
                )
                return False

            await self._cleanup_zero_or_stale_history(keep_active_id=None)
            active_branches_json = await asyncio.to_thread(get_active_branches_json_sync)

            await db.upsert(
                "heating_table",
                [{"id": 1, "status_heating": True}],
                pk_col="id",
                log_to_api=False,
            )
            await db.upsert(
                "history_of_heating",
                [
                    {
                        "id": latest_sensor["id"],
                        "status_heating": True,
                        "stop_heat_plus": 0,
                        "automation_start": is_automation,
                        "automation_stop": False,
                        "active_branches": active_branches_json,
                    }
                ],
                pk_col="id",
                log_to_api=False,
            )

            logger.info(
                f"[start] Heating cycle started in DB: sensor_id={latest_sensor['id']}, active_branches={active_branches_json}"
            )
            return True

    async def stop(
        self, is_automation: bool = False, stop_forcibly: int = 0
    ) -> Optional[bool]:
        """Stop heating cycle and preserve recorded active_branches in history_of_heating."""
        if self._lock.locked():
            logger.warning(
                "[stop] Operation already in progress. Request rejected.",
                extra={"i18n_key": "log.heat_busy"},
            )
            return None

        async with self._lock:
            rows_heating = await db.get(
                "heating_table",
                order_col="id",
                order_asc=False,
                limit=1,
                log_to_api=False,
            )
            latest_off = rows_heating[0] if rows_heating else None
            if not latest_off or not bool(latest_off.get("status_heating")):
                await self._cleanup_zero_or_stale_history(keep_active_id=None)
                logger.info("[stop] Heating is already off. Stop skipped.")
                return False

            rows_history = await db.get(
                "history_of_heating",
                where={"status_heating": True},
                order_col="id",
                order_asc=False,
                limit=1,
                log_to_api=False,
            )
            latest_heat = rows_history[0] if rows_history else None
            if not latest_heat:
                logger.warning(
                    "[stop] Start record not found in history_of_heating.",
                    extra={"i18n_key": "log.heat_no_history"},
                )
                turn_off_ok = await self.relay_turn_off(stop_programm=stop_forcibly)
                relay_state = await self.get_relay_state()
                if (not turn_off_ok or relay_state) and stop_forcibly == 0:
                    return False
                await db.upsert(
                    "heating_table",
                    [{"id": 1, "status_heating": False}],
                    pk_col="id",
                    log_to_api=False,
                )
                await self._cleanup_zero_or_stale_history(keep_active_id=None)
                return True

            rows_sensor = await db.get(
                "table_sensor_data",
                order_col="id",
                order_asc=False,
                limit=1,
                log_to_api=False,
            )
            latest_sensor = rows_sensor[0] if rows_sensor else None
            current_sensor_id = (
                latest_sensor["id"]
                if (latest_sensor and "id" in latest_sensor)
                else latest_heat["id"]
            )
            heat_start_id = latest_heat["id"]
            stop_heat_plus = max(0, int(current_sensor_id) - int(heat_start_id))

            turn_off_ok = await self.relay_turn_off(stop_programm=stop_forcibly)
            relay_state = await self.get_relay_state()
            if (not turn_off_ok or relay_state) and stop_forcibly == 0:
                logger.error(
                    "[stop] Relay turn-off failed or blocked: turn_off=%s, get_relay_state=%s. DB write cancelled.",
                    turn_off_ok,
                    relay_state,
                    extra={"i18n_key": "log.heat_relay_off_failed"},
                )
                return False

            await db.upsert(
                "heating_table",
                [{"id": 1, "status_heating": False}],
                pk_col="id",
                log_to_api=False,
            )

            if stop_heat_plus <= 0:
                await db.delete(
                    "history_of_heating",
                    pk=heat_start_id,
                    pk_col="id",
                    log_to_api=False,
                )
                logger.info(
                    f"[stop] Deleted zero-length heating cycle (stop_heat_plus=0): id={heat_start_id}"
                )
            else:
                current_branches_json = await asyncio.to_thread(
                    get_active_branches_json_sync
                )
                await db.upsert(
                    "history_of_heating",
                    [
                        {
                            "id": heat_start_id,
                            "status_heating": False,
                            "stop_heat_plus": stop_heat_plus,
                            "automation_start": bool(
                                latest_heat.get("automation_start", False)
                            ),
                            "automation_stop": is_automation,
                            "active_branches": current_branches_json,
                        }
                    ],
                    pk_col="id",
                    log_to_api=False,
                )
                logger.info(
                    f"[stop] Heating stop recorded: start_id={heat_start_id}, "
                    f"current_id={current_sensor_id}, diff={stop_heat_plus}"
                )

            await self._cleanup_zero_or_stale_history(keep_active_id=None)
            return True

    async def check_temperature(
        self,
        temperature: float,
        humidity: Optional[float] = None,
        humidity_programmer: Optional[bool] = None,
    ) -> Optional[bool]:
        rows_heating = await db.get(
            "heating_table",
            order_col="id",
            order_asc=False,
            limit=1,
            log_to_api=False,
        )
        latest_heating = rows_heating[0] if rows_heating else None
        if (
            not latest_heating
            or latest_heating.get("temperature_start") is None
            or latest_heating.get("temperature_stop") is None
        ):
            logger.warning(
                "[check_temperature] Missing thresholds in heating_table.",
                extra={"i18n_key": "log.heat_missing_thresholds"},
            )
            return False

        sys_settings = await get_settings_db()
        if humidity_programmer is None:
            humidity_programmer = bool(getattr(sys_settings, "humidity_programmer", False))
        maximum_temperature = getattr(sys_settings, "maximum_temperature", None)

        minimum_temperature = latest_heating["temperature_start"]
        stop_temperature = latest_heating["temperature_stop"]
        humidity_min = latest_heating.get("humidity_min")
        humidity_max = latest_heating.get("humidity_max")
        is_active = bool(latest_heating.get("status_heating"))

        if maximum_temperature is not None and temperature >= float(maximum_temperature):
            return False

        need_heat_by_temp = temperature <= minimum_temperature
        need_heat_by_humi = bool(
            humidity_programmer
            and humidity is not None
            and humidity_max is not None
            and humidity >= float(humidity_max)
        )

        if not is_active:
            if need_heat_by_temp or need_heat_by_humi:
                if await self._is_ventilation_active():
                    logger.warning(
                        "[check_temperature] Auto-starting heating while ventilation is active (e.g. 2h override expired).",
                        extra={"i18n_key": "log.heat_during_ventilation"},
                    )
                if need_heat_by_temp:
                    logger.info(
                        f"[check_temperature] Temperature {temperature}°C <= {minimum_temperature}°C. Auto-starting heating."
                    )
                else:
                    logger.info(
                        f"[check_temperature] Humidity {humidity}% >= {humidity_max}%. Auto-starting heating for dehumidification."
                    )
                res = await self.start(is_automation=True)
                return res if res is not None else False
            return False

        temp_satisfied = temperature >= stop_temperature
        if not humidity_programmer or humidity is None:
            humi_satisfied = True
        elif humidity_min is not None:
            humi_satisfied = humidity <= float(humidity_min)
        elif humidity_max is not None:
            humi_satisfied = humidity <= float(humidity_max) - 2.0
        else:
            humi_satisfied = True

        if temp_satisfied and humi_satisfied:
            logger.info(
                f"[check_temperature] Temperature {temperature}°C >= {stop_temperature}°C "
                f"(humidity={humidity}% / min={humidity_min}%). Auto-stopping heating."
            )
            res = await self.stop(is_automation=True)
            return res if res is not None else False

        if temp_satisfied and not humi_satisfied:
            logger.debug(
                f"[check_temperature] Temperature {temperature}°C >= {stop_temperature}°C, "
                f"holding heating ON until humidity {humidity}% <= {humidity_min}%."
            )

        return False

    async def min_max_temperature(
        self,
        sensor_record: Dict[str, Any],
        temp_sensor_id: Optional[int] = None,
    ) -> None:
        if not sensor_record:
            return

        sid = temp_sensor_id
        if sid is None:
            sid = await self._resolve_main_temp_sensor_id()
        if sid is None:
            return

        current_temp = sensor_record.get(f"temp_{sid}")
        if current_temp is None:
            return

        sys_settings = await get_settings_db()
        minimum_temperature = getattr(sys_settings, "minimum_temperature", None)
        maximum_temperature = getattr(sys_settings, "maximum_temperature", None)

        rows_heating = await db.get(
            "heating_table",
            order_col="id",
            order_asc=False,
            limit=1,
            log_to_api=False,
        )
        latest_heat = rows_heating[0] if rows_heating else None
        is_heating_active = bool(latest_heat and latest_heat.get("status_heating"))

        if not is_heating_active:
            if minimum_temperature is not None and current_temp <= minimum_temperature:
                if await self._is_ventilation_active():
                    logger.warning(
                        "[min_max_temperature] Emergency heating start while ventilation is active!",
                        extra={"i18n_key": "log.heat_during_ventilation"},
                    )
                logger.warning(
                    f"[min_max_temperature] Critical low temperature ({current_temp}°C <= {minimum_temperature}°C). Emergency heating start.",
                    extra={
                        "i18n_key": "log.heat_emergency_min",
                        "i18n_params": {
                            "temp": current_temp,
                            "limit": minimum_temperature,
                        },
                    },
                )
                await self.start(is_automation=True)
        else:
            if maximum_temperature is not None and current_temp >= maximum_temperature:
                logger.warning(
                    f"[min_max_temperature] Critical high temperature ({current_temp}°C >= {maximum_temperature}°C). Emergency heating stop.",
                    extra={
                        "i18n_key": "log.heat_emergency_max",
                        "i18n_params": {
                            "temp": current_temp,
                            "limit": maximum_temperature,
                        },
                    },
                )
                await self.stop(is_automation=True)
