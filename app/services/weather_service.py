# app/services/weather_service.py

import asyncio
import calendar
from datetime import datetime, timedelta
import json
import logging
import sqlite3
import time
from typing import Any, Dict, List, Optional, Tuple
import urllib.error
import urllib.request

from app.core.config import WeatherProvider, settings
from app.core.languages import t
import app.db.crud as db
from app.db.connection import get_db_connection
from app.services.climate_service import (
    calculate_absolute_humidity,
    calculate_dew_point,
)
from app.services.graph_service import (
    _pick_target_sensor_id,
    extract_event_spans,
    get_table_columns_sync,
    resolve_date_range,
)

work_log = logging.getLogger("climat_app.weather_service")
api_log = logging.getLogger("api_app.weather_service")

_TS_FORMAT = "%Y-%m-%d %H:%M:%S"
_DATE_FORMAT = "%Y-%m-%d"
# MET Norway requires a descriptive User-Agent with contact information. Replace with your own email.
_USER_AGENT = "ClimatApp/1.0 your@email.com"
_KEYLESS = (WeatherProvider.OPEN_METEO, WeatherProvider.MET_NO)

ALL_WEATHER_PROVIDERS: Tuple[WeatherProvider, ...] = (
    WeatherProvider.OPEN_METEO,
    WeatherProvider.MET_NO,
    WeatherProvider.OPENWEATHERMAP,
    WeatherProvider.TOMORROW,
)

_FORECAST_CACHE_TTL = 1800  # 30 minutes on-demand forecast cache
_forecast_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}

ALLOWED_STEPS = ("5m", "15m", "1h", "1d")


def normalize_provider(raw: Optional[str]) -> Optional[WeatherProvider]:
    """Normalize provider string into WeatherProvider enum or None."""
    if not raw:
        return None
    val = str(raw).strip().upper()
    for p in WeatherProvider:
        if p.value == val:
            return p
    return None


def provider_requires_key(provider: WeatherProvider) -> bool:
    return provider not in _KEYLESS


def provider_api_key(provider: WeatherProvider) -> str:
    if provider == WeatherProvider.OPENWEATHERMAP and settings.openweathermap_api_key:
        return settings.openweathermap_api_key.get_secret_value().strip()
    if provider == WeatherProvider.TOMORROW and settings.tomorrow_api_key:
        return settings.tomorrow_api_key.get_secret_value().strip()
    return ""


def provider_has_key(provider: WeatherProvider) -> bool:
    if not provider_requires_key(provider):
        return True
    return bool(provider_api_key(provider))


def get_cycle_weather_provider_sync(conn: Optional[sqlite3.Connection] = None) -> WeatherProvider:
    """Return active permanent weather provider from settings_table (fallback: config.settings)."""
    try:
        rows = db.get_sync("settings_table", pk=1, pk_col="id", conn=conn, log_to_api=False)
        if rows:
            p = normalize_provider(rows[0].get("site_weather"))
            if p is not None and provider_has_key(p):
                settings.site_weather = p
                return p
    except sqlite3.OperationalError:
        pass
    return settings.site_weather


def get_providers_status(cycle_provider: Optional[WeatherProvider] = None) -> List[Dict[str, Any]]:
    """Return UI metadata for all 4 supported weather providers."""
    active_cycle = cycle_provider or settings.site_weather
    labels = {
        WeatherProvider.OPEN_METEO: "Open-Meteo",
        WeatherProvider.MET_NO: "MET Norway",
        WeatherProvider.OPENWEATHERMAP: "OpenWeatherMap",
        WeatherProvider.TOMORROW: "Tomorrow.io",
    }
    granularity_map = {
        WeatherProvider.OPEN_METEO: "15m / 1h",
        WeatherProvider.MET_NO: "1h",
        WeatherProvider.OPENWEATHERMAP: "3h",
        WeatherProvider.TOMORROW: "1h",
    }
    res: List[Dict[str, Any]] = []
    for p in ALL_WEATHER_PROVIDERS:
        has_key = provider_has_key(p)
        res.append(
            {
                "id": p.value,
                "label": labels.get(p, p.value),
                "requires_key": provider_requires_key(p),
                "has_key": has_key,
                "is_cycle": p == active_cycle,
                "granularity": granularity_map.get(p, "1h"),
            }
        )
    return res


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


def _http_get_json(url: str, timeout: int = 12) -> Any:
    """Synchronous HTTP GET executed via asyncio.to_thread to keep the event loop non-blocking."""
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


async def fetch_site_weather_data() -> Optional[Dict[str, float]]:
    """Fetch current weather data from the active permanent cycle provider."""
    provider = await asyncio.to_thread(get_cycle_weather_provider_sync)
    key_str = provider_api_key(provider)

    if not key_str and provider_requires_key(provider):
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
    otherwise fetch fresh data from the configured permanent cycle provider.
    """
    ts = timestamp or datetime.now().strftime(_TS_FORMAT)
    cycle_provider = await asyncio.to_thread(get_cycle_weather_provider_sync)
    provider_name = cycle_provider.value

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


# ==============================================================================
# Interactive Weather Page: On-demand Forecast & Historical Comparison
# ==============================================================================


def _map_wmo_condition(code: Any) -> str:
    try:
        c = int(code)
    except (TypeError, ValueError):
        return "cloudy"
    if c == 0:
        return "clear"
    if c in (1, 2):
        return "partly_cloudy"
    if c == 3:
        return "cloudy"
    if c in (45, 48):
        return "fog"
    if c in (51, 53, 55, 56, 57):
        return "drizzle"
    if c in (61, 63, 65, 66, 67, 80, 81, 82):
        return "rain"
    if c in (71, 73, 75, 77, 85, 86):
        return "snow"
    if c in (95, 96, 99):
        return "thunder"
    return "cloudy"


def _map_metno_symbol(symbol: Optional[str]) -> str:
    s = str(symbol or "").lower()
    if "thunder" in s:
        return "thunder"
    if "snow" in s or "sleet" in s:
        return "snow"
    if "rain" in s or "drizzle" in s:
        return "rain"
    if "fog" in s:
        return "fog"
    if "clearsky" in s:
        return "clear"
    if "fair" in s or "partlycloudy" in s:
        return "partly_cloudy"
    return "cloudy"


def _map_owm_id(weather_id: Any) -> str:
    try:
        wid = int(weather_id)
    except (TypeError, ValueError):
        return "cloudy"
    if 200 <= wid < 300:
        return "thunder"
    if 300 <= wid < 400:
        return "drizzle"
    if 500 <= wid < 600:
        return "rain"
    if 600 <= wid < 700:
        return "snow"
    if 700 <= wid < 800:
        return "fog"
    if wid == 800:
        return "clear"
    if wid in (801, 802):
        return "partly_cloudy"
    return "cloudy"


def _map_tomorrow_code(code: Any) -> str:
    try:
        c = int(code)
    except (TypeError, ValueError):
        return "cloudy"
    if c in (1000,):
        return "clear"
    if c in (1100, 1101):
        return "partly_cloudy"
    if c in (1102, 1001):
        return "cloudy"
    if c in (2000, 2100):
        return "fog"
    if c in (4000, 4200, 4001, 4201):
        return "rain"
    if c in (5000, 5001, 5100, 5101, 6000, 6001, 6200, 6201, 7000, 7101, 7102):
        return "snow"
    if c == 8000:
        return "thunder"
    return "cloudy"


def _parse_iso_to_local_str(raw: Optional[str], convert_utc: bool = False) -> Optional[str]:
    if not raw:
        return None
    text = str(raw).strip()
    if convert_utc:
        try:
            iso = text.replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is not None:
                dt = dt.astimezone().replace(tzinfo=None)
            return dt.strftime(_TS_FORMAT)
        except ValueError:
            pass
    # Open-Meteo local timezone string: '2026-12-07T08:00' or '2026-12-07T08:00:00'
    cleaned = text.replace("T", " ").split("+")[0].split("Z")[0].strip()
    if len(cleaned) == 16:
        cleaned += ":00"
    elif len(cleaned) == 10:
        cleaned += " 00:00:00"
    try:
        return datetime.strptime(cleaned[:19], _TS_FORMAT).strftime(_TS_FORMAT)
    except ValueError:
        return None


def _safe_float(val: Any, digits: int = 1) -> Optional[float]:
    if val is None:
        return None
    try:
        return round(float(val), digits)
    except (TypeError, ValueError):
        return None


def _compute_apparent_temp(temp: Optional[float], humi: Optional[float], wind_ms: Optional[float]) -> Optional[float]:
    """Steadman apparent temperature approximation when API omits feels_like."""
    if temp is None or humi is None:
        return temp
    wind = float(wind_ms or 0.0)
    import math

    e = (humi / 100.0) * 6.105 * math.exp((17.27 * temp) / (237.7 + temp))
    return round(temp + 0.33 * e - 0.70 * wind - 4.0, 1)


def _condition_priority(cond: str) -> int:
    order = {
        "clear": 1,
        "partly_cloudy": 2,
        "cloudy": 3,
        "fog": 4,
        "drizzle": 5,
        "rain": 6,
        "snow": 7,
        "thunder": 8,
    }
    return order.get(cond, 2)


def _build_daily_from_hourly(hourly: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    by_day: Dict[str, List[Dict[str, Any]]] = {}
    for pt in hourly:
        day = str(pt.get("timestamp") or "")[:10]
        if len(day) == 10:
            by_day.setdefault(day, []).append(pt)

    daily: List[Dict[str, Any]] = []
    for day in sorted(by_day.keys())[:9]:
        pts = by_day[day]
        temps = [p["temp"] for p in pts if p.get("temp") is not None]
        if not temps:
            continue
        precips = [float(p["precip"] or 0.0) for p in pts if p.get("precip") is not None]
        probs = [float(p["precip_prob"]) for p in pts if p.get("precip_prob") is not None]
        winds = [float(p["wind_speed"]) for p in pts if p.get("wind_speed") is not None]
        conds = [str(p.get("condition") or "cloudy") for p in pts]
        worst_cond = max(conds, key=_condition_priority) if conds else "cloudy"
        daily.append(
            {
                "date": day,
                "temp_min": round(min(temps), 1),
                "temp_max": round(max(temps), 1),
                "precip_sum": round(sum(precips), 1) if precips else 0.0,
                "precip_prob_max": int(round(max(probs))) if probs else None,
                "wind_max": round(max(winds), 1) if winds else None,
                "condition": worst_cond,
                "sunrise": None,
                "sunset": None,
                "hours": pts,
            }
        )
    return daily


def _fetch_open_meteo_bundle() -> Dict[str, Any]:
    lat, lon = settings.location_lat, settings.location_lon
    url = (
        f"https://api.open-meteo.com/v1/forecast?"
        f"latitude={lat}&longitude={lon}&timezone=auto&wind_speed_unit=ms"
        f"&current=temperature_2m,relative_humidity_2m,apparent_temperature,is_day,"
        f"precipitation,weather_code,cloud_cover,surface_pressure,wind_speed_10m,"
        f"wind_direction_10m,wind_gusts_10m"
        f"&minutely_15=temperature_2m,relative_humidity_2m,precipitation,weather_code,wind_speed_10m"
        f"&hourly=temperature_2m,relative_humidity_2m,apparent_temperature,precipitation_probability,"
        f"precipitation,weather_code,surface_pressure,cloud_cover,wind_speed_10m,wind_direction_10m,"
        f"wind_gusts_10m,is_day"
        f"&daily=weather_code,temperature_2m_max,temperature_2m_min,sunrise,sunset,"
        f"precipitation_sum,precipitation_probability_max,wind_speed_10m_max"
        f"&forecast_days=7&forecast_minutely_15=96"
    )
    data = _http_get_json(url, timeout=12)
    cur = data.get("current") or {}
    c_temp = _safe_float(cur.get("temperature_2m"), 1)
    c_humi = _safe_float(cur.get("relative_humidity_2m"), 1)
    c_ah = calculate_absolute_humidity(c_temp, c_humi) if c_temp is not None and c_humi is not None else None
    c_dp = calculate_dew_point(c_temp, c_humi) if c_temp is not None and c_humi is not None else None

    daily_raw = data.get("daily") or {}
    d_dates = daily_raw.get("time") or []
    d_sunrises = daily_raw.get("sunrise") or []
    d_sunsets = daily_raw.get("sunset") or []
    today_sunrise = str(d_sunrises[0])[11:16] if d_sunrises and len(str(d_sunrises[0])) >= 16 else None
    today_sunset = str(d_sunsets[0])[11:16] if d_sunsets and len(str(d_sunsets[0])) >= 16 else None

    current = {
        "timestamp": _parse_iso_to_local_str(cur.get("time")) or datetime.now().strftime(_TS_FORMAT),
        "temp": c_temp,
        "feels_like": _safe_float(cur.get("apparent_temperature"), 1),
        "humi": c_humi,
        "a_humi": c_ah,
        "dew_point": c_dp,
        "wind_speed": _safe_float(cur.get("wind_speed_10m"), 1),
        "wind_gust": _safe_float(cur.get("wind_gusts_10m"), 1),
        "wind_deg": _safe_float(cur.get("wind_direction_10m"), 0),
        "pressure_hpa": _safe_float(cur.get("surface_pressure"), 0),
        "cloud_cover": _safe_float(cur.get("cloud_cover"), 0),
        "precip": _safe_float(cur.get("precipitation"), 1),
        "condition": _map_wmo_condition(cur.get("weather_code")),
        "is_day": bool(cur.get("is_day", 1)),
        "sunrise": today_sunrise,
        "sunset": today_sunset,
        "granularity": "15m",
    }

    # Parse hourly for 7 days
    h_raw = data.get("hourly") or {}
    h_times = h_raw.get("time") or []
    hourly: List[Dict[str, Any]] = []
    for idx, t_str in enumerate(h_times):
        ts = _parse_iso_to_local_str(t_str)
        if not ts:
            continue
        temp_v = _safe_float((h_raw.get("temperature_2m") or [None])[idx] if idx < len(h_raw.get("temperature_2m") or []) else None, 1)
        humi_v = _safe_float((h_raw.get("relative_humidity_2m") or [None])[idx] if idx < len(h_raw.get("relative_humidity_2m") or []) else None, 1)
        if temp_v is None:
            continue
        ah_v = calculate_absolute_humidity(temp_v, humi_v) if humi_v is not None else None
        dp_v = calculate_dew_point(temp_v, humi_v) if humi_v is not None else None
        hourly.append(
            {
                "timestamp": ts,
                "temp": temp_v,
                "feels_like": _safe_float((h_raw.get("apparent_temperature") or [])[idx] if idx < len(h_raw.get("apparent_temperature") or []) else None, 1),
                "humi": humi_v,
                "a_humi": ah_v,
                "dew_point": dp_v,
                "precip": _safe_float((h_raw.get("precipitation") or [])[idx] if idx < len(h_raw.get("precipitation") or []) else None, 1) or 0.0,
                "precip_prob": _safe_float((h_raw.get("precipitation_probability") or [])[idx] if idx < len(h_raw.get("precipitation_probability") or []) else None, 0),
                "pressure_hpa": _safe_float((h_raw.get("surface_pressure") or [])[idx] if idx < len(h_raw.get("surface_pressure") or []) else None, 0),
                "cloud_cover": _safe_float((h_raw.get("cloud_cover") or [])[idx] if idx < len(h_raw.get("cloud_cover") or []) else None, 0),
                "wind_speed": _safe_float((h_raw.get("wind_speed_10m") or [])[idx] if idx < len(h_raw.get("wind_speed_10m") or []) else None, 1),
                "wind_gust": _safe_float((h_raw.get("wind_gusts_10m") or [])[idx] if idx < len(h_raw.get("wind_gusts_10m") or []) else None, 1),
                "wind_deg": _safe_float((h_raw.get("wind_direction_10m") or [])[idx] if idx < len(h_raw.get("wind_direction_10m") or []) else None, 0),
                "condition": _map_wmo_condition((h_raw.get("weather_code") or [])[idx] if idx < len(h_raw.get("weather_code") or []) else None),
                "is_day": bool((h_raw.get("is_day") or [1])[idx] if idx < len(h_raw.get("is_day") or []) else 1),
                "step_min": 60,
            }
        )

    # Parse 15-minute resolution (first 24h)
    m_raw = data.get("minutely_15") or {}
    m_times = m_raw.get("time") or []
    minutely_15: List[Dict[str, Any]] = []
    for idx, t_str in enumerate(m_times):
        ts = _parse_iso_to_local_str(t_str)
        if not ts:
            continue
        temp_v = _safe_float((m_raw.get("temperature_2m") or [])[idx] if idx < len(m_raw.get("temperature_2m") or []) else None, 1)
        humi_v = _safe_float((m_raw.get("relative_humidity_2m") or [])[idx] if idx < len(m_raw.get("relative_humidity_2m") or []) else None, 1)
        if temp_v is None:
            continue
        ah_v = calculate_absolute_humidity(temp_v, humi_v) if humi_v is not None else None
        dp_v = calculate_dew_point(temp_v, humi_v) if humi_v is not None else None
        minutely_15.append(
            {
                "timestamp": ts,
                "temp": temp_v,
                "humi": humi_v,
                "a_humi": ah_v,
                "dew_point": dp_v,
                "precip": _safe_float((m_raw.get("precipitation") or [])[idx] if idx < len(m_raw.get("precipitation") or []) else None, 1) or 0.0,
                "wind_speed": _safe_float((m_raw.get("wind_speed_10m") or [])[idx] if idx < len(m_raw.get("wind_speed_10m") or []) else None, 1),
                "condition": _map_wmo_condition((m_raw.get("weather_code") or [])[idx] if idx < len(m_raw.get("weather_code") or []) else None),
                "step_min": 15,
            }
        )

    hours_by_day: Dict[str, List[Dict[str, Any]]] = {}
    for pt in hourly:
        hours_by_day.setdefault(pt["timestamp"][:10], []).append(pt)

    daily: List[Dict[str, Any]] = []
    for idx, d_str in enumerate(d_dates):
        day = str(d_str)[:10]
        sr = str(d_sunrises[idx])[11:16] if idx < len(d_sunrises) and len(str(d_sunrises[idx])) >= 16 else None
        ss = str(d_sunsets[idx])[11:16] if idx < len(d_sunsets) and len(str(d_sunsets[idx])) >= 16 else None
        daily.append(
            {
                "date": day,
                "temp_min": _safe_float((daily_raw.get("temperature_2m_min") or [])[idx] if idx < len(daily_raw.get("temperature_2m_min") or []) else None, 1),
                "temp_max": _safe_float((daily_raw.get("temperature_2m_max") or [])[idx] if idx < len(daily_raw.get("temperature_2m_max") or []) else None, 1),
                "precip_sum": _safe_float((daily_raw.get("precipitation_sum") or [])[idx] if idx < len(daily_raw.get("precipitation_sum") or []) else None, 1) or 0.0,
                "precip_prob_max": _safe_float((daily_raw.get("precipitation_probability_max") or [])[idx] if idx < len(daily_raw.get("precipitation_probability_max") or []) else None, 0),
                "wind_max": _safe_float((daily_raw.get("wind_speed_10m_max") or [])[idx] if idx < len(daily_raw.get("wind_speed_10m_max") or []) else None, 1),
                "condition": _map_wmo_condition((daily_raw.get("weather_code") or [])[idx] if idx < len(daily_raw.get("weather_code") or []) else None),
                "sunrise": sr,
                "sunset": ss,
                "hours": hours_by_day.get(day, []),
            }
        )

    return {
        "ok": True,
        "provider": WeatherProvider.OPEN_METEO.value,
        "current": current,
        "minutely_15": minutely_15,
        "hourly": hourly,
        "daily": daily,
    }


def _fetch_metno_bundle() -> Dict[str, Any]:
    lat, lon = settings.location_lat, settings.location_lon
    url = f"https://api.met.no/weatherapi/locationforecast/2.0/compact?lat={lat:.4f}&lon={lon:.4f}"
    data = _http_get_json(url, timeout=12)
    series = ((data.get("properties") or {}).get("timeseries") or [])
    if not series:
        raise ValueError("MET Norway returned empty timeseries.")

    hourly: List[Dict[str, Any]] = []
    for entry in series:
        ts = _parse_iso_to_local_str(entry.get("time"), convert_utc=True)
        if not ts:
            continue
        dt_obj = datetime.strptime(ts, _TS_FORMAT)
        inst = ((entry.get("data") or {}).get("instant") or {}).get("details") or {}
        n1h = ((entry.get("data") or {}).get("next_1_hours") or {})
        n6h = ((entry.get("data") or {}).get("next_6_hours") or {})
        summary = (n1h.get("summary") or n6h.get("summary") or {})
        precip_det = (n1h.get("details") or n6h.get("details") or {})
        temp_v = _safe_float(inst.get("air_temperature"), 1)
        humi_v = _safe_float(inst.get("relative_humidity"), 1)
        if temp_v is None:
            continue
        wind_v = _safe_float(inst.get("wind_speed"), 1)
        ah_v = calculate_absolute_humidity(temp_v, humi_v) if humi_v is not None else None
        dp_v = calculate_dew_point(temp_v, humi_v) if humi_v is not None else None
        hourly.append(
            {
                "timestamp": ts,
                "temp": temp_v,
                "feels_like": _compute_apparent_temp(temp_v, humi_v, wind_v),
                "humi": humi_v,
                "a_humi": ah_v,
                "dew_point": dp_v,
                "precip": _safe_float(precip_det.get("precipitation_amount"), 1) or 0.0,
                "precip_prob": None,
                "pressure_hpa": _safe_float(inst.get("air_pressure_at_sea_level"), 0),
                "cloud_cover": _safe_float(inst.get("cloud_area_fraction"), 0),
                "wind_speed": wind_v,
                "wind_gust": _safe_float(inst.get("wind_speed_of_gust"), 1),
                "wind_deg": _safe_float(inst.get("wind_from_direction"), 0),
                "condition": _map_metno_symbol(summary.get("symbol_code")),
                "is_day": 6 <= dt_obj.hour < 20,
                "step_min": 60,
            }
        )

    cur = dict(hourly[0]) if hourly else {}
    cur["granularity"] = "1h"
    cur["sunrise"] = None
    cur["sunset"] = None

    return {
        "ok": True,
        "provider": WeatherProvider.MET_NO.value,
        "current": cur,
        "minutely_15": [],
        "hourly": hourly,
        "daily": _build_daily_from_hourly(hourly),
    }


def _fetch_owm_bundle(api_key: str) -> Dict[str, Any]:
    lat, lon = settings.location_lat, settings.location_lon
    cur_url = (
        f"https://api.openweathermap.org/data/2.5/weather?"
        f"lat={lat}&lon={lon}&appid={api_key}&units=metric"
    )
    fc_url = (
        f"https://api.openweathermap.org/data/2.5/forecast?"
        f"lat={lat}&lon={lon}&appid={api_key}&units=metric"
    )
    cur_data = _http_get_json(cur_url, timeout=12)
    fc_data = _http_get_json(fc_url, timeout=12)

    main_c = cur_data.get("main") or {}
    wind_c = cur_data.get("wind") or {}
    sys_c = cur_data.get("sys") or {}
    clouds_c = cur_data.get("clouds") or {}
    w_c = (cur_data.get("weather") or [{}])[0]

    c_temp = _safe_float(main_c.get("temp"), 1)
    c_humi = _safe_float(main_c.get("humidity"), 1)
    c_ah = calculate_absolute_humidity(c_temp, c_humi) if c_temp is not None and c_humi is not None else None
    c_dp = calculate_dew_point(c_temp, c_humi) if c_temp is not None and c_humi is not None else None

    sr_ts = sys_c.get("sunrise")
    ss_ts = sys_c.get("sunset")
    now_epoch = time.time()
    is_day_now = True
    if sr_ts and ss_ts:
        is_day_now = float(sr_ts) <= now_epoch <= float(ss_ts)

    current = {
        "timestamp": datetime.now().strftime(_TS_FORMAT),
        "temp": c_temp,
        "feels_like": _safe_float(main_c.get("feels_like"), 1),
        "humi": c_humi,
        "a_humi": c_ah,
        "dew_point": c_dp,
        "wind_speed": _safe_float(wind_c.get("speed"), 1),
        "wind_gust": _safe_float(wind_c.get("gust"), 1),
        "wind_deg": _safe_float(wind_c.get("deg"), 0),
        "pressure_hpa": _safe_float(main_c.get("pressure"), 0),
        "cloud_cover": _safe_float(clouds_c.get("all"), 0),
        "precip": _safe_float(((cur_data.get("rain") or {}).get("1h") or (cur_data.get("snow") or {}).get("1h")), 1) or 0.0,
        "condition": _map_owm_id(w_c.get("id")),
        "is_day": is_day_now,
        "sunrise": datetime.fromtimestamp(float(sr_ts)).strftime("%H:%M") if sr_ts else None,
        "sunset": datetime.fromtimestamp(float(ss_ts)).strftime("%H:%M") if ss_ts else None,
        "granularity": "3h",
    }

    hourly: List[Dict[str, Any]] = []
    for item in fc_data.get("list") or []:
        dt_epoch = item.get("dt")
        if dt_epoch:
            ts = datetime.fromtimestamp(float(dt_epoch)).strftime(_TS_FORMAT)
        else:
            ts = _parse_iso_to_local_str(item.get("dt_txt")) or ""
        if not ts:
            continue
        m = item.get("main") or {}
        w = item.get("wind") or {}
        wi = (item.get("weather") or [{}])[0]
        t_v = _safe_float(m.get("temp"), 1)
        h_v = _safe_float(m.get("humidity"), 1)
        if t_v is None:
            continue
        ah_v = calculate_absolute_humidity(t_v, h_v) if h_v is not None else None
        dp_v = calculate_dew_point(t_v, h_v) if h_v is not None else None
        rain3 = (item.get("rain") or {}).get("3h")
        snow3 = (item.get("snow") or {}).get("3h")
        precip_v = _safe_float(rain3 if rain3 is not None else snow3, 1) or 0.0
        pop = item.get("pop")
        hourly.append(
            {
                "timestamp": ts,
                "temp": t_v,
                "feels_like": _safe_float(m.get("feels_like"), 1),
                "humi": h_v,
                "a_humi": ah_v,
                "dew_point": dp_v,
                "precip": precip_v,
                "precip_prob": int(round(float(pop) * 100)) if pop is not None else None,
                "pressure_hpa": _safe_float(m.get("pressure"), 0),
                "cloud_cover": _safe_float((item.get("clouds") or {}).get("all"), 0),
                "wind_speed": _safe_float(w.get("speed"), 1),
                "wind_gust": _safe_float(w.get("gust"), 1),
                "wind_deg": _safe_float(w.get("deg"), 0),
                "condition": _map_owm_id(wi.get("id")),
                "is_day": (item.get("sys") or {}).get("pod", "d") == "d",
                "step_min": 180,
            }
        )

    return {
        "ok": True,
        "provider": WeatherProvider.OPENWEATHERMAP.value,
        "current": current,
        "minutely_15": [],
        "hourly": hourly,
        "daily": _build_daily_from_hourly(hourly),
    }


def _fetch_tomorrow_bundle(api_key: str) -> Dict[str, Any]:
    lat, lon = settings.location_lat, settings.location_lon
    url = (
        f"https://api.tomorrow.io/v4/weather/forecast?"
        f"location={lat},{lon}&timesteps=1h,1d&units=metric&apikey={api_key}"
    )
    data = _http_get_json(url, timeout=12)
    timelines = data.get("timelines") or {}

    hourly: List[Dict[str, Any]] = []
    for entry in timelines.get("hourly") or []:
        ts = _parse_iso_to_local_str(entry.get("time"), convert_utc=True)
        if not ts:
            continue
        v = entry.get("values") or {}
        t_v = _safe_float(v.get("temperature"), 1)
        h_v = _safe_float(v.get("humidity"), 1)
        if t_v is None:
            continue
        dt_obj = datetime.strptime(ts, _TS_FORMAT)
        ah_v = calculate_absolute_humidity(t_v, h_v) if h_v is not None else None
        dp_v = calculate_dew_point(t_v, h_v) if h_v is not None else None
        precip_v = _safe_float(
            float(v.get("rainIntensity") or 0.0) + float(v.get("snowIntensity") or 0.0),
            1,
        ) or 0.0
        hourly.append(
            {
                "timestamp": ts,
                "temp": t_v,
                "feels_like": _safe_float(v.get("temperatureApparent"), 1),
                "humi": h_v,
                "a_humi": ah_v,
                "dew_point": dp_v,
                "precip": precip_v,
                "precip_prob": _safe_float(v.get("precipitationProbability"), 0),
                "pressure_hpa": _safe_float(v.get("pressureSurfaceLevel"), 0),
                "cloud_cover": _safe_float(v.get("cloudCover"), 0),
                "wind_speed": _safe_float(v.get("windSpeed"), 1),
                "wind_gust": _safe_float(v.get("windGust"), 1),
                "wind_deg": _safe_float(v.get("windDirection"), 0),
                "condition": _map_tomorrow_code(v.get("weatherCode")),
                "is_day": 6 <= dt_obj.hour < 20,
                "step_min": 60,
            }
        )

    hours_by_day: Dict[str, List[Dict[str, Any]]] = {}
    for pt in hourly:
        hours_by_day.setdefault(pt["timestamp"][:10], []).append(pt)

    daily: List[Dict[str, Any]] = []
    for entry in (timelines.get("daily") or [])[:8]:
        ts = _parse_iso_to_local_str(entry.get("time"), convert_utc=True)
        if not ts:
            continue
        day = ts[:10]
        v = entry.get("values") or {}
        sr = _parse_iso_to_local_str(v.get("sunriseTime"), convert_utc=True)
        ss = _parse_iso_to_local_str(v.get("sunsetTime"), convert_utc=True)
        daily.append(
            {
                "date": day,
                "temp_min": _safe_float(v.get("temperatureMin"), 1),
                "temp_max": _safe_float(v.get("temperatureMax"), 1),
                "precip_sum": _safe_float(v.get("rainAccumulationSum"), 1) or 0.0,
                "precip_prob_max": _safe_float(v.get("precipitationProbabilityMax"), 0),
                "wind_max": _safe_float(v.get("windSpeedMax"), 1),
                "condition": _map_tomorrow_code(v.get("weatherCodeMax")),
                "sunrise": sr[11:16] if sr else None,
                "sunset": ss[11:16] if ss else None,
                "hours": hours_by_day.get(day, []),
            }
        )

    if not daily:
        daily = _build_daily_from_hourly(hourly)

    cur = dict(hourly[0]) if hourly else {}
    cur["granularity"] = "1h"
    if daily:
        cur["sunrise"] = daily[0].get("sunrise")
        cur["sunset"] = daily[0].get("sunset")

    return {
        "ok": True,
        "provider": WeatherProvider.TOMORROW.value,
        "current": cur,
        "minutely_15": [],
        "hourly": hourly,
        "daily": daily,
    }


def _fetch_weather_bundle_sync(provider: WeatherProvider, force: bool = False) -> Dict[str, Any]:
    """Fetch and cache full current + forecast payload for the given provider on demand."""
    now_epoch = time.time()
    cache_key = provider.value
    if not force and cache_key in _forecast_cache:
        cached_ts, cached_payload = _forecast_cache[cache_key]
        if (now_epoch - cached_ts) < _FORECAST_CACHE_TTL:
            res = dict(cached_payload)
            res["from_cache"] = True
            res["cache_age_sec"] = int(now_epoch - cached_ts)
            return res

    if provider_requires_key(provider) and not provider_has_key(provider):
        return {
            "ok": False,
            "provider": provider.value,
            "error": t("weather.err_no_key", provider=provider.value),
            "current": None,
            "minutely_15": [],
            "hourly": [],
            "daily": [],
            "from_cache": False,
        }

    try:
        if provider == WeatherProvider.OPEN_METEO:
            bundle = _fetch_open_meteo_bundle()
        elif provider == WeatherProvider.MET_NO:
            bundle = _fetch_metno_bundle()
        elif provider == WeatherProvider.OPENWEATHERMAP:
            bundle = _fetch_owm_bundle(provider_api_key(provider))
        else:
            bundle = _fetch_tomorrow_bundle(provider_api_key(provider))

        bundle["fetched_at"] = datetime.now().strftime(_TS_FORMAT)
        bundle["from_cache"] = False
        bundle["cache_age_sec"] = 0
        _forecast_cache[cache_key] = (now_epoch, bundle)
        return bundle
    except Exception as exc:
        api_log.warning(f"Weather page forecast fetch failed [{provider.value}]: {exc}")
        return {
            "ok": False,
            "provider": provider.value,
            "error": t("weather.err_fetch_failed", provider=provider.value, error=str(exc)),
            "current": None,
            "minutely_15": [],
            "hourly": [],
            "daily": [],
            "from_cache": False,
        }


async def fetch_weather_bundle(provider: WeatherProvider, force: bool = False) -> Dict[str, Any]:
    """Async wrapper over on-demand forecast fetcher."""
    return await asyncio.to_thread(_fetch_weather_bundle_sync, provider, force)


def _normalize_step(raw_step: Optional[str], period: str) -> str:
    val = str(raw_step or "").strip().lower()
    if val in ALLOWED_STEPS:
        return val
    if period == "24h" or period == "day":
        return "5m"
    if period == "week":
        return "1h"
    if period == "month":
        return "1d"
    return "15m"


def _bucket_timestamp(ts: str, step: str) -> str:
    """Group 'YYYY-MM-DD HH:MM:SS' into bucket label according to step ('5m', '15m', '1h', '1d')."""
    if step == "5m":
        return ts
    if step == "1d":
        return ts[:10] + " 12:00:00"
    if step == "1h":
        return ts[:13] + ":00:00"
    # 15m
    try:
        dt = datetime.strptime(ts[:19], _TS_FORMAT)
        minute_bucket = (dt.minute // 15) * 15
        return dt.replace(minute=minute_bucket, second=0).strftime(_TS_FORMAT)
    except ValueError:
        return ts


def _aggregate_history_rows(
    site_rows: List[Dict[str, Any]],
    sensor_rows: List[Dict[str, Any]],
    step: str,
) -> List[Dict[str, Any]]:
    """
    Join 5-minute weather_site_table rows with street sensor #1 from table_sensor_data
    and aggregate to step ('5m', '15m', '1h', '1d') with min/max spread envelope.
    """
    sensor_by_id = {int(r["id"]): r for r in sensor_rows if r.get("id") is not None}
    sensor_by_ts = {str(r["timestamp"]): r for r in sensor_rows if r.get("timestamp")}

    joined: List[Dict[str, Any]] = []
    seen_ts = set()

    for sr in site_rows:
        ts = str(sr.get("timestamp") or "")
        if not ts:
            continue
        rid = sr.get("id")
        tsd = sensor_by_id.get(int(rid)) if rid is not None else None
        if tsd is None:
            tsd = sensor_by_ts.get(ts)
        seen_ts.add(ts)
        joined.append(
            {
                "timestamp": ts,
                "site_temp": _safe_float(sr.get("site_temp"), 1),
                "site_humi": _safe_float(sr.get("site_humi"), 1),
                "site_ah": _safe_float(sr.get("site_ah"), 2),
                "name_site": str(sr.get("name_site") or ""),
                "sensor_temp": _safe_float(tsd.get("temp_1"), 1) if tsd else None,
                "sensor_humi": _safe_float(tsd.get("humi_1"), 1) if tsd else None,
                "sensor_ah": _safe_float(tsd.get("a_humi_1"), 2) if tsd else None,
                "sensor_real": bool(tsd.get("sensor_or_calc_1")) if tsd else False,
            }
        )

    # Include physical/virtual street sensor points even if weather_site_table missed a cycle.
    for tsd in sensor_rows:
        ts = str(tsd.get("timestamp") or "")
        if not ts or ts in seen_ts:
            continue
        if tsd.get("temp_1") is None:
            continue
        joined.append(
            {
                "timestamp": ts,
                "site_temp": None,
                "site_humi": None,
                "site_ah": None,
                "name_site": "",
                "sensor_temp": _safe_float(tsd.get("temp_1"), 1),
                "sensor_humi": _safe_float(tsd.get("humi_1"), 1),
                "sensor_ah": _safe_float(tsd.get("a_humi_1"), 2),
                "sensor_real": bool(tsd.get("sensor_or_calc_1")),
            }
        )

    joined.sort(key=lambda r: r["timestamp"])
    if step == "5m":
        out: List[Dict[str, Any]] = []
        for r in joined:
            st = r["site_temp"]
            out.append(
                {
                    **r,
                    "site_temp_min": st,
                    "site_temp_max": st,
                    "count": 1,
                }
            )
        return out

    buckets: Dict[str, List[Dict[str, Any]]] = {}
    for r in joined:
        b = _bucket_timestamp(r["timestamp"], step)
        buckets.setdefault(b, []).append(r)

    result: List[Dict[str, Any]] = []
    for b_ts in sorted(buckets.keys()):
        items = buckets[b_ts]
        st_vals = [x["site_temp"] for x in items if x["site_temp"] is not None]
        sh_vals = [x["site_humi"] for x in items if x["site_humi"] is not None]
        sa_vals = [x["site_ah"] for x in items if x["site_ah"] is not None]
        dt_vals = [x["sensor_temp"] for x in items if x["sensor_temp"] is not None]
        dh_vals = [x["sensor_humi"] for x in items if x["sensor_humi"] is not None]
        da_vals = [x["sensor_ah"] for x in items if x["sensor_ah"] is not None]
        names = sorted({x["name_site"] for x in items if x["name_site"]})
        result.append(
            {
                "timestamp": b_ts,
                "site_temp": round(sum(st_vals) / len(st_vals), 1) if st_vals else None,
                "site_temp_min": round(min(st_vals), 1) if st_vals else None,
                "site_temp_max": round(max(st_vals), 1) if st_vals else None,
                "site_humi": round(sum(sh_vals) / len(sh_vals), 1) if sh_vals else None,
                "site_ah": round(sum(sa_vals) / len(sa_vals), 2) if sa_vals else None,
                "sensor_temp": round(sum(dt_vals) / len(dt_vals), 1) if dt_vals else None,
                "sensor_humi": round(sum(dh_vals) / len(dh_vals), 1) if dh_vals else None,
                "sensor_ah": round(sum(da_vals) / len(da_vals), 2) if da_vals else None,
                "name_site": ", ".join(names),
                "sensor_real": any(x["sensor_real"] for x in items),
                "count": len(items),
            }
        )
    return result


def _load_weather_history_sync(
    *,
    period: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    step: Optional[str] = None,
) -> Dict[str, Any]:
    """Load 5-minute site weather history, indoor context, gas model, and equipment spans."""
    with get_db_connection() as conn:
        cycle_provider = get_cycle_weather_provider_sync(conn=conn)

        latest_rows = db.query_sync(
            "SELECT timestamp FROM weather_site_table ORDER BY timestamp DESC, id DESC LIMIT 1;",
            (),
            conn=conn,
            log_to_api=True,
        )
        latest_ts = str(latest_rows[0]["timestamp"]) if latest_rows else None
        if not latest_ts:
            tsd_latest = db.query_sync(
                "SELECT timestamp FROM table_sensor_data ORDER BY timestamp DESC, id DESC LIMIT 1;",
                (),
                conn=conn,
                log_to_api=True,
            )
            latest_ts = str(tsd_latest[0]["timestamp"]) if tsd_latest else None

        bounds = resolve_date_range(
            "temperature",
            period=period,
            date_from=date_from,
            date_to=date_to,
            latest_db_ts=latest_ts,
        )
        eff_step = _normalize_step(step, bounds["period"])

        site_rows = db.query_sync(
            "SELECT id, timestamp, site_temp, site_humi, site_ah, name_site "
            "FROM weather_site_table WHERE timestamp >= ? AND timestamp <= ? "
            "ORDER BY timestamp ASC, id ASC;",
            (bounds["start_ts"], bounds["end_ts"]),
            conn=conn,
            log_to_api=True,
        )

        tsd_cols = get_table_columns_sync(conn, "table_sensor_data")
        has_street_cols = all(c in tsd_cols for c in ("temp_1", "humi_1", "a_humi_1"))
        if has_street_cols:
            sensor_rows = db.query_sync(
                "SELECT id, timestamp, temp_1, humi_1, a_humi_1, sensor_or_calc_1 "
                "FROM table_sensor_data WHERE timestamp >= ? AND timestamp <= ? "
                "ORDER BY timestamp ASC, id ASC;",
                (bounds["start_ts"], bounds["end_ts"]),
                conn=conn,
                log_to_api=True,
            )
        else:
            sensor_rows = []

        vent_spans, heat_spans, _ = extract_event_spans(conn, sensor_rows or site_rows)

        # Latest house state for indoor vs outdoor comparison & drying advisor
        sensors = db.get_sync(
            "name_sensor", where={"enabled": 1}, order_col="sort_order", order_asc=True, conn=conn, log_to_api=False
        )
        street_sensor = next((s for s in sensors if int(s["id"]) == 1 or s.get("role") == "street"), None)
        street_is_real = bool(street_sensor.get("is_real", 0)) if street_sensor else False

        heat_rows = db.get_sync("heating_table", order_col="id", order_asc=False, limit=1, conn=conn, log_to_api=False)
        heat_row = dict(heat_rows[0]) if heat_rows else {}
        temp_sid = _pick_target_sensor_id(sensors, heat_row.get("name_id_temp"), ("temperature", "temperature_humidity"), fallback=2)
        humi_sid = _pick_target_sensor_id(sensors, heat_row.get("name_id_humi"), ("humidity", "temperature_humidity"), fallback=temp_sid)

        settings_rows = db.get_sync("settings_table", pk=1, conn=conn, log_to_api=False)
        sys_row = dict(settings_rows[0]) if settings_rows else {}
        ah_tol = float(sys_row.get("absolute_humidity_tolerance") or settings.absolute_humidity_tolerance)
        target_temp = float(sys_row.get("target_temperature") or settings.target_temperature)
        price_gas = float(sys_row.get("price_gas") or settings.price_gas)
        hot_water_h = float(sys_row.get("hot_water_per_hour") or settings.hot_water_per_hour)

        latest_tsd_rows = db.get_sync("table_sensor_data", order_col="id", order_asc=False, limit=1, conn=conn, log_to_api=False)
        latest_tsd = dict(latest_tsd_rows[0]) if latest_tsd_rows else {}
        latest_site_rows = db.get_sync("weather_site_table", order_col="id", order_asc=False, limit=1, conn=conn, log_to_api=False)
        latest_site = dict(latest_site_rows[0]) if latest_site_rows else {}

        indoor_temp = _safe_float(latest_tsd.get(f"temp_{temp_sid}"), 1) if temp_sid else None
        indoor_humi = _safe_float(latest_tsd.get(f"humi_{humi_sid}"), 1) if humi_sid else None
        indoor_ah = _safe_float(latest_tsd.get(f"a_humi_{humi_sid}"), 2) if humi_sid else None
        street_temp_now = _safe_float(latest_tsd.get("temp_1"), 1)
        street_humi_now = _safe_float(latest_tsd.get("humi_1"), 1)
        street_ah_now = _safe_float(latest_tsd.get("a_humi_1"), 2)

        # Latest gas heating coefficient converted from monthly m3/(month*C) to daily m3/(day*C)
        gas_coeff = None
        try:
            gas_rows = db.query_sync(
                "SELECT timestamp, coefficient_gas, interval_coefficient_gas, price_gas FROM gas_table "
                "WHERE coefficient_gas IS NOT NULL OR interval_coefficient_gas IS NOT NULL "
                "ORDER BY timestamp DESC, id DESC LIMIT 5;",
                (),
                conn=conn,
                log_to_api=False,
            )
            for gr in gas_rows:
                val = gr.get("interval_coefficient_gas") or gr.get("coefficient_gas")
                if val is not None and float(val) > 0:
                    ts_val = str(gr.get("timestamp") or "")
                    days_in_month = 30
                    if len(ts_val) >= 7 and ts_val[:4].isdigit() and ts_val[5:7].isdigit():
                        yr, mo = int(ts_val[:4]), int(ts_val[5:7])
                        if 1 <= mo <= 12:
                            days_in_month = calendar.monthrange(yr, mo)[1]
                    gas_coeff = float(val) / float(days_in_month)
                    if gr.get("price_gas"):
                        price_gas = float(gr["price_gas"])
                    break
        except sqlite3.OperationalError:
            pass

    aggregated = _aggregate_history_rows(site_rows, sensor_rows, eff_step)

    # Downsample extreme long ranges if > 650 points for smooth ECharts rendering
    chart_history = aggregated
    if len(chart_history) > 650:
        stride = max(1, len(chart_history) // 600)
        chart_history = chart_history[::stride]
        if aggregated and chart_history[-1] != aggregated[-1]:
            chart_history.append(aggregated[-1])

    # Summary statistics across raw 5-minute points in range
    temps_raw = [float(r["site_temp"]) for r in site_rows if r.get("site_temp") is not None]
    ahs_raw = [float(r["site_ah"]) for r in site_rows if r.get("site_ah") is not None]
    provider_counts: Dict[str, int] = {}
    for r in site_rows:
        pname = str(r.get("name_site") or "").strip()
        if pname:
            provider_counts[pname] = provider_counts.get(pname, 0) + 1

    # Average bias (site_temp - street_sensor_1) when sensor #1 has real measurements
    diffs_vs_sensor: List[float] = []
    if street_is_real:
        sensor_by_id = {int(r["id"]): r for r in sensor_rows if r.get("id") is not None}
        for sr in site_rows:
            rid = sr.get("id")
            tsd = sensor_by_id.get(int(rid)) if rid is not None else None
            if (
                tsd
                and tsd.get("sensor_or_calc_1")
                and tsd.get("temp_1") is not None
                and sr.get("site_temp") is not None
            ):
                diffs_vs_sensor.append(float(sr["site_temp"]) - float(tsd["temp_1"]))

    stats = {
        "raw_count": len(site_rows),
        "shown_count": len(chart_history),
        "t_min": round(min(temps_raw), 1) if temps_raw else None,
        "t_max": round(max(temps_raw), 1) if temps_raw else None,
        "t_avg": round(sum(temps_raw) / len(temps_raw), 1) if temps_raw else None,
        "ah_min": round(min(ahs_raw), 2) if ahs_raw else None,
        "ah_max": round(max(ahs_raw), 2) if ahs_raw else None,
        "bias_vs_sensor": (
            round(sum(diffs_vs_sensor) / len(diffs_vs_sensor), 2)
            if diffs_vs_sensor
            else None
        ),
        "bias_pairs": len(diffs_vs_sensor),
        "provider_counts": [
            {"name": k, "count": v}
            for k, v in sorted(provider_counts.items(), key=lambda x: -x[1])
        ],
    }

    return {
        "cycle_provider": cycle_provider.value,
        "bounds": bounds,
        "step": eff_step,
        "history": chart_history,
        "recent_rows": list(reversed(aggregated[-48:])),
        "stats": stats,
        "vent_spans": [[s, e] for s, e in vent_spans],
        "heat_spans": [[s, e] for s, e in heat_spans],
        "house": {
            "street_is_real": street_is_real,
            "street_temp": street_temp_now,
            "street_humi": street_humi_now,
            "street_ah": street_ah_now,
            "last_site_temp": _safe_float(latest_site.get("site_temp"), 1),
            "last_site_humi": _safe_float(latest_site.get("site_humi"), 1),
            "last_site_ah": _safe_float(latest_site.get("site_ah"), 2),
            "last_site_name": latest_site.get("name_site"),
            "last_site_ts": latest_site.get("timestamp"),
            "indoor_temp": indoor_temp,
            "indoor_humi": indoor_humi,
            "indoor_ah": indoor_ah,
            "ah_tolerance": ah_tol,
            "target_temperature": target_temp,
            "gas_coeff": gas_coeff,
            "price_gas": price_gas,
            "hot_water_per_hour": hot_water_h,
        },
    }


def _enrich_forecast_with_house(
    bundle: Dict[str, Any],
    house: Dict[str, Any],
) -> Dict[str, Any]:
    """Annotate forecast with indoor drying windows, ΔT/ΔAH vs house sensor, and daily gas estimate."""
    indoor_ah = house.get("indoor_ah")
    tol = float(house.get("ah_tolerance") or 0.5)
    target_temp = float(house.get("target_temperature") or 22.0)
    gas_coeff = house.get("gas_coeff")
    price_gas = float(house.get("price_gas") or 0.0)
    hot_water_h = float(house.get("hot_water_per_hour") or 0.0)

    cur = bundle.get("current")
    if cur:
        c_ah = cur.get("a_humi")
        c_t = cur.get("temp")
        c_rh = cur.get("humi")
        st_t = house.get("street_temp")
        st_rh = house.get("street_humi")
        st_ah = house.get("street_ah")

        cur["delta_vs_street_temp"] = (
            round(float(c_t) - float(st_t), 1)
            if c_t is not None and st_t is not None
            else None
        )
        cur["delta_vs_street_humi"] = (
            round(float(c_rh) - float(st_rh), 1)
            if c_rh is not None and st_rh is not None
            else None
        )
        cur["delta_vs_street_ah"] = (
            round(float(c_ah) - float(st_ah), 2)
            if c_ah is not None and st_ah is not None
            else None
        )

        if indoor_ah is not None and c_ah is not None:
            ah_diff = round(float(indoor_ah) - float(c_ah), 2)
            cur["vent_ah_diff"] = ah_diff
            cur["can_vent_dry"] = ah_diff >= tol
        else:
            cur["vent_ah_diff"] = None
            cur["can_vent_dry"] = None

    for key in ("minutely_15", "hourly"):
        for pt in bundle.get(key) or []:
            pt_ah = pt.get("a_humi")
            if indoor_ah is not None and pt_ah is not None:
                diff = round(float(indoor_ah) - float(pt_ah), 2)
                pt["vent_ah_diff"] = diff
                pt["can_vent_dry"] = diff >= tol
            else:
                pt["vent_ah_diff"] = None
                pt["can_vent_dry"] = False

    # Annotate daily cards with temperature bar bounds & estimated gas consumption
    daily = bundle.get("daily") or []
    mins = [d["temp_min"] for d in daily if d.get("temp_min") is not None]
    maxs = [d["temp_max"] for d in daily if d.get("temp_max") is not None]
    week_min = min(mins) if mins else 0.0
    week_max = max(maxs) if maxs else 1.0
    span = max(1.0, week_max - week_min)

    for d in daily:
        tmin = d.get("temp_min")
        tmax = d.get("temp_max")
        if tmin is not None and tmax is not None:
            d["bar_left_pct"] = round(max(0.0, (tmin - week_min) / span * 100.0), 1)
            d["bar_width_pct"] = round(max(6.0, (tmax - tmin) / span * 100.0), 1)
            avg_t = (float(tmin) + float(tmax)) / 2.0
            if gas_coeff is not None and gas_coeff > 0:
                delta_t = max(0.0, target_temp - avg_t)
                est_m3 = round(delta_t * float(gas_coeff) + hot_water_h * 24.0, 1)
                d["est_gas_m3"] = est_m3
                d["est_gas_cost"] = round(est_m3 * price_gas, 0) if price_gas > 0 else None
            else:
                d["est_gas_m3"] = None
                d["est_gas_cost"] = None
        else:
            d["bar_left_pct"] = 0.0
            d["bar_width_pct"] = 100.0
            d["est_gas_m3"] = None
            d["est_gas_cost"] = None

        for h in d.get("hours") or []:
            pt_ah = h.get("a_humi")
            if indoor_ah is not None and pt_ah is not None:
                diff = round(float(indoor_ah) - float(pt_ah), 2)
                h["vent_ah_diff"] = diff
                h["can_vent_dry"] = diff >= tol
            else:
                h["vent_ah_diff"] = None
                h["can_vent_dry"] = False

    return bundle


async def build_weather_page_payload(
    *,
    view_provider: Optional[str] = None,
    period: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    step: Optional[str] = None,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """
    Assemble complete payload for GET /weather and GET /api/weather/data:
      - Historical 5-minute / aggregated records from weather_site_table & street #1
      - On-demand forecast + current weather for selected view_provider
      - Permanent cycle provider status & all 4 providers metadata
    """
    history_data = await asyncio.to_thread(
        _load_weather_history_sync,
        period=period,
        date_from=date_from,
        date_to=date_to,
        step=step,
    )
    cycle_provider = normalize_provider(history_data["cycle_provider"]) or settings.site_weather
    selected_view = normalize_provider(view_provider) or cycle_provider

    forecast_bundle = await fetch_weather_bundle(selected_view, force=force_refresh)
    forecast_bundle = _enrich_forecast_with_house(forecast_bundle, history_data["house"])

    # Choose forecast slice for unified ECharts timeline:
    # if step is 5m/15m and Open-Meteo 15m data is present, combine 15m (first 24h) + remaining hourly!
    eff_step = history_data["step"]
    m15 = forecast_bundle.get("minutely_15") or []
    hourly = forecast_bundle.get("hourly") or []
    if eff_step in ("5m", "15m") and m15:
        last_m15_ts = m15[-1]["timestamp"]
        tail_hourly = [h for h in hourly if h["timestamp"] > last_m15_ts]
        forecast_series = list(m15) + tail_hourly[:72]
    else:
        forecast_series = hourly[:96]

    return {
        "cycle_provider": cycle_provider.value,
        "view_provider": selected_view.value,
        "providers": get_providers_status(cycle_provider=cycle_provider),
        "location": {
            "lat": settings.location_lat,
            "lon": settings.location_lon,
        },
        "bounds": history_data["bounds"],
        "step": eff_step,
        "now_ts": datetime.now().strftime(_TS_FORMAT),
        "house": history_data["house"],
        "history": history_data["history"],
        "recent_rows": history_data["recent_rows"],
        "stats": history_data["stats"],
        "vent_spans": history_data["vent_spans"],
        "heat_spans": history_data["heat_spans"],
        "forecast_ok": bool(forecast_bundle.get("ok")),
        "forecast_error": forecast_bundle.get("error"),
        "forecast_from_cache": bool(forecast_bundle.get("from_cache")),
        "forecast_fetched_at": forecast_bundle.get("fetched_at"),
        "current": forecast_bundle.get("current"),
        "forecast_series": forecast_series,
        "daily": forecast_bundle.get("daily") or [],
    }
