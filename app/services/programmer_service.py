# app/services/programmer_service.py

import asyncio
from datetime import datetime, time as dtime, timedelta
import logging
from typing import Any, Dict, List, Optional, Tuple

from app.core.config import settings
from app.core.db_settings import get_settings_db
import app.db.crud as db
from app.services.heating_service import HeatingController

logger = logging.getLogger("climat_app.programmer_service")

# Serializes id allocation and check-then-insert for programmer tables.
_INSERT_LOCK = asyncio.Lock()

# Weekday order aligned with datetime.weekday(): Mo=0 ... Su=6.
WEEK_DAYS = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"]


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
    """

    def __init__(self, heating_controller: HeatingController) -> None:
        self.heating_controller = heating_controller

    # ------------------------------------------------------------------
    # Active sensors and per-sensor program rows
    # ------------------------------------------------------------------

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

    async def load_indoor_sensors(self) -> List[Dict[str, Any]]:
        """Load all enabled indoor sensors (id >= 2, excluding the outdoor sensor)."""
        sensors = await db.get(
            "name_sensor",
            where={"enabled": 1},
            order_col="sort_order",
            order_asc=True,
            log_to_api=False,
        )
        sensors.sort(key=lambda r: (int(r.get("sort_order", 0) or 0), int(r["id"])))
        indoor: List[Dict[str, Any]] = []
        for s in sensors:
            if int(s["id"]) < 2 or s.get("role") == "street":
                continue
            indoor.append(
                {
                    "id": int(s["id"]),
                    "name": str(s.get("name") or f"#{s['id']}"),
                    "room": str(s.get("room") or "—"),
                    "branch": int(s.get("branch", 0) or 0),
                    "role": str(s.get("role") or "monitor"),
                }
            )
        return indoor

    async def _get_heat_row(self) -> Optional[Dict[str, Any]]:
        """Return heating_table (id=1) or None."""
        rows = await db.get("heating_table", pk=1, pk_col="id", log_to_api=False)
        return rows[0] if rows else None

    @staticmethod
    def _active_week_mode(heat_row: Optional[Dict[str, Any]]) -> str:
        """Return the valid active week_mode of heating_table or 'week'."""
        mode = heat_row.get("week_mode") if heat_row else None
        return mode if mode in settings.days_week_mode else "week"

    async def _is_valid_indoor_sensor(self, sensor_id: Any) -> bool:
        """True if sensor_id is an enabled indoor sensor (id >= 2, not the street one)."""
        try:
            sid = int(sensor_id)
        except (TypeError, ValueError):
            return False
        if sid < 2:
            return False
        rows = await db.get("name_sensor", pk=sid, pk_col="id", log_to_api=False)
        row = rows[0] if rows else None
        return bool(row) and bool(row.get("enabled", 1)) and row.get("role") != "street"

    async def get_active_sensor_ids(
        self, persist: bool = True
    ) -> Tuple[Optional[int], Optional[int]]:
        """
        Return (temperature_sensor_id, humidity_sensor_id) from heating_table.

        A missing or invalid pointer is derived from the sensor roles in `name_sensor`.
        With persist=True the derived pointers are saved and default programs are created
        for them; with persist=False nothing is written (used by GET requests).
        """
        heat_row = await self._get_heat_row()
        cur_t = heat_row.get("name_id_temp") if heat_row else None
        cur_h = heat_row.get("name_id_humi") if heat_row else None
        cur_t = int(cur_t) if cur_t is not None else None
        cur_h = int(cur_h) if cur_h is not None else None

        ok_t = await self._is_valid_indoor_sensor(cur_t)
        ok_h = await self._is_valid_indoor_sensor(cur_h)
        if ok_t and ok_h:
            return cur_t, cur_h

        indoor = await self.load_indoor_sensors()
        pick_t = self._pick_temp_sensor(indoor)
        new_t = cur_t if ok_t else (int(pick_t["id"]) if pick_t else None)
        temp_row = next((s for s in indoor if int(s["id"]) == new_t), None) or pick_t
        pick_h = self._pick_humi_sensor(indoor, fallback_temp=temp_row)
        new_h = cur_h if ok_h else (int(pick_h["id"]) if pick_h else None)

        if persist and (new_t, new_h) != (cur_t, cur_h) and (new_t, new_h) != (None, None):
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            await db.upsert(
                "heating_table",
                [
                    {
                        "id": 1,
                        "name_id_temp": new_t,
                        "name_id_humi": new_h,
                        "updated_at": now_str,
                    }
                ],
                pk_col="id",
                log_to_api=False,
            )
            logger.info(
                f"[get_active_sensor_ids] Active sensors set: temperature={new_t}, humidity={new_h}"
            )
            await self._ensure_programs(new_t, new_h)
        return new_t, new_h

    async def _insert_row_unlocked(self, table: str, record: Dict[str, Any]) -> int:
        """Insert a row with id = max(id) + 1. The caller must hold _INSERT_LOCK."""
        rows = await db.get(
            table, order_col="id", order_asc=False, limit=1, log_to_api=False
        )
        new_id = (int(rows[0]["id"]) if rows else 0) + 1
        await db.upsert(table, [{**record, "id": new_id}], pk_col="id", log_to_api=False)
        return new_id

    async def _insert_row(self, table: str, record: Dict[str, Any]) -> int:
        """Insert a new row with the next free id and return that id."""
        async with _INSERT_LOCK:
            return await self._insert_row_unlocked(table, record)

    async def _insert_if_missing(
        self, table: str, where: Dict[str, Any], values: Dict[str, Any]
    ) -> bool:
        """Insert {**where, **values} unless a row matching `where` exists. True if inserted."""
        async with _INSERT_LOCK:
            existing = await db.get(table, where=where, limit=1, log_to_api=False)
            if existing:
                return False
            await self._insert_row_unlocked(table, {**where, **values})
            return True

    async def get_sensor_row(
        self, table: str, name_id: Optional[int]
    ) -> Optional[Dict[str, Any]]:
        """Return the first row of a per-sensor table (const, temporarily, humidity) or None."""
        if name_id is None:
            return None
        rows = await db.get(
            table,
            where={"name_id": name_id},
            order_col="id",
            order_asc=True,
            limit=1,
            log_to_api=False,
        )
        return rows[0] if rows else None

    async def _save_sensor_row(
        self, table: str, name_id: int, values: Dict[str, Any]
    ) -> None:
        """Update the sensor's row in a per-sensor table or create it."""
        row = await self.get_sensor_row(table, name_id)
        if row is None:
            if await self._insert_if_missing(table, {"name_id": name_id}, values):
                return
            row = await self.get_sensor_row(table, name_id)
            if row is None:
                return
        await db.update(table, [{"id": row["id"], **values}], pk_col="id", log_to_api=False)

    async def _ensure_programs(self, temp_id: Optional[int], humi_id: Optional[int]) -> None:
        """
        Create missing default programs for the active sensors:
        const limits and one weekly row (active week_mode) for the temperature sensor,
        humidity limits for the humidity sensor. Existing rows are never changed.
        """
        heat_row = await self._get_heat_row()
        week_mode = self._active_week_mode(heat_row)
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        if temp_id is not None:
            await self._insert_if_missing(
                "programmer_const",
                {"name_id": temp_id},
                {"const_min": 18.0, "const_max": 24.0, "updated_at": now_str},
            )
            created = await self._insert_if_missing(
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
                await self._relink_week_mode_rows(week_mode, temp_id)

        if humi_id is not None:
            sys_settings = await get_settings_db()
            h_min = float(getattr(sys_settings, "minimum_humidity", 40.0) or 40.0)
            h_max = float(getattr(sys_settings, "dangerous_humidity", 65.0) or 65.0)
            await self._insert_if_missing(
                "programmer_humidity_const",
                {"name_id": humi_id},
                {"humidity_min": h_min, "humidity_max": h_max, "updated_at": now_str},
            )

    # ------------------------------------------------------------------
    # Schedule link and time helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _calculate_target_datetime(
        updated_at_str: str, temporarily_time_str: str
    ) -> Optional[datetime]:
        """Compute temporary mode expiration datetime accounting for midnight wrap-around."""
        if not updated_at_str or not temporarily_time_str:
            return None

        try:
            updated_at_dt = datetime.strptime(updated_at_str[:19], "%Y-%m-%d %H:%M:%S")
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

    async def _get_mode_records(
        self, week_mode: str, name_id: int
    ) -> List[Dict[str, Any]]:
        """Load all schedule rows of the sensor for week_mode sorted canonically."""
        records = await db.get(
            "programmer_week",
            where={"week_mode": week_mode, "name_id": name_id},
            log_to_api=False,
        )
        return self._canonical_sort_records(week_mode, records)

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

    async def _relink_week_mode_rows(
        self, week_mode: str, name_id: int
    ) -> List[Dict[str, Any]]:
        """
        Recompute and persist `next_id` on every programmer_week row of `week_mode` of one sensor.
        Called on save, add, delete, or mode switch rather than inside polling cycles.
        """
        ordered = await self._get_mode_records(week_mode, name_id)
        n = len(ordered)
        if n == 0:
            return []

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        to_update: List[Dict[str, Any]] = []
        for idx, row in enumerate(ordered):
            target_next_id = int(ordered[(idx + 1) % n]["id"])
            if row.get("next_id") != target_next_id:
                row["next_id"] = target_next_id
                to_update.append(
                    {
                        "id": row["id"],
                        "next_id": target_next_id,
                        "updated_at": now_str,
                    }
                )

        if to_update:
            await db.update("programmer_week", to_update, pk_col="id", log_to_api=False)
            logger.debug(
                f"[_relink_week_mode_rows] Updated next_id on {len(to_update)} rows for mode '{week_mode}'."
            )
        return ordered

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

    async def _sync_heating_schedule(
        self,
        week_mode: str,
        now: Optional[datetime] = None,
        mode_records: Optional[List[Dict[str, Any]]] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Compute and persist active weekly state (`week_mode`, `now_id`, `next_id`, `period_end`)
        of the active temperature sensor into `heating_table` (id=1).
        `mode_records` must belong to the active temperature sensor.
        """
        ref_now = now or datetime.now()
        temp_id, _ = await self.get_active_sensor_ids()
        if temp_id is None:
            logger.warning("[_sync_heating_schedule] No active temperature sensor.")
            return None
        records = (
            mode_records
            if mode_records is not None
            else await self._relink_week_mode_rows(week_mode, temp_id)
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
        now_str = ref_now.strftime("%Y-%m-%d %H:%M:%S")
        update_data = {
            "id": 1,
            "week_mode": week_mode,
            "now_id": int(now_rec["id"]),
            "next_id": int(next_rec["id"]),
            "period_end": next_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "updated_at": now_str,
        }
        await db.upsert("heating_table", [update_data], pk_col="id", log_to_api=False)
        logger.debug(
            f"[_sync_heating_schedule] Updated heating_table (id=1): {update_data}"
        )
        return update_data

    async def _ensure_heating_schedule_current(
        self, now: Optional[datetime] = None
    ) -> Optional[Dict[str, Any]]:
        """
        Ensure `heating_table` (id=1) has an up-to-date `now_id`, `next_id`, and `period_end > now`.
        Used before switching from weekly mode into temporary mode.
        """
        ref_now = now or datetime.now()
        rows = await db.get("heating_table", pk=1, pk_col="id", log_to_api=False)
        heat_row = rows[0] if rows else None
        week_mode = heat_row.get("week_mode") if heat_row else None
        if week_mode not in settings.days_week_mode:
            week_mode = "week"

        period_end_str = heat_row.get("period_end") if heat_row else None
        if (
            heat_row
            and heat_row.get("now_id") is not None
            and heat_row.get("next_id") is not None
            and period_end_str
        ):
            try:
                period_end_dt = datetime.strptime(
                    str(period_end_str)[:19], "%Y-%m-%d %H:%M:%S"
                )
                if ref_now < period_end_dt:
                    return heat_row
            except ValueError:
                pass

        return await self._sync_heating_schedule(week_mode, now=ref_now)

    async def _advance_at_boundary(
        self, heat_row: Dict[str, Any], now: datetime
    ) -> Optional[Dict[str, Any]]:
        """
        Advance `heating_table` (id=1) when `now >= period_end`.

        Uses the precomputed `heating_table.next_id` and `programmer_week.next_id` links
        directly for single-step transitions in 'week'/'day' modes; falls back cleanly to
        `_sync_heating_schedule` for multi-day group transitions ('weekdays'/'weekdays_weekend')
        or when more than one schedule step has elapsed (e.g., returning from temporary mode).
        """
        week_mode = heat_row.get("week_mode")
        if week_mode not in settings.days_week_mode:
            week_mode = "week"

        temp_id, _ = await self.get_active_sensor_ids()
        if temp_id is None:
            return None

        curr_next_id = heat_row.get("next_id")
        if curr_next_id is None:
            return await self._sync_heating_schedule(week_mode, now=now)

        if week_mode not in ("week", "day"):
            return await self._sync_heating_schedule(week_mode, now=now)

        new_now_rows = await db.get(
            "programmer_week", pk=int(curr_next_id), pk_col="id", log_to_api=False
        )
        new_now_rec = new_now_rows[0] if new_now_rows else None
        if (
            not new_now_rec
            or new_now_rec.get("week_mode") != week_mode
            or new_now_rec.get("name_id") != temp_id
            or new_now_rec.get("next_id") is None
        ):
            return await self._sync_heating_schedule(week_mode, now=now)

        following_id = int(new_now_rec["next_id"])
        following_rows = await db.get(
            "programmer_week", pk=following_id, pk_col="id", log_to_api=False
        )
        following_rec = following_rows[0] if following_rows else None
        if (
            not following_rec
            or following_rec.get("week_mode") != week_mode
            or following_rec.get("name_id") != temp_id
        ):
            return await self._sync_heating_schedule(week_mode, now=now)

        # If `period_end` was passed long ago (for instance during a long temporary override),
        # check from old period_end whether we skipped past the immediate next step too.
        period_end_str = heat_row.get("period_end")
        try:
            old_end_dt = datetime.strptime(str(period_end_str)[:19], "%Y-%m-%d %H:%M:%S")
        except Exception:
            return await self._sync_heating_schedule(week_mode, now=now)

        next_after_step = self._next_occurrence_after(following_rec, old_end_dt)
        if next_after_step is None or now >= next_after_step:
            return await self._sync_heating_schedule(week_mode, now=now)

        update_data = {
            "id": 1,
            "week_mode": week_mode,
            "now_id": int(new_now_rec["id"]),
            "next_id": following_id,
            "period_end": next_after_step.strftime("%Y-%m-%d %H:%M:%S"),
            "updated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        }
        await db.upsert("heating_table", [update_data], pk_col="id", log_to_api=False)
        logger.info(
            f"[_advance_at_boundary] Advanced weekly program: now_id={update_data['now_id']}, "
            f"next_id={update_data['next_id']}, period_end={update_data['period_end']}"
        )
        return update_data

    # ------------------------------------------------------------------
    # Main cycle evaluation
    # ------------------------------------------------------------------

    async def evaluate(self) -> None:
        """
        Evaluate active programmer_mode and update heating_table start/stop thresholds
        for the active temperature and humidity sensors.
        Does NOT recompute weekly schedules during normal cycles inside an active interval.
        """
        sys_settings = await get_settings_db()
        programmer_mode = getattr(sys_settings, "programmer_mode", "PROGRAMMER_CONST")
        now = datetime.now()

        temp_id, humi_id = await self.get_active_sensor_ids()
        await self._process_programmer_humidity(humi_id)

        if temp_id is None:
            logger.warning("[evaluate] No active temperature sensor. Temperature programmer skipped.")
            return

        if programmer_mode == "PROGRAMMER_CONST":
            await self._process_programmer_const(temp_id)
            return

        if programmer_mode == "PROGRAMMER_WEEK":
            heat_row = await self._get_heat_row()
            if not heat_row or heat_row.get("now_id") is None or not heat_row.get("period_end"):
                week_mode = self._active_week_mode(heat_row)
                heat_row = await self._sync_heating_schedule(week_mode, now=now)
                if not heat_row:
                    return

            try:
                period_end_dt = datetime.strptime(
                    str(heat_row["period_end"])[:19], "%Y-%m-%d %H:%M:%S"
                )
            except Exception as e:
                logger.warning(
                    f"[evaluate] Invalid heating_table.period_end ({heat_row.get('period_end')}): {e}"
                )
                heat_row = await self._sync_heating_schedule(
                    heat_row.get("week_mode") or "week", now=now
                )
                if not heat_row:
                    return
                period_end_dt = datetime.strptime(
                    str(heat_row["period_end"])[:19], "%Y-%m-%d %H:%M:%S"
                )

            if now >= period_end_dt:
                logger.info(
                    f"[evaluate] Weekly program boundary reached ({now:%Y-%m-%d %H:%M:%S} >= {period_end_dt:%Y-%m-%d %H:%M:%S}). Advancing..."
                )
                heat_row = await self._advance_at_boundary(heat_row, now)

            await self._process_programmer_week(heat_row)
            return

        if programmer_mode == "PROGRAMMER_TEMPORARILY_CONST":
            record = await self.get_sensor_row("programmer_temporarily", temp_id)
            if self._is_temporarily_expired(record, now):
                logger.info(
                    "[evaluate] Temporary constant mode expired. Returning to PROGRAMMER_CONST."
                )
                await db.upsert(
                    "settings_table",
                    [{"id": 1, "programmer_mode": "PROGRAMMER_CONST"}],
                    pk_col="id",
                    log_to_api=False,
                )
                await self._process_programmer_const(temp_id)
            else:
                await self._process_programmer_temporarily(temp_id)
            return

        if programmer_mode == "PROGRAMMER_TEMPORARILY_WEEK":
            record = await self.get_sensor_row("programmer_temporarily", temp_id)
            if self._is_temporarily_expired(record, now):
                logger.info(
                    "[evaluate] Temporary weekly mode expired. Returning to PROGRAMMER_WEEK."
                )
                await db.upsert(
                    "settings_table",
                    [{"id": 1, "programmer_mode": "PROGRAMMER_WEEK"}],
                    pk_col="id",
                    log_to_api=False,
                )
                heat_row = await self._get_heat_row()
                if not heat_row or not heat_row.get("period_end"):
                    heat_row = await self._sync_heating_schedule("week", now=now)
                else:
                    try:
                        end_dt = datetime.strptime(
                            str(heat_row["period_end"])[:19], "%Y-%m-%d %H:%M:%S"
                        )
                        if now >= end_dt:
                            heat_row = await self._advance_at_boundary(heat_row, now)
                    except Exception:
                        heat_row = await self._sync_heating_schedule(
                            heat_row.get("week_mode") or "week", now=now
                        )
                await self._process_programmer_week(heat_row)
            else:
                await self._process_programmer_temporarily(temp_id)

    @staticmethod
    def _is_temporarily_expired(record: Optional[Dict[str, Any]], now: datetime) -> bool:
        """Return True if temporary mode time is empty, zero, unparseable, or in the past."""
        temp_time_str = record.get("temporarily_time") if record else None
        if not temp_time_str or str(temp_time_str).strip() in (
            "",
            "0",
            "00:00",
            "None",
        ):
            return True
        try:
            target_dt = datetime.strptime(str(temp_time_str)[:19], "%Y-%m-%d %H:%M:%S")
            return now >= target_dt
        except Exception as e:
            logger.error(
                f"[_is_temporarily_expired] Error parsing temporarily_time ({temp_time_str}): {e}"
            )
            return True

    # ------------------------------------------------------------------
    # Mode transitions and persistence
    # ------------------------------------------------------------------

    async def update_programmer_mode(
        self,
        flag_temporarily: bool = False,
        flag_const: bool = False,
        flag_week: bool = False,
    ) -> str:
        """Determine and persist new `programmer_mode` in `settings_table`."""
        sys_settings = await get_settings_db()
        current_mode = getattr(sys_settings, "programmer_mode", "PROGRAMMER_CONST")

        if flag_week:
            is_week = True
        elif flag_const:
            is_week = False
        else:
            is_week = current_mode in ("PROGRAMMER_WEEK", "PROGRAMMER_TEMPORARILY_WEEK")

        if flag_temporarily:
            new_mode = (
                "PROGRAMMER_TEMPORARILY_WEEK"
                if is_week
                else "PROGRAMMER_TEMPORARILY_CONST"
            )
        else:
            new_mode = "PROGRAMMER_WEEK" if is_week else "PROGRAMMER_CONST"

        # Ensure weekly schedule pointers are current before entering or leaving weekly modes.
        if new_mode in ("PROGRAMMER_TEMPORARILY_WEEK", "PROGRAMMER_WEEK"):
            await self._ensure_heating_schedule_current()

        logger.debug(f"[update_programmer_mode] Mode change: {current_mode} -> {new_mode}")
        await db.upsert(
            "settings_table",
            [{"id": 1, "programmer_mode": new_mode}],
            pk_col="id",
            log_to_api=False,
        )
        return new_mode

    async def update_week_mode(self, week_mode: str) -> bool:
        """
        Switch active `week_mode` in `heating_table` (id=1) for the active temperature sensor.
        If the sensor has no rows for that mode, one default row is created.
        `programmer_week.next_id` links of the mode are refreshed.
        """
        temp_id, _ = await self.get_active_sensor_ids()
        if temp_id is None:
            return False

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        await self._insert_if_missing(
            "programmer_week",
            {"name_id": temp_id, "week_mode": week_mode},
            {
                "week_day": settings.days_week_mode.get(week_mode, ["Mo_Su"])[0],
                "week_time": "23:59",
                "week_temperature": 20.0,
                "updated_at": now_str,
            },
        )
        records = await self._relink_week_mode_rows(week_mode, temp_id)
        if not records:
            logger.debug(
                f"[update_week_mode] No records for week_mode='{week_mode}'. heating_table unchanged."
            )
            return False

        return (await self._sync_heating_schedule(week_mode, mode_records=records)) is not None

    async def save_programmer_const(self, const_min: float, const_max: float) -> bool:
        """Persist constant mode limits in `programmer_const` for the active temperature sensor."""
        temp_id, _ = await self.get_active_sensor_ids()
        if temp_id is None:
            return False
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        await self._save_sensor_row(
            "programmer_const",
            temp_id,
            {"const_min": const_min, "const_max": const_max, "updated_at": now_str},
        )
        return True

    async def save_programmer_temporarily(
        self, temporarily: float, temporarily_time: Optional[str] = None
    ) -> bool:
        """
        Persist temporary mode settings in `programmer_temporarily` for the active temperature sensor.

        When switching from weekly mode without an explicit `temporarily_time`, computes/reads
        the active weekly cycle end (`heating_table.period_end`) as the expiration timestamp.
        """
        temp_id, _ = await self.get_active_sensor_ids()
        if temp_id is None:
            return False
        now = datetime.now()
        now_str = now.strftime("%Y-%m-%d %H:%M:%S")

        if temporarily_time and str(temporarily_time).strip() not in (
            "",
            "0",
            "00:00",
            "None",
        ):
            target_dt = self._calculate_target_datetime(now_str, str(temporarily_time))
            target_time_str = (
                target_dt.strftime("%Y-%m-%d %H:%M:%S") if target_dt else None
            )
        else:
            heat_row = await self._ensure_heating_schedule_current(now=now)
            target_time_str = heat_row.get("period_end") if heat_row else None

        await self._save_sensor_row(
            "programmer_temporarily",
            temp_id,
            {
                "temporarily": temporarily,
                "temporarily_time": target_time_str,
                "updated_at": now_str,
            },
        )
        return True

    async def save_programmer_week(
        self,
        week_ids: List[int],
        week_days: List[str],
        week_times: List[str],
        week_temps: List[Optional[float]],
    ) -> bool:
        """
        Persist edits to `programmer_week` rows of the active temperature sensor, remove
        duplicates, relink `next_id` pointers and refresh `heating_table` (id=1).
        Rows that belong to another sensor are skipped.
        """
        temp_id, _ = await self.get_active_sensor_ids()
        if temp_id is None:
            return False

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        updated_modes: set[str] = set()

        for w_id, w_day, w_time, w_temp in zip(
            week_ids, week_days, week_times, week_temps
        ):
            if w_id < 1 or w_temp is None:
                continue

            rows = await db.get("programmer_week", pk=w_id, pk_col="id", log_to_api=False)
            rec = rows[0] if rows else None
            if not rec:
                logger.warning(f"[save_programmer_week] Row id={w_id} not found, skipping.")
                continue
            if rec.get("name_id") != temp_id:
                logger.warning(
                    f"[save_programmer_week] Row id={w_id} belongs to sensor "
                    f"{rec.get('name_id')}, active is {temp_id}. Skipping."
                )
                continue
            if rec.get("week_mode"):
                updated_modes.add(rec["week_mode"])

            data = {
                "id": w_id,
                "week_day": w_day,
                "week_time": w_time,
                "week_temperature": w_temp,
                "updated_at": now_str,
            }
            await db.update("programmer_week", [data], pk_col="id", log_to_api=False)

        # Deduplicate rows sharing (week_mode, week_day, week_time) within updated modes.
        for week_mode in updated_modes:
            mode_records = await self._get_mode_records(week_mode, temp_id)
            groups: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
            for r in mode_records:
                key = (
                    str(r.get("week_mode", "")).strip(),
                    str(r.get("week_day", "")).strip(),
                    str(r.get("week_time", "")).strip(),
                )
                groups.setdefault(key, []).append(r)

            for (g_mode, g_day, g_time), group in groups.items():
                if len(group) < 2:
                    continue
                group.sort(key=lambda x: int(x.get("id", 0)))
                for dup_rec in group[1:]:
                    logger.info(
                        f"[save_programmer_week] Removing duplicate row id={dup_rec.get('id')} "
                        f"({g_mode}, {g_day}, {g_time})"
                    )
                    await db.delete(
                        "programmer_week", pk=dup_rec["id"], pk_col="id", log_to_api=False
                    )

            ordered = await self._relink_week_mode_rows(week_mode, temp_id)

            # Refresh heating_table schedule state if this mode is currently active in heating_table.
            active_mode = self._active_week_mode(await self._get_heat_row())
            if week_mode == active_mode and ordered:
                await self._sync_heating_schedule(week_mode, mode_records=ordered)

        return True

    async def add_programmer_week_row(self, new_record: Dict[str, Any]) -> bool:
        """
        Insert a new row into `programmer_week` for a sensor (`name_id`, default: the active
        temperature sensor), relink `next_id`, and refresh `heating_table`.
        """
        temp_id, _ = await self.get_active_sensor_ids()
        name_id = new_record.get("name_id") or temp_id
        if name_id is None:
            return False

        record = {k: v for k, v in new_record.items() if k not in ("id", "next_id")}
        record["name_id"] = int(name_id)

        if new_record.get("id"):
            await db.upsert(
                "programmer_week",
                [{**record, "id": int(new_record["id"])}],
                pk_col="id",
                log_to_api=False,
            )
        else:
            await self._insert_row("programmer_week", record)

        week_mode = str(record.get("week_mode") or "week")
        ordered = await self._relink_week_mode_rows(week_mode, int(name_id))
        active_mode = self._active_week_mode(await self._get_heat_row())
        if week_mode == active_mode and int(name_id) == temp_id and ordered:
            await self._sync_heating_schedule(week_mode, mode_records=ordered)
        return True

    async def delete_programmer_week_row(self, row_id: int) -> bool:
        """
        Delete a row from `programmer_week` (preserving at least 1 row per week_mode and sensor),
        relink `next_id`, and refresh `heating_table`.
        """
        if row_id < 1:
            logger.warning(
                f"[delete_programmer_week_row] Invalid row id={row_id} ignored."
            )
            return False

        rows = await db.get("programmer_week", pk=row_id, pk_col="id", log_to_api=False)
        rec = rows[0] if rows else None
        if not rec:
            logger.warning(
                f"[delete_programmer_week_row] Row id={row_id} not found in programmer_week."
            )
            return False

        week_mode = str(rec.get("week_mode") or "week")
        name_id = rec.get("name_id")
        same_mode = await db.get(
            "programmer_week",
            where={"week_mode": week_mode, "name_id": name_id},
            log_to_api=False,
        )
        if len(same_mode) <= 1:
            logger.warning(
                f"[delete_programmer_week_row] Cannot delete the last remaining row of week_mode='{week_mode}' (sensor {name_id})."
            )
            return False

        await db.delete("programmer_week", pk=row_id, pk_col="id", log_to_api=False)
        ordered = await self._relink_week_mode_rows(week_mode, name_id)

        temp_id, _ = await self.get_active_sensor_ids()
        active_mode = self._active_week_mode(await self._get_heat_row())
        if week_mode == active_mode and name_id == temp_id and ordered:
            await self._sync_heating_schedule(week_mode, mode_records=ordered)
        return True

    # ------------------------------------------------------------------
    # Applying target thresholds to heating_table
    # ------------------------------------------------------------------

    async def save_programmer_humidity(
        self,
        humidity_min: float,
        humidity_max: float,
        humidity_programmer: bool,
    ) -> bool:
        """
        Persist humidity bounds of the active humidity sensor in programmer_humidity_const
        and heating_table, and the humidity programmer flag in settings_table.
        """
        _, humi_id = await self.get_active_sensor_ids()
        if humi_id is None:
            return False
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        await self._save_sensor_row(
            "programmer_humidity_const",
            humi_id,
            {
                "humidity_min": humidity_min,
                "humidity_max": humidity_max,
                "updated_at": now_str,
            },
        )
        await db.upsert(
            "heating_table",
            [
                {
                    "id": 1,
                    "humidity_min": humidity_min,
                    "humidity_max": humidity_max,
                    "updated_at": now_str,
                }
            ],
            pk_col="id",
            log_to_api=False,
        )
        await db.upsert(
            "settings_table",
            [{"id": 1, "humidity_programmer": bool(humidity_programmer)}],
            pk_col="id",
            log_to_api=False,
        )
        return True

    async def select_primary_sensor(self, sensor_id: int, target_kind: str) -> bool:
        """
        Assign primary 'temperature' or 'humidity' role to an active indoor sensor (id >= 2)
        while preserving combined 'temperature_humidity' roles cleanly. The choice is also stored in
        heating_table (`name_id_temp` / `name_id_humi`) and missing programs of the sensor are created:
        - temperature selection: old temperature -> monitor, old temperature_humidity -> humidity;
          selected sensor -> temperature_humidity (if it was humidity/temperature_humidity) else temperature.
        - humidity selection: old humidity -> monitor, old temperature_humidity -> temperature;
          selected sensor -> temperature_humidity (if it was temperature/temperature_humidity) else humidity.
        """
        if target_kind not in ("temperature", "humidity") or sensor_id < 2:
            return False

        sensors = await db.get(
            "name_sensor", start=1, order_col="id", order_asc=True, log_to_api=False
        )
        target_row = next(
            (
                s
                for s in sensors
                if int(s["id"]) == sensor_id
                and bool(s.get("enabled", 1))
                and s.get("role") != "street"
            ),
            None,
        )
        if not target_row:
            logger.warning(
                f"[select_primary_sensor] Active indoor sensor id={sensor_id} not found."
            )
            return False

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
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
            await db.update("name_sensor", updates, pk_col="id", log_to_api=False)
            logger.info(
                f"[select_primary_sensor] Updated roles for {target_kind} sensor_id={sensor_id}: {updates}"
            )

        # Switch the active sensor pointer; programs of the other sensors stay in the DB.
        pointer_col = "name_id_temp" if target_kind == "temperature" else "name_id_humi"
        await db.upsert(
            "heating_table",
            [{"id": 1, pointer_col: sensor_id, "updated_at": now_str}],
            pk_col="id",
            log_to_api=False,
        )
        temp_id, humi_id = await self.get_active_sensor_ids()
        await self._ensure_programs(temp_id, humi_id)

        if target_kind == "temperature":
            # Re-point the active weekly interval to the new sensor's program.
            week_mode = self._active_week_mode(await self._get_heat_row())
            await self._sync_heating_schedule(week_mode)

        return True

    async def _process_programmer_humidity(self, humi_id: Optional[int]) -> bool:
        """Sync humidity bounds of the active humidity sensor into heating_table (id=1)."""
        record = await self.get_sensor_row("programmer_humidity_const", humi_id)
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

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        await db.upsert(
            "heating_table",
            [
                {
                    "id": 1,
                    "humidity_min": record["humidity_min"],
                    "humidity_max": record["humidity_max"],
                    "updated_at": now_str,
                }
            ],
            pk_col="id",
            log_to_api=False,
        )
        return True

    async def _process_programmer_const(self, temp_id: Optional[int]) -> bool:
        record = await self.get_sensor_row("programmer_const", temp_id)
        if not record:
            logger.warning(
                f"Row for sensor {temp_id} not found in programmer_const.",
                extra={"i18n_key": "log.prog_no_const"},
            )
            return False

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        heating_data = {
            "id": 1,
            "temperature_start": record["const_min"],
            "temperature_stop": record["const_max"],
            "updated_at": now_str,
        }
        await db.upsert("heating_table", [heating_data], pk_col="id", log_to_api=False)
        return True

    async def _process_programmer_temporarily(self, temp_id: Optional[int]) -> bool:
        record = await self.get_sensor_row("programmer_temporarily", temp_id)
        if not record or record.get("temporarily") is None:
            logger.warning(
                f"Row for sensor {temp_id} not found in programmer_temporarily.",
                extra={"i18n_key": "log.prog_no_temp"},
            )
            return False

        return await self._apply_heating_thresholds(
            float(record["temporarily"]), "_process_programmer_temporarily"
        )

    async def _process_programmer_week(
        self, heat_row: Optional[Dict[str, Any]] = None
    ) -> bool:
        if heat_row is None:
            heat_row = await self._get_heat_row()

        temp_id, _ = await self.get_active_sensor_ids()
        now_id = heat_row.get("now_id") if heat_row else None
        prog_rec: Optional[Dict[str, Any]] = None
        if now_id is not None:
            prog_rows = await db.get(
                "programmer_week", pk=int(now_id), pk_col="id", log_to_api=False
            )
            prog_rec = prog_rows[0] if prog_rows else None
            if prog_rec is not None and prog_rec.get("name_id") != temp_id:
                # Pointer belongs to another sensor (e.g. sensor was changed): rebuild it.
                heat_row = await self._sync_heating_schedule(
                    self._active_week_mode(heat_row)
                )
                now_id = heat_row.get("now_id") if heat_row else None
                prog_rec = None
                if now_id is not None:
                    prog_rows = await db.get(
                        "programmer_week", pk=int(now_id), pk_col="id", log_to_api=False
                    )
                    prog_rec = prog_rows[0] if prog_rows else None

        if not prog_rec or prog_rec.get("week_temperature") is None:
            logger.warning(
                "Active weekly program not found in heating_table / programmer_week.",
                extra={"i18n_key": "log.prog_no_week"},
            )
            return False

        return await self._apply_heating_thresholds(
            float(prog_rec["week_temperature"]), "_process_programmer_week"
        )

    async def _apply_heating_thresholds(self, target_temp: float, caller: str) -> bool:
        """Compute heating start/stop hysteresis thresholds from target_temp and write heating_table."""
        sys_settings = await get_settings_db()
        hysteresis = getattr(sys_settings, "hysteresis_temperature", 1.0)
        if hysteresis is None:
            hysteresis = 1.0

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        heating_data = {
            "id": 1,
            "temperature_start": round(target_temp - hysteresis / 2, 1),
            "temperature_stop": round(target_temp + hysteresis / 2, 1),
            "updated_at": now_str,
        }
        await db.upsert("heating_table", [heating_data], pk_col="id", log_to_api=False)
        logger.debug(f"[{caller}] Updated heating_table thresholds: {heating_data}")
        return True
    