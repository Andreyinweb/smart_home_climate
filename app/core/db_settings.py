# app/core/db_settings.py

"""
Access to system settings in the database (settings_table) via app/db/crud.py.

Public interface:
- get_settings_db(log_to_api=False) -> Optional[SystemSettings]: Read settings (id=1).
- update_settings(update_dto, settings_id=1, log_to_api=False) -> Optional[SystemSettings]: Partially update settings.

Behavior notes:
- If the settings row does not exist, functions return None.
- In update_settings, all fields are validated via SystemSettings BEFORE writing to the DB;
  invalid data raises pydantic.ValidationError and nothing is written.
"""

import logging
from datetime import datetime
from typing import Any, Optional

from app.core.languages import set_current_language, t
from app.db import crud
from app.schemas.settings_schema import SystemSettings, SystemSettingsUpdate

work_log = logging.getLogger("climat_app.db_settings")
api_log = logging.getLogger("api_app.db_settings")


def _logger(log_to_api: bool) -> logging.Logger:
    """Return api_log (True) or work_log (False)."""
    return api_log if log_to_api else work_log


def _sync_runtime_weather_provider(raw_provider: Any) -> None:
    """Keep config.settings.site_weather synchronized with persisted settings_table."""
    from app.core.config import WeatherProvider, settings

    val = str(raw_provider or "").strip().upper()
    if val in {p.value for p in WeatherProvider}:
        settings.site_weather = WeatherProvider(val)


async def _read_settings(
    settings_id: int, log_to_api: bool
) -> Optional[SystemSettings]:
    """
    Read a settings row by id and validate all fields through SystemSettings.

    :param settings_id: Settings row identifier.
    :param log_to_api: Use api_log (True) or work_log (False).
    :return: SystemSettings instance, or None if the row does not exist.
    :raises pydantic.ValidationError: If any field in the DB row fails validation.
    """
    rows = await crud.get(
        "settings_table", pk=settings_id, pk_col="id", log_to_api=log_to_api
    )
    if not rows:
        _logger(log_to_api).warning(
            f"Settings record id={settings_id} not found in 'settings_table'."
        )
        return None
    row = dict(rows[0])
    if not row.get("site_weather") or row.get("connection_timeout") is None:
        from app.core.config import settings as cfg_settings

        if not row.get("site_weather"):
            row["site_weather"] = (
                cfg_settings.site_weather.value
                if hasattr(cfg_settings.site_weather, "value")
                else str(cfg_settings.site_weather)
            )
        if row.get("connection_timeout") is None:
            row["connection_timeout"] = cfg_settings.connection_timeout

    raw_interval = str(row.get("backup_interval") or "").strip().lower()
    row["backup_interval"] = (
        raw_interval if raw_interval in ("cycle", "hour", "day") else "day"
    )

    raw_max_count = row.get("backup_max_count")
    try:
        parsed_max_count = int(raw_max_count) if raw_max_count is not None else 5
    except (TypeError, ValueError):
        parsed_max_count = 5
    row["backup_max_count"] = max(5, parsed_max_count)

    raw_gas_sensor = row.get("gas_sensor_id")
    if raw_gas_sensor is None or isinstance(raw_gas_sensor, bool):
        row["gas_sensor_id"] = None
    else:
        try:
            parsed_gas_sensor = int(raw_gas_sensor)
            row["gas_sensor_id"] = parsed_gas_sensor if parsed_gas_sensor >= 2 else None
        except (TypeError, ValueError):
            row["gas_sensor_id"] = None

    validated = SystemSettings.model_validate(row)
    set_current_language(validated.language)
    _sync_runtime_weather_provider(validated.site_weather)
    return validated


async def get_settings_db(log_to_api: bool = False) -> Optional[SystemSettings]:
    """
    Fetch system settings (record id=1) from the database and validate all fields.

    :param log_to_api: Use api_log (True) or work_log (False).
    :return: SystemSettings instance, or None if missing.
    :raises pydantic.ValidationError: If the DB record fails validation.
    """
    return await _read_settings(1, log_to_api)


async def update_settings(
    update_dto: SystemSettingsUpdate,
    settings_id: int = 1,
    log_to_api: bool = False,
) -> Optional[SystemSettings]:
    """
    Partially update system settings: only fields explicitly set in update_dto are changed.

    Flow: read current record, apply changes, update timestamp, validate all fields
    through SystemSettings, and upsert into settings_table. If update_dto has no set
    fields, no database write is performed.

    :param update_dto: DTO containing fields to update.
    :param settings_id: Settings row identifier (defaults to 1).
    :param log_to_api: Use api_log (True) or work_log (False).
    :return: Updated SystemSettings, current SystemSettings if unchanged, or None if missing.
    :raises pydantic.ValidationError: If resulting data is invalid (nothing is written to DB).
    """
    logger = _logger(log_to_api)

    await crud.add_columns(
        "settings_table",
        {
            "site_weather": "TEXT DEFAULT 'MET_NO'",
            "connection_timeout": "REAL DEFAULT 15.0",
            "gas_sensor_id": "INTEGER",
            "backup_interval": "TEXT DEFAULT 'day'",
            "backup_max_count": "INTEGER DEFAULT 5",
        },
        log_to_api=log_to_api,
    )

    current = await _read_settings(settings_id, log_to_api)
    if current is None:
        logger.error(
            f"Cannot update settings: record id={settings_id} does not exist."
        )
        return None

    changes = update_dto.model_dump(exclude_unset=True)
    if not changes:
        return current

    data = current.model_dump()
    data.update(changes)
    data["id"] = settings_id
    data["timestamp"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    updated = SystemSettings.model_validate(data)

    await crud.upsert(
        "settings_table", [updated.model_dump()], pk_col="id", log_to_api=log_to_api
    )
    set_current_language(updated.language)
    _sync_runtime_weather_provider(updated.site_weather)
    if "language" in changes:
        await sync_street_sensor_name(updated.language, log_to_api=log_to_api)
    logger.debug(f"Settings id={settings_id} updated: {sorted(changes)}.")
    return updated


async def sync_street_sensor_name(lang: str, log_to_api: bool = False) -> None:
    """Update outdoor sensor (#1) name in name_sensor to match the specified language."""
    try:
        rows = await crud.get("name_sensor", pk=1, pk_col="id", log_to_api=log_to_api)
        if not rows:
            return
        target_name = t("sensors.street_name", lang=lang)
        row = dict(rows[0])
        if row.get("name") != target_name:
            row["name"] = target_name
            row["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            await crud.upsert("name_sensor", [row], pk_col="id", log_to_api=log_to_api)
            _logger(log_to_api).info(
                f"Renamed outdoor sensor (#1) to '{target_name}' for language '{lang}'."
            )
    except Exception as exc:
        _logger(log_to_api).debug(
            f"Skipped outdoor sensor (#1) rename for language '{lang}': {exc}"
        )
