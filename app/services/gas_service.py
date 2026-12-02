# app/services/gas_service.py

import asyncio
import calendar
import logging
import sqlite3
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from app.core.config import settings
from app.core.db_settings import get_settings_db
from app.core.languages import t
from app.db.connection import get_db_connection
import app.db.crud as db
from app.db import queries
from app.schemas.gas_schema import GasUpdateInputSchema

api_log = logging.getLogger("api_app.services.gas")

_DATETIME_FORMAT = "%Y-%m-%d %H:%M:%S"


class GasEngineService:
    """Service for gas consumption calculation, interval analytics, and persistence."""

    @staticmethod
    def _parse_dt(timestamp_str: str) -> Optional[datetime]:
        """Parse standard SQLite timestamp string into datetime."""
        if not timestamp_str:
            return None
        try:
            return datetime.strptime(str(timestamp_str)[:19], _DATETIME_FORMAT)
        except (ValueError, TypeError):
            return None

    @classmethod
    def calculate_hours_passed(cls, timestamp_str: str) -> float:
        """Return hours elapsed since the beginning of the month."""
        dt = cls._parse_dt(timestamp_str)
        if dt is None:
            return 0.0
        hours = (dt.day - 1) * 24 + dt.hour + dt.minute / 60.0 + dt.second / 3600.0
        return max(0.0, hours)

    @classmethod
    def calculate_interval_hours(
        cls, prev_timestamp_str: Optional[str], cur_timestamp_str: str
    ) -> float:
        """Return elapsed hours between two timestamps."""
        dt_prev = cls._parse_dt(prev_timestamp_str or "")
        dt_cur = cls._parse_dt(cur_timestamp_str)
        if dt_prev is None or dt_cur is None:
            return 0.0
        hours = (dt_cur - dt_prev).total_seconds() / 3600.0
        return max(0.0, hours)

    @classmethod
    def get_days_in_month(cls, timestamp_str: str) -> int:
        """Return number of calendar days in the timestamp's month."""
        dt = cls._parse_dt(timestamp_str)
        if dt is None:
            return 30
        return calendar.monthrange(dt.year, dt.month)[1]

    @staticmethod
    def _get_table_columns_sync(conn: sqlite3.Connection, table: str) -> set[str]:
        """Return set of existing column names for a SQLite table."""
        rows = db.query_sync(
            f"PRAGMA table_info({table});", conn=conn, log_to_api=True
        )
        return {str(row["name"]) for row in rows if row.get("name")}

    @staticmethod
    def _resolve_sensor_ids_sync(
        conn: sqlite3.Connection,
    ) -> Tuple[Optional[int], Optional[int]]:
        """
        Resolve street and indoor temperature sensor IDs from name_sensor and heating_table.

        Indoor sensor comes from heating_table.name_id_temp when configured and enabled,
        with role-based fallback ('temperature' -> 'temperature_humidity' -> id=2 -> first indoor).
        """
        sensors = db.get_sync(
            "name_sensor",
            where={"enabled": 1},
            order_col="sort_order",
            order_asc=True,
            conn=conn,
            log_to_api=True,
        )
        sensors.sort(key=lambda r: (int(r.get("sort_order", 0) or 0), int(r["id"])))

        street_sensor = next(
            (s for s in sensors if s.get("role") == "street"), None
        ) or next((s for s in sensors if int(s["id"]) == 1), None)
        street_id = int(street_sensor["id"]) if street_sensor else 1

        indoor = [s for s in sensors if int(s["id"]) >= 2]
        indoor_ids = {int(s["id"]) for s in indoor}

        indoor_id: Optional[int] = None
        heating_rows = db.get_sync(
            "heating_table", pk=1, pk_col="id", conn=conn, log_to_api=True
        )
        heat_row = heating_rows[0] if heating_rows else None
        raw_temp_id = heat_row.get("name_id_temp") if heat_row else None
        if raw_temp_id is not None:
            try:
                candidate = int(raw_temp_id)
                if candidate in indoor_ids:
                    indoor_id = candidate
            except (TypeError, ValueError):
                indoor_id = None

        if indoor_id is None:
            chosen = (
                next((s for s in indoor if s.get("role") == "temperature"), None)
                or next(
                    (s for s in indoor if s.get("role") == "temperature_humidity"),
                    None,
                )
                or next((s for s in indoor if int(s["id"]) == 2), None)
                or (indoor[0] if indoor else None)
            )
            indoor_id = int(chosen["id"]) if chosen else None

        return street_id, indoor_id

    @staticmethod
    def _query_avg_temp_sync(
        conn: sqlite3.Connection,
        sensor_columns: set[str],
        sensor_id: Optional[int],
        start_ts: str,
        end_ts: str,
        inclusive_start: bool = True,
    ) -> Optional[float]:
        """Compute average temperature for sensor_id within the given timestamp window."""
        if sensor_id is None or f"temp_{sensor_id}" not in sensor_columns:
            return None

        sql = queries.build_avg_temp_range_query(
            sensor_id, inclusive_start=inclusive_start
        )
        rows = db.query_sync(sql, (start_ts, end_ts), conn=conn, log_to_api=True)
        val = rows[0].get("res") if rows else None

        if val is None and not inclusive_start:
            fallback_sql = queries.build_avg_temp_range_query(
                sensor_id, inclusive_start=True
            )
            rows = db.query_sync(
                fallback_sql, (start_ts, end_ts), conn=conn, log_to_api=True
            )
            val = rows[0].get("res") if rows else None

        return round(float(val), 2) if val is not None else None

    @classmethod
    def calculate_full_record(
        cls,
        *,
        record_id: int,
        timestamp_str: str,
        gas_meter: float,
        start_of_month_gas_meter: float,
        price_gas: float,
        hot_water_per_hour: float,
        avg_street_temp: Optional[float] = None,
        avg_indoor_temp: Optional[float] = None,
        prev_gas_meter: Optional[float] = None,
        prev_timestamp_str: Optional[str] = None,
        interval_street_temp: Optional[float] = None,
        interval_indoor_temp: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Calculate all 22 columns of a gas_table record."""
        days_in_month = cls.get_days_in_month(timestamp_str)
        hours_passed = cls.calculate_hours_passed(timestamp_str)

        gas_difference = round(gas_meter - start_of_month_gas_meter, 3)
        hot_water_per_month = round(hot_water_per_hour * 24 * days_in_month, 3)

        street_val = round(avg_street_temp, 2) if avg_street_temp is not None else None
        indoor_val = round(avg_indoor_temp, 2) if avg_indoor_temp is not None else None
        delta_t = round(
            (indoor_val if indoor_val is not None else 0.0)
            - (street_val if street_val is not None else 0.0),
            2,
        )

        if hours_passed > 0:
            gas_per_hour_raw = (gas_difference / hours_passed) - hot_water_per_hour
            gas_per_hour = max(0.0, round(gas_per_hour_raw, 3))
        else:
            gas_per_hour = 0.0

        gas_per_day = round(gas_per_hour * 24, 3)
        gas_per_month = round(gas_per_hour * 24 * days_in_month, 3)

        if delta_t != 0.0:
            coefficient_gas = round(gas_per_month / delta_t, 3)
        else:
            coefficient_gas = 0.0

        cost_of_gas = round(gas_difference * price_gas, 2)
        gas_forecast = round(gas_per_month + hot_water_per_month, 2)
        projected_price = round(gas_forecast * price_gas, 2)

        # Interval metrics against previous gas_table record (remain None for first record).
        gas_interval_hour: Optional[float] = None
        gas_interval_day: Optional[float] = None
        delta_t_interval: Optional[float] = None
        interval_coefficient_gas: Optional[float] = None

        if prev_gas_meter is not None and prev_timestamp_str:
            interval_hours = cls.calculate_interval_hours(
                prev_timestamp_str, timestamp_str
            )
            interval_gas = float(gas_meter) - float(prev_gas_meter)

            if interval_hours > 0:
                interval_hour_raw = (interval_gas / interval_hours) - hot_water_per_hour
                gas_interval_hour = max(0.0, round(interval_hour_raw, 3))
            else:
                gas_interval_hour = 0.0

            gas_interval_day = round(gas_interval_hour * 24, 3)

            if interval_street_temp is not None and interval_indoor_temp is not None:
                delta_t_interval = round(
                    float(interval_indoor_temp) - float(interval_street_temp), 2
                )
                if delta_t_interval != 0.0:
                    interval_gas_per_month = gas_interval_hour * 24 * days_in_month
                    interval_coefficient_gas = round(
                        interval_gas_per_month / delta_t_interval, 3
                    )
                else:
                    interval_coefficient_gas = 0.0

        return {
            "id": record_id,
            "timestamp": timestamp_str,
            "start_of_month_gas_meter": start_of_month_gas_meter,
            "gas_meter": gas_meter,
            "gas_difference": gas_difference,
            "average_street_temp": street_val,
            "average_indoor_temp": indoor_val,
            "delta_T": delta_t,
            "gas_per_hour": gas_per_hour,
            "gas_per_day": gas_per_day,
            "gas_per_month": gas_per_month,
            "gas_interval_hour": gas_interval_hour,
            "gas_interval_day": gas_interval_day,
            "delta_T_interval": delta_t_interval,
            "interval_coefficient_gas": interval_coefficient_gas,
            "hot_water_per_month": hot_water_per_month,
            "hot_water_per_hour": hot_water_per_hour,
            "coefficient_gas": coefficient_gas,
            "price_gas": price_gas,
            "cost_of_gas": cost_of_gas,
            "gas_forecast": gas_forecast,
            "projected_price": projected_price,
        }

    async def get_gas_page_context(self, error: Optional[str] = None) -> Dict[str, Any]:
        """Prepare context for the /gas page (4 monthly KPI cards and input form)."""
        sys_settings = await get_settings_db(log_to_api=True)
        website_return_time = getattr(
            sys_settings, "website_return_time", settings.website_return_time
        )
        price_gas = float(getattr(sys_settings, "price_gas", 0.0) or 0.0)
        config_start_gas = float(getattr(settings, "start_of_month_gas_meter", 0.0) or 0.0)
        unit_m3 = t("unit.m3")

        latest_gas_rows = await db.get("gas_table", log_to_api=True)
        latest_gas = latest_gas_rows[0] if latest_gas_rows else None

        if not latest_gas:
            gas_display = t("gas.not_set")
            start_gas_display = f"{config_start_gas:.3f} {unit_m3}"
            gas_input_val = ""
            start_gas_input_val = f"{config_start_gas:.3f}"
            timestamp_val = t("gas.first_day_month")
            gas_diff_display = f"0.000 {unit_m3}"
            cost_display = "0.00"
        else:
            gas_val = latest_gas.get("gas_meter")
            start_gas_val = latest_gas.get("start_of_month_gas_meter")
            if start_gas_val is None:
                start_gas_val = config_start_gas

            gas_display = (
                f"{gas_val:.3f} {unit_m3}"
                if gas_val is not None
                else t("gas.not_set")
            )
            start_gas_display = (
                f"{start_gas_val:.3f} {unit_m3}"
                if start_gas_val is not None
                else f"0.000 {unit_m3}"
            )
            gas_input_val = f"{gas_val:.3f}" if gas_val is not None else ""
            start_gas_input_val = (
                f"{start_gas_val:.3f}" if start_gas_val is not None else ""
            )
            timestamp_val = latest_gas.get("timestamp") or "—"

            gas_diff = latest_gas.get("gas_difference")
            if gas_diff is None and gas_val is not None and start_gas_val is not None:
                gas_diff = round(float(gas_val) - float(start_gas_val), 3)

            gas_diff_display = (
                f"{gas_diff:.3f} {unit_m3}"
                if gas_diff is not None
                else f"0.000 {unit_m3}"
            )

            cost_val = latest_gas.get("cost_of_gas")
            if cost_val is None and gas_diff is not None:
                cost_val = round(float(gas_diff) * price_gas, 2)

            cost_display = f"{cost_val:.2f}" if cost_val is not None else "0.00"

        return {
            "website_return_time": website_return_time,
            "current_gas": gas_display,
            "start_of_month_gas": start_gas_display,
            "gas_input_value": gas_input_val,
            "start_gas_input_value": start_gas_input_val,
            "gas_difference": gas_diff_display,
            "cost_of_gas": cost_display,
            "timestamp": timestamp_val,
            "error": error,
        }

    def _update_gas_meter_sync(
        self,
        input_dto: GasUpdateInputSchema,
        price_gas: float,
        hot_water_per_hour: float,
    ) -> Dict[str, Any]:
        """Validate, compute monthly + interval fields, and persist atomically."""
        gas_meter = input_dto.gas_meter
        start_of_month_input = input_dto.start_of_month_gas_meter
        config_start_gas = float(getattr(settings, "start_of_month_gas_meter", 0.0) or 0.0)

        with get_db_connection() as conn:
            latest_sensor_rows = db.get_sync(
                "table_sensor_data", conn=conn, log_to_api=True
            )
            latest_sensor = latest_sensor_rows[0] if latest_sensor_rows else None
            if (
                not latest_sensor
                or "id" not in latest_sensor
                or "timestamp" not in latest_sensor
            ):
                raise ValueError(t("gas.err_no_sensor_data"))

            sensor_id = int(latest_sensor["id"])
            timestamp_str = str(latest_sensor["timestamp"])
            target_month = timestamp_str[:7]

            prev_rows = db.query_sync(
                queries.GAS_PREVIOUS_RECORD, (sensor_id,), conn=conn, log_to_api=True
            )
            prev_record = prev_rows[0] if prev_rows else None

            if prev_record and prev_record.get("gas_meter") is not None:
                prev_gas_meter = float(prev_record["gas_meter"])
                if gas_meter < prev_gas_meter:
                    raise ValueError(
                        t(
                            "gas.err_less_than_prev",
                            value=f"{gas_meter:.3f}",
                            prev=f"{prev_gas_meter:.3f}",
                        )
                    )

            records_this_month = db.query_sync(
                queries.GAS_RECORDS_BY_MONTH,
                (f"{target_month}%",),
                conn=conn,
                log_to_api=True,
            )

            latest_gas_rows = db.get_sync("gas_table", conn=conn, log_to_api=True)
            latest_gas = latest_gas_rows[0] if latest_gas_rows else None

            current_month_start = (
                records_this_month[-1].get("start_of_month_gas_meter")
                if records_this_month
                else None
            )

            if start_of_month_input is not None:
                start_gas = start_of_month_input
            elif current_month_start is not None:
                start_gas = float(current_month_start)
            elif latest_gas and latest_gas.get("gas_meter") is not None:
                # New calendar month without prior month records starts from last reading.
                start_gas = float(latest_gas["gas_meter"])
            else:
                start_gas = config_start_gas

            existing_other_month_records = [
                rec for rec in records_this_month if int(rec["id"]) != sensor_id
            ]
            if existing_other_month_records:
                first_gas_meter = existing_other_month_records[0].get("gas_meter")
                if first_gas_meter is not None and start_gas > float(first_gas_meter):
                    raise ValueError(
                        t(
                            "gas.err_start_gt_first",
                            start=f"{start_gas:.3f}",
                            first=f"{float(first_gas_meter):.3f}",
                        )
                    )
            if start_gas > gas_meter:
                raise ValueError(
                    t(
                        "gas.err_start_gt_meter",
                        start=f"{start_gas:.3f}",
                        value=f"{gas_meter:.3f}",
                    )
                )

            street_id, indoor_id = self._resolve_sensor_ids_sync(conn)
            sensor_columns = self._get_table_columns_sync(conn, "table_sensor_data")

            rolling_prev: Optional[Dict[str, Any]] = None
            if start_of_month_input is not None and existing_other_month_records:
                first_recalc_id = int(existing_other_month_records[0]["id"])
                before_month_rows = db.query_sync(
                    queries.GAS_PREVIOUS_RECORD,
                    (first_recalc_id,),
                    conn=conn,
                    log_to_api=True,
                )
                rolling_prev = before_month_rows[0] if before_month_rows else None

                recalculated_rows: List[Dict[str, Any]] = []
                for rec in existing_other_month_records:
                    rec_id = int(rec["id"])
                    rec_ts = str(rec["timestamp"])
                    rec_gas_meter = float(rec.get("gas_meter", 0.0))
                    rec_month_start = f"{rec_ts[:7]}-01 00:00:00"

                    rec_avg_street = self._query_avg_temp_sync(
                        conn, sensor_columns, street_id, rec_month_start, rec_ts
                    )
                    rec_avg_indoor = self._query_avg_temp_sync(
                        conn, sensor_columns, indoor_id, rec_month_start, rec_ts
                    )

                    prev_ts = (
                        str(rolling_prev["timestamp"])
                        if rolling_prev and rolling_prev.get("timestamp")
                        else None
                    )
                    prev_meter = (
                        float(rolling_prev["gas_meter"])
                        if rolling_prev and rolling_prev.get("gas_meter") is not None
                        else None
                    )

                    rec_int_street: Optional[float] = None
                    rec_int_indoor: Optional[float] = None
                    if prev_ts and prev_meter is not None:
                        rec_int_street = self._query_avg_temp_sync(
                            conn,
                            sensor_columns,
                            street_id,
                            prev_ts,
                            rec_ts,
                            inclusive_start=False,
                        )
                        rec_int_indoor = self._query_avg_temp_sync(
                            conn,
                            sensor_columns,
                            indoor_id,
                            prev_ts,
                            rec_ts,
                            inclusive_start=False,
                        )

                    updated_rec = self.calculate_full_record(
                        record_id=rec_id,
                        timestamp_str=rec_ts,
                        gas_meter=rec_gas_meter,
                        start_of_month_gas_meter=start_gas,
                        price_gas=price_gas,
                        hot_water_per_hour=hot_water_per_hour,
                        avg_street_temp=rec_avg_street,
                        avg_indoor_temp=rec_avg_indoor,
                        prev_gas_meter=prev_meter,
                        prev_timestamp_str=prev_ts,
                        interval_street_temp=rec_int_street,
                        interval_indoor_temp=rec_int_indoor,
                    )
                    recalculated_rows.append(updated_rec)
                    rolling_prev = updated_rec

                db.upsert_sync(
                    "gas_table", recalculated_rows, pk_col="id", conn=conn, log_to_api=True
                )

            month_start = f"{target_month}-01 00:00:00"
            avg_street_temp = self._query_avg_temp_sync(
                conn, sensor_columns, street_id, month_start, timestamp_str
            )
            avg_indoor_temp = self._query_avg_temp_sync(
                conn, sensor_columns, indoor_id, month_start, timestamp_str
            )

            effective_prev = rolling_prev if rolling_prev is not None else prev_record
            prev_ts = (
                str(effective_prev["timestamp"])
                if effective_prev and effective_prev.get("timestamp")
                else None
            )
            prev_meter = (
                float(effective_prev["gas_meter"])
                if effective_prev and effective_prev.get("gas_meter") is not None
                else None
            )

            int_street_temp: Optional[float] = None
            int_indoor_temp: Optional[float] = None
            if prev_ts and prev_meter is not None:
                int_street_temp = self._query_avg_temp_sync(
                    conn,
                    sensor_columns,
                    street_id,
                    prev_ts,
                    timestamp_str,
                    inclusive_start=False,
                )
                int_indoor_temp = self._query_avg_temp_sync(
                    conn,
                    sensor_columns,
                    indoor_id,
                    prev_ts,
                    timestamp_str,
                    inclusive_start=False,
                )

            record_to_write = self.calculate_full_record(
                record_id=sensor_id,
                timestamp_str=timestamp_str,
                gas_meter=gas_meter,
                start_of_month_gas_meter=start_gas,
                price_gas=price_gas,
                hot_water_per_hour=hot_water_per_hour,
                avg_street_temp=avg_street_temp,
                avg_indoor_temp=avg_indoor_temp,
                prev_gas_meter=prev_meter,
                prev_timestamp_str=prev_ts,
                interval_street_temp=int_street_temp,
                interval_indoor_temp=int_indoor_temp,
            )

            db.upsert_sync(
                "gas_table", [record_to_write], pk_col="id", conn=conn, log_to_api=True
            )

        api_log.info(
            "Updated and calculated gas meter: %.3f m3 (id=%s, indoor_sensor=%s)",
            gas_meter,
            sensor_id,
            indoor_id,
        )
        return record_to_write

    async def update_gas_meter(self, input_dto: GasUpdateInputSchema) -> Dict[str, Any]:
        """Load current pricing/water settings and run transactional gas calculation."""
        sys_settings = await get_settings_db(log_to_api=True)
        price_gas = float(getattr(sys_settings, "price_gas", 0.0) or 0.0)
        hot_water_per_hour = float(
            getattr(sys_settings, "hot_water_per_hour", 0.0) or 0.0
        )

        return await asyncio.to_thread(
            self._update_gas_meter_sync,
            input_dto,
            price_gas,
            hot_water_per_hour,
        )

    async def get_gas_table_context(self) -> Dict[str, Any]:
        """Prepare context for the /gas/table page (latest full 22-column record)."""
        sys_settings = await get_settings_db(log_to_api=True)
        website_return_time = getattr(
            sys_settings, "website_return_time", settings.website_return_time
        )

        latest_gas_rows = await db.get("gas_table", log_to_api=True)
        latest_gas = latest_gas_rows[0] if latest_gas_rows else None
        gas_data = dict(latest_gas) if latest_gas else {}

        return {
            "website_return_time": website_return_time,
            "gas_data": gas_data,
        }

