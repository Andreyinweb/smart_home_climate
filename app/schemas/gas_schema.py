# app/schemas/gas_schema.py

import math
from typing import Any, List, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


class GasUpdateInputSchema(BaseModel):
    """Input payload for submitting gas meter readings."""

    gas_meter: float = Field(
        ..., gt=0, description="Current gas meter reading (m3)"
    )
    coolant_temp: float = Field(
        ..., gt=0, le=120, description="Boiler coolant (supply) temperature (C)"
    )
    start_of_month_gas_meter: Optional[float] = Field(
        default=None, ge=0, description="Start-of-month gas meter reading (m3)"
    )

    @field_validator("gas_meter")
    @classmethod
    def validate_gas_meter(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("Gas meter reading must be a finite number.")
        return round(value, 3)

    @field_validator("coolant_temp")
    @classmethod
    def validate_coolant_temp(cls, value: float) -> float:
        if not math.isfinite(value) or value <= 0 or value > 120:
            raise ValueError("Coolant temperature must be between 0 and 120 C.")
        return round(value, 1)

    @field_validator("start_of_month_gas_meter")
    @classmethod
    def validate_start_of_month(cls, value: Optional[float]) -> Optional[float]:
        if value is not None:
            if not math.isfinite(value):
                raise ValueError("Start-of-month reading must be a finite number.")
            return round(value, 3)
        return value


class GasRecordSchema(BaseModel):
    """Full schema matching gas_table in SQLite."""

    model_config = ConfigDict(from_attributes=True)

    id: int = Field(ge=1)
    timestamp: str
    name_id: Optional[int] = None
    start_of_month_gas_meter: Optional[float] = None
    gas_meter: Optional[float] = None
    coolant_temp: Optional[float] = None
    gas_difference: Optional[float] = None
    average_street_temp: Optional[float] = None
    average_indoor_temp: Optional[float] = None
    delta_T: Optional[float] = None
    gas_per_hour: Optional[float] = None
    gas_per_day: Optional[float] = None
    gas_per_month: Optional[float] = None
    boiler_hours_month: Optional[float] = None
    gas_per_boiler_hour: Optional[float] = None
    gas_interval_hour: Optional[float] = None
    gas_interval_day: Optional[float] = None
    boiler_hours_interval: Optional[float] = None
    gas_interval_boiler_hour: Optional[float] = None
    delta_T_interval: Optional[float] = None
    interval_coefficient_gas: Optional[float] = None
    hot_water_per_month: Optional[float] = None
    hot_water_per_hour: Optional[float] = None
    coefficient_gas: Optional[float] = None
    price_gas: Optional[float] = None
    cost_of_gas: Optional[float] = None
    gas_forecast: Optional[float] = None
    projected_price: Optional[float] = None


class BranchHeatLossMetric(BaseModel):
    """Per-branch heat-loss coefficient summary for gas analytics."""

    id: int
    name: str
    is_active: bool = True
    heat_weight: float = 1.0
    loss_coeff_k: Optional[float] = None
    active_share: Optional[float] = None


class GasPageContextSchema(BaseModel):
    """Template context model for the /gas summary and input page."""

    website_return_time: int = 60
    current_gas: str = "—"
    start_of_month_gas: str = "0.000"
    gas_input_value: str = ""
    coolant_temp_input_value: str = ""
    start_gas_input_value: str = ""
    gas_difference: str = "0.000"
    cost_of_gas: str = "0.00"
    coolant_temp_display: str = "—"
    gas_per_boiler_hour_display: str = "—"
    gas_interval_boiler_hour_display: str = "—"
    timestamp: str = "—"
    error: Optional[str] = None
    branch_analytics: List[Any] = Field(default_factory=list)
    total_active_k: Optional[float] = None
    branch_forecast_note: Optional[str] = None
