# app/schemas/climate_schema.py

from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class SensorLinkType(str, Enum):
    """Supported restoration link types in sensor_links."""

    FALLBACK = "fallback"
    VIRTUAL = "virtual"


class BranchState(str, Enum):
    """Heating branch activity pairing state for period_link_stats."""

    BOTH_ON = "both_on"
    SOURCE_ONLY = "source_only"
    TARGET_ONLY = "target_only"
    BOTH_OFF = "both_off"


class SensorMetricValues(BaseModel):
    """Per-sensor climate metrics extracted from a table_sensor_data row."""

    model_config = ConfigDict(from_attributes=True)

    temp: Optional[float] = Field(default=None, description="Temperature, C")
    humi: Optional[float] = Field(default=None, ge=0.0, le=100.0, description="Relative humidity, %")
    a_humi: Optional[float] = Field(default=None, ge=0.0, description="Absolute humidity, g/m3")
    dp: Optional[float] = Field(default=None, description="Dew point temperature, C")
    voltage: Optional[float] = Field(default=None, ge=0.0, description="Battery voltage, V")
    sensor_or_calc: bool = Field(
        default=False,
        description="True when read from a live source, False when calculated or restored",
    )


class SensorReading(BaseModel):
    """Dynamic row schema for table_sensor_data."""

    model_config = ConfigDict(from_attributes=True, extra="allow")

    id: Optional[int] = Field(default=None, ge=1, description="Polling cycle identifier")
    timestamp: str = Field(min_length=1, description="Cycle timestamp (YYYY-MM-DD HH:MM:SS)")

    def get_sensor_metrics(self, sensor_id: int) -> SensorMetricValues:
        """Extract typed metric values for a specific sensor_id from dynamic fields."""
        extra: dict[str, Any] = self.__pydantic_extra__ or {}
        raw_flag = extra.get(f"sensor_or_calc_{sensor_id}")
        return SensorMetricValues(
            temp=extra.get(f"temp_{sensor_id}"),
            humi=extra.get(f"humi_{sensor_id}"),
            a_humi=extra.get(f"a_humi_{sensor_id}"),
            dp=extra.get(f"dp_{sensor_id}"),
            voltage=extra.get(f"voltage_{sensor_id}"),
            sensor_or_calc=bool(raw_flag) if raw_flag is not None else False,
        )


class SensorLinkSchema(BaseModel):
    """Validation schema for sensor_links restoration rules."""

    model_config = ConfigDict(from_attributes=True)

    id: Optional[int] = Field(default=None, ge=1)
    target_sensor_id: int = Field(ge=1, description="Restored sensor id (name_sensor.id)")
    source_sensor_id: int = Field(ge=1, description="Donor sensor id (name_sensor.id)")
    link_type: SensorLinkType = Field(default=SensorLinkType.FALLBACK)
    temp_offset: float = Field(default=0.0, description="Static temperature offset, C")
    temp_gradient_per_m: float = Field(default=0.0, description="Temperature gradient per meter, C/m")
    ah_ratio: float = Field(default=1.0, gt=0.0, description="Target/source absolute humidity ratio")
    priority: int = Field(default=1, ge=1, description="Ascending link evaluation priority")
    auto_calibrated_at: Optional[str] = Field(default=None, description="Last auto-calibration timestamp")
    calibration_pairs: int = Field(default=0, ge=0, description="Number of real pairs used for auto-calibration")

    @model_validator(mode="after")
    def validate_distinct_sensors(self) -> "SensorLinkSchema":
        if self.target_sensor_id == self.source_sensor_id:
            raise ValueError("target_sensor_id and source_sensor_id must differ.")
        return self


class PeriodLinkStats(BaseModel):
    """Validation schema for period_link_stats records."""

    model_config = ConfigDict(from_attributes=True)

    id: Optional[int] = Field(default=None, ge=1)
    period_kind: str = Field(min_length=1, description="Period kind: 'ventilation' or 'heating'")
    period_id: int = Field(ge=1, description="Starting cycle id of the period")
    link_id: int = Field(ge=1, description="Foreign key to sensor_links.id")
    branch_state: str = Field(default=BranchState.BOTH_ON.value, description="Heating branch state pairing")
    real_pairs: int = Field(default=0, ge=0)
    start_diff: Optional[float] = None
    diff_before: Optional[float] = None
    diff_median: Optional[float] = None
    diff_end: Optional[float] = None
    ah_ratio_median: Optional[float] = Field(default=None, gt=0.0)


class HeatingBranchRecord(BaseModel):
    """Validation schema for dynamic heating_branches table."""

    model_config = ConfigDict(from_attributes=True)

    id: Optional[int] = Field(default=None, ge=1)
    name: str = Field(min_length=1, max_length=100)
    is_active: bool = True
    heat_weight: float = Field(default=1.0, gt=0.0)
    loss_coeff_k: Optional[float] = Field(default=None, ge=0.0)
    sort_order: int = Field(default=0, ge=0)
    updated_at: Optional[str] = None


class WeatherSiteRecord(BaseModel):
    """Validation schema for weather_site_table entries."""

    model_config = ConfigDict(from_attributes=True)

    id: Optional[int] = Field(default=None, ge=1)
    timestamp: str = Field(min_length=1)
    site_temp: float
    site_humi: float = Field(ge=0.0, le=100.0)
    site_ah: float = Field(ge=0.0)
    name_site: Optional[str] = None

    @field_validator("name_site", mode="before")
    @classmethod
    def clean_site_name(cls, value: object) -> Optional[str]:
        if value is None:
            return None
        text = str(value).strip()
        return text or None


class GraphSensorPoint(BaseModel):
    """Time-series point for chart rendering."""

    model_config = ConfigDict(from_attributes=True, extra="allow")

    id: int = Field(ge=1)
    timestamp: str = Field(min_length=1)
    vent_status: int = Field(default=0, ge=0, le=1)
    heat_status: int = Field(default=0, ge=0, le=1)
