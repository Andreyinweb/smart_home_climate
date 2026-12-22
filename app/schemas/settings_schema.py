# app/schemas/settings_schema.py

from typing import Literal, Optional
from pydantic import BaseModel, ConfigDict, Field


SupportedLanguage = Literal["ru", "uk", "de", "en"]
SupportedWeatherProvider = Literal["OPEN_METEO", "MET_NO", "OPENWEATHERMAP", "TOMORROW"]
SupportedBackupInterval = Literal["cycle", "hour", "day"]


class SystemSettings(BaseModel):
    """Schema representing a settings record from the database (settings_table)."""

    model_config = ConfigDict(from_attributes=True)

    id: int = Field(default=1, description="ID of the single settings record")
    timestamp: str = Field(
        description="Timestamp of the last settings update (YYYY-MM-DD HH:MM:SS)"
    )
    interval_seconds: int = Field(
        ge=1, description="Sensor polling interval in seconds"
    )
    previous_interval_in_seconds: int = Field(
        ge=1, description="Previous sensor polling interval in seconds"
    )
    max_retries: int = Field(
        ge=1, description="Maximum number of retries after a failed request"
    )
    connection_timeout: float = Field(
        default=15.0, gt=0, description="BLE connection timeout in seconds"
    )
    website_return_time: int = Field(
        ge=0, description="Delay before returning to weather site data (seconds)"
    )

    # Physical and climate thresholds
    absolute_humidity_tolerance: float = Field(
        description="Absolute humidity difference tolerance for ventilation (g/m3)"
    )
    minimum_humidity: float = Field(
        description="Minimum allowed relative humidity (%)"
    )
    target_rh: float = Field(description="Target relative humidity (%)")
    dangerous_humidity: float = Field(
        description="Dangerous relative humidity threshold (%)"
    )

    # Gas tariff and hot water usage
    price_gas: float = Field(description="Gas price per cubic meter")
    hot_water_per_hour: float = Field(
        description="Gas used for hot water per hour (m3/h)"
    )

    # Temperature thresholds
    minimum_temperature: float = Field(
        description="Minimum allowed temperature (C)"
    )
    target_temperature: float = Field(description="Target temperature (C)")
    maximum_temperature: float = Field(
        description="Maximum allowed temperature (C)"
    )
    hysteresis_temperature: float = Field(
        default=1.0, description="Temperature hysteresis dead band (C)"
    )

    # Programmer, weather provider and language settings
    programmer_mode: str = Field(
        default="PROGRAMMER_CONST", description="Temperature programmer mode"
    )
    humidity_programmer: bool = Field(
        default=False, description="Humidity programmer enabled flag"
    )
    language: SupportedLanguage = Field(
        default="en", description="System language code (ru, uk, de, en)"
    )
    site_weather: SupportedWeatherProvider = Field(
        default="MET_NO",
        description="Permanent weather provider used in the polling cycle",
    )
    gas_sensor_id: Optional[int] = Field(
        default=None,
        ge=2,
        description="Indoor sensor ID used for new gas_table calculations",
    )
    backup_interval: SupportedBackupInterval = Field(
        default="day",
        description="Automatic database backup interval (cycle, hour, day)",
    )
    backup_max_count: int = Field(
        default=5,
        ge=5,
        description="Maximum number of backup files to retain (minimum 5)",
    )


class SystemSettingsUpdate(BaseModel):
    """Schema for partial updates to settings_table."""

    interval_seconds: Optional[int] = Field(default=None, ge=1)
    previous_interval_in_seconds: Optional[int] = Field(default=None, ge=1)
    max_retries: Optional[int] = Field(default=None, ge=1)
    connection_timeout: Optional[float] = Field(default=None, gt=0)
    website_return_time: Optional[int] = Field(default=None, ge=0)

    absolute_humidity_tolerance: Optional[float] = None
    minimum_humidity: Optional[float] = None
    target_rh: Optional[float] = None
    dangerous_humidity: Optional[float] = None

    price_gas: Optional[float] = None
    hot_water_per_hour: Optional[float] = None

    minimum_temperature: Optional[float] = None
    target_temperature: Optional[float] = None
    maximum_temperature: Optional[float] = None
    hysteresis_temperature: Optional[float] = None

    programmer_mode: Optional[str] = None
    humidity_programmer: Optional[bool] = None
    language: Optional[SupportedLanguage] = None
    site_weather: Optional[SupportedWeatherProvider] = None
    gas_sensor_id: Optional[int] = Field(default=None, ge=2)
    backup_interval: Optional[SupportedBackupInterval] = None
    backup_max_count: Optional[int] = Field(default=None, ge=5)
