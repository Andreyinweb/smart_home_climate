# app/services/programmer_service.py

import asyncio
import logging
import threading
from datetime import datetime, time as dtime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.core.config import settings
from app.core.db_settings import get_settings_db
import app.db.crud as db
from app.db.connection import get_db_connection
from app.services.heating_service import HeatingController

logger = logging.getLogger("climat_app.programmer_service")

# Serializes every programmer transaction (id allocation, check-then-insert, read-modify-write).
# Transactions run in worker threads, so a threading lock is used instead of an asyncio one.
_DB_LOCK = threading.RLock()

# Weekday order aligned with datetime.weekday(): Mo=0 ... Su=6.
WEEK_DAYS = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"]

# Values of temporarily_time that mean "not set".
_EMPTY_TIMES = ("", "0", "00:00", "None")

_FMT = "%Y-%m-%d %H:%M:%S"


class ShiftError(Exception):
    """Raised when a schedule shift cannot be applied; carries a translation key."""

    def __init__(self, i18n_key: str) -> None:
        super().__init__(i18n_key)
        self.i18n_key = i18n_key


def _now_str() -> str:
    return datetime.now().strftime(_FMT)


class Programmer:
    """
    Temperature programmer controller managing constant, temporary, and weekly heating modes.

    Weekly schedule rows live in `programmer_week` (id >= 1, no dummy system row).
    Each `programmer_week` row stores `next_id` pointing to the next row in its `week_mode`,
    updated on save/add/delete/mode-switch. The active interval state (`week_mode`, `now_id`,
    `next_id`, `period_end`) is stored in `heating_table` (id=1).

    Programs are stored per sensor: every row of `programmer_week`, `programmer_const`,
    `programmer_temporarily` and `programmer_humidity_const` carries `name_id`. The active
    sensors are `heating_table.name_id_temp` (temperature) and `heating_table.name_id_humi`
    (humidity); they may be the same sensor. Programs of other sensors stay in the DB and
    become active when the sensor is selected.

    DB access model:
    - All DB logic is implemented in synchronous `*_s` methods that receive one open
      connection (`conn`) and use the crud `*_sync` functions with it.
    - Every public async method runs ONE `*_s` method in a worker thread inside ONE
      transaction (one connection, one commit, full rollback on error).
    - Rows are read and written in batches (IN / executemany), never row by row.
    - heating_table thresholds are written only when their values actually change.
    """

    def __init__(self, heating_controller: HeatingController) -> None:
        self.heating_controller = heating_controller

    # ------------------------------------------------------------------
    # Transaction runner
    # ------------------------------------------------------------------

    async def _tx(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Run `fn(conn, *args, **kwargs)` in a worker thread within a single transaction."""

        def runner() -> Any:
            with _DB_LOCK:
                with get_db_connection() as conn:
                    return fn(conn, *args, **kwargs)

        return await asyncio.to_thread(runner)

    async def _load_ctx(self) -> Tuple[str, float]:
        """Return (programmer_mode, hysteresis_temperature) from validated system settings."""
        sys_settings = await get_settings_db()
        mode = getattr(sys_settings, "programmer_mode", "PROGRAMMER_CONST")
        mode = str(getattr(mode, "value", mode))
        hysteresis = getattr(sys_settings, "hysteresis_temperature", 1.0)
        return mode, (1.0 if hysteresis is None else float(hysteresis))

    # ------------------------------------------------------------------
    # Pure helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _same(a: Any, b: Any) -> bool:
        """Compare two DB values; numbers with a small tolerance."""
        if a is None or b is None:
            return a is None and b is None
        try:
            return abs(float(a) - float(b)) < 1e-6
        except (TypeError, ValueError):
            return a == b

    @staticmethod
    def _pick_temp_sensor(indoor: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """Select the primary indoor temperature sensor by role (fallback: id=2, first)."""
        return (
            next((s for s in indoor if s.get("role") == "temperature"), None)
            or next((s for s in indoor if s.get("role") == "temperature_humidity"), None)
            or next((s for s in indoor if int(s["id"]) == 2), None)
            or (indoor[0] if indoor else None)
        )

    @staticmethod
    def _pick_humi_sensor(
        indoor: List[Dict[str, Any]], fallback_temp: Optional[Dict[str, Any]] = None
    ) -> Optional[Dict[str, Any]]:
        """Select the primary indoor humidity sensor by role (fallback: temperature sensor, first)."""
        return (
            next((s for s in indoor if s.get("role") == "humidity"), None)
            or next((s for s in indoor if s.get("role") == "temperature_humidity"), None)
            or fallback_temp
            or (indoor[0] if indoor else None)
        )

    @staticmethod
    def _active_week_mode(heat_row: Optional[Dict[str, Any]]) -> str:
        """Return the valid active week_mode of heating_table or 'week'."""
        mode = heat_row.get("week_mode") if heat_row else None
        return mode if mode in settings.days_week_mode else "week"

    @staticmethod
    def _calculate_target_datetime(
        updated_at_str: str, temporarily_time_str: str
    ) -> Optional[datetime]:
        """Compute temporary mode expiration datetime accounting for midnight wrap-around."""
        if not updated_at_str or not temporarily_time_str:
            return None

        try:
            updated_at_dt = datetime.strptime(updated_at_str[:19], _FMT)
            time_parts = temporarily_time_str.strip().split(":")
            hours = int(time_parts[0])
            minutes = int(time_parts[1]) if len(time_parts) > 1 else 0

            target_dt = updated_at_dt.replace(
                hour=hours, minute=minutes, second=0, microsecond=0
            )
            if target_dt <= updated_at_dt:
                target_dt += timedelta(days=1)
            return target_dt
        except Exception as e:
            logger.error(
                f"[_calculate_target_datetime] Error calculating target datetime: {e}"
            )
            return None

    @staticmethod
    def _week_day_indices(week_day: Optional[str]) -> set[int]:
        """Convert week_day ('Mo_Fr', 'Sa_Su', 'Mo_Su', 'Sa_Mo', 'Mo') to weekday indices."""
        value = str(week_day or "").strip()
        if "_" in value:
            start_s, end_s = value.split("_", 1)
            if start_s in WEEK_DAYS and end_s in WEEK_DAYS:
                i, j = WEEK_DAYS.index(start_s), WEEK_DAYS.index(end_s)
                if i <= j:
                    return set(range(i, j + 1))
                return set(range(i, 7)) | set(range(0, j + 1))
        elif value in WEEK_DAYS:
            return {WEEK_DAYS.index(value)}

        logger.warning(
            f"[_week_day_indices] Unknown week_day='{value}', falling back to all weekdays."
        )
        return set(range(7))

    @staticmethod
    def _canonical_sort_records(
        week_mode: str, mode_records: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Sort rows of a week_mode canonically by (day group order, week_time, id)."""
        allowed_days = settings.days_week_mode.get(week_mode, [])
        ordered = [dict(r) for r in mode_records]
        ordered.sort(
            key=lambda r: (
                allowed_days.index(r.get("week_day"))
                if r.get("week_day") in allowed_days
                else len(allowed_days),
                str(r.get("week_time", "")),
                int(r.get("id", 0)),
            )
        )
        return ordered

    @staticmethod
    def _parse_hhmm_minutes(time_str: Optional[str]) -> Optional[int]:
        """Parse 'HH:MM' into total minutes since 00:00."""
        try:
            parts = str(time_str or "").strip().split(":")
            hours = int(parts[0])
            minutes = int(parts[1]) if len(parts) > 1 else 0
            if 0 <= hours < 24 and 0 <= minutes < 60:
                return hours * 60 + minutes
        except (ValueError, IndexError):
            pass
        return None

    @staticmethod
    def _day_bounds(week_day: Optional[str]) -> Tuple[int, int]:
        """Return (first_weekday_idx, last_weekday_idx) for a week_day token."""
        value = str(week_day or "").strip()
        if "_" in value:
            start_s, end_s = value.split("_", 1)
            if start_s in WEEK_DAYS and end_s in WEEK_DAYS:
                return WEEK_DAYS.index(start_s), WEEK_DAYS.index(end_s)
        elif value in WEEK_DAYS:
            idx = WEEK_DAYS.index(value)
            return idx, idx
        return 0, 6

    @classmethod
    def compute_week_durations(
        cls, mode_records: List[Dict[str, Any]], week_mode: str
    ) -> Dict[int, str]:
        """
        Compute cyclic duration ('HH:MM') for each programmer_week row using its `next_id`.
        Falls back to canonical cyclic successor when `next_id` is missing.
        """
        n = len(mode_records)
        if n == 0:
            return {}

        by_id = {int(r["id"]): r for r in mode_records if r.get("id") is not None}
        durations: Dict[int, str] = {}

        for idx, row in enumerate(mode_records):
            row_id = int(row["id"])
            t_curr = cls._parse_hhmm_minutes(row.get("week_time"))
            if t_curr is None:
                durations[row_id] = "—"
                continue

            if n == 1:
                total_min = 7 * 1440 if week_mode == "day" else 1440
                durations[row_id] = f"{total_min // 60:02d}:{total_min % 60:02d}"
                continue

            next_id_raw = row.get("next_id")
            next_row = (
                by_id.get(int(next_id_raw))
                if next_id_raw is not None and int(next_id_raw) in by_id
                else mode_records[(idx + 1) % n]
            )
            t_next = cls._parse_hhmm_minutes(next_row.get("week_time"))
            if t_next is None:
                durations[row_id] = "—"
                continue

            if week_mode == "day":
                d_curr, _ = cls._day_bounds(row.get("week_day"))
                d_next, _ = cls._day_bounds(next_row.get("week_day"))
                diff = ((d_next * 1440 + t_next) - (d_curr * 1440 + t_curr)) % (7 * 1440)
                if diff == 0:
                    diff = 7 * 1440
            elif week_mode == "week" or row.get("week_day") == next_row.get("week_day"):
                diff = (t_next - t_curr) % 1440
                if diff == 0:
                    diff = 1440
            else:
                _, last_curr = cls._day_bounds(row.get("week_day"))
                first_next, _ = cls._day_bounds(next_row.get("week_day"))
                day_delta = (first_next - last_curr) % 7
                diff = day_delta * 1440 + (t_next - t_curr)
                if diff <= 0:
                    diff += 7 * 1440

            durations[row_id] = f"{diff // 60:02d}:{diff % 60:02d}"

        return durations

    def _next_occurrence_after(
        self, rec: Dict[str, Any], after_dt: datetime
    ) -> Optional[datetime]:
        """Return the earliest datetime strictly after `after_dt` matching `rec`."""
        try:
            parts = str(rec.get("week_time", "")).strip().split(":")
            rec_time = dtime(int(parts[0]), int(parts[1]) if len(parts) > 1 else 0)
        except (ValueError, IndexError):
            logger.warning(
                f"[_next_occurrence_after] Invalid week_time in id={rec.get('id')}: {rec.get('week_time')}"
            )
            return None

        day_indices = self._week_day_indices(rec.get("week_day"))
        for offset in range(0, 8):
            day = after_dt.date() + timedelta(days=offset)
            if day.weekday() in day_indices:
                cand = datetime.combine(day, rec_time)
                if cand > after_dt:
                    return cand
        return None

    def _select_week_records(
        self, mode_records: List[Dict[str, Any]], now: datetime
    ) -> Optional[Tuple[Dict[str, Any], Dict[str, Any], datetime]]:
        """
        Resolve active row, next row, and exact transition datetime at `now`.
        Used on save/switch/init or recovery when advancing across multiple missed cycles.
        """
        events: List[Tuple[datetime, int, Dict[str, Any]]] = []
        for rec in mode_records:
            try:
                parts = str(rec.get("week_time", "")).strip().split(":")
                rec_time = dtime(int(parts[0]), int(parts[1]) if len(parts) > 1 else 0)
            except (ValueError, IndexError):
                logger.warning(
                    f"[_select_week_records] Invalid week_time on id={rec.get('id')}, skipping."
                )
                continue

            day_indices = self._week_day_indices(rec.get("week_day"))
            for offset in range(-7, 8):
                day = now.date() + timedelta(days=offset)
                if day.weekday() in day_indices:
                    events.append(
                        (datetime.combine(day, rec_time), int(rec.get("id", 0)), rec)
                    )

        if not events:
            return None

        events.sort(key=lambda e: (e[0], e[1]))
        past = [e for e in events if e[0] <= now]
        future = [e for e in events if e[0] > now]
        if not past or not future:
            return None

        now_rec = past[-1][2]
        next_dt, _, next_rec = future[0]
        return now_rec, next_rec, next_dt

    @staticmethod
    def _is_temporarily_expired(record: Optional[Dict[str, Any]], now: datetime) -> bool:
        """Return True if temporary mode time is empty, zero, unparseable, or in the past."""
        temp_time_str = record.get("temporarily_time") if record else None
        if not temp_time_str or str(temp_time_str).strip() in _EMPTY_TIMES:
            return True
        try:
            target_dt = datetime.strptime(str(temp_time_str)[:19], _FMT)
            return now >= target_dt
        except Exception as e:
            logger.error(
                f"[_is_temporarily_expired] Error parsing temporarily_time ({temp_time_str}): {e}"
            )
            return True

    # ------------------------------------------------------------------
    # Sync DB primitives (one connection)
    # ------------------------------------------------------------------

    @staticmethod
    def _get_heat_row_s(conn) -> Optional[Dict[str, Any]]:
        """Return heating_table (id=1) or None."""
        rows = db.get_sync("heating_table", pk=1, pk_col="id", conn=conn)
        return rows[0] if rows else None

    @staticmethod
    def _all_sensors_s(conn) -> List[Dict[str, Any]]:
        """Return all name_sensor rows ordered by id (one query)."""
        return db.get_sync(
            "name_sensor", start=1, order_col="id", order_asc=True, conn=conn
        )

    @staticmethod
    def _is_indoor_row(s: Dict[str, Any]) -> bool:
        """True for an enabled indoor sensor row (id >= 2, not the street one)."""
        return (
            int(s["id"]) >= 2
            and bool(s.get("enabled", 1))
            and s.get("role") != "street"
        )

    def _indoor_from(self, sensors: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Build the indoor sensor list from raw name_sensor rows."""
        rows = [s for s in sensors if self._is_indoor_row(s)]
        rows.sort(key=lambda r: (int(r.get("sort_order", 0) or 0), int(r["id"])))
        return [
            {
                "id": int(s["id"]),
                "name": str(s.get("name") or f"#{s['id']}"),
                "room": str(s.get("room") or "—"),
                "branch": int(s.get("branch", 0) or 0),
                "role": str(s.get("role") or "monitor"),
            }
            for s in rows
        ]

    def _load_indoor_sensors_s(self, conn) -> List[Dict[str, Any]]:
        return self._indoor_from(self._all_sensors_s(conn))

    def _get_active_sensor_ids_s(
        self, conn, persist: bool = True
    ) -> Tuple[Optional[int], Optional[int]]:
        """
        Return (temperature_sensor_id, humidity_sensor_id) from heating_table.

        A missing or invalid pointer is derived from the sensor roles in `name_sensor`.
        With persist=True the derived pointers are saved and default programs are created
        for them; with persist=False nothing is written (used by GET requests).
        """
        heat_row = self._get_heat_row_s(conn)
        cur_t = heat_row.get("name_id_temp") if heat_row else None
        cur_h = heat_row.get("name_id_humi") if heat_row else None
        cur_t = int(cur_t) if cur_t is not None else None
        cur_h = int(cur_h) if cur_h is not None else None

        sensors = self._all_sensors_s(conn)
        valid_ids = {int(s["id"]) for s in sensors if self._is_indoor_row(s)}
        ok_t = cur_t in valid_ids
        ok_h = cur_h in valid_ids
        if ok_t and ok_h:
            return cur_t, cur_h

        indoor = self._indoor_from(sensors)
        pick_t = self._pick_temp_sensor(indoor)
        new_t = cur_t if ok_t else (int(pick_t["id"]) if pick_t else None)
        temp_row = next((s for s in indoor if int(s["id"]) == new_t), None) or pick_t
        pick_h = self._pick_humi_sensor(indoor, fallback_temp=temp_row)
        new_h = cur_h if ok_h else (int(pick_h["id"]) if pick_h else None)

        if persist and (new_t, new_h) != (cur_t, cur_h) and (new_t, new_h) != (None, None):
            db.upsert_sync(
                "heating_table",
                [
                    {
                        "id": 1,
                        "name_id_temp": new_t,
                        "name_id_humi": new_h,
                        "updated_at": _now_str(),
                    }
                ],
                pk_col="id",
                conn=conn,
            )
            logger.info(
                f"[get_active_sensor_ids] Active sensors set: temperature={new_t}, humidity={new_h}"
            )
            self._ensure_programs_s(conn, new_t, new_h)
        return new_t, new_h

    @staticmethod
    def _insert_row_s(conn, table: str, record: Dict[str, Any]) -> int:
        """Insert a row with id = max(id) + 1. Called under _DB_LOCK inside a transaction."""
        rows = db.get_sync(table, order_col="id", order_asc=False, limit=1, conn=conn)
        new_id = (int(rows[0]["id"]) if rows else 0) + 1
        db.upsert_sync(table, [{**record, "id": new_id}], pk_col="id", conn=conn)
        return new_id

    def _insert_if_missing_s(
        self, conn, table: str, where: Dict[str, Any], values: Dict[str, Any]
    ) -> bool:
        """Insert {**where, **values} unless a row matching `where` exists. True if inserted."""
        if db.get_sync(table, where=where, limit=1, conn=conn):
            return False
        self._insert_row_s(conn, table, {**where, **values})
        return True

    @staticmethod
    def _get_sensor_row_s(
        conn, table: str, name_id: Optional[int]
    ) -> Optional[Dict[str, Any]]:
        """Return the first row of a per-sensor table (const, temporarily, humidity) or None."""
        if name_id is None:
            return None
        rows = db.get_sync(
            table,
            where={"name_id": name_id},
            order_col="id",
            order_asc=True,
            limit=1,
            conn=conn,
        )
        return rows[0] if rows else None

    def _save_sensor_row_s(
        self, conn, table: str, name_id: int, values: Dict[str, Any]
    ) -> None:
        """Update the sensor's row in a per-sensor table or create it."""
        row = self._get_sensor_row_s(conn, table, name_id)
        if row is None:
            self._insert_row_s(conn, table, {"name_id": name_id, **values})
            return
        db.update_sync(table, [{"id": row["id"], **values}], pk_col="id", conn=conn)

    def _update_heating_if_changed_s(self, conn, data: Dict[str, Any]) -> bool:
        """
        Write columns into heating_table (id=1) only if at least one value differs from the DB.
        `updated_at` is refreshed only together with a real change. Returns True if written.
        """
        row = self._get_heat_row_s(conn) or {}
        changed = {k: v for k, v in data.items() if not self._same(row.get(k), v)}
        if not changed:
            return False
        changed["id"] = 1
        changed["updated_at"] = _now_str()
        db.upsert_sync("heating_table", [changed], pk_col="id", conn=conn)
        return True

    def _ensure_programs_s(
        self, conn, temp_id: Optional[int], humi_id: Optional[int]
    ) -> None:
        """
        Create missing default programs for the active sensors:
        const limits and one weekly row (active week_mode) for the temperature sensor,
        humidity limits for the humidity sensor. Existing rows are never changed.
        """
        week_mode = self._active_week_mode(self._get_heat_row_s(conn))
        now_str = _now_str()

        if temp_id is not None:
            self._insert_if_missing_s(
                conn,
                "programmer_const",
                {"name_id": temp_id},
                {"const_min": 18.0, "const_max": 24.0, "updated_at": now_str},
            )
            created = self._insert_if_missing_s(
                conn,
                "programmer_week",
                {"name_id": temp_id, "week_mode": week_mode},
                {
                    "week_day": settings.days_week_mode.get(week_mode, ["Mo_Su"])[0],
                    "week_time": "23:59",
                    "week_temperature": 20.0,
                    "updated_at": now_str,
                },
            )
            if created:
                self._relink_week_mode_rows_s(conn, week_mode, temp_id)

        if humi_id is not None:
            srow = (
                db.get_sync("settings_table", pk=1, pk_col="id", conn=conn) or [{}]
            )[0]
            h_min = float(srow.get("minimum_humidity") or 40.0)
            h_max = float(srow.get("dangerous_humidity") or 65.0)
            self._insert_if_missing_s(
                conn,
                "programmer_humidity_const",
                {"name_id": humi_id},
                {"humidity_min": h_min, "humidity_max": h_max, "updated_at": now_str},
            )

    # ------------------------------------------------------------------
    # Weekly schedule links (sync)
    # ------------------------------------------------------------------

    def _get_mode_records_s(
        self, conn, week_mode: str, name_id: int
    ) -> List[Dict[str, Any]]:
        """Load all schedule rows of the sensor for week_mode sorted canonically (one query)."""
        records = db.get_sync(
            "programmer_week",
            where={"week_mode": week_mode, "name_id": name_id},
            conn=conn,
        )
        return self._canonical_sort_records(week_mode, records)

    def _relink_week_mode_rows_s(
        self,
        conn,
        week_mode: str,
        name_id: int,
        ordered: Optional[List[Dict[str, Any]]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Recompute `next_id` for every programmer_week row of `week_mode` of one sensor and
        persist only changed links with a single executemany.
        `ordered` may carry already loaded canonical rows to avoid a re-read.
        """
        if ordered is None:
            ordered = self._get_mode_records_s(conn, week_mode, name_id)
        n = len(ordered)
        if n == 0:
            return []

        now_str = _now_str()
        to_update: List[Dict[str, Any]] = []
        for idx, row in enumerate(ordered):
            target_next_id = int(ordered[(idx + 1) % n]["id"])
            if row.get("next_id") != target_next_id:
                row["next_id"] = target_next_id
                to_update.append(
                    {"id": row["id"], "next_id": target_next_id, "updated_at": now_str}
                )

        if to_update:
            db.update_sync("programmer_week", to_update, pk_col="id", conn=conn)
            logger.debug(
                f"[_relink_week_mode_rows] Updated next_id on {len(to_update)} rows for mode '{week_mode}'."
            )
        return ordered

    def _sync_heating_schedule_s(
        self,
        conn,
        week_mode: str,
        now: Optional[datetime] = None,
        mode_records: Optional[List[Dict[str, Any]]] = None,
        temp_id: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Compute and persist active weekly state (`week_mode`, `now_id`, `next_id`, `period_end`)
        of the active temperature sensor into `heating_table` (id=1).
        `mode_records` must belong to the active temperature sensor.
        """
        ref_now = now or datetime.now()
        if temp_id is None:
            temp_id, _ = self._get_active_sensor_ids_s(conn)
        if temp_id is None:
            logger.warning("[_sync_heating_schedule] No active temperature sensor.")
            return None
        records = (
            mode_records
            if mode_records is not None
            else self._relink_week_mode_rows_s(conn, week_mode, temp_id)
        )
        if not records:
            logger.warning(
                f"[_sync_heating_schedule] No records found for week_mode='{week_mode}'."
            )
            return None

        selected = self._select_week_records(records, ref_now)
        if not selected:
            logger.warning(
                f"[_sync_heating_schedule] Could not resolve active interval for '{week_mode}'."
            )
            return None

        now_rec, next_rec, next_dt = selected
        update_data = {
            "id": 1,
            "week_mode": week_mode,
            "now_id": int(now_rec["id"]),
            "next_id": int(next_rec["id"]),
            "period_end": next_dt.strftime(_FMT),
            "updated_at": ref_now.strftime(_FMT),
        }
        db.upsert_sync("heating_table", [update_data], pk_col="id", conn=conn)
        logger.debug(f"[_sync_heating_schedule] Updated heating_table (id=1): {update_data}")
        return update_data

    def _ensure_heating_schedule_current_s(
        self, conn, now: Optional[datetime] = None
    ) -> Optional[Dict[str, Any]]:
        """
        Ensure `heating_table` (id=1) has an up-to-date `now_id`, `next_id`, and `period_end > now`.
        Used before switching from weekly mode into temporary mode.
        """
        ref_now = now or datetime.now()
        heat_row = self._get_heat_row_s(conn)
        week_mode = self._active_week_mode(heat_row)

        period_end_str = heat_row.get("period_end") if heat_row else None
        if (
            heat_row
            and heat_row.get("now_id") is not None
            and heat_row.get("next_id") is not None
            and period_end_str
        ):
            try:
                period_end_dt = datetime.strptime(str(period_end_str)[:19], _FMT)
                if ref_now < period_end_dt:
                    return heat_row
            except ValueError:
                pass

        return self._sync_heating_schedule_s(conn, week_mode, now=ref_now)

    def _advance_at_boundary_s(
        self, conn, heat_row: Dict[str, Any], now: datetime
    ) -> Optional[Dict[str, Any]]:
        """
        Advance `heating_table` (id=1) when `now >= period_end`.

        Uses the precomputed `heating_table.next_id` and `programmer_week.next_id` links
        directly for single-step transitions in 'week'/'day' modes; falls back cleanly to
        `_sync_heating_schedule_s` for multi-day group transitions ('weekdays'/'weekdays_weekend')
        or when more than one schedule step has elapsed (e.g., returning from temporary mode).
        """
        week_mode = self._active_week_mode(heat_row)

        temp_id, _ = self._get_active_sensor_ids_s(conn)
        if temp_id is None:
            return None

        curr_next_id = heat_row.get("next_id")
        if curr_next_id is None or week_mode not in ("week", "day"):
            return self._sync_heating_schedule_s(conn, week_mode, now=now, temp_id=temp_id)

        # Load the next two links in one query.
        following_hint = db.get_sync(
            "programmer_week", pk=int(curr_next_id), pk_col="id", conn=conn
        )
        new_now_rec = following_hint[0] if following_hint else None
        if (
            not new_now_rec
            or new_now_rec.get("week_mode") != week_mode
            or new_now_rec.get("name_id") != temp_id
            or new_now_rec.get("next_id") is None
        ):
            return self._sync_heating_schedule_s(conn, week_mode, now=now, temp_id=temp_id)

        following_id = int(new_now_rec["next_id"])
        following_rows = db.get_sync(
            "programmer_week", pk=following_id, pk_col="id", conn=conn
        )
        following_rec = following_rows[0] if following_rows else None
        if (
            not following_rec
            or following_rec.get("week_mode") != week_mode
            or following_rec.get("name_id") != temp_id
        ):
            return self._sync_heating_schedule_s(conn, week_mode, now=now, temp_id=temp_id)

        # If `period_end` was passed long ago (for instance during a long temporary override),
        # check from old period_end whether we skipped past the immediate next step too.
        try:
            old_end_dt = datetime.strptime(str(heat_row.get("period_end"))[:19], _FMT)
        except Exception:
            return self._sync_heating_schedule_s(conn, week_mode, now=now, temp_id=temp_id)

        next_after_step = self._next_occurrence_after(following_rec, old_end_dt)
        if next_after_step is None or now >= next_after_step:
            return self._sync_heating_schedule_s(conn, week_mode, now=now, temp_id=temp_id)

        update_data = {
            "id": 1,
            "week_mode": week_mode,
            "now_id": int(new_now_rec["id"]),
            "next_id": following_id,
            "period_end": next_after_step.strftime(_FMT),
            "updated_at": now.strftime(_FMT),
        }
        db.upsert_sync("heating_table", [update_data], pk_col="id", conn=conn)
        logger.info(
            f"[_advance_at_boundary] Advanced weekly program: now_id={update_data['now_id']}, "
            f"next_id={update_data['next_id']}, period_end={update_data['period_end']}"
        )
        return update_data

    # ------------------------------------------------------------------
    # Applying targets to heating_table (write only on change)
    # ------------------------------------------------------------------

    def _process_programmer_humidity_s(self, conn, humi_id: Optional[int]) -> bool:
        """Sync humidity bounds of the active humidity sensor into heating_table (if changed)."""
        record = self._get_sensor_row_s(conn, "programmer_humidity_const", humi_id)
        if (
            not record
            or record.get("humidity_min") is None
            or record.get("humidity_max") is None
        ):
            logger.warning(
                f"Row for sensor {humi_id} not found in programmer_humidity_const.",
                extra={"i18n_key": "log.prog_no_humi_const"},
            )
            return False
        self._update_heating_if_changed_s(
            conn,
            {
                "humidity_min": record["humidity_min"],
                "humidity_max": record["humidity_max"],
            },
        )
        return True

    def _process_programmer_const_s(self, conn, temp_id: Optional[int]) -> bool:
        record = self._get_sensor_row_s(conn, "programmer_const", temp_id)
        if not record:
            logger.warning(
                f"Row for sensor {temp_id} not found in programmer_const.",
                extra={"i18n_key": "log.prog_no_const"},
            )
            return False
        self._update_heating_if_changed_s(
            conn,
            {
                "temperature_start": record["const_min"],
                "temperature_stop": record["const_max"],
            },
        )
        return True

    def _apply_heating_thresholds_s(
        self, conn, target_temp: float, hysteresis: float, caller: str
    ) -> bool:
        """Compute hysteresis thresholds from target_temp and write heating_table only if changed."""
        data = {
            "temperature_start": round(target_temp - hysteresis / 2, 1),
            "temperature_stop": round(target_temp + hysteresis / 2, 1),
        }
        if self._update_heating_if_changed_s(conn, data):
            logger.debug(f"[{caller}] Updated heating_table thresholds: {data}")
        return True

    def _process_programmer_temporarily_s(
        self, conn, temp_id: Optional[int], hysteresis: float
    ) -> bool:
        record = self._get_sensor_row_s(conn, "programmer_temporarily", temp_id)
        if not record or record.get("temporarily") is None:
            logger.warning(
                f"Row for sensor {temp_id} not found in programmer_temporarily.",
                extra={"i18n_key": "log.prog_no_temp"},
            )
            return False
        return self._apply_heating_thresholds_s(
            conn, float(record["temporarily"]), hysteresis, "_process_programmer_temporarily"
        )

    def _process_programmer_week_s(
        self,
        conn,
        heat_row: Optional[Dict[str, Any]],
        temp_id: Optional[int],
        hysteresis: float,
    ) -> bool:
        if heat_row is None:
            heat_row = self._get_heat_row_s(conn)

        now_id = heat_row.get("now_id") if heat_row else None
        prog_rec: Optional[Dict[str, Any]] = None
        if now_id is not None:
            rows = db.get_sync("programmer_week", pk=int(now_id), pk_col="id", conn=conn)
            prog_rec = rows[0] if rows else None
            if prog_rec is not None and prog_rec.get("name_id") != temp_id:
                # Pointer belongs to another sensor (e.g. sensor was changed): rebuild it.
                heat_row = self._sync_heating_schedule_s(
                    conn, self._active_week_mode(heat_row), temp_id=temp_id
                )
                now_id = heat_row.get("now_id") if heat_row else None
                prog_rec = None
                if now_id is not None:
                    rows = db.get_sync(
                        "programmer_week", pk=int(now_id), pk_col="id", conn=conn
                    )
                    prog_rec = rows[0] if rows else None

        if not prog_rec or prog_rec.get("week_temperature") is None:
            logger.warning(
                "Active weekly program not found in heating_table / programmer_week.",
                extra={"i18n_key": "log.prog_no_week"},
            )
            return False

        return self._apply_heating_thresholds_s(
            conn, float(prog_rec["week_temperature"]), hysteresis, "_process_programmer_week"
        )

    # ------------------------------------------------------------------
    # Main cycle evaluation (sync core)
    # ------------------------------------------------------------------

    def _evaluate_s(
        self, conn, mode: str, hysteresis: float, now: Optional[datetime] = None
    ) -> None:
        """
        Evaluate active programmer_mode and update heating_table start/stop thresholds
        for the active temperature and humidity sensors.

        Weekly schedules are NOT recomputed inside an active interval, and heating_table
        is written only when a threshold value actually changes.
        """
        now = now or datetime.now()

        temp_id, humi_id = self._get_active_sensor_ids_s(conn)
        self._process_programmer_humidity_s(conn, humi_id)

        if temp_id is None:
            logger.warning("[evaluate] No active temperature sensor. Temperature programmer skipped.")
            return

        if mode == "PROGRAMMER_CONST":
            self._process_programmer_const_s(conn, temp_id)
            return

        if mode == "PROGRAMMER_WEEK":
            heat_row = self._get_heat_row_s(conn)
            if not heat_row or heat_row.get("now_id") is None or not heat_row.get("period_end"):
                heat_row = self._sync_heating_schedule_s(
                    conn, self._active_week_mode(heat_row), now=now, temp_id=temp_id
                )
                if not heat_row:
                    return

            try:
                period_end_dt = datetime.strptime(str(heat_row["period_end"])[:19], _FMT)
            except Exception as e:
                logger.warning(
                    f"[evaluate] Invalid heating_table.period_end ({heat_row.get('period_end')}): {e}"
                )
                heat_row = self._sync_heating_schedule_s(
                    conn, self._active_week_mode(heat_row), now=now, temp_id=temp_id
                )
                if not heat_row:
                    return
                period_end_dt = datetime.strptime(str(heat_row["period_end"])[:19], _FMT)

            if now >= period_end_dt:
                logger.info(
                    f"[evaluate] Weekly program boundary reached ({now:%Y-%m-%d %H:%M:%S} >= {period_end_dt:%Y-%m-%d %H:%M:%S}). Advancing..."
                )
                heat_row = self._advance_at_boundary_s(conn, heat_row, now)

            self._process_programmer_week_s(conn, heat_row, temp_id, hysteresis)
            return

        if mode == "PROGRAMMER_TEMPORARILY_CONST":
            record = self._get_sensor_row_s(conn, "programmer_temporarily", temp_id)
            if self._is_temporarily_expired(record, now):
                logger.info(
                    "[evaluate] Temporary constant mode expired. Returning to PROGRAMMER_CONST."
                )
                db.upsert_sync(
                    "settings_table",
                    [{"id": 1, "programmer_mode": "PROGRAMMER_CONST"}],
                    pk_col="id",
                    conn=conn,
                )
                self._process_programmer_const_s(conn, temp_id)
            else:
                self._process_programmer_temporarily_s(conn, temp_id, hysteresis)
            return

        if mode == "PROGRAMMER_TEMPORARILY_WEEK":
            record = self._get_sensor_row_s(conn, "programmer_temporarily", temp_id)
            if self._is_temporarily_expired(record, now):
                logger.info(
                    "[evaluate] Temporary weekly mode expired. Returning to PROGRAMMER_WEEK."
                )
                db.upsert_sync(
                    "settings_table",
                    [{"id": 1, "programmer_mode": "PROGRAMMER_WEEK"}],
                    pk_col="id",
                    conn=conn,
                )
                heat_row = self._get_heat_row_s(conn)
                if not heat_row or not heat_row.get("period_end"):
                    heat_row = self._sync_heating_schedule_s(
                        conn, self._active_week_mode(heat_row), now=now, temp_id=temp_id
                    )
                else:
                    try:
                        end_dt = datetime.strptime(str(heat_row["period_end"])[:19], _FMT)
                        if now >= end_dt:
                            heat_row = self._advance_at_boundary_s(conn, heat_row, now)
                    except Exception:
                        heat_row = self._sync_heating_schedule_s(
                            conn, self._active_week_mode(heat_row), now=now, temp_id=temp_id
                        )
                self._process_programmer_week_s(conn, heat_row, temp_id, hysteresis)
            else:
                self._process_programmer_temporarily_s(conn, temp_id, hysteresis)

    # ------------------------------------------------------------------
    # Mode transitions and persistence (sync core)
    # ------------------------------------------------------------------

    def _update_programmer_mode_s(
        self,
        conn,
        current_mode: str,
        flag_temporarily: bool,
        flag_const: bool,
        flag_week: bool,
    ) -> str:
        """Determine and persist new `programmer_mode` in `settings_table` (only if it changed)."""
        if flag_week:
            is_week = True
        elif flag_const:
            is_week = False
        else:
            is_week = current_mode in ("PROGRAMMER_WEEK", "PROGRAMMER_TEMPORARILY_WEEK")

        if flag_temporarily:
            new_mode = (
                "PROGRAMMER_TEMPORARILY_WEEK" if is_week else "PROGRAMMER_TEMPORARILY_CONST"
            )
        else:
            new_mode = "PROGRAMMER_WEEK" if is_week else "PROGRAMMER_CONST"

        # Ensure weekly schedule pointers are current before entering or leaving weekly modes.
        if new_mode in ("PROGRAMMER_TEMPORARILY_WEEK", "PROGRAMMER_WEEK"):
            self._ensure_heating_schedule_current_s(conn)

        if new_mode != current_mode:
            logger.debug(f"[update_programmer_mode] Mode change: {current_mode} -> {new_mode}")
            db.upsert_sync(
                "settings_table",
                [{"id": 1, "programmer_mode": new_mode}],
                pk_col="id",
                conn=conn,
            )
        return new_mode

    def _update_week_mode_s(self, conn, week_mode: str) -> bool:
        """
        Switch active `week_mode` in `heating_table` (id=1) for the active temperature sensor.
        If the sensor has no rows for that mode, one default row is created.
        """
        temp_id, _ = self._get_active_sensor_ids_s(conn)
        if temp_id is None:
            return False

        self._insert_if_missing_s(
            conn,
            "programmer_week",
            {"name_id": temp_id, "week_mode": week_mode},
            {
                "week_day": settings.days_week_mode.get(week_mode, ["Mo_Su"])[0],
                "week_time": "23:59",
                "week_temperature": 20.0,
                "updated_at": _now_str(),
            },
        )
        records = self._relink_week_mode_rows_s(conn, week_mode, temp_id)
        if not records:
            logger.debug(
                f"[update_week_mode] No records for week_mode='{week_mode}'. heating_table unchanged."
            )
            return False
        return (
            self._sync_heating_schedule_s(
                conn, week_mode, mode_records=records, temp_id=temp_id
            )
            is not None
        )

    def _save_programmer_const_s(
        self, conn, temp_id: Optional[int], const_min: float, const_max: float
    ) -> bool:
        if temp_id is None:
            return False
        self._save_sensor_row_s(
            conn,
            "programmer_const",
            temp_id,
            {"const_min": const_min, "const_max": const_max, "updated_at": _now_str()},
        )
        return True

    def _save_programmer_temporarily_s(
        self,
        conn,
        temp_id: Optional[int],
        temporarily: float,
        temporarily_time: Optional[str] = None,
    ) -> bool:
        """
        Persist temporary mode settings for the active temperature sensor.

        Without an explicit `temporarily_time`, the active weekly cycle end
        (`heating_table.period_end`) is used as the expiration timestamp.
        """
        if temp_id is None:
            return False
        now = datetime.now()
        now_str = now.strftime(_FMT)

        if temporarily_time and str(temporarily_time).strip() not in _EMPTY_TIMES:
            target_dt = self._calculate_target_datetime(now_str, str(temporarily_time))
            target_time_str = target_dt.strftime(_FMT) if target_dt else None
        else:
            heat_row = self._ensure_heating_schedule_current_s(conn, now=now)
            target_time_str = heat_row.get("period_end") if heat_row else None

        self._save_sensor_row_s(
            conn,
            "programmer_temporarily",
            temp_id,
            {
                "temporarily": temporarily,
                "temporarily_time": target_time_str,
                "updated_at": now_str,
            },
        )
        return True

    def _save_programmer_week_s(
        self,
        conn,
        temp_id: Optional[int],
        week_ids: List[int],
        week_days: List[str],
        week_times: List[str],
        week_temps: List[Optional[float]],
    ) -> bool:
        """
        Persist edits to `programmer_week` rows of the active temperature sensor in batches:
        one SELECT (IN), one executemany UPDATE, one DELETE of duplicates and one executemany
        for `next_id` per touched week_mode. Days are sanitized against the row's own week_mode.
        Rows of another sensor and rows with an invalid time are skipped.
        """
        if temp_id is None:
            return False

        items: Dict[int, Tuple[str, str, float]] = {}
        for w_id, w_day, w_time, w_temp in zip(week_ids, week_days, week_times, week_temps):
            if w_id < 1 or w_temp is None:
                continue
            if self._parse_hhmm_minutes(w_time) is None:
                logger.warning(
                    f"[save_programmer_week] Row id={w_id}: invalid time '{w_time}', skipping."
                )
                continue
            items[int(w_id)] = (str(w_day), str(w_time).strip(), float(w_temp))
        if not items:
            return True

        rows = db.get_sync("programmer_week", pk=list(items), pk_col="id", conn=conn)
        by_id = {int(r["id"]): r for r in rows}

        now_str = _now_str()
        updates: List[Dict[str, Any]] = []
        modes: set[str] = set()
        for w_id, (day, tm, temp) in items.items():
            rec = by_id.get(w_id)
            if not rec:
                logger.warning(f"[save_programmer_week] Row id={w_id} not found, skipping.")
                continue
            if rec.get("name_id") != temp_id:
                logger.warning(
                    f"[save_programmer_week] Row id={w_id} belongs to sensor "
                    f"{rec.get('name_id')}, active is {temp_id}. Skipping."
                )
                continue
            mode = str(rec.get("week_mode") or "week")
            allowed = settings.days_week_mode.get(mode, ["Mo_Su"])
            if day not in allowed:
                day = allowed[0]
            modes.add(mode)
            updates.append(
                {
                    "id": w_id,
                    "week_day": day,
                    "week_time": tm,
                    "week_temperature": temp,
                    "updated_at": now_str,
                }
            )

        if updates:
            db.update_sync("programmer_week", updates, pk_col="id", conn=conn)

        active_mode = self._active_week_mode(self._get_heat_row_s(conn))
        for week_mode in modes:
            mode_records = self._get_mode_records_s(conn, week_mode, temp_id)

            # Deduplicate rows sharing (week_mode, week_day, week_time); the lowest id stays.
            groups: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
            for r in mode_records:
                key = (
                    str(r.get("week_mode", "")).strip(),
                    str(r.get("week_day", "")).strip(),
                    str(r.get("week_time", "")).strip(),
                )
                groups.setdefault(key, []).append(r)

            to_delete: List[int] = []
            for (g_mode, g_day, g_time), group in groups.items():
                if len(group) < 2:
                    continue
                group.sort(key=lambda x: int(x.get("id", 0)))
                for dup_rec in group[1:]:
                    logger.info(
                        f"[save_programmer_week] Removing duplicate row id={dup_rec.get('id')} "
                        f"({g_mode}, {g_day}, {g_time})"
                    )
                    to_delete.append(int(dup_rec["id"]))

            if to_delete:
                db.delete_sync("programmer_week", pk=to_delete, pk_col="id", conn=conn)
                dead = set(to_delete)
                mode_records = [r for r in mode_records if int(r["id"]) not in dead]

            ordered = self._relink_week_mode_rows_s(
                conn, week_mode, temp_id, ordered=mode_records
            )
            if week_mode == active_mode and ordered:
                self._sync_heating_schedule_s(
                    conn, week_mode, mode_records=ordered, temp_id=temp_id
                )
        return True

    def _add_programmer_week_row_s(self, conn, new_record: Dict[str, Any]) -> bool:
        temp_id, _ = self._get_active_sensor_ids_s(conn)
        name_id = new_record.get("name_id") or temp_id
        if name_id is None:
            return False

        record = {k: v for k, v in new_record.items() if k not in ("id", "next_id")}
        record["name_id"] = int(name_id)

        if new_record.get("id"):
            db.upsert_sync(
                "programmer_week",
                [{**record, "id": int(new_record["id"])}],
                pk_col="id",
                conn=conn,
            )
        else:
            self._insert_row_s(conn, "programmer_week", record)

        week_mode = str(record.get("week_mode") or "week")
        ordered = self._relink_week_mode_rows_s(conn, week_mode, int(name_id))
        active_mode = self._active_week_mode(self._get_heat_row_s(conn))
        if week_mode == active_mode and int(name_id) == temp_id and ordered:
            self._sync_heating_schedule_s(
                conn, week_mode, mode_records=ordered, temp_id=temp_id
            )
        return True

    def _delete_programmer_week_row_s(self, conn, row_id: int) -> bool:
        if row_id < 1:
            logger.warning(f"[delete_programmer_week_row] Invalid row id={row_id} ignored.")
            return False

        rows = db.get_sync("programmer_week", pk=row_id, pk_col="id", conn=conn)
        rec = rows[0] if rows else None
        if not rec:
            logger.warning(
                f"[delete_programmer_week_row] Row id={row_id} not found in programmer_week."
            )
            return False

        week_mode = str(rec.get("week_mode") or "week")
        name_id = rec.get("name_id")
        same_mode = db.get_sync(
            "programmer_week",
            where={"week_mode": week_mode, "name_id": name_id},
            conn=conn,
        )
        if len(same_mode) <= 1:
            logger.warning(
                f"[delete_programmer_week_row] Cannot delete the last remaining row of week_mode='{week_mode}' (sensor {name_id})."
            )
            return False

        db.delete_sync("programmer_week", pk=row_id, pk_col="id", conn=conn)
        remaining = self._canonical_sort_records(
            week_mode, [r for r in same_mode if int(r["id"]) != row_id]
        )
        ordered = self._relink_week_mode_rows_s(
            conn, week_mode, name_id, ordered=remaining
        )

        temp_id, _ = self._get_active_sensor_ids_s(conn)
        active_mode = self._active_week_mode(self._get_heat_row_s(conn))
        if week_mode == active_mode and name_id == temp_id and ordered:
            self._sync_heating_schedule_s(
                conn, week_mode, mode_records=ordered, temp_id=temp_id
            )
        return True

    def _save_programmer_humidity_s(
        self,
        conn,
        humidity_min: float,
        humidity_max: float,
        humidity_programmer: bool,
    ) -> bool:
        _, humi_id = self._get_active_sensor_ids_s(conn)
        if humi_id is None:
            return False
        self._save_sensor_row_s(
            conn,
            "programmer_humidity_const",
            humi_id,
            {
                "humidity_min": humidity_min,
                "humidity_max": humidity_max,
                "updated_at": _now_str(),
            },
        )
        self._update_heating_if_changed_s(
            conn, {"humidity_min": humidity_min, "humidity_max": humidity_max}
        )
        db.upsert_sync(
            "settings_table",
            [{"id": 1, "humidity_programmer": bool(humidity_programmer)}],
            pk_col="id",
            conn=conn,
        )
        return True

    def _select_primary_sensor_s(self, conn, sensor_id: int, target_kind: str) -> bool:
        """
        Assign primary 'temperature' or 'humidity' role to an active indoor sensor (id >= 2)
        while preserving combined 'temperature_humidity' roles. The choice is also stored in
        heating_table (`name_id_temp` / `name_id_humi`) and missing programs are created:
        - temperature selection: old temperature -> monitor, old temperature_humidity -> humidity;
          selected sensor -> temperature_humidity (if it was humidity/temperature_humidity) else temperature.
        - humidity selection: old humidity -> monitor, old temperature_humidity -> temperature;
          selected sensor -> temperature_humidity (if it was temperature/temperature_humidity) else humidity.
        """
        if target_kind not in ("temperature", "humidity") or sensor_id < 2:
            return False

        sensors = self._all_sensors_s(conn)
        target_row = next(
            (s for s in sensors if int(s["id"]) == sensor_id and self._is_indoor_row(s)),
            None,
        )
        if not target_row:
            logger.warning(
                f"[select_primary_sensor] Active indoor sensor id={sensor_id} not found."
            )
            return False

        now_str = _now_str()
        updates: List[Dict[str, Any]] = []

        for s in sensors:
            sid = int(s["id"])
            if sid < 2:
                continue
            cur_role = str(s.get("role") or "monitor")
            new_role = cur_role

            if target_kind == "temperature":
                if sid == sensor_id:
                    new_role = (
                        "temperature_humidity"
                        if cur_role in ("humidity", "temperature_humidity")
                        else "temperature"
                    )
                else:
                    if cur_role == "temperature":
                        new_role = "monitor"
                    elif cur_role == "temperature_humidity":
                        new_role = "humidity"
            else:
                if sid == sensor_id:
                    new_role = (
                        "temperature_humidity"
                        if cur_role in ("temperature", "temperature_humidity")
                        else "humidity"
                    )
                else:
                    if cur_role == "humidity":
                        new_role = "monitor"
                    elif cur_role == "temperature_humidity":
                        new_role = "temperature"

            if new_role != cur_role:
                updates.append({"id": sid, "role": new_role, "updated_at": now_str})

        if updates:
            db.update_sync("name_sensor", updates, pk_col="id", conn=conn)
            logger.info(
                f"[select_primary_sensor] Updated roles for {target_kind} sensor_id={sensor_id}: {updates}"
            )

        # Switch the active sensor pointer; programs of the other sensors stay in the DB.
        pointer_col = "name_id_temp" if target_kind == "temperature" else "name_id_humi"
        db.upsert_sync(
            "heating_table",
            [{"id": 1, pointer_col: sensor_id, "updated_at": now_str}],
            pk_col="id",
            conn=conn,
        )
        temp_id, humi_id = self._get_active_sensor_ids_s(conn)
        self._ensure_programs_s(conn, temp_id, humi_id)

        if target_kind == "temperature":
            # Re-point the active weekly interval to the new sensor's program.
            week_mode = self._active_week_mode(self._get_heat_row_s(conn))
            self._sync_heating_schedule_s(conn, week_mode, temp_id=temp_id)

        return True

    def _shift_week_group_s(
        self,
        conn,
        row_id: int,
        mode: str,
        hysteresis: float,
        now: datetime,
    ) -> bool:
        """
        Shift the day group of the given row so that this row starts "now" on a whole-hour basis.

        The new time of the row is the latest time <= now that keeps the row's own minutes
        (14:00 at 12:25 -> 12:00; 14:25 at 12:15 -> 11:25). All rows of the same
        (sensor, week_mode, week_day) group get the same delta, so their mutual intervals stay.
        - 'week' mode wraps around midnight.
        - Group modes refuse the shift if any row of the group leaves 00:00-23:59.
        - The group must be active today, otherwise the shift is refused.
        Runs in the caller's transaction: update rows, relink, sync heating_table, evaluate.
        Returns False if nothing had to change.
        """
        rows = db.get_sync("programmer_week", pk=row_id, pk_col="id", conn=conn)
        rec = rows[0] if rows else None
        temp_id, _ = self._get_active_sensor_ids_s(conn)
        week_mode = self._active_week_mode(self._get_heat_row_s(conn))

        if (
            not rec
            or rec.get("name_id") != temp_id
            or str(rec.get("week_mode") or "week") != week_mode
        ):
            raise ShiftError("prog.err_shift_row")

        group_day = str(rec.get("week_day") or "")
        if now.weekday() not in self._week_day_indices(group_day):
            raise ShiftError("prog.err_shift_day")

        old_min = self._parse_hhmm_minutes(rec.get("week_time"))
        if old_min is None:
            raise ShiftError("prog.err_shift_row")

        now_min = now.hour * 60 + now.minute
        target = (now_min // 60) * 60 + old_min % 60
        if target > now_min:
            target -= 60
        delta = target - old_min
        if delta == 0:
            return False

        group = db.get_sync(
            "programmer_week",
            where={"week_mode": week_mode, "name_id": temp_id, "week_day": group_day},
            conn=conn,
        )
        now_str = now.strftime(_FMT)
        updates: List[Dict[str, Any]] = []
        for r in group:
            minutes = self._parse_hhmm_minutes(r.get("week_time"))
            if minutes is None:
                continue
            new_min = minutes + delta
            if week_mode == "week":
                new_min %= 1440
            elif not 0 <= new_min <= 1439:
                raise ShiftError("prog.err_shift_range")
            updates.append(
                {
                    "id": r["id"],
                    "week_time": f"{new_min // 60:02d}:{new_min % 60:02d}",
                    "updated_at": now_str,
                }
            )

        db.update_sync("programmer_week", updates, pk_col="id", conn=conn)
        logger.info(
            f"[shift_week_group] row id={row_id}, group '{group_day}', mode '{week_mode}': "
            f"shifted {len(updates)} rows by {delta:+d} min."
        )

        ordered = self._relink_week_mode_rows_s(conn, week_mode, temp_id)
        self._sync_heating_schedule_s(
            conn, week_mode, now=now, mode_records=ordered, temp_id=temp_id
        )
        self._evaluate_s(conn, mode, hysteresis, now)
        return True

    def _save_all_s(
        self,
        conn,
        current_mode: str,
        hysteresis: float,
        const: Optional[Tuple[float, float]],
        temporarily: Optional[Tuple[float, str]],
        week: Optional[Tuple[List[int], List[str], List[str], List[Optional[float]]]],
        flag_temporarily: bool,
        flag_const: bool,
        flag_week: bool,
    ) -> str:
        """Whole 'Save' button flow of the programmer page in one transaction."""
        temp_id, _ = self._get_active_sensor_ids_s(conn)

        if const is not None:
            self._save_programmer_const_s(conn, temp_id, const[0], const[1])

        if week is not None:
            self._save_programmer_week_s(conn, temp_id, *week)

        new_mode = self._update_programmer_mode_s(
            conn, current_mode, flag_temporarily, flag_const, flag_week
        )

        if temporarily is not None:
            self._save_programmer_temporarily_s(conn, temp_id, temporarily[0], temporarily[1])

        self._evaluate_s(conn, new_mode, hysteresis)
        return new_mode

    def _start_ventilation_override_s(
        self,
        conn,
        current_mode: str,
        hysteresis: float,
        min_temp: float,
        duration_hours: int,
    ) -> Dict[str, Any]:
        """
        Save current programmer state and activate temporary mode at `min_temp`
        for `duration_hours` (default 2h) to prevent heating during ventilation.
        """
        now = datetime.now()
        now_str = now.strftime(_FMT)
        temp_id, _ = self._get_active_sensor_ids_s(conn)
        prev_row = self._get_sensor_row_s(conn, "programmer_temporarily", temp_id)

        snapshot = {
            "prev_programmer_mode": current_mode,
            "prev_temporarily": (
                float(prev_row["temporarily"])
                if prev_row and prev_row.get("temporarily") is not None
                else None
            ),
            "prev_temporarily_time": (
                str(prev_row["temporarily_time"])
                if prev_row and prev_row.get("temporarily_time")
                else None
            ),
        }

        target_dt = now + timedelta(hours=max(1, int(duration_hours)))
        if temp_id is not None:
            self._save_sensor_row_s(
                conn,
                "programmer_temporarily",
                temp_id,
                {
                    "temporarily": float(min_temp),
                    "temporarily_time": target_dt.strftime(_FMT),
                    "updated_at": now_str,
                },
            )

        new_mode = self._update_programmer_mode_s(
            conn,
            current_mode,
            flag_temporarily=True,
            flag_const=False,
            flag_week=False,
        )
        self._evaluate_s(conn, new_mode, hysteresis, now=now)
        logger.info(
            f"[start_ventilation_override] Activated temporary mode {new_mode} at {min_temp}°C until {target_dt:%Y-%m-%d %H:%M:%S} (prev={current_mode})."
        )
        return snapshot

    def _restore_after_ventilation_s(
        self,
        conn,
        current_mode: str,
        hysteresis: float,
        prev_mode: Optional[str],
        prev_temporarily: Optional[float],
        prev_temporarily_time: Optional[str],
    ) -> bool:
        """
        Restore pre-ventilation programmer mode if temporary override is still active.
        Skips restoration when the 2h timer already expired or user changed mode manually.
        """
        if not prev_mode or current_mode not in (
            "PROGRAMMER_TEMPORARILY_CONST",
            "PROGRAMMER_TEMPORARILY_WEEK",
        ):
            return False

        now = datetime.now()
        now_str = now.strftime(_FMT)
        temp_id, _ = self._get_active_sensor_ids_s(conn)

        if prev_mode in ("PROGRAMMER_TEMPORARILY_CONST", "PROGRAMMER_TEMPORARILY_WEEK"):
            if (
                prev_temporarily is not None
                and prev_temporarily_time
                and not self._is_temporarily_expired(
                    {"temporarily_time": prev_temporarily_time}, now
                )
                and temp_id is not None
            ):
                self._save_sensor_row_s(
                    conn,
                    "programmer_temporarily",
                    temp_id,
                    {
                        "temporarily": float(prev_temporarily),
                        "temporarily_time": prev_temporarily_time,
                        "updated_at": now_str,
                    },
                )
                target_mode = prev_mode
            else:
                target_mode = (
                    "PROGRAMMER_WEEK"
                    if prev_mode == "PROGRAMMER_TEMPORARILY_WEEK"
                    else "PROGRAMMER_CONST"
                )
        elif prev_mode in ("PROGRAMMER_CONST", "PROGRAMMER_WEEK"):
            target_mode = prev_mode
        else:
            target_mode = (
                "PROGRAMMER_WEEK"
                if current_mode == "PROGRAMMER_TEMPORARILY_WEEK"
                else "PROGRAMMER_CONST"
            )

        if target_mode in ("PROGRAMMER_WEEK", "PROGRAMMER_TEMPORARILY_WEEK"):
            self._ensure_heating_schedule_current_s(conn, now=now)

        if target_mode != current_mode:
            db.upsert_sync(
                "settings_table",
                [{"id": 1, "programmer_mode": target_mode}],
                pk_col="id",
                conn=conn,
            )

        self._evaluate_s(conn, target_mode, hysteresis, now=now)
        logger.info(
            f"[restore_after_ventilation] Restored programmer mode {current_mode} -> {target_mode}."
        )
        return True

    # ------------------------------------------------------------------
    # Public async API (each call = one thread, one connection, one transaction)
    # ------------------------------------------------------------------

    async def load_indoor_sensors(self) -> List[Dict[str, Any]]:
        """Load all enabled indoor sensors (id >= 2, excluding the outdoor sensor)."""
        return await self._tx(self._load_indoor_sensors_s)

    async def get_active_sensor_ids(
        self, persist: bool = True
    ) -> Tuple[Optional[int], Optional[int]]:
        """Return (temperature_sensor_id, humidity_sensor_id) from heating_table."""
        return await self._tx(self._get_active_sensor_ids_s, persist)

    async def get_sensor_row(
        self, table: str, name_id: Optional[int]
    ) -> Optional[Dict[str, Any]]:
        """Return the first row of a per-sensor table (const, temporarily, humidity) or None."""
        return await self._tx(self._get_sensor_row_s, table, name_id)

    async def evaluate(self) -> None:
        """Evaluate the active programmer mode (see `_evaluate_s`)."""
        mode, hysteresis = await self._load_ctx()
        await self._tx(self._evaluate_s, mode, hysteresis)

    async def update_programmer_mode(
        self,
        flag_temporarily: bool = False,
        flag_const: bool = False,
        flag_week: bool = False,
    ) -> str:
        """Determine and persist new `programmer_mode` in `settings_table`."""
        mode, _ = await self._load_ctx()
        return await self._tx(
            self._update_programmer_mode_s, mode, flag_temporarily, flag_const, flag_week
        )

    async def update_week_mode(self, week_mode: str) -> bool:
        """Switch active `week_mode` in `heating_table` (id=1) for the active temperature sensor."""
        return await self._tx(self._update_week_mode_s, week_mode)

    async def save_programmer_const(self, const_min: float, const_max: float) -> bool:
        """Persist constant mode limits for the active temperature sensor."""

        def op(conn) -> bool:
            temp_id, _ = self._get_active_sensor_ids_s(conn)
            return self._save_programmer_const_s(conn, temp_id, const_min, const_max)

        return await self._tx(op)

    async def save_programmer_temporarily(
        self, temporarily: float, temporarily_time: Optional[str] = None
    ) -> bool:
        """Persist temporary mode settings for the active temperature sensor."""

        def op(conn) -> bool:
            temp_id, _ = self._get_active_sensor_ids_s(conn)
            return self._save_programmer_temporarily_s(
                conn, temp_id, temporarily, temporarily_time
            )

        return await self._tx(op)

    async def save_programmer_week(
        self,
        week_ids: List[int],
        week_days: List[str],
        week_times: List[str],
        week_temps: List[Optional[float]],
    ) -> bool:
        """Persist weekly rows of the active temperature sensor (batched, single transaction)."""

        def op(conn) -> bool:
            temp_id, _ = self._get_active_sensor_ids_s(conn)
            return self._save_programmer_week_s(
                conn, temp_id, week_ids, week_days, week_times, week_temps
            )

        return await self._tx(op)

    async def add_programmer_week_row(self, new_record: Dict[str, Any]) -> bool:
        """Insert a new row into `programmer_week`, relink `next_id`, refresh `heating_table`."""
        return await self._tx(self._add_programmer_week_row_s, new_record)

    async def delete_programmer_week_row(self, row_id: int) -> bool:
        """Delete a row from `programmer_week` (keeping at least 1 row per mode and sensor)."""
        return await self._tx(self._delete_programmer_week_row_s, row_id)

    async def save_programmer_humidity(
        self,
        humidity_min: float,
        humidity_max: float,
        humidity_programmer: bool,
    ) -> bool:
        """Persist humidity bounds of the active humidity sensor and the programmer flag."""
        return await self._tx(
            self._save_programmer_humidity_s,
            humidity_min,
            humidity_max,
            humidity_programmer,
        )

    async def select_primary_sensor(self, sensor_id: int, target_kind: str) -> bool:
        """Assign the primary 'temperature' or 'humidity' sensor."""
        return await self._tx(self._select_primary_sensor_s, sensor_id, target_kind)

    async def save_all(
        self,
        *,
        const_min: Optional[float],
        const_max: Optional[float],
        temporarily: Optional[float],
        temporarily_time: Optional[str],
        week_ids: List[int],
        week_days: List[str],
        week_times: List[str],
        week_temps: List[Optional[float]],
        flag_temporarily: bool,
        flag_const: bool,
        flag_week: bool,
    ) -> str:
        """
        Handle the whole 'Save' of the programmer page: const limits, weekly rows,
        mode flags, temporary mode and threshold evaluation in ONE transaction.
        Returns the new programmer_mode.
        """
        mode, hysteresis = await self._load_ctx()
        const = (
            (const_min, const_max)
            if const_min is not None and const_max is not None
            else None
        )
        temp = (temporarily, temporarily_time or "") if temporarily is not None else None
        week = (week_ids, week_days, week_times, week_temps) if week_ids else None
        return await self._tx(
            self._save_all_s,
            mode,
            hysteresis,
            const,
            temp,
            week,
            flag_temporarily,
            flag_const,
            flag_week,
        )

    async def shift_week_group(self, row_id: int) -> bool:
        """Shift the day group of the row so the row starts now (whole hours). Raises ShiftError."""
        mode, hysteresis = await self._load_ctx()
        return await self._tx(
            self._shift_week_group_s, row_id, mode, hysteresis, datetime.now()
        )

    async def start_ventilation_override(
        self, min_temp: float, duration_hours: int = 2
    ) -> Dict[str, Any]:
        """Switch programmer to temporary min_temp mode for duration_hours and return snapshot."""
        mode, hysteresis = await self._load_ctx()
        return await self._tx(
            self._start_ventilation_override_s,
            mode,
            hysteresis,
            min_temp,
            duration_hours,
        )

    async def restore_after_ventilation(
        self,
        prev_mode: Optional[str],
        prev_temporarily: Optional[float] = None,
        prev_temporarily_time: Optional[str] = None,
    ) -> bool:
        """Restore programmer mode saved prior to ventilation start (if still in override)."""
        mode, hysteresis = await self._load_ctx()
        return await self._tx(
            self._restore_after_ventilation_s,
            mode,
            hysteresis,
            prev_mode,
            prev_temporarily,
            prev_temporarily_time,
        )

    # --- Thin async wrappers kept for compatibility with other modules ---

    async def _get_heat_row(self) -> Optional[Dict[str, Any]]:
        return await self._tx(self._get_heat_row_s)

    async def _sync_heating_schedule(
        self,
        week_mode: str,
        now: Optional[datetime] = None,
        mode_records: Optional[List[Dict[str, Any]]] = None,
    ) -> Optional[Dict[str, Any]]:
        return await self._tx(
            self._sync_heating_schedule_s, week_mode, now=now, mode_records=mode_records
        )

    async def _relink_week_mode_rows(
        self, week_mode: str, name_id: int
    ) -> List[Dict[str, Any]]:
        return await self._tx(self._relink_week_mode_rows_s, week_mode, name_id)

    async def _ensure_programs(
        self, temp_id: Optional[int], humi_id: Optional[int]
    ) -> None:
        await self._tx(self._ensure_programs_s, temp_id, humi_id)
        