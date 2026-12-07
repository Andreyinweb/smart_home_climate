# app/schemas/sensor_schema.py

import re
from enum import Enum
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.languages import t

_MAC_RE = re.compile(r"^([0-9A-F]{2}:){5}[0-9A-F]{2}$")


class SensorRole(str, Enum):
    TEMPERATURE = "temperature"
    HUMIDITY = "humidity"
    MONITOR = "monitor"
    STREET = "street"
    TEMPERATURE_HUMIDITY = "temperature_humidity"


class SensorLinkType(str, Enum):
    FALLBACK = "fallback"
    VIRTUAL = "virtual"


INDOOR_SENSOR_ROLES = (
    SensorRole.TEMPERATURE_HUMIDITY.value,
    SensorRole.TEMPERATURE.value,
    SensorRole.HUMIDITY.value,
    SensorRole.MONITOR.value,
    SensorRole.STREET.value,
)


class SensorRecord(BaseModel):
    """Schema representing a sensor entry in name_sensor."""

    model_config = ConfigDict(from_attributes=True)

    id: int = Field(ge=1, description="Sensor ID used as column suffix in table_sensor_data")
    name: str = Field(min_length=1, max_length=100, description="Display name of the sensor")
    mac: Optional[str] = Field(default=None, description="Bluetooth MAC address")
    room: Optional[str] = Field(default=None, max_length=100, description="Room name")
    height: float = Field(default=0.0, description="Installation height in meters")
    role: SensorRole = Field(default=SensorRole.MONITOR, description="Sensor role in the system")
    is_real: bool = Field(default=True, description="True for physical BLE sensor, False for virtual")
    branch: int = Field(default=0, ge=0, description="Heating branch id (0 = unassigned)")
    sort_order: int = Field(default=0, ge=0, description="Display order")
    enabled: bool = Field(default=True, description="Active flag (False means archived)")
    updated_at: Optional[str] = Field(default=None, description="Last update timestamp")

    @field_validator("name", mode="before")
    @classmethod
    def clean_name(cls, value: object) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError(t("sensors.err_empty_name"))
        return text

    @field_validator("room", mode="before")
    @classmethod
    def clean_room(cls, value: object) -> Optional[str]:
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    @field_validator("mac", mode="before")
    @classmethod
    def normalize_mac(cls, value: object) -> Optional[str]:
        if value is None:
            return None
        text = str(value).strip().replace("-", ":").upper()
        if not text:
            return None
        if not _MAC_RE.fullmatch(text):
            raise ValueError(t("sensors.err_invalid_mac", mac=repr(value)))
        return text

    @model_validator(mode="after")
    def validate_source_rules(self) -> "SensorRecord":
        if not self.is_real:
            self.mac = None
        elif self.mac is None:
            raise ValueError(t("sensors.err_mac_required", name=self.name))

        # Outdoor sensor #1 (Street) cannot be disabled.
        if self.id == 1:
            self.enabled = True
            self.name = t("sensors.street_name")
            self.role = SensorRole.MONITOR

        return self


class SensorLinkRecord(BaseModel):
    """Schema representing a restoration link entry in sensor_links."""

    model_config = ConfigDict(from_attributes=True)

    id: Optional[int] = Field(default=None, ge=1)
    target_sensor_id: int = Field(ge=1)
    source_sensor_id: int = Field(ge=1)
    link_type: SensorLinkType = Field(default=SensorLinkType.FALLBACK)
    temp_offset: float = Field(default=0.0)
    temp_gradient_per_m: float = Field(default=0.0)
    ah_ratio: float = Field(default=1.0, gt=0.0)
    priority: int = Field(default=1, ge=1)
    auto_calibrated_at: Optional[str] = Field(default=None)
    calibration_pairs: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def validate_distinct_sensors(self) -> "SensorLinkRecord":
        if self.target_sensor_id == self.source_sensor_id:
            raise ValueError(t("sensors.err_link_self"))
        return self


class ManualSensorReadingInput(BaseModel):
    """Input schema for recording a manual non-BLE thermometer/hygrometer reading."""

    sensor_id: int = Field(ge=2)
    temp: float = Field(ge=-60.0, le=80.0)
    humi: Optional[float] = Field(default=None, ge=0.0, le=100.0)
    timestamp: Optional[str] = None
    notes: Optional[str] = Field(default=None, max_length=250)

    @field_validator("notes", mode="before")
    @classmethod
    def clean_notes(cls, value: object) -> Optional[str]:
        if value is None:
            return None
        text = str(value).strip()
        return text or None


class ManualSensorReadingUpdateInput(BaseModel):
    """Input schema for editing temp and optional humi of an existing manual reading."""

    temp: float = Field(ge=-60.0, le=80.0)
    humi: Optional[float] = Field(default=None, ge=0.0, le=100.0)


class ManualSensorReadingRecord(BaseModel):
    """Row schema for manual_sensor_readings."""

    model_config = ConfigDict(from_attributes=True)

    id: int = Field(ge=1)
    sensor_id: int = Field(ge=1)
    timestamp: str
    cycle_id: Optional[int] = None
    temp: float
    humi: Optional[float] = None
    a_humi: Optional[float] = None
    system_state: str = "rest"
    applied_calibration: bool = False
    notes: Optional[str] = None
    created_at: str


class SensorTransferRequest(BaseModel):
    """Input schema for atomic physical-to-virtual sensor transfer wizard."""

    old_sensor_id: int = Field(ge=2)
    new_name: str = Field(min_length=1, max_length=100)
    new_room: Optional[str] = Field(default=None, max_length=100)
    new_mac: str
    new_height: float = 0.0
    new_role: SensorRole = SensorRole.TEMPERATURE_HUMIDITY
    new_branch: int = Field(default=0, ge=0)
    link_as_virtual: bool = True
    update_heating_pointers: bool = True

    @field_validator("new_name", mode="before")
    @classmethod
    def clean_new_name(cls, value: object) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError(t("sensors.err_empty_name"))
        return text

    @field_validator("new_room", mode="before")
    @classmethod
    def clean_new_room(cls, value: object) -> Optional[str]:
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    @field_validator("new_mac", mode="before")
    @classmethod
    def normalize_new_mac(cls, value: object) -> str:
        text = str(value or "").strip().replace("-", ":").upper()
        if not _MAC_RE.fullmatch(text):
            raise ValueError(t("sensors.err_invalid_mac", mac=repr(value)))
        return text
