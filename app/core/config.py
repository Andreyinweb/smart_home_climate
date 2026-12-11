# app/core/config.py

import sys
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import (
    BaseModel,
    Field,
    SecretStr,
    computed_field,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.languages import normalize_language


class WeatherProvider(str, Enum):
    TOMORROW = "TOMORROW"
    OPENWEATHERMAP = "OPENWEATHERMAP"
    OPEN_METEO = "OPEN_METEO"
    MET_NO = "MET_NO"


class ProgrammerMode(str, Enum):
    PROGRAMMER_CONST = "PROGRAMMER_CONST"
    PROGRAMMER_TEMPORARILY_CONST = "PROGRAMMER_TEMPORARILY_CONST"
    PROGRAMMER_TEMPORARILY_WEEK = "PROGRAMMER_TEMPORARILY_WEEK"
    PROGRAMMER_WEEK = "PROGRAMMER_WEEK"


class AppEnv(str, Enum):
    PRODUCTION = "PRODUCTION"
    STAGING = "STAGING"
    DEVELOPMENT = "DEVELOPMENT"
    PREVIOUS = "PREVIOUS"
    # TODO: добавлен режим демо — режим демо
    DEMO = "DEMO"


class ClimatePhysicsDefaults(BaseModel):
    """
    IMPORTANT: Values in this class can be adjusted directly in code.
    Default physics, gas, and programmer settings are defined here.
    """

    absolute_humidity_tolerance: float = Field(
        default=0.5, description="Absolute humidity difference tolerance (g/m3)"
    )
    minimum_humidity: float = Field(
        default=65.0, description="Minimum allowed relative humidity (%)"
    )
    target_rh: float = Field(
        default=70.0, description="Target relative humidity (%)"
    )
    dangerous_humidity: float = Field(
        default=75.0, description="Dangerous relative humidity threshold (%)"
    )

    price_gas: float = Field(default=7.96, description="Gas price per cubic meter")
    hot_water_per_hour: float = Field(
        default=0.0457, description="Hot water gas consumption per hour (m3/h)"
    )
    start_of_month_gas_meter: float = Field(
        default=36870.0, description="Gas meter reading at the start of the month (m3)"
    )

    minimum_temperature: float = Field(
        default=13.0, description="Minimum allowed temperature (C)"
    )
    target_temperature: float = Field(
        default=22.0, description="Target temperature (C)"
    )
    maximum_temperature: float = Field(
        default=26.0, description="Maximum allowed temperature (C)"
    )
    hysteresis_temperature: float = Field(
        default=1.0, description="Temperature hysteresis dead band (C)"
    )
    programmer_mode: ProgrammerMode = Field(
        default=ProgrammerMode.PROGRAMMER_CONST,
        description="Temperature programmer operating mode",
    )
    humidity_programmer: bool = Field(
        default=False,
        description="Humidity programmer enabled flag",
    )
    days_week_mode: Dict[str, List[str]] = Field(
        default_factory=lambda: {
            "week": ["Mo_Su"],
            "weekdays": ["Mo_Fr", "Sa_Su"],
            "weekdays_weekend": ["Mo_Fr", "Sa", "Su"],
            "day": ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"],
        },
        description="Weekly programmer day-group mapping",
    )


class Settings(BaseSettings, ClimatePhysicsDefaults):
    model_config = SettingsConfigDict(
        env_file=(
            "/etc/climat_app/config.env",
            Path.home() / ".config/climat_app/config.env",
            ".env",
        ),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Application mode and language ---
    # TODO: значение по умолчанию APP_ENV установлено в DEMO — режим демо
    app_env: AppEnv = Field(default=AppEnv.DEMO, alias="APP_ENV")
    app_language: str = Field(default="en", alias="APP_LANGUAGE")

    # --- Paths (AppConfig & DatabaseConfig) ---
    project_dir: Path = Field(default_factory=Path.cwd, alias="PROJECT_DIR")
    log_dir: Path = Field(default=Path("logs"), alias="LOG_DIR")
    work_log: Optional[Path] = Field(default=None, alias="WORK_LOG")
    api_log: Optional[Path] = Field(default=None, alias="API_LOG")
    backup: Path = Field(default=Path("backup"), alias="BACKUP")

    db_dir: Path = Field(default=Path("."), alias="DB_DIR")
    db_name: str = Field(default="climate_data.sqlite3", alias="DB_NAME")

    # --- Weather provider and API keys ---
    site_weather: WeatherProvider = Field(
        default=WeatherProvider.MET_NO, alias="SITE_WEATHER"
    )
    openweathermap_api_key: Optional[SecretStr] = Field(
        default=None, alias="OPENWEATHERMAP_API_KEY"
    )
    tomorrow_api_key: Optional[SecretStr] = Field(
        default=None, alias="TOMORROW_API_KEY"
    )

    # --- Polling intervals and timeouts ---
    interval_seconds: int = Field(default=300, alias="INTERVAL_SECONDS", ge=1)
    previous_interval_in_seconds: int = Field(
        default=300, alias="INTERVAL_SECONDS", ge=1
    )
    max_retries: int = Field(default=5, alias="MAX_RETRIES", ge=1)
    connection_timeout: float = Field(
        default=15.0, alias="CONNECTION_TIMEOUT", gt=0
    )
    website_return_time: int = Field(default=300, alias="WEBSITE_RETURN_TIME", ge=0)

    # --- Boiler USB relay settings ---
    relay_id: str = Field(default="959BI_1", alias="RELAY_ID")
    relay_inverted: bool = Field(default=False, alias="RELAY_INVERTED")
    relay_timeout: float = Field(default=2.0, alias="RELAY_TIMEOUT")
    relay_max_retries: int = Field(default=3, alias="RELAY_MAX_RETRIES")

    # --- Web server and geolocation ---
    server_host: str = Field(default="0.0.0.0", alias="SERVER_HOST")
    server_port: int = Field(default=8000, alias="SERVER_PORT", ge=1, le=65535)
    location_lat: float = Field(default=50.4501, alias="LOCATION_LAT")
    location_lon: float = Field(default=30.5234, alias="LOCATION_LON")

    # --- Computed properties ---
    @computed_field
    @property
    def db_path(self) -> Path:
        return self.db_dir / self.db_name

    @computed_field
    @property
    def active_weather_api_key(self) -> Optional[SecretStr]:
        if self.site_weather == WeatherProvider.OPENWEATHERMAP:
            return self.openweathermap_api_key
        if self.site_weather == WeatherProvider.TOMORROW:
            return self.tomorrow_api_key
        return None

    # --- Input normalization ---
    @model_validator(mode="before")
    @classmethod
    def drop_empty_env_strings(cls, data: Any) -> Any:
        """Drop empty string values from env files so field defaults apply."""
        if not isinstance(data, dict):
            return data
        return {
            key: value
            for key, value in data.items()
            if not (isinstance(value, str) and not value.strip())
        }

    @field_validator("app_env", "site_weather", mode="before")
    @classmethod
    def normalize_upper_enum(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().upper()
        return value

    @field_validator("app_language", mode="before")
    @classmethod
    def normalize_app_language(cls, value: Any) -> str:
        return normalize_language(value)

    # --- Path and provider key validation ---
    @model_validator(mode="after")
    def validate_all_dependencies(self) -> "Settings":
        if not self.log_dir.is_absolute():
            self.log_dir = self.project_dir / self.log_dir

        if not self.backup.is_absolute():
            self.backup = self.project_dir / self.backup

        if not self.db_dir.is_absolute():
            self.db_dir = self.project_dir / self.db_dir

        if self.work_log is None:
            self.work_log = self.log_dir / "work_log.log"
        elif not self.work_log.is_absolute():
            self.work_log = self.project_dir / self.work_log

        if self.api_log is None:
            self.api_log = self.log_dir / "api_log.log"
        elif not self.api_log.is_absolute():
            self.api_log = self.project_dir / self.api_log

        # API keys are checked only for providers that require authentication.
        # MET_NO and OPEN_METEO work without keys.
        if self.site_weather in (
            WeatherProvider.TOMORROW,
            WeatherProvider.OPENWEATHERMAP,
        ):
            active_key = self.active_weather_api_key
            if not active_key or not active_key.get_secret_value().strip():
                raise ValueError(
                    f"Missing valid API key for selected SITE_WEATHER='{self.site_weather.value}'."
                )

        return self

    def create_required_directories(self) -> None:
        for folder in (self.log_dir, self.backup, self.db_dir):
            folder.mkdir(parents=True, exist_ok=True)


try:
    settings = Settings()
    settings.create_required_directories()
except Exception as e:
    print(f"Configuration load error: {e}")
    sys.exit(1)
