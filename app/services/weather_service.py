# app/services/weather_service.py

import asyncio
import json
import logging
import urllib.error
import urllib.request
from datetime import datetime
from typing import Any, Dict, Optional, Tuple

from app.core.config import WeatherProvider, settings
import app.db.crud as db
from app.services.climate_service import calculate_absolute_humidity

work_log = logging.getLogger("climat_app.weather_service")

_TS_FORMAT = "%Y-%m-%d %H:%M:%S"
# MET Norway requires a descriptive User-Agent with contact information. Replace with your own email.
_USER_AGENT = "ClimatApp/1.0 your@email.com"
_KEYLESS = (WeatherProvider.OPEN_METEO, WeatherProvider.MET_NO)


def _build_url(provider: WeatherProvider, key: str) -> Optional[str]:
    lat, lon = settings.location_lat, settings.location_lon
    if provider == WeatherProvider.OPENWEATHERMAP:
        return (
            f"https://api.openweathermap.org/data/2.5/weather?"
            f"lat={lat}&lon={lon}&appid={key}&units=metric"
        )
    if provider == WeatherProvider.TOMORROW:
        return f"https://api.tomorrow.io/v4/weather/realtime?location={lat},{lon}&apikey={key}"
    if provider == WeatherProvider.OPEN_METEO:
        return (
            f"https://api.open-meteo.com/v1/forecast?"
            f"latitude={lat}&longitude={lon}&current=temperature_2m,relative_humidity_2m"
        )
    if provider == WeatherProvider.MET_NO:
        # MET Norway rejects coordinates with more than 4 decimal places (HTTP 403).
        return f"https://api.met.no/weatherapi/locationforecast/2.0/compact?lat={lat:.4f}&lon={lon:.4f}"
    return None


def _extract(provider: WeatherProvider, data: Dict[str, Any]) -> Tuple[float, float]:
    """Return (temperature C, relative humidity %)."""
    if provider == WeatherProvider.OPENWEATHERMAP:
        return float(data["main"]["temp"]), float(data["main"]["humidity"])
    if provider == WeatherProvider.TOMORROW:
        v = data["data"]["values"]
        return float(v["temperature"]), float(v["humidity"])
    if provider == WeatherProvider.OPEN_METEO:
        c = data["current"]
        return float(c["temperature_2m"]), float(c["relative_humidity_2m"])
    d = data["properties"]["timeseries"][0]["data"]["instant"]["details"]
    return float(d["air_temperature"]), float(d["relative_humidity"])


def _http_get_json(url: str) -> Any:
    """Synchronous HTTP GET executed via asyncio.to_thread to keep the event loop non-blocking."""
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(req, timeout=10) as response:
        return json.loads(response.read().decode("utf-8"))


async def fetch_site_weather_data() -> Optional[Dict[str, float]]:
    """Fetch current weather data from the configured provider."""
    provider = settings.site_weather
    api_key = settings.active_weather_api_key
    key_str = api_key.get_secret_value() if api_key else ""

    if not key_str and provider not in _KEYLESS:
        work_log.warning(
            "Weather API key is not configured.",
            extra={"i18n_key": "log.weather_no_key"},
        )
        return None

    url = _build_url(provider, key_str)
    if url is None:
        work_log.warning(
            f"Unknown weather provider: {provider}",
            extra={
                "i18n_key": "log.weather_unknown_provider",
                "i18n_params": {"provider": provider},
            },
        )
        return None

    try:
        data = await asyncio.to_thread(_http_get_json, url)
        temp, humi = _extract(provider, data)
        return {"temp": round(temp, 1), "humi": round(humi, 1)}
    except urllib.error.URLError as e:
        work_log.error(
            f"[{provider.value}] Connection error: {e}",
            extra={
                "i18n_key": "log.weather_fetch_error",
                "i18n_params": {"provider": provider.value, "error": str(e)},
            },
        )
    except Exception as e:
        work_log.error(
            f"[{provider.value}] Error fetching weather data: {e}",
            extra={
                "i18n_key": "log.weather_fetch_error",
                "i18n_params": {"provider": provider.value, "error": str(e)},
            },
        )

    return None


async def fetch_or_cached_site_weather(
    timestamp: Optional[str] = None,
    cache_seconds: int = 240,
) -> Optional[Dict[str, Any]]:
    """
    Return site weather from recent weather_site_table cache if fresher than cache_seconds,
    otherwise fetch fresh data from the configured provider.
    """
    ts = timestamp or datetime.now().strftime(_TS_FORMAT)
    provider_name = settings.site_weather.value

    site_temp = site_humi = site_ah = None
    rows = await db.get("weather_site_table", order_col="id", limit=1)
    last = rows[0] if rows else None
    if last and last.get("name_site") == provider_name:
        try:
            age = (
                datetime.strptime(ts, _TS_FORMAT)
                - datetime.strptime(last["timestamp"], _TS_FORMAT)
            ).total_seconds()
            if 0 <= age < cache_seconds:
                site_temp = float(last["site_temp"])
                site_humi = float(last["site_humi"])
                site_ah = float(last["site_ah"])
        except (ValueError, TypeError, KeyError):
            pass

    from_cache = site_temp is not None
    if not from_cache:
        weather_data = await fetch_site_weather_data()
        if not weather_data:
            work_log.warning(
                f"Failed to retrieve weather data from {provider_name}.",
                extra={
                    "i18n_key": "log.weather_unavailable",
                    "i18n_params": {"provider": provider_name},
                },
            )
            return None
        site_temp = weather_data["temp"]
        site_humi = weather_data["humi"]
        site_ah = calculate_absolute_humidity(site_temp, site_humi)

    return {
        "timestamp": ts,
        "site_temp": site_temp,
        "site_humi": site_humi,
        "site_ah": site_ah,
        "name_site": provider_name,
        "from_cache": from_cache,
    }


async def get_virtual_street_reading(
    timestamp: Optional[str] = None,
    cache_seconds: int = 240,
) -> Optional[Dict[str, Any]]:
    """
    Build a sensor reading payload for virtual outdoor sensor #1 (Street, is_real=0)
    directly from the weather site data with sensor_or_calc=False.
    """
    payload = await fetch_or_cached_site_weather(
        timestamp=timestamp, cache_seconds=cache_seconds
    )
    if not payload:
        return None

    return {
        "temp": payload["site_temp"],
        "humi": payload["site_humi"],
        "voltage": 0.0,
        "sensor_or_calc": False,
        "weather_payload": payload,
    }


async def record_site_weather(
    timestamp: Optional[str] = None,
    row_id: Optional[int] = None,
    cache_seconds: int = 240,
    weather_payload: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Persist site weather into weather_site_table only after the corresponding
    table_sensor_data row (row_id) is confirmed to exist.
    Reuses cached data or pre-fetched weather_payload when provided.
    """
    if row_id is None:
        work_log.warning("row_id was not provided for recording site weather.")
        return None

    # Wait until the parent row exists in table_sensor_data (foreign key constraint).
    sensor_record_exists = False
    for _ in range(10):
        rows = await db.get("table_sensor_data", pk=row_id, pk_col="id")
        if rows:
            sensor_record_exists = True
            break
        await asyncio.sleep(0.5)

    if not sensor_record_exists:
        work_log.warning(
            f"Sensor record ID={row_id} not found in table_sensor_data. Site weather not saved."
        )
        return None

    ts = timestamp or datetime.now().strftime(_TS_FORMAT)
    payload = weather_payload or await fetch_or_cached_site_weather(
        timestamp=ts, cache_seconds=cache_seconds
    )
    if not payload:
        return None

    data_to_write = {
        "id": row_id,
        "timestamp": ts,
        "site_temp": payload["site_temp"],
        "site_humi": payload["site_humi"],
        "site_ah": payload["site_ah"],
        "name_site": payload["name_site"],
    }

    await db.upsert("weather_site_table", [data_to_write], pk_col="id")
    action = "Copied cached site data" if payload.get("from_cache") else "Recorded site data"
    work_log.info(
        f"[{payload['name_site']}] {action} ({ts}): "
        f"T={payload['site_temp']}C, RH={payload['site_humi']}%, AH={payload['site_ah']}g/m3"
    )
    return data_to_write
