# app/services/ble_service.py

import asyncio
import logging
import random
import struct
from typing import Any, Dict, List, Optional, Tuple

from bleak import BleakClient

# TODO: импорт AppEnv для генератора температуры и влажности — режим демо
from app.core.config import AppEnv, settings
from app.core.db_settings import get_settings_db
from app.db import crud
from app.schemas.settings_schema import SystemSettings

work_log = logging.getLogger("climat_app.ble_service")

# Real-time measurement characteristic UUID for Xiaomi LYWSD03MMC
REALTIME_DATA_CHAR = "ebe0ccc1-7a0a-4b0c-8a1a-6ff2997da3a6"


# TODO: включение генератора температуры и влажности для режима демо — режим демо
def fake_sensor_data(sensor_key: str = "default") -> Dict[str, float]:
    """Generate realistic indoor temperature, humidity, and voltage values in DEMO mode."""
    t_min, t_max = 17.5, 22.8  # temperature, C
    h_min, h_max = 58.0, 72.0  # relative humidity, %
    v_min, v_max = 2.90, 3.00  # battery voltage, V
    drift = 0.25  # random walk step (fraction of range)
    pull = 0.30  # mean reversion pull toward midpoint

    states = fake_sensor_data.__dict__.setdefault("states", {})
    st = states.setdefault(
        str(sensor_key or "default"),
        [(t_min + t_max) / 2.0, (h_min + h_max) / 2.0],
    )
    for i, (lo, hi) in enumerate(((t_min, t_max), (h_min, h_max))):
        st[i] = min(
            hi,
            max(
                lo,
                st[i]
                + ((lo + hi) / 2.0 - st[i]) * pull
                + random.gauss(0, (hi - lo) * drift),
            ),
        )
    return {
        "temp": round(st[0], 1),
        "humi": float(round(st[1])),
        "voltage": round(random.uniform(v_min, v_max), 3),
    }


def _parse_xiaomi_packet(
    data: bytes,
) -> Tuple[Optional[float], Optional[float], Optional[float]]:
    """
    Parse 5-byte Xiaomi LYWSD03MMC notification packet (temperature, humidity, battery voltage).

    Packet layout:
    - Bytes 0-1: Temperature (signed short, x100, little-endian)
    - Byte 2: Relative humidity (unsigned char)
    - Bytes 3-4: Battery voltage (unsigned short, mV, x1000, little-endian)
    """
    if len(data) >= 5:
        try:
            temp = struct.unpack("<h", data[0:2])[0] / 100.0
            humi = float(data[2])
            voltage = struct.unpack("<H", data[3:5])[0] / 1000.0
            return round(temp, 1), round(humi, 1), round(voltage, 3)
        except Exception as e:
            work_log.debug(f"Failed to unpack BLE packet: {e}")
            return None, None, None
    return None, None, None


async def read_single_sensor(
    mac_address: str,
    connection_timeout: Optional[float] = None,
    read_timeout: float = 10.0,
) -> Dict[str, float]:
    """
    Connect to a BLE sensor by MAC address and read current climate values.
    Uses connection_timeout from settings_table when not explicitly provided.

    Returns:
        Dict with keys 'temp', 'humi', and 'voltage'.
    """
    # TODO: в режиме демо датчики не считываются, используется генератор — режим демо
    if settings.app_env == AppEnv.DEMO:
        return fake_sensor_data(mac_address)

    if connection_timeout is None:
        sys_settings = await get_settings_db()
        connection_timeout = float(
            getattr(sys_settings, "connection_timeout", settings.connection_timeout)
            or settings.connection_timeout
        )

    data_received = asyncio.Event()
    result: Dict[str, float] = {}
    mac = str(mac_address).strip()

    def notification_handler(_, data: bytes) -> None:
        temp, humi, voltage = _parse_xiaomi_packet(data)
        if temp is not None:
            result["temp"] = temp
            result["humi"] = humi
            result["voltage"] = voltage
            data_received.set()

    async with BleakClient(mac, timeout=connection_timeout) as client:
        if not client.is_connected:
            raise ConnectionError("BLE connection was not established")

        await client.start_notify(REALTIME_DATA_CHAR, notification_handler)
        try:
            await asyncio.wait_for(data_received.wait(), timeout=read_timeout)
        finally:
            await client.stop_notify(REALTIME_DATA_CHAR)

    return result


async def fetch_all_ble_sensors(
    all_data,
    sys_settings: Optional[SystemSettings] = None,
    sensors: Optional[List[Dict[str, Any]]] = None,
) -> Dict[int, Dict[str, Any]]:
    """
    Poll all active physical BLE sensors from name_sensor (enabled=1, is_real=1).

    Returns:
        Dict keyed by sensor_id: {sensor_id: {"temp": ..., "humi": ..., "voltage": ...}}.
    """
    if sensors is None:
        sensors = await crud.get(
            "name_sensor",
            where={"enabled": 1, "is_real": 1},
            order_col="sort_order",
            order_asc=True,
        )
    else:
        sensors = [
            s
            for s in sensors
            if bool(s.get("enabled", 1)) and bool(s.get("is_real", 0))
        ]

    sensors = sorted(
        sensors, key=lambda r: (int(r.get("sort_order", 0) or 0), int(r["id"]))
    )
    max_retries = int(getattr(sys_settings, "max_retries", 5) or 5)
    conn_timeout = (
        float(
            getattr(sys_settings, "connection_timeout", settings.connection_timeout)
            or settings.connection_timeout
        )
        if sys_settings is not None
        else None
    )

    successful_labels: List[str] = []

    # TODO: поддержка опроса с генератором без реального MAC и задержек — режим демо
    is_demo_mode = settings.app_env == AppEnv.DEMO

    for sensor in sensors:
        sensor_id = int(sensor["id"])
        sensor_name = str(sensor.get("name") or f"id={sensor_id}")
        mac = str(sensor.get("mac") or "").strip()

        if not mac and not is_demo_mode:
            work_log.warning(
                f"[{sensor_name} (#{sensor_id})] Physical sensor has no MAC address configured.",
                extra={
                    "i18n_key": "log.ble_no_mac",
                    "i18n_params": {"name": sensor_name, "id": sensor_id},
                },
            )
            continue

        effective_mac = mac or f"DEMO_{sensor_id}"
        data: Dict[str, float] = {}
        retries = 0

        while "temp" not in data and retries < max_retries:
            retries += 1
            try:
                data = await read_single_sensor(
                    effective_mac, connection_timeout=conn_timeout
                )
            except Exception as e:
                err_msg = str(e).strip() or type(e).__name__
                work_log.debug(
                    f"[{sensor_name} (#{sensor_id})] Attempt {retries}/{max_retries} failed: {err_msg}"
                )
                await asyncio.sleep(1)

        if data and "temp" in data and "humi" in data:
            all_data[sensor_id] = {
                "temp": data["temp"],
                "humi": data["humi"],
                "voltage": data.get("voltage", 0.0),
                "sensor_or_calc": True,
            }
            successful_labels.append(f"{sensor_name}(#{sensor_id})")
            work_log.debug(
                f"[{sensor_name} (#{sensor_id})] T={data['temp']}C, H={data['humi']}%, "
                f"V={data.get('voltage', 0.0)}V (attempt {retries})"
            )
        else:
            work_log.error(
                f"[{sensor_name} (#{sensor_id})] Failed to read BLE data after {retries} attempts.",
                extra={
                    "i18n_key": "log.ble_read_failed",
                    "i18n_params": {"name": sensor_name, "id": sensor_id, "retries": retries},
                },
            )

        if not is_demo_mode:
            await asyncio.sleep(1)

    if successful_labels:
        work_log.info(f"BLE sensors polled [{', '.join(successful_labels)}].")
    elif sensors:
        work_log.error(
            "Failed to receive data from any physical BLE sensor.",
            extra={"i18n_key": "log.ble_all_failed"},
        )
    else:
        work_log.info("No active physical BLE sensors configured in name_sensor.")

    return all_data
