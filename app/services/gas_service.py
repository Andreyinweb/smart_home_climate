# app/services/gas_service.py

import asyncio
from bisect import bisect_right
import calendar
import logging
import math
import sqlite3
from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple
import numpy as np

from app.core.config import settings
from app.core.db_settings import get_settings_db, update_settings
from app.core.languages import t
from app.db.connection import get_db_connection
import app.db.crud as db
from app.db import queries
from app.schemas.gas_schema import GasUpdateInputSchema
from app.schemas.settings_schema import SystemSettingsUpdate
from app.services.branch_service import (
    list_branches_sync,
    parse_active_branches_json,
)

api_log = logging.getLogger("api_app.services.gas")

_DATETIME_FORMAT = "%Y-%m-%d %H:%M:%S"
_MIN_INTERVAL_DELTA_T = 1.0
_FACTOR_MIN = 0.25
_FACTOR_MAX = 4.0
# Equivalent to ~15 independent off-state intervals per branch anchoring the
# radiator-power prior against collinear zeroing while letting real switching dominate.
_BRANCH_PRIOR_STRENGTH = 15.0


def _solve_nonnegative_ridge(
    x_rows: List[List[float]],
    y_vals: List[float],
    prior: List[float],
    reg: float = 1e-4,
) -> List[float]:
    """
    Solve min_{k >= 0} ||X k - y||^2 + reg * ||k - prior||^2.
    Uses NumPy if available, otherwise pure-Python Gaussian elimination + NNLS coordinate projection.
    """
    m = len(prior)
    if m == 0:
        return []
    if not x_rows or not y_vals:
        return [max(0.0, float(p)) for p in prior]

    if np is not None:
        x_arr = np.asarray(x_rows, dtype=float)
        y_arr = np.asarray(y_vals, dtype=float)
        p_arr = np.asarray(prior, dtype=float)
        ata = x_arr.T @ x_arr + reg * np.eye(m, dtype=float)
        aty = x_arr.T @ y_arr + reg * p_arr
        try:
            k_arr = np.linalg.solve(ata, aty)
        except np.linalg.LinAlgError:
            k_arr, *_ = np.linalg.lstsq(ata, aty, rcond=None)
        if np.all(k_arr >= 0.0):
            return [max(0.0, float(v)) for v in k_arr.tolist()]

        # Projected coordinate descent for guaranteed non-negativity.
        k = np.maximum(0.0, k_arr).astype(float)
        diag = np.diag(ata)
        for _ in range(200):
            max_step = 0.0
            for j in range(m):
                d = float(diag[j])
                if d <= 1e-12:
                    continue
                r = float(aty[j] - (ata[j, :] @ k - d * k[j]))
                new_val = max(0.0, r / d)
                max_step = max(max_step, abs(new_val - float(k[j])))
                k[j] = new_val
            if max_step < 1e-8:
                break
        return [max(0.0, float(v)) for v in k.tolist()]

    # Pure-Python normal equations: (X^T X + reg * I) k = X^T y + reg * prior.
    ata = [[0.0] * m for _ in range(m)]
    aty = [0.0] * m
    for row, y in zip(x_rows, y_vals):
        for i in range(m):
            ri = float(row[i])
            aty[i] += ri * float(y)
            for j in range(m):
                ata[i][j] += ri * float(row[j])
    for i in range(m):
        ata[i][i] += reg
        aty[i] += reg * float(prior[i])

    # Gaussian elimination with partial pivoting.
    aug = [ata[i][:] + [aty[i]] for i in range(m)]
    solved_ok = True
    for col in range(m):
        piv = max(range(col, m), key=lambda r: abs(aug[r][col]))
        if abs(aug[piv][col]) < 1e-12:
            solved_ok = False
            break
        if piv != col:
            aug[col], aug[piv] = aug[piv], aug[col]
        div = aug[col][col]
        for j in range(col, m + 1):
            aug[col][j] /= div
        for r in range(m):
            if r == col or aug[r][col] == 0.0:
                continue
            factor = aug[r][col]
            for j in range(col, m + 1):
                aug[r][j] -= factor * aug[col][j]

    if solved_ok:
        k_vec = [aug[i][m] for i in range(m)]
        if all(v >= 0.0 and math.isfinite(v) for v in k_vec):
            return [max(0.0, v) for v in k_vec]
        k_vec = [max(0.0, v) if math.isfinite(v) else max(0.0, prior[i]) for i, v in enumerate(k_vec)]
    else:
        k_vec = [max(0.0, float(p)) for p in prior]

    # Projected coordinate descent ensuring exact constrained minimum k >= 0.
    for _ in range(250):
        max_step = 0.0
        for j in range(m):
            d = ata[j][j]
            if d <= 1e-12:
                continue
            dot_other = sum(ata[j][l] * k_vec[l] for l in range(m) if l != j)
            new_val = max(0.0, (aty[j] - dot_other) / d)
            max_step = max(max_step, abs(new_val - k_vec[j]))
            k_vec[j] = new_val
        if max_step < 1e-8:
            break
    return [max(0.0, float(v)) for v in k_vec]


class GasEngineService:
    """Service for gas consumption calculation, branch heat-loss analytics, and persistence."""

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
        Resolve street and indoor temperature sensor IDs for new gas calculations.

        Uses settings_table.gas_sensor_id when configured and enabled, otherwise falls
        back to the first active indoor sensor (id >= 2, excluding street) ordered by
        (sort_order, id).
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

        indoor = [
            s for s in sensors if int(s["id"]) >= 2 and s.get("role") != "street"
        ]
        indoor_ids = {int(s["id"]) for s in indoor}

        indoor_id: Optional[int] = None
        settings_rows = db.get_sync(
            "settings_table", pk=1, pk_col="id", conn=conn, log_to_api=True
        )
        settings_row = settings_rows[0] if settings_rows else None
        raw_gas_sensor_id = settings_row.get("gas_sensor_id") if settings_row else None
        if raw_gas_sensor_id is not None and not isinstance(raw_gas_sensor_id, bool):
            try:
                candidate = int(raw_gas_sensor_id)
                if candidate in indoor_ids:
                    indoor_id = candidate
            except (TypeError, ValueError):
                indoor_id = None

        if indoor_id is None and indoor:
            indoor_id = int(indoor[0]["id"])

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
    def _load_branch_history_events_sync(
        cls,
        conn: sqlite3.Connection,
    ) -> Tuple[List[datetime], List[Set[int]]]:
        """
        Load all chronological branch-switch events once as parallel sorted lists
        (event_times, event_states) for fast timestamp-window lookup.
        """
        try:
            rows = db.query_sync(
                queries.BRANCH_HISTORY_EVENTS,
                conn=conn,
                log_to_api=False,
            )
        except sqlite3.OperationalError:
            return [], []

        parsed: List[Tuple[datetime, int, Set[int]]] = []
        for row in rows:
            ev_dt = cls._parse_dt(str(row.get("timestamp") or ""))
            if ev_dt is None:
                continue
            ev_id = int(row.get("id") or 0)
            active = parse_active_branches_json(row.get("active_branches"))
            parsed.append((ev_dt, ev_id, active))

        parsed.sort(key=lambda item: (item[0], item[1]))
        return [item[0] for item in parsed], [item[2] for item in parsed]

    @classmethod
    def _interval_branch_shares_sync(
        cls,
        prev_timestamp_str: Optional[str],
        cur_timestamp_str: Optional[str],
        branches: List[Dict[str, Any]],
        event_times: List[datetime],
        event_states: List[Set[int]],
    ) -> Dict[int, float]:
        """
        Compute time-weighted active share f_i in [0, 1] for each branch over
        (prev_timestamp_str, cur_timestamp_str] using preloaded branch-switch events.
        Falls back to current is_active state if no branch switch history covers the window.
        """
        fallback = {
            int(b["id"]): (1.0 if b.get("is_active") else 0.0) for b in branches
        }
        if not event_times:
            return fallback

        prev_dt = cls._parse_dt(prev_timestamp_str or "")
        cur_dt = cls._parse_dt(cur_timestamp_str or "")
        if prev_dt is None or cur_dt is None or cur_dt <= prev_dt:
            return fallback

        start_idx = bisect_right(event_times, prev_dt)
        end_idx = bisect_right(event_times, cur_dt)
        if start_idx == 0 and start_idx == end_idx:
            return fallback

        branch_ids = [int(b["id"]) for b in branches]
        cur_active: Set[int] = (
            set(event_states[start_idx - 1])
            if start_idx > 0
            else {int(b["id"]) for b in branches if b.get("is_active")}
        )

        durations: Dict[int, float] = {bid: 0.0 for bid in branch_ids}
        seg_start = prev_dt
        for idx in range(start_idx, end_idx):
            ev_dt = event_times[idx]
            delta_s = (ev_dt - seg_start).total_seconds()
            if delta_s > 0.0:
                for bid in cur_active:
                    if bid in durations:
                        durations[bid] += delta_s
            cur_active = event_states[idx]
            seg_start = ev_dt

        tail_s = (cur_dt - seg_start).total_seconds()
        if tail_s > 0.0:
            for bid in cur_active:
                if bid in durations:
                    durations[bid] += tail_s

        total_s = (cur_dt - prev_dt).total_seconds()
        if total_s <= 0.0:
            return fallback
        return {bid: durations[bid] / total_s for bid in branch_ids}

    @classmethod
    def compute_boiler_hours_sync(
        cls,
        conn: sqlite3.Connection,
        start_ts: Optional[str],
        end_ts: Optional[str],
    ) -> float:
        """
        Calculate actual active boiler runtime (in hours) inside [start_ts, end_ts]
        from history_of_heating joined with table_sensor_data timestamps.
        Handles cycles crossing boundaries and currently open heating cycles.
        """
        start_dt = cls._parse_dt(start_ts or "")
        end_dt = cls._parse_dt(end_ts or "")
        if start_dt is None or end_dt is None or end_dt <= start_dt:
            return 0.0

        try:
            rows = db.query_sync(
                "SELECT h.id, h.status_heating, h.stop_heat_plus, "
                "s1.timestamp AS start_ts, s2.timestamp AS stop_ts "
                "FROM history_of_heating AS h "
                "INNER JOIN table_sensor_data AS s1 ON s1.id = h.id "
                "LEFT JOIN table_sensor_data AS s2 "
                "  ON COALESCE(h.stop_heat_plus, 0) > 0 AND s2.id = (h.id + h.stop_heat_plus) "
                "WHERE h.id > 0 AND s1.timestamp <= ? "
                "ORDER BY h.id ASC;",
                (end_ts,),
                conn=conn,
                log_to_api=False,
            )
        except sqlite3.OperationalError:
            return 0.0

        total_seconds = 0.0
        last_covered_end = start_dt
        for r in rows:
            c_start = cls._parse_dt(str(r.get("start_ts") or ""))
            if c_start is None:
                continue

            stop_plus = int(r.get("stop_heat_plus") or 0)
            is_open = bool(r.get("status_heating")) and stop_plus <= 0
            if is_open:
                c_end = end_dt
            elif stop_plus > 0 and r.get("stop_ts"):
                c_end = cls._parse_dt(str(r.get("stop_ts") or ""))
            else:
                continue

            if c_end is None or c_end <= c_start:
                continue

            ov_start = max(c_start, last_covered_end)
            ov_end = min(c_end, end_dt)
            if ov_end > ov_start:
                total_seconds += (ov_end - ov_start).total_seconds()
                last_covered_end = ov_end

        return round(total_seconds / 3600.0, 4)

    @classmethod
    def fit_branch_loss_coeffs_sync(
        cls,
        conn: sqlite3.Connection,
    ) -> List[Dict[str, Any]]:
        """
        Fit per-branch heat-loss coefficients K_i (m3 / (day * C)) from historical
        gas intervals and heating_branch_history, persist loss_coeff_k to heating_branches
        when valid intervals exist, and return branch analytics dicts.

        Returns [] when heating_branches is empty.
        """
        branches = list_branches_sync(conn=conn)
        if not branches:
            return []

        branch_ids = [int(b["id"]) for b in branches]
        tables = {
            r["name"]
            for r in db.query_sync(
                "SELECT name FROM sqlite_master WHERE type='table';", conn=conn
            )
        }
        has_hist = "heating_branch_history" in tables

        gas_rows: List[Dict[str, Any]] = []
        if "gas_table" in tables:
            gas_rows = db.query_sync(
                queries.GAS_FIT_INTERVALS,
                conn=conn,
                log_to_api=False,
            )

        event_times: List[datetime] = []
        event_states: List[Set[int]] = []
        if has_hist and len(gas_rows) >= 2:
            event_times, event_states = cls._load_branch_history_events_sync(conn)

        x_rows: List[List[float]] = []
        y_vals: List[float] = []
        shares_sum: Dict[int, float] = {bid: 0.0 for bid in branch_ids}

        for prev_row, cur_row in zip(gas_rows, gas_rows[1:]):
            g_day = cur_row.get("gas_interval_day")
            dt_int = cur_row.get("delta_T_interval")
            if g_day is None or dt_int is None:
                continue
            try:
                g_day_f = float(g_day)
                dt_f = float(dt_int)
            except (TypeError, ValueError):
                continue
            if g_day_f <= 0.0 or dt_f < _MIN_INTERVAL_DELTA_T:
                continue

            shares = cls._interval_branch_shares_sync(
                prev_row.get("timestamp"),
                cur_row.get("timestamp"),
                branches,
                event_times,
                event_states,
            )
            vec = [float(shares.get(bid, 0.0)) for bid in branch_ids]
            if sum(vec) <= 1e-9:
                continue

            for bid, fval in zip(branch_ids, vec):
                shares_sum[bid] += fval
            x_rows.append(vec)
            y_vals.append(g_day_f / dt_f)

        n_samples = len(x_rows)
        if n_samples == 0:
            return [
                {
                    "id": int(b["id"]),
                    "name": b["name"],
                    "is_active": bool(b.get("is_active")),
                    "heat_weight": float(b.get("heat_weight", 1.0)),
                    "loss_coeff_k": b.get("loss_coeff_k"),
                    "active_share": 1.0 if b.get("is_active") else 0.0,
                }
                for b in branches
            ]

        y_mean = sum(y_vals) / n_samples
        weights = [max(0.01, float(b.get("heat_weight", 1.0) or 1.0)) for b in branches]
        mean_eff_weight = sum(
            w * (shares_sum[bid] / n_samples) for bid, w in zip(branch_ids, weights)
        )
        scale = y_mean / mean_eff_weight if mean_eff_weight > 1e-9 else (y_mean / sum(weights))
        prior = [max(0.0, w * scale) for w in weights]

        fitted_k = _solve_nonnegative_ridge(x_rows, y_vals, prior, reg=_BRANCH_PRIOR_STRENGTH)

        now_str = datetime.now().strftime(_DATETIME_FORMAT)
        analytics: List[Dict[str, Any]] = []
        branch_updates: List[Dict[str, Any]] = []
        for b, k_val in zip(branches, fitted_k):
            bid = int(b["id"])
            k_rounded = round(float(k_val), 4)
            branch_updates.append(
                {
                    "id": bid,
                    "loss_coeff_k": k_rounded,
                    "updated_at": now_str,
                }
            )
            analytics.append(
                {
                    "id": bid,
                    "name": b["name"],
                    "is_active": bool(b.get("is_active")),
                    "heat_weight": float(b.get("heat_weight", 1.0)),
                    "loss_coeff_k": k_rounded,
                    "active_share": round(shares_sum[bid] / n_samples, 3),
                }
            )
        if branch_updates:
            db.update_sync(
                "heating_branches",
                branch_updates,
                pk_col="id",
                conn=conn,
                log_to_api=False,
            )

        return analytics

    @classmethod
    def compute_branch_forecast_adjustment_sync(
        cls,
        conn: sqlite3.Connection,
        analytics: Optional[List[Dict[str, Any]]] = None,
    ) -> Tuple[float, Optional[float]]:
        """
        Compute (forecast_factor, total_active_k) comparing currently active branches'
        sum(K_i) against the average historical active Σ(share_i * K_i).
        Returns (1.0, None) when no fitted branch model exists.
        """
        if analytics is None:
            branches = list_branches_sync(conn=conn)
            if not branches:
                return 1.0, None
            branch_ids = [int(b["id"]) for b in branches]
            durations: Dict[int, float] = {bid: 0.0 for bid in branch_ids}
            total_s = 0.0
            try:
                ev_rows = db.query_sync(
                    queries.BRANCH_HISTORY_EVENTS,
                    conn=conn,
                    log_to_api=False,
                )
                latest_sensor = db.query_sync(
                    queries.LATEST_SENSOR_TIMESTAMP,
                    conn=conn,
                    log_to_api=False,
                )
                end_dt = (
                    cls._parse_dt(str(latest_sensor[0].get("timestamp") or ""))
                    if latest_sensor
                    else None
                )
                for idx, ev in enumerate(ev_rows):
                    cur_dt = cls._parse_dt(str(ev.get("timestamp") or ""))
                    if cur_dt is None:
                        continue
                    nxt_dt = (
                        cls._parse_dt(str(ev_rows[idx + 1].get("timestamp") or ""))
                        if idx + 1 < len(ev_rows)
                        else end_dt
                    )
                    if nxt_dt is None or nxt_dt <= cur_dt:
                        continue
                    delta_s = (nxt_dt - cur_dt).total_seconds()
                    total_s += delta_s
                    for bid in parse_active_branches_json(ev.get("active_branches")):
                        if bid in durations:
                            durations[bid] += delta_s
            except sqlite3.OperationalError:
                total_s = 0.0

            analytics = [
                {
                    "id": int(b["id"]),
                    "name": b["name"],
                    "is_active": bool(b.get("is_active")),
                    "heat_weight": float(b.get("heat_weight", 1.0)),
                    "loss_coeff_k": b.get("loss_coeff_k"),
                    "active_share": (
                        round(durations[int(b["id"])] / total_s, 4)
                        if total_s > 0.0
                        else (1.0 if b.get("is_active") else 0.0)
                    ),
                }
                for b in branches
            ]

        fitted = [a for a in analytics if a.get("loss_coeff_k") is not None]
        if not fitted:
            return 1.0, None

        total_active_k = round(
            sum(
                float(a["loss_coeff_k"])
                for a in fitted
                if a.get("is_active")
            ),
            4,
        )
        baseline_k = sum(
            float(a["loss_coeff_k"]) * float(a.get("active_share") or 0.0)
            for a in fitted
        )
        if baseline_k <= 1e-6:
            return 1.0, total_active_k

        raw_factor = total_active_k / baseline_k
        factor = round(min(_FACTOR_MAX, max(_FACTOR_MIN, raw_factor)), 3)
        return factor, total_active_k

    @classmethod
    def calculate_full_record(
        cls,
        *,
        record_id: int,
        timestamp_str: str,
        name_id: Optional[int] = None,
        gas_meter: float,
        start_of_month_gas_meter: float,
        price_gas: float,
        hot_water_per_hour: float,
        coolant_temp: Optional[float] = None,
        boiler_hours_month: Optional[float] = None,
        boiler_hours_interval: Optional[float] = None,
        avg_street_temp: Optional[float] = None,
        avg_indoor_temp: Optional[float] = None,
        prev_gas_meter: Optional[float] = None,
        prev_timestamp_str: Optional[str] = None,
        interval_street_temp: Optional[float] = None,
        interval_indoor_temp: Optional[float] = None,
        branch_forecast_factor: float = 1.0,
    ) -> Dict[str, Any]:
        """Calculate all columns of a gas_table record including coolant_temp and boiler-runtime rates."""
        days_in_month = cls.get_days_in_month(timestamp_str)
        hours_passed = cls.calculate_hours_passed(timestamp_str)

        gas_difference = round(gas_meter - start_of_month_gas_meter, 3)
        hot_water_per_month = round(hot_water_per_hour * 24 * days_in_month, 3)

        street_val = round(avg_street_temp, 2) if avg_street_temp is not None else None
        indoor_val = round(avg_indoor_temp, 2) if avg_indoor_temp is not None else None
        delta_t: Optional[float] = (
            round(indoor_val - street_val, 2)
            if street_val is not None and indoor_val is not None
            else None
        )

        if hours_passed > 0:
            gas_per_hour_raw = (gas_difference / hours_passed) - hot_water_per_hour
            gas_per_hour = max(0.0, round(gas_per_hour_raw, 3))
        else:
            gas_per_hour = 0.0

        gas_per_day = round(gas_per_hour * 24, 3)
        gas_per_month = round(gas_per_hour * 24 * days_in_month, 3)

        boiler_hours_month_val = (
            round(float(boiler_hours_month), 3)
            if boiler_hours_month is not None
            else None
        )
        gas_per_boiler_hour: Optional[float] = None
        if boiler_hours_month is not None and float(boiler_hours_month) > 0.0:
            gas_heating_month = max(
                0.0, gas_difference - (hot_water_per_hour * hours_passed)
            )
            gas_per_boiler_hour = round(
                gas_heating_month / float(boiler_hours_month), 3
            )

        coefficient_gas: Optional[float] = None
        if delta_t is not None:
            coefficient_gas = (
                round(gas_per_month / delta_t, 3) if delta_t > 0.0 else 0.0
            )

        cost_of_gas = round(gas_difference * price_gas, 2)

        total_month_hours = float(days_in_month * 24)
        remaining_hours = max(0.0, total_month_hours - hours_passed)
        if abs(branch_forecast_factor - 1.0) > 1e-6 and hours_passed > 0:
            elapsed_heating = gas_per_hour * min(hours_passed, total_month_hours)
            remaining_heating = gas_per_hour * remaining_hours * branch_forecast_factor
            projected_heating = elapsed_heating + remaining_heating
            gas_forecast = round(projected_heating + hot_water_per_month, 2)
        else:
            gas_forecast = round(gas_per_month + hot_water_per_month, 2)
        projected_price = round(gas_forecast * price_gas, 2)

        # Interval metrics against previous gas_table record (remain None for first record).
        gas_interval_hour: Optional[float] = None
        gas_interval_day: Optional[float] = None
        boiler_hours_interval_val: Optional[float] = None
        gas_interval_boiler_hour: Optional[float] = None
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

            if boiler_hours_interval is not None:
                boiler_hours_interval_val = round(float(boiler_hours_interval), 3)
                if float(boiler_hours_interval) > 0.0:
                    gas_heating_interval = max(
                        0.0, interval_gas - (hot_water_per_hour * interval_hours)
                    )
                    gas_interval_boiler_hour = round(
                        gas_heating_interval / float(boiler_hours_interval), 3
                    )

            if interval_street_temp is not None and interval_indoor_temp is not None:
                delta_t_interval = round(
                    float(interval_indoor_temp) - float(interval_street_temp), 2
                )
                if delta_t_interval > 0.0:
                    interval_gas_per_month = gas_interval_hour * 24 * days_in_month
                    interval_coefficient_gas = round(
                        interval_gas_per_month / delta_t_interval, 3
                    )
                else:
                    interval_coefficient_gas = 0.0

        return {
            "id": record_id,
            "timestamp": timestamp_str,
            "name_id": name_id,
            "start_of_month_gas_meter": start_of_month_gas_meter,
            "gas_meter": gas_meter,
            "coolant_temp": (
                round(float(coolant_temp), 1) if coolant_temp is not None else None
            ),
            "gas_difference": gas_difference,
            "average_street_temp": street_val,
            "average_indoor_temp": indoor_val,
            "delta_T": delta_t,
            "gas_per_hour": gas_per_hour,
            "gas_per_day": gas_per_day,
            "gas_per_month": gas_per_month,
            "boiler_hours_month": boiler_hours_month_val,
            "gas_per_boiler_hour": gas_per_boiler_hour,
            "gas_interval_hour": gas_interval_hour,
            "gas_interval_day": gas_interval_day,
            "boiler_hours_interval": boiler_hours_interval_val,
            "gas_interval_boiler_hour": gas_interval_boiler_hour,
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

    def _load_branch_analytics_sync(self) -> Dict[str, Any]:
        with get_db_connection() as conn:
            analytics = self.fit_branch_loss_coeffs_sync(conn)
            factor, total_active_k = self.compute_branch_forecast_adjustment_sync(
                conn, analytics=analytics
            )
            return {
                "branch_analytics": analytics,
                "total_active_k": total_active_k,
                "branch_forecast_factor": factor,
                "branch_forecast_note": (
                    t("gas.branch_forecast_note", factor=f"{factor:.2f}")
                    if analytics and total_active_k is not None and abs(factor - 1.0) > 1e-3
                    else None
                ),
            }

    async def get_gas_page_context(self, error: Optional[str] = None) -> Dict[str, Any]:
        """Prepare context for the /gas page (4 monthly KPI cards, form, and branch analytics)."""
        sys_settings = await get_settings_db(log_to_api=True)
        website_return_time = getattr(
            sys_settings, "website_return_time", settings.website_return_time
        )
        price_gas = float(getattr(sys_settings, "price_gas", 0.0) or 0.0)
        config_start_gas = float(getattr(settings, "start_of_month_gas_meter", 0.0) or 0.0)
        unit_m3 = t("unit.m3")
        unit_c = "°C"
        unit_m3h = t("graphs.unit_m3h")

        latest_gas_rows = await db.get("gas_table", log_to_api=True)
        latest_gas = latest_gas_rows[0] if latest_gas_rows else None
        last_coolant_rows = await db.query(
            "SELECT coolant_temp FROM gas_table WHERE coolant_temp IS NOT NULL ORDER BY id DESC LIMIT 1;",
            log_to_api=False,
        )
        last_coolant_val = (
            last_coolant_rows[0].get("coolant_temp") if last_coolant_rows else None
        )
        coolant_temp_input_val = (
            f"{float(last_coolant_val):.1f}" if last_coolant_val is not None else ""
        )

        if not latest_gas:
            gas_display = t("gas.not_set")
            start_gas_display = f"{config_start_gas:.3f} {unit_m3}"
            gas_input_val = ""
            start_gas_input_val = f"{config_start_gas:.3f}"
            timestamp_val = t("gas.first_day_month")
            gas_diff_display = f"0.000 {unit_m3}"
            cost_display = "0.00"
            coolant_temp_display = "—"
            gas_per_boiler_hour_display = "—"
            gas_interval_boiler_hour_display = "—"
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

            c_temp = latest_gas.get("coolant_temp")
            coolant_temp_display = (
                f"{float(c_temp):.1f} {unit_c}" if c_temp is not None else "—"
            )
            g_bh_month = latest_gas.get("gas_per_boiler_hour")
            gas_per_boiler_hour_display = (
                f"{float(g_bh_month):.3f} {unit_m3h}"
                if g_bh_month is not None
                else "—"
            )
            g_bh_int = latest_gas.get("gas_interval_boiler_hour")
            gas_interval_boiler_hour_display = (
                f"{float(g_bh_int):.3f} {unit_m3h}"
                if g_bh_int is not None
                else "—"
            )

        branch_info = await asyncio.to_thread(self._load_branch_analytics_sync)

        return {
            "website_return_time": website_return_time,
            "current_gas": gas_display,
            "start_of_month_gas": start_gas_display,
            "gas_input_value": gas_input_val,
            "coolant_temp_input_value": coolant_temp_input_val,
            "start_gas_input_value": start_gas_input_val,
            "gas_difference": gas_diff_display,
            "cost_of_gas": cost_display,
            "coolant_temp_display": coolant_temp_display,
            "gas_per_boiler_hour_display": gas_per_boiler_hour_display,
            "gas_interval_boiler_hour_display": gas_interval_boiler_hour_display,
            "timestamp": timestamp_val,
            "error": error,
            **branch_info,
        }

    def _update_gas_meter_sync(
        self,
        input_dto: GasUpdateInputSchema,
        price_gas: float,
        hot_water_per_hour: float,
    ) -> Dict[str, Any]:
        """Validate, compute monthly + interval fields, fit branch K_i, and persist atomically."""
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

            if indoor_id is None:
                api_log.warning("Gas update rejected: no indoor temperature sensor resolved.")
                raise ValueError(t("gas.err_no_indoor_sensor"))

            indoor_temp_col = f"temp_{indoor_id}"
            if (
                indoor_temp_col not in sensor_columns
                or latest_sensor.get(indoor_temp_col) is None
            ):
                api_log.warning(
                    "Gas update rejected: indoor sensor #%s has no temperature at cycle id=%s.",
                    indoor_id,
                    sensor_id,
                )
                raise ValueError(t("gas.err_no_indoor_temp", sensor_id=indoor_id))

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

                    raw_rec_name_id = rec.get("name_id")
                    if raw_rec_name_id is None or isinstance(raw_rec_name_id, bool):
                        api_log.error(
                            "Gas month recalculation failed: record id=%s has missing name_id.",
                            rec_id,
                        )
                        raise ValueError(t("gas.err_missing_name_id", record_id=rec_id))
                    try:
                        rec_indoor_id = int(raw_rec_name_id)
                    except (TypeError, ValueError) as exc:
                        raise ValueError(t("gas.err_missing_name_id", record_id=rec_id)) from exc
                    if rec_indoor_id < 2:
                        raise ValueError(t("gas.err_missing_name_id", record_id=rec_id))

                    rec_avg_street = self._query_avg_temp_sync(
                        conn, sensor_columns, street_id, rec_month_start, rec_ts
                    )
                    rec_avg_indoor = self._query_avg_temp_sync(
                        conn, sensor_columns, rec_indoor_id, rec_month_start, rec_ts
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
                            rec_indoor_id,
                            prev_ts,
                            rec_ts,
                            inclusive_start=False,
                        )

                    rec_boiler_month = self.compute_boiler_hours_sync(
                        conn, rec_month_start, rec_ts
                    )
                    rec_boiler_interval = (
                        self.compute_boiler_hours_sync(conn, prev_ts, rec_ts)
                        if (prev_ts and prev_meter is not None)
                        else None
                    )

                    updated_rec = self.calculate_full_record(
                        record_id=rec_id,
                        timestamp_str=rec_ts,
                        name_id=rec_indoor_id,
                        gas_meter=rec_gas_meter,
                        start_of_month_gas_meter=start_gas,
                        price_gas=price_gas,
                        hot_water_per_hour=hot_water_per_hour,
                        coolant_temp=rec.get("coolant_temp"),
                        boiler_hours_month=rec_boiler_month,
                        boiler_hours_interval=rec_boiler_interval,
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
            boiler_hours_month = self.compute_boiler_hours_sync(
                conn, month_start, timestamp_str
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
            boiler_hours_interval: Optional[float] = None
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
                boiler_hours_interval = self.compute_boiler_hours_sync(
                    conn, prev_ts, timestamp_str
                )

            record_to_write = self.calculate_full_record(
                record_id=sensor_id,
                timestamp_str=timestamp_str,
                name_id=indoor_id,
                gas_meter=gas_meter,
                start_of_month_gas_meter=start_gas,
                price_gas=price_gas,
                hot_water_per_hour=hot_water_per_hour,
                coolant_temp=input_dto.coolant_temp,
                boiler_hours_month=boiler_hours_month,
                boiler_hours_interval=boiler_hours_interval,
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

            # Re-fit per-branch K_i with the new interval and adjust forecast if branches are active.
            analytics = self.fit_branch_loss_coeffs_sync(conn)
            factor, _ = self.compute_branch_forecast_adjustment_sync(
                conn, analytics=analytics
            )
            if abs(factor - 1.0) > 1e-6:
                record_to_write = self.calculate_full_record(
                    record_id=sensor_id,
                    timestamp_str=timestamp_str,
                    name_id=indoor_id,
                    gas_meter=gas_meter,
                    start_of_month_gas_meter=start_gas,
                    price_gas=price_gas,
                    hot_water_per_hour=hot_water_per_hour,
                    coolant_temp=input_dto.coolant_temp,
                    boiler_hours_month=boiler_hours_month,
                    boiler_hours_interval=boiler_hours_interval,
                    avg_street_temp=avg_street_temp,
                    avg_indoor_temp=avg_indoor_temp,
                    prev_gas_meter=prev_meter,
                    prev_timestamp_str=prev_ts,
                    interval_street_temp=int_street_temp,
                    interval_indoor_temp=int_indoor_temp,
                    branch_forecast_factor=factor,
                )
                db.upsert_sync(
                    "gas_table",
                    [record_to_write],
                    pk_col="id",
                    conn=conn,
                    log_to_api=True,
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

    async def _load_enabled_indoor_sensors(self) -> List[Dict[str, Any]]:
        """Load enabled indoor sensors (id >= 2, excluding street) ordered by (sort_order, id)."""
        sensors = await db.get(
            "name_sensor",
            where={"enabled": 1},
            order_col="sort_order",
            order_asc=True,
            log_to_api=True,
        )
        sensors.sort(key=lambda r: (int(r.get("sort_order", 0) or 0), int(r["id"])))
        return [
            s for s in sensors if int(s["id"]) >= 2 and s.get("role") != "street"
        ]

    async def set_gas_sensor(self, sensor_id: int) -> bool:
        """Validate sensor_id as an enabled indoor sensor and save it to settings_table."""
        indoor = await self._load_enabled_indoor_sensors()
        valid_ids = {int(s["id"]) for s in indoor}
        if int(sensor_id) not in valid_ids:
            return False

        updated = await update_settings(
            SystemSettingsUpdate(gas_sensor_id=int(sensor_id)),
            log_to_api=True,
        )
        return updated is not None

    async def get_gas_table_context(self) -> Dict[str, Any]:
        """Prepare context for the /gas/table page (latest record, sensor selector, branch K_i)."""
        sys_settings = await get_settings_db(log_to_api=True)
        website_return_time = getattr(
            sys_settings, "website_return_time", settings.website_return_time
        )

        latest_gas_rows = await db.get("gas_table", log_to_api=True)
        latest_gas = latest_gas_rows[0] if latest_gas_rows else None
        gas_data = dict(latest_gas) if latest_gas else {}

        name_id_display: Optional[str] = None
        raw_name_id = gas_data.get("name_id")
        if raw_name_id is not None and not isinstance(raw_name_id, bool):
            try:
                nid = int(raw_name_id)
                sensor_rows = await db.get(
                    "name_sensor", pk=nid, pk_col="id", log_to_api=False
                )
                sensor_name = (
                    str(sensor_rows[0].get("name") or "").strip()
                    if sensor_rows
                    else ""
                )
                name_id_display = f"#{nid} · {sensor_name}" if sensor_name else f"#{nid}"
            except (TypeError, ValueError):
                name_id_display = str(raw_name_id)

        indoor_sensors = await self._load_enabled_indoor_sensors()
        gas_sensor_options = [
            {
                "id": int(s["id"]),
                "name": str(s.get("name") or "").strip() or f"Sensor {s['id']}",
            }
            for s in indoor_sensors
        ]
        valid_ids = {opt["id"] for opt in gas_sensor_options}
        saved_gas_sensor_id = getattr(sys_settings, "gas_sensor_id", None)
        selected_gas_sensor_id: Optional[int] = None
        if saved_gas_sensor_id in valid_ids:
            selected_gas_sensor_id = int(saved_gas_sensor_id)
        elif gas_sensor_options:
            selected_gas_sensor_id = gas_sensor_options[0]["id"]

        branch_info = await asyncio.to_thread(self._load_branch_analytics_sync)

        return {
            "website_return_time": website_return_time,
            "gas_data": gas_data,
            "name_id_display": name_id_display,
            "gas_sensor_options": gas_sensor_options,
            "selected_gas_sensor_id": selected_gas_sensor_id,
            **branch_info,
        }
