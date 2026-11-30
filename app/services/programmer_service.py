# app/services/programmer_service.py

from datetime import datetime, time as dtime, timedelta
import logging
from typing import Any, Dict, List, Optional, Tuple

from app.core.config import settings
from app.core.db_settings import get_settings_db
import app.db.crud as db
from app.services.heating_service import HeatingController

logger = logging.getLogger("climat_app.programmer_service")

# Weekday order aligned with datetime.weekday(): Mo=0 ... Su=6.
WEEK_DAYS = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"]


class Programmer:
    """
    Temperature programmer controller managing constant, temporary, and weekly heating modes.

    Weekly schedule rows live in `programmer_week` (id >= 1, no dummy system row).
    Each `programmer_week` row stores `next_id` pointing to the next row in its `week_mode`,
    updated on save/add/delete/mode-switch. The active interval state (`week_mode`, `now_id`,
    `next_id`, `period_end`) is stored in `heating_table` (id=1).
    """

    def __init__(self, heating_controller: HeatingController) -> None:
        self.heating_controller = heating_controller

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

    async def _get_mode_records(self, week_mode: str) -> List[Dict[str, Any]]:
        """Load all schedule rows (id >= 1) for week_mode sorted canonically."""
        records = await db.get(
            "programmer_week", where={"week_mode": week_mode}, log_to_api=False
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

    async def _relink_week_mode_rows(self, week_mode: str) -> List[Dict[str, Any]]:
        """
        Recompute and persist `next_id` on every programmer_week row of `week_mode`.
        Called on save, add, delete, or mode switch rather than inside polling cycles.
        """
        ordered = await self._get_mode_records(week_mode)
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
        into `heating_table` (id=1).
        """
        ref_now = now or datetime.now()
        records = (
            mode_records
            if mode_records is not None
            else await self._relink_week_mode_rows(week_mode)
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
            or new_now_rec.get("next_id") is None
        ):
            return await self._sync_heating_schedule(week_mode, now=now)

        following_id = int(new_now_rec["next_id"])
        following_rows = await db.get(
            "programmer_week", pk=following_id, pk_col="id", log_to_api=False
        )
        following_rec = following_rows[0] if following_rows else None
        if not following_rec or following_rec.get("week_mode") != week_mode:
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
        Evaluate active programmer_mode and update heating_table start/stop thresholds.
        Does NOT recompute weekly schedules during normal cycles inside an active interval.
        """
        sys_settings = await get_settings_db()
        programmer_mode = getattr(sys_settings, "programmer_mode", "PROGRAMMER_CONST")
        now = datetime.now()

        await self._process_programmer_humidity()

        if programmer_mode == "PROGRAMMER_CONST":
            await self._process_programmer_const()
            return

        if programmer_mode == "PROGRAMMER_WEEK":
            rows = await db.get("heating_table", pk=1, pk_col="id", log_to_api=False)
            heat_row = rows[0] if rows else None
            if not heat_row or heat_row.get("now_id") is None or not heat_row.get("period_end"):
                week_mode = (
                    heat_row.get("week_mode")
                    if heat_row and heat_row.get("week_mode") in settings.days_week_mode
                    else "week"
                )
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
            rows_temp = await db.get(
                "programmer_temporarily", pk=1, pk_col="id", log_to_api=False
            )
            record = rows_temp[0] if rows_temp else None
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
                await self._process_programmer_const()
            else:
                await self._process_programmer_temporarily()
            return

        if programmer_mode == "PROGRAMMER_TEMPORARILY_WEEK":
            rows_temp = await db.get(
                "programmer_temporarily", pk=1, pk_col="id", log_to_api=False
            )
            record = rows_temp[0] if rows_temp else None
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
                rows_heat = await db.get(
                    "heating_table", pk=1, pk_col="id", log_to_api=False
                )
                heat_row = rows_heat[0] if rows_heat else None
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
                await self._process_programmer_temporarily()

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
        Switch active `week_mode` in `heating_table` (id=1) and ensure `programmer_week.next_id`
        links for that mode are up to date.
        """
        records = await self._relink_week_mode_rows(week_mode)
        if not records:
            logger.debug(
                f"[update_week_mode] No records for week_mode='{week_mode}'. heating_table unchanged."
            )
            return False

        return (await self._sync_heating_schedule(week_mode, mode_records=records)) is not None

    async def save_programmer_const(self, const_min: float, const_max: float) -> bool:
        """Persist constant mode limits in `programmer_const` (id=1)."""
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        data = {
            "id": 1,
            "const_min": const_min,
            "const_max": const_max,
            "updated_at": now_str,
        }
        await db.upsert("programmer_const", [data], pk_col="id", log_to_api=False)
        return True

    async def save_programmer_temporarily(
        self, temporarily: float, temporarily_time: Optional[str] = None
    ) -> bool:
        """
        Persist temporary mode settings in `programmer_temporarily` (id=1).

        When switching from weekly mode without an explicit `temporarily_time`, computes/reads
        the active weekly cycle end (`heating_table.period_end`) as the expiration timestamp.
        """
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

        data = {
            "id": 1,
            "temporarily": temporarily,
            "temporarily_time": target_time_str,
            "updated_at": now_str,
        }
        await db.upsert("programmer_temporarily", [data], pk_col="id", log_to_api=False)
        return True

    async def save_programmer_week(
        self,
        week_ids: List[int],
        week_days: List[str],
        week_times: List[str],
        week_temps: List[Optional[float]],
    ) -> bool:
        """
        Persist edits to `programmer_week` rows (id >= 1), remove duplicates,
        relink `next_id` pointers in `programmer_week`, and refresh `heating_table` (id=1).
        """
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
            mode_records = await self._get_mode_records(week_mode)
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

            ordered = await self._relink_week_mode_rows(week_mode)

            # Refresh heating_table schedule state if this mode is currently active in heating_table.
            heat_rows = await db.get("heating_table", pk=1, pk_col="id", log_to_api=False)
            active_mode = (
                heat_rows[0].get("week_mode")
                if heat_rows and heat_rows[0].get("week_mode") in settings.days_week_mode
                else "week"
            )
            if week_mode == active_mode and ordered:
                await self._sync_heating_schedule(week_mode, mode_records=ordered)

        return True

    async def add_programmer_week_row(self, new_record: Dict[str, Any]) -> bool:
        """
        Insert a new row into `programmer_week`, relink `next_id`, and refresh `heating_table`.
        """
        if not new_record.get("id"):
            rows = await db.get(
                "programmer_week",
                order_col="id",
                order_asc=False,
                limit=1,
                log_to_api=False,
            )
            max_rec = rows[0] if rows else None
            new_id = (int(max_rec["id"]) if max_rec else 0) + 1
        else:
            new_id = int(new_record["id"])

        record = {k: v for k, v in new_record.items() if k != "next_id"}
        record["id"] = new_id

        await db.upsert("programmer_week", [record], pk_col="id", log_to_api=False)

        week_mode = str(record.get("week_mode") or "week")
        ordered = await self._relink_week_mode_rows(week_mode)
        heat_rows = await db.get("heating_table", pk=1, pk_col="id", log_to_api=False)
        active_mode = heat_rows[0].get("week_mode") if heat_rows else "week"
        if week_mode == active_mode and ordered:
            await self._sync_heating_schedule(week_mode, mode_records=ordered)
        return True

    async def delete_programmer_week_row(self, row_id: int) -> bool:
        """
        Delete a row from `programmer_week` (preserving at least 1 row per week_mode),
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
        same_mode = await db.get(
            "programmer_week", where={"week_mode": week_mode}, log_to_api=False
        )
        if len(same_mode) <= 1:
            logger.warning(
                f"[delete_programmer_week_row] Cannot delete the last remaining row of week_mode='{week_mode}'."
            )
            return False

        await db.delete("programmer_week", pk=row_id, pk_col="id", log_to_api=False)
        ordered = await self._relink_week_mode_rows(week_mode)

        heat_rows = await db.get("heating_table", pk=1, pk_col="id", log_to_api=False)
        active_mode = heat_rows[0].get("week_mode") if heat_rows else "week"
        if week_mode == active_mode and ordered:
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
        """Persist humidity bounds in programmer_humidity_const & heating_table and flag in settings_table."""
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        await db.upsert(
            "programmer_humidity_const",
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
        while preserving combined 'temperature_humidity' roles cleanly:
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
            (s for s in sensors if int(s["id"]) == sensor_id and bool(s.get("enabled", 1))),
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

        if target_kind == "temperature":
            week_rows = await db.get("programmer_week", start=1, log_to_api=False)
            week_updates = [
                {"id": r["id"], "name_id": sensor_id, "updated_at": now_str}
                for r in week_rows
                if r.get("name_id") != sensor_id
            ]
            if week_updates:
                await db.update("programmer_week", week_updates, pk_col="id", log_to_api=False)

        return True

    async def _process_programmer_humidity(self) -> bool:
        """Sync programmer_humidity_const (id=1) bounds into heating_table (id=1)."""
        rows = await db.get("programmer_humidity_const", pk=1, pk_col="id", log_to_api=False)
        record = rows[0] if rows else None
        if (
            not record
            or record.get("humidity_min") is None
            or record.get("humidity_max") is None
        ):
            logger.warning(
                "Row id=1 not found in programmer_humidity_const.",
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

    async def _process_programmer_const(self) -> bool:
        rows = await db.get("programmer_const", pk=1, pk_col="id", log_to_api=False)
        record = rows[0] if rows else None
        if not record:
            logger.warning(
                "Row id=1 not found in programmer_const.",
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

    async def _process_programmer_temporarily(self) -> bool:
        rows = await db.get("programmer_temporarily", pk=1, pk_col="id", log_to_api=False)
        record = rows[0] if rows else None
        if not record or record.get("temporarily") is None:
            logger.warning(
                "Row id=1 not found in programmer_temporarily.",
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
            rows = await db.get("heating_table", pk=1, pk_col="id", log_to_api=False)
            heat_row = rows[0] if rows else None

        now_id = heat_row.get("now_id") if heat_row else None
        if now_id is None:
            logger.warning(
                "Active weekly program not found in heating_table / programmer_week.",
                extra={"i18n_key": "log.prog_no_week"},
            )
            return False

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
        