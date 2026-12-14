# run/initial_calculations.py
"""
Database recalculation and backfill script (invoked manually or via run/run.sh -calc).

Recalculates and fills empty cells across:
  1. period_link_stats  (branch-aware closed ventilation/heating link statistics)
  2. table_sensor_data  (Step C only: absolute humidity and dew point from recorded
                         temp and humi; auto-calibrates sensor_links without modifying
                         temp_<id> or humi_<id>)
  3. gas_table          (all monthly cumulative and interval consumption metrics while
                         preserving gas_meter and NULL start_of_month_gas_meter, plus
                         branch heat-loss K_i fitting)

Nothing is executed on import.
"""

from bisect import bisect_left, bisect_right
import logging
import math
from pathlib import Path
import sqlite3
import sys
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

# Ensure project root is importable regardless of working directory / invocation style.
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from app.core.config import settings
from app.core.languages import CURRENT_LANGUAGE, DEFAULT_LANGUAGE
from app.db import crud
from app.db.connection import get_db_connection
from app.services import climate_service, sensor_restore_service
from app.services.branch_service import get_active_branch_ids_sync
from app.services.gas_service import GasEngineService


# ==============================================================================
# 1. RECALCULATION SETTINGS (ADJUST BEFORE RUNNING IF NEEDED)
# ==============================================================================

# True  -> clear existing calculated columns (a_humi/dp, period_link_stats, calculated gas cols)
#          and recalculate from scratch (temp, humi, gas_meter, tariffs, and NULL start_of_month are kept).
# False -> fill only empty (NULL) calculated cells and missing period_link_stats rows.
OVERWRITE_EXISTING: bool = False

# Tables included in recalculation. Comment out (#) any entry to skip it.
TABLES_TO_RECALCULATE: List[str] = [
    "table_sensor_data",
    "period_link_stats",
    "gas_table",
]

# Batch size (rows per executemany) to save RAM and reduce CPU load.
BATCH_SIZE: int = 500


# ==============================================================================
# 2. SCRIPT MESSAGE LOCALIZATION
# ==============================================================================

log = logging.getLogger("climat_app.initial_calculations")

MESSAGES: Dict[str, Dict[str, str]] = {
    "en": {
        "banner_start": "STARTING INITIAL DATABASE CALCULATIONS (OVERWRITE_EXISTING={overwrite})",
        "banner_end": "INITIAL DATABASE CALCULATIONS COMPLETED",
        "db_missing": "[Error] Database file not found: {db}",
        "tables_selected": "[Info] Tables enabled for recalculation: {tables}",
        "table_skipped": "[Skip] {table} is disabled in TABLES_TO_RECALCULATE.",
        "table_missing": "[Skip] Table {table} does not exist in database.",
        "stats_section": "\n--- [1/3 period_link_stats] ---",
        "stats_cleared": "  [-] Cleared {count} existing row(s) from period_link_stats.",
        "stats_no_links": "  [Skip] sensor_links is empty; nothing to calculate.",
        "stats_empty": "  [Info] No closed ventilation/heating periods found.",
        "stats_done": "  [+] period_link_stats: written/updated {count} row(s) across {periods} period(s).",
        "sensor_section": "\n--- [2/3 table_sensor_data] ---",
        "sensor_empty": "  [Info] table_sensor_data is empty.",
        "sensor_cols_added": "  [+] Added missing dynamic column(s): {cols}",
        "sensor_cleared": "  [-] Cleared existing a_humi/dp columns (OVERWRITE_EXISTING=True).",
        "sensor_done": "  [+] table_sensor_data: scanned {total} row(s), updated {updated} row(s) (a_humi/dp); auto-calibrated {calibrated} link(s).",
        "gas_section": "\n--- [3/3 gas_table] ---",
        "gas_empty": "  [Info] gas_table is empty.",
        "gas_cleared": "  [-] Cleared calculated columns in gas_table (OVERWRITE_EXISTING=True).",
        "gas_skip_null_meter": "  [Warning] Row id={id} skipped: gas_meter is NULL.",
        "gas_missing_schema_name_id": "Column 'name_id' is missing in gas_table.",
        "gas_missing_name_id": "Row id={id} in gas_table has empty or invalid name_id.",
        "gas_missing_sensor_col": "Row id={id} references name_id={name_id}, but column temp_{name_id} is missing in table_sensor_data.",
        "gas_done": "  [+] gas_table: scanned {total} row(s), updated {updated} row(s), skipped {skipped}.",
        "fatal_error": "[Critical error] Recalculation failed and rolled back: {error}",
    },
    "ru": {
        "banner_start": "ЗАПУСК ПЕРЕСЧЁТА И ДОЗАПОЛНЕНИЯ БД (OVERWRITE_EXISTING={overwrite})",
        "banner_end": "ПЕРЕСЧЁТ И ДОЗАПОЛНЕНИЕ БД ЗАВЕРШЕНЫ",
        "db_missing": "[Ошибка] Файл базы данных не найден: {db}",
        "tables_selected": "[Инфо] Таблицы для пересчёта: {tables}",
        "table_skipped": "[Пропуск] Таблица {table} отключена в TABLES_TO_RECALCULATE.",
        "table_missing": "[Пропуск] Таблица {table} отсутствует в БД.",
        "stats_section": "\n--- [1/3 period_link_stats] ---",
        "stats_cleared": "  [-] Удалено {count} существующих записей из period_link_stats.",
        "stats_no_links": "  [Пропуск] Таблица sensor_links пуста; расчёт невозможен.",
        "stats_empty": "  [Инфо] Закрытых периодов проветривания и отопления не найдено.",
        "stats_done": "  [+] period_link_stats: записано/обновлено {count} строк для {periods} периодов.",
        "sensor_section": "\n--- [2/3 table_sensor_data] ---",
        "sensor_empty": "  [Инфо] Таблица table_sensor_data пуста.",
        "sensor_cols_added": "  [+] Добавлены недостающие колонки: {cols}",
        "sensor_cleared": "  [-] Очищены расчётные поля a_humi/dp в table_sensor_data (OVERWRITE_EXISTING=True).",
        "sensor_done": "  [+] table_sensor_data: проверено {total} строк, обновлено {updated} строк (a_humi/dp); автокалибровано связей: {calibrated}.",
        "gas_section": "\n--- [3/3 gas_table] ---",
        "gas_empty": "  [Инфо] Таблица gas_table пуста.",
        "gas_cleared": "  [-] Очищены расчётные поля gas_table (OVERWRITE_EXISTING=True).",
        "gas_skip_null_meter": "  [Предупреждение] Строка id={id} пропущена: gas_meter равен NULL.",
        "gas_missing_schema_name_id": "В таблице gas_table отсутствует колонка 'name_id'.",
        "gas_missing_name_id": "В строке gas_table id={id} не заполнено или некорректно поле name_id.",
        "gas_missing_sensor_col": "Строка gas_table id={id} ссылается на name_id={name_id}, но колонка temp_{name_id} отсутствует в table_sensor_data.",
        "gas_done": "  [+] gas_table: проверено {total} строк, обновлено {updated} строк, пропущено {skipped}.",
        "fatal_error": "[Критическая ошибка] Пересчёт прерван и откачен: {error}",
    },
    "uk": {
        "banner_start": "ЗАПУСК ПЕРЕРАХУНКУ ТА ДОЗАПОВНЕННЯ БД (OVERWRITE_EXISTING={overwrite})",
        "banner_end": "ПЕРЕРАХУНОК ТА ДОЗАПОВНЕННЯ БД ЗАВЕРШЕНО",
        "db_missing": "[Помилка] Файл бази даних не знайдено: {db}",
        "tables_selected": "[Інфо] Таблиці для перерахунку: {tables}",
        "table_skipped": "[Пропуск] Таблицю {table} вимкнено у TABLES_TO_RECALCULATE.",
        "table_missing": "[Пропуск] Таблиця {table} відсутня в БД.",
        "stats_section": "\n--- [1/3 period_link_stats] ---",
        "stats_cleared": "  [-] Видалено {count} наявних записів із period_link_stats.",
        "stats_no_links": "  [Пропуск] Таблиця sensor_links порожня; розрахунок неможливий.",
        "stats_empty": "  [Інфо] Закритих періодів провітрювання та опалення не знайдено.",
        "stats_done": "  [+] period_link_stats: записано/оновлено {count} рядків для {periods} періодів.",
        "sensor_section": "\n--- [2/3 table_sensor_data] ---",
        "sensor_empty": "  [Інфо] Таблиця table_sensor_data порожня.",
        "sensor_cols_added": "  [+] Додано відсутні стовпці: {cols}",
        "sensor_cleared": "  [-] Очищено розрахункові поля a_humi/dp у table_sensor_data (OVERWRITE_EXISTING=True).",
        "sensor_done": "  [+] table_sensor_data: перевірено {total} рядків, оновлено {updated} рядків (a_humi/dp); автокалібровано звʼязків: {calibrated}.",
        "gas_section": "\n--- [3/3 gas_table] ---",
        "gas_empty": "  [Інфо] Таблица gas_table порожня.",
        "gas_cleared": "  [-] Очищено розрахункові поля gas_table (OVERWRITE_EXISTING=True).",
        "gas_skip_null_meter": "  [Попередження] Рядок id={id} пропущено: gas_meter дорівнює NULL.",
        "gas_missing_schema_name_id": "У таблиці gas_table відсутній стовпець 'name_id'.",
        "gas_missing_name_id": "У рядку gas_table id={id} не заповнено або некоректне поле name_id.",
        "gas_missing_sensor_col": "Рядок gas_table id={id} посилається на name_id={name_id}, але стовпець temp_{name_id} відсутній у table_sensor_data.",
        "gas_done": "  [+] gas_table: перевірено {total} рядків, оновлено {updated} рядків, пропущено {skipped}.",
        "fatal_error": "[Критична помилка] Перерахунок перервано та відкочено: {error}",
    },
    "de": {
        "banner_start": "START DER NEUBERECHNUNG UND DATENVERVOLLSTÄNDIGUNG (OVERWRITE_EXISTING={overwrite})",
        "banner_end": "NEUBERECHNUNG DER DATENBANK ABGESCHLOSSEN",
        "db_missing": "[Fehler] Datenbankdatei nicht gefunden: {db}",
        "tables_selected": "[Info] Tabellen für Neuberechnung: {tables}",
        "table_skipped": "[Übersprungen] Tabelle {table} ist in TABLES_TO_RECALCULATE deaktiviert.",
        "table_missing": "[Übersprungen] Tabelle {table} fehlt in der Datenbank.",
        "stats_section": "\n--- [1/3 period_link_stats] ---",
        "stats_cleared": "  [-] {count} vorhandene Einträge aus period_link_stats gelöscht.",
        "stats_no_links": "  [Übersprungen] sensor_links ist leer; keine Berechnung möglich.",
        "stats_empty": "  [Info] Keine abgeschlossenen Lüftungs-/Heizperioden gefunden.",
        "stats_done": "  [+] period_link_stats: {count} Einträge für {periods} Perioden geschrieben/aktualisiert.",
        "sensor_section": "\n--- [2/3 table_sensor_data] ---",
        "sensor_empty": "  [Info] Tabelle table_sensor_data ist leer.",
        "sensor_cols_added": "  [+] Fehlende Spalten hinzugefügt: {cols}",
        "sensor_cleared": "  [-] Berechnete Felder a_humi/dp in table_sensor_data zurückgesetzt (OVERWRITE_EXISTING=True).",
        "sensor_done": "  [+] table_sensor_data: {total} Zeilen geprüft, {updated} aktualisiert (a_humi/dp); {calibrated} Verknüpfungen kalibriert.",
        "gas_section": "\n--- [3/3 gas_table] ---",
        "gas_empty": "  [Info] Tabelle gas_table ist leer.",
        "gas_cleared": "  [-] Berechnete Felder in gas_table zurückgesetzt (OVERWRITE_EXISTING=True).",
        "gas_skip_null_meter": "  [Warnung] Zeile id={id} übersprungen: gas_meter ist NULL.",
        "gas_missing_schema_name_id": "Spalte 'name_id' fehlt in gas_table.",
        "gas_missing_name_id": "Zeile id={id} in gas_table hat eine leere oder ungültige name_id.",
        "gas_missing_sensor_col": "Zeile id={id} verweist auf name_id={name_id}, aber Spalte temp_{name_id} fehlt in table_sensor_data.",
        "gas_done": "  [+] gas_table: {total} Zeilen geprüft, {updated} aktualisiert, {skipped} übersprungen.",
        "fatal_error": "[Kritischer Fehler] Neuberechnung fehlgeschlagen und zurückgesetzt: {error}",
    },
}


def msg(key: str, **params: Any) -> str:
    template = MESSAGES.get(CURRENT_LANGUAGE, {}).get(key) or MESSAGES[DEFAULT_LANGUAGE].get(key, key)
    return template.format(**params)


# ==============================================================================
# 3. DATABASE AND BATCHING HELPERS
# ==============================================================================

_SENSOR_PREFIXES: Tuple[str, ...] = (
    "temp",
    "humi",
    "a_humi",
    "dp",
    "voltage",
    "sensor_or_calc",
)

_GAS_CALCULATED_COLS: Tuple[str, ...] = (
    "gas_difference",
    "average_street_temp",
    "average_indoor_temp",
    "delta_T",
    "gas_per_hour",
    "gas_per_day",
    "gas_per_month",
    "boiler_hours_month",
    "gas_per_boiler_hour",
    "gas_interval_hour",
    "gas_interval_day",
    "boiler_hours_interval",
    "gas_interval_boiler_hour",
    "delta_T_interval",
    "interval_coefficient_gas",
    "hot_water_per_month",
    "coefficient_gas",
    "cost_of_gas",
    "gas_forecast",
    "projected_price",
)


def _table_columns(conn: sqlite3.Connection, table_name: str) -> List[str]:
    rows = crud.query_sync(f"PRAGMA table_info({table_name});", conn=conn)
    return [str(r["name"]) for r in rows if r.get("name")]


def _chunks(items: List[Dict[str, Any]], size: int = BATCH_SIZE) -> Iterable[List[Dict[str, Any]]]:
    for idx in range(0, len(items), size):
        yield items[idx : idx + size]


def _flush_updates_grouped(
    conn: sqlite3.Connection,
    table_name: str,
    updates: List[Dict[str, Any]],
) -> int:
    """Group sparse update dicts by exact column set and persist via crud.update_sync."""
    if not updates:
        return 0
    grouped: Dict[Tuple[str, ...], List[Dict[str, Any]]] = {}
    for row in updates:
        sig = tuple(sorted(k for k in row.keys() if k != "id"))
        if not sig:
            continue
        grouped.setdefault(sig, []).append(row)

    total_written = 0
    for batch_rows in grouped.values():
        for chunk in _chunks(batch_rows):
            total_written += crud.update_sync(table_name, chunk, pk_col="id", conn=conn)
    return total_written


def _values_differ(a: Any, b: Any, tol: float = 1e-9) -> bool:
    if a is None and b is None:
        return False
    if a is None or b is None:
        return True
    if isinstance(a, bool) or isinstance(b, bool):
        return bool(a) != bool(b)
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(float(a) - float(b)) > tol
    return a != b


# ==============================================================================
# 4. RECALCULATE period_link_stats (STEP 1)
# ==============================================================================


def recalculate_period_link_stats(
    conn: sqlite3.Connection, overwrite: bool
) -> None:
    """Recalculate or backfill branch-aware period_link_stats for all closed periods."""
    print(msg("stats_section"))
    cols = _table_columns(conn, "period_link_stats")
    if not cols:
        print(msg("table_missing", table="period_link_stats"))
        return

    links = crud.get_sync("sensor_links", start=1, order_col="id", order_asc=True, conn=conn)
    if not links:
        print(msg("stats_no_links"))
        return

    if overwrite:
        cnt_rows = crud.query_sync("SELECT COUNT(*) AS cnt FROM period_link_stats;", conn=conn)
        old_cnt = int(cnt_rows[0]["cnt"]) if cnt_rows else 0
        crud.query_sync("DELETE FROM period_link_stats;", conn=conn)
        if old_cnt > 0:
            print(msg("stats_cleared", count=old_cnt))

    last_rows = crud.get_sync("table_sensor_data", conn=conn)
    last_id = int(last_rows[0]["id"]) if last_rows else 0
    if last_id <= 0:
        print(msg("stats_empty"))
        return

    existing_map: Dict[Tuple[str, int, int, str], Dict[str, Any]] = {}
    if not overwrite:
        for r in crud.query_sync("SELECT * FROM period_link_stats;", conn=conn):
            key = (
                str(r["period_kind"]),
                int(r["period_id"]),
                int(r["link_id"]),
                str(r.get("branch_state") or sensor_restore_service.BRANCH_BOTH_ON),
            )
            existing_map[key] = r

    closed_periods: List[Tuple[str, int, int]] = []
    for kind, (table, status_col, stop_col) in sensor_restore_service._PERIOD_TABLES.items():
        if not _table_columns(conn, table):
            continue
        rows = crud.get_sync(
            table,
            where={status_col: 0},
            start=1,
            order_col="id",
            order_asc=True,
            conn=conn,
        )
        for r in rows:
            start = int(r["id"])
            stop_val = int(r.get(stop_col) or 0)
            if start <= 0 or stop_val <= 0:
                continue
            end = start + stop_val
            if end > last_id:
                continue
            closed_periods.append((kind, start, end))

    if not closed_periods:
        print(msg("stats_empty"))
        return

    s_rows = crud.get_sync("name_sensor", start=1, conn=conn)
    sensor_branches = {int(s["id"]): int(s.get("branch", 0) or 0) for s in s_rows}
    active_branches_set = set(get_active_branch_ids_sync(conn=conn))

    stat_cols = (
        "real_pairs",
        "start_diff",
        "diff_before",
        "diff_median",
        "diff_end",
        "ah_ratio_median",
    )

    to_upsert: List[Dict[str, Any]] = []
    periods_touched: Set[Tuple[str, int]] = set()

    for kind, start, end in closed_periods:
        b_hist = (
            sensor_restore_service._load_branch_history_map(conn, start, end)
            if kind == sensor_restore_service.STATE_HEAT
            else {}
        )
        for lk in links:
            lid = int(lk["id"])
            fresh_rows = sensor_restore_service._compute_period_link_stats_rows(
                conn,
                kind,
                start,
                end,
                lk,
                sensor_branches=sensor_branches,
                branch_history_by_id=b_hist,
                fallback_active_branches=active_branches_set,
            )

            for fresh in fresh_rows:
                b_state = str(
                    fresh.get("branch_state") or sensor_restore_service.BRANCH_BOTH_ON
                )
                key = (kind, start, lid, b_state)
                existing = existing_map.get(key)

                if existing is not None and not overwrite:
                    rp = existing.get("real_pairs")
                    needs_backfill = (
                        rp is None
                        or existing.get("start_diff") is None
                        or (
                            int(rp) >= sensor_restore_service.MIN_PAIRS
                            and any(
                                existing.get(col) is None
                                for col in ("diff_before", "diff_median", "diff_end")
                            )
                        )
                    )
                    if not needs_backfill:
                        continue

                    merged = dict(fresh)
                    changed = False
                    for col in stat_cols:
                        if existing.get(col) is not None:
                            merged[col] = existing[col]
                        elif fresh.get(col) is not None:
                            changed = True
                    if not changed:
                        continue
                    to_upsert.append(merged)
                    periods_touched.add((kind, start))
                else:
                    to_upsert.append(fresh)
                    periods_touched.add((kind, start))

    written = 0
    if to_upsert:
        sql = (
            "INSERT INTO period_link_stats "
            "(period_kind, period_id, link_id, branch_state, real_pairs, start_diff, "
            "diff_before, diff_median, diff_end, ah_ratio_median) "
            "VALUES (:period_kind, :period_id, :link_id, :branch_state, :real_pairs, :start_diff, "
            ":diff_before, :diff_median, :diff_end, :ah_ratio_median) "
            "ON CONFLICT(period_kind, period_id, link_id, branch_state) DO UPDATE SET "
            "real_pairs = excluded.real_pairs, "
            "start_diff = excluded.start_diff, "
            "diff_before = excluded.diff_before, "
            "diff_median = excluded.diff_median, "
            "diff_end = excluded.diff_end, "
            "ah_ratio_median = excluded.ah_ratio_median;"
        )
        for chunk in _chunks(to_upsert):
            crud.query_sync(sql, chunk, conn=conn)
            written += len(chunk)

    print(msg("stats_done", count=written, periods=len(periods_touched)))


# ==============================================================================
# 5. RECALCULATE table_sensor_data (STEP C ONLY + AUTO-CALIBRATION)
# ==============================================================================


def _discover_sensor_ids(
    sensors: List[Dict[str, Any]], tsd_cols: List[str]
) -> List[int]:
    """Collect sorted unique sensor IDs from name_sensor and table_sensor_data columns."""
    ids: Set[int] = {int(s["id"]) for s in sensors if s.get("id") is not None}
    for col in tsd_cols:
        for prefix in _SENSOR_PREFIXES:
            marker = f"{prefix}_"
            if col.startswith(marker):
                suffix = col[len(marker) :]
                if suffix.isdigit():
                    ids.add(int(suffix))
    return sorted(ids)


def _ensure_sensor_calc_columns(
    conn: sqlite3.Connection,
    sensor_ids: List[int],
    tsd_cols: List[str],
) -> List[str]:
    """Add missing a_humi_<id> and dp_<id> columns when base temp/humi columns exist."""
    col_set = set(tsd_cols)
    to_add: Dict[str, str] = {}
    for sid in sensor_ids:
        if f"temp_{sid}" not in col_set and f"humi_{sid}" not in col_set:
            continue
        if f"a_humi_{sid}" not in col_set:
            to_add[f"a_humi_{sid}"] = "REAL"
        if f"dp_{sid}" not in col_set:
            to_add[f"dp_{sid}"] = "REAL"

    if to_add:
        added = crud.add_columns_sync("table_sensor_data", to_add, conn=conn)
        if isinstance(added, list) and added:
            print(msg("sensor_cols_added", cols=", ".join(added)))
        return _table_columns(conn, "table_sensor_data")
    return tsd_cols


def recalculate_sensor_data(conn: sqlite3.Connection, overwrite: bool) -> None:
    """
    Step C only:
      - NEVER overwrite, clear, or restore temp_<id>, humi_<id>, or sensor_or_calc_<id>.
      - Clear ONLY a_humi_<id> and dp_<id> when overwrite=True.
      - Compute/backfill a_humi_<id> and dp_<id> from already recorded temp_<id> and humi_<id>.
      - Run auto-calibration across sensor_links from historical live resting pairs.
    """
    print(msg("sensor_section"))
    tsd_cols = _table_columns(conn, "table_sensor_data")
    if not tsd_cols:
        print(msg("table_missing", table="table_sensor_data"))
        return

    count_rows = crud.query_sync("SELECT COUNT(*) AS cnt FROM table_sensor_data;", conn=conn)
    total_rows = int(count_rows[0]["cnt"]) if count_rows else 0
    if total_rows == 0:
        print(msg("sensor_empty"))
        return

    sensors = crud.get_sync(
        "name_sensor", start=1, order_col="sort_order", order_asc=True, conn=conn
    )
    sensor_ids = _discover_sensor_ids(sensors, tsd_cols)
    tsd_cols = _ensure_sensor_calc_columns(conn, sensor_ids, tsd_cols)
    tsd_col_set = set(tsd_cols)

    if overwrite:
        clear_assignments: List[str] = []
        for sid in sensor_ids:
            if f"a_humi_{sid}" in tsd_col_set:
                clear_assignments.append(f"a_humi_{sid} = NULL")
            if f"dp_{sid}" in tsd_col_set:
                clear_assignments.append(f"dp_{sid} = NULL")
        if clear_assignments:
            crud.query_sync(
                f"UPDATE table_sensor_data SET {', '.join(clear_assignments)};",
                conn=conn,
            )
            print(msg("sensor_cleared"))

    rows = crud.query_sync(
        "SELECT * FROM table_sensor_data ORDER BY timestamp ASC, id ASC;", conn=conn
    )

    pending_updates: List[Dict[str, Any]] = []
    updated_count = 0

    for row in rows:
        row_id = int(row["id"])
        row_patch: Dict[str, Any] = {"id": row_id}

        # Step C: compute/backfill a_humi_<id> and dp_<id> from existing temp_<id> & humi_<id>.
        for sid in sensor_ids:
            t_val = row.get(f"temp_{sid}")
            h_val = row.get(f"humi_{sid}")
            if t_val is None or h_val is None:
                continue

            t_num = float(t_val)
            h_num = float(h_val)

            ah_col = f"a_humi_{sid}"
            if ah_col in tsd_col_set and (overwrite or row.get(ah_col) is None):
                calc_ah = climate_service._abs_humi(t_num, h_num)
                if calc_ah is not None and _values_differ(row.get(ah_col), calc_ah):
                    row_patch[ah_col] = calc_ah

            dp_col = f"dp_{sid}"
            if dp_col in tsd_col_set and h_num > 0 and (overwrite or row.get(dp_col) is None):
                calc_dp = climate_service.calculate_dew_point(t_num, h_num)
                if _values_differ(row.get(dp_col), calc_dp):
                    row_patch[dp_col] = calc_dp

        if len(row_patch) > 1:
            pending_updates.append(row_patch)
            updated_count += 1
            if len(pending_updates) >= BATCH_SIZE:
                _flush_updates_grouped(conn, "table_sensor_data", pending_updates)
                pending_updates.clear()

    _flush_updates_grouped(conn, "table_sensor_data", pending_updates)

    calibrated_links = 0
    if _table_columns(conn, "sensor_links"):
        calibrated_links = sensor_restore_service.calibrate_sensor_links_sync(conn=conn)

    print(
        msg(
            "sensor_done",
            total=total_rows,
            updated=updated_count,
            calibrated=calibrated_links,
        )
    )


# ==============================================================================
# 6. RECALCULATE gas_table (STEP 3)
# ==============================================================================


class _TempSeriesIndex:
    """Fast O(log N) prefix-sum index for AVG(temp_<id>) over table_sensor_data windows."""

    def __init__(self, timestamps: List[str], values: List[float]) -> None:
        self.timestamps = timestamps
        self.prefix: List[float] = [0.0]
        acc = 0.0
        for v in values:
            acc += v
            self.prefix.append(acc)

    def avg_range(
        self, start_ts: str, end_ts: str, inclusive_start: bool = True
    ) -> Optional[float]:
        if not self.timestamps:
            return None
        lo = bisect_left(self.timestamps, start_ts) if inclusive_start else bisect_right(self.timestamps, start_ts)
        hi = bisect_right(self.timestamps, end_ts)
        cnt = hi - lo
        if cnt <= 0 and not inclusive_start:
            lo = bisect_left(self.timestamps, start_ts)
            cnt = hi - lo
        if cnt <= 0:
            return None
        return round((self.prefix[hi] - self.prefix[lo]) / cnt, 2)


def _build_temp_index(
    conn: sqlite3.Connection,
    sensor_columns: Set[str],
    sensor_id: Optional[int],
) -> Optional[_TempSeriesIndex]:
    if sensor_id is None:
        return None
    col = f"temp_{sensor_id}"
    if col not in sensor_columns:
        return None
    rows = crud.query_sync(
        f"SELECT timestamp, {col} AS val FROM table_sensor_data "
        f"WHERE timestamp IS NOT NULL AND {col} IS NOT NULL "
        f"ORDER BY timestamp ASC, id ASC;",
        conn=conn,
    )
    timestamps = [str(r["timestamp"]) for r in rows]
    values = [float(r["val"]) for r in rows]
    return _TempSeriesIndex(timestamps, values)


def _read_default_gas_params(conn: sqlite3.Connection) -> Tuple[float, float, float]:
    """Load fallback (price_gas, hot_water_per_hour, start_of_month_gas_meter) from DB/config."""
    s_rows = crud.get_sync("settings_table", pk=1, conn=conn)
    s_row = s_rows[0] if s_rows else {}

    def _pick(key: str, default_val: float) -> float:
        raw = s_row.get(key)
        if raw is not None:
            try:
                val = float(raw)
                if math.isfinite(val):
                    return val
            except (TypeError, ValueError):
                pass
        return float(getattr(settings, key, default_val) or default_val)

    price_gas = _pick("price_gas", 0.0)
    hot_water = _pick("hot_water_per_hour", 0.0)
    start_meter = float(getattr(settings, "start_of_month_gas_meter", 0.0) or 0.0)
    return price_gas, hot_water, start_meter


def recalculate_gas_table(conn: sqlite3.Connection, overwrite: bool) -> None:
    """
    Recalculate or backfill gas_table chronologically (monthly cumulative + interval fields).
    NEVER modifies gas_meter or start_of_month_gas_meter (if NULL on an old row, leaves it NULL).
    Also updates fitted branch heat-loss coefficients K_i in heating_branches.
    """
    print(msg("gas_section"))
    gas_cols = _table_columns(conn, "gas_table")
    if not gas_cols:
        print(msg("table_missing", table="gas_table"))
        return

    count_rows = crud.query_sync("SELECT COUNT(*) AS cnt FROM gas_table;", conn=conn)
    total_rows = int(count_rows[0]["cnt"]) if count_rows else 0
    if total_rows == 0:
        print(msg("gas_empty"))
        return

    gas_col_set = set(gas_cols)
    if "name_id" not in gas_col_set:
        raise ValueError(msg("gas_missing_schema_name_id"))

    if overwrite:
        cols_to_clear = [c for c in _GAS_CALCULATED_COLS if c in gas_col_set]
        if cols_to_clear:
            clear_sql = ", ".join(f"{c} = NULL" for c in cols_to_clear)
            crud.query_sync(f"UPDATE gas_table SET {clear_sql};", conn=conn)
            print(msg("gas_cleared"))

    default_price, default_hw, default_start_meter = _read_default_gas_params(conn)
    street_id, _ = GasEngineService._resolve_sensor_ids_sync(conn)
    tsd_col_set = set(_table_columns(conn, "table_sensor_data"))
    street_idx = _build_temp_index(conn, tsd_col_set, street_id)
    indoor_index_cache: Dict[int, Optional[_TempSeriesIndex]] = {}

    rows = crud.query_sync(
        "SELECT * FROM gas_table ORDER BY timestamp ASC, id ASC;", conn=conn
    )

    pending_updates: List[Dict[str, Any]] = []
    prev_row: Optional[Dict[str, Any]] = None
    month_start_cache: Dict[str, float] = {}
    updated_count = 0
    skipped_count = 0

    for row in rows:
        row_id = int(row["id"])
        ts_str = str(row.get("timestamp") or "")
        raw_meter = row.get("gas_meter")
        if raw_meter is None or not ts_str:
            print(msg("gas_skip_null_meter", id=row_id))
            skipped_count += 1
            continue

        raw_name_id = row.get("name_id")
        if raw_name_id is None or isinstance(raw_name_id, bool):
            raise ValueError(msg("gas_missing_name_id", id=row_id))
        try:
            row_indoor_id = int(raw_name_id)
        except (TypeError, ValueError) as exc:
            raise ValueError(msg("gas_missing_name_id", id=row_id)) from exc
        if row_indoor_id < 2:
            raise ValueError(msg("gas_missing_name_id", id=row_id))
        if f"temp_{row_indoor_id}" not in tsd_col_set:
            raise ValueError(
                msg("gas_missing_sensor_col", id=row_id, name_id=row_indoor_id)
            )

        if row_indoor_id not in indoor_index_cache:
            indoor_index_cache[row_indoor_id] = _build_temp_index(
                conn, tsd_col_set, row_indoor_id
            )
        indoor_idx = indoor_index_cache[row_indoor_id]

        gas_meter = float(raw_meter)
        ym = ts_str[:7]
        month_start_ts = f"{ym}-01 00:00:00"

        # Preserve historical tariffs stored per row; backfill only if NULL.
        row_price = (
            float(row["price_gas"])
            if row.get("price_gas") is not None
            else default_price
        )
        row_hw = (
            float(row["hot_water_per_hour"])
            if row.get("hot_water_per_hour") is not None
            else default_hw
        )

        # Resolve start_of_month_gas_meter in memory only (NEVER overwrite DB column or fill NULL).
        has_start_in_db = row.get("start_of_month_gas_meter") is not None
        if has_start_in_db:
            start_gas = float(row["start_of_month_gas_meter"])
            month_start_cache.setdefault(ym, start_gas)
        elif ym in month_start_cache:
            start_gas = month_start_cache[ym]
        elif prev_row is not None and prev_row.get("gas_meter") is not None:
            start_gas = float(prev_row["gas_meter"])
            month_start_cache[ym] = start_gas
        else:
            start_gas = (
                default_start_meter
                if default_start_meter <= gas_meter
                else gas_meter
            )
            month_start_cache[ym] = start_gas

        avg_street = (
            street_idx.avg_range(month_start_ts, ts_str, inclusive_start=True)
            if street_idx is not None
            else None
        )
        avg_indoor = (
            indoor_idx.avg_range(month_start_ts, ts_str, inclusive_start=True)
            if indoor_idx is not None
            else None
        )

        prev_ts = str(prev_row["timestamp"]) if prev_row and prev_row.get("timestamp") else None
        prev_meter = (
            float(prev_row["gas_meter"])
            if prev_row and prev_row.get("gas_meter") is not None
            else None
        )
        int_street = (
            street_idx.avg_range(prev_ts, ts_str, inclusive_start=False)
            if (prev_ts and street_idx is not None)
            else None
        )
        int_indoor = (
            indoor_idx.avg_range(prev_ts, ts_str, inclusive_start=False)
            if (prev_ts and indoor_idx is not None)
            else None
        )

        boiler_hours_month = GasEngineService.compute_boiler_hours_sync(
            conn, month_start_ts, ts_str
        )
        boiler_hours_interval = (
            GasEngineService.compute_boiler_hours_sync(conn, prev_ts, ts_str)
            if prev_ts
            else None
        )

        full_record = GasEngineService.calculate_full_record(
            record_id=row_id,
            timestamp_str=ts_str,
            name_id=row_indoor_id,
            gas_meter=gas_meter,
            start_of_month_gas_meter=start_gas,
            price_gas=row_price,
            hot_water_per_hour=row_hw,
            coolant_temp=row.get("coolant_temp"),
            boiler_hours_month=boiler_hours_month,
            boiler_hours_interval=boiler_hours_interval,
            avg_street_temp=avg_street,
            avg_indoor_temp=avg_indoor,
            prev_gas_meter=prev_meter,
            prev_timestamp_str=prev_ts,
            interval_street_temp=int_street,
            interval_indoor_temp=int_indoor,
        )

        row_patch: Dict[str, Any] = {"id": row_id}
        for col, new_val in full_record.items():
            # Never touch primary gas_meter, name_id, or start_of_month_gas_meter (preserve NULL if NULL).
            if (
                col in ("id", "timestamp", "name_id", "gas_meter", "start_of_month_gas_meter")
                or col not in gas_col_set
            ):
                continue
            cur_val = row.get(col)
            if cur_val is None and new_val is not None:
                row_patch[col] = new_val
            elif overwrite and col in _GAS_CALCULATED_COLS and _values_differ(cur_val, new_val):
                row_patch[col] = new_val

        if len(row_patch) > 1:
            pending_updates.append(row_patch)
            updated_count += 1
            if len(pending_updates) >= BATCH_SIZE:
                _flush_updates_grouped(conn, "gas_table", pending_updates)
                pending_updates.clear()

        prev_row = {
            "id": row_id,
            "timestamp": ts_str,
            "gas_meter": gas_meter,
        }

    _flush_updates_grouped(conn, "gas_table", pending_updates)
    GasEngineService.fit_branch_loss_coeffs_sync(conn)
    print(
        msg(
            "gas_done",
            total=total_rows,
            updated=updated_count,
            skipped=skipped_count,
        )
    )


# ==============================================================================
# 7. ENTRY POINT (CALLED FROM run/run.sh -calc OR DIRECTLY)
# ==============================================================================


def run_initial_calculations(
    overwrite: bool = OVERWRITE_EXISTING,
    tables: Optional[Iterable[str]] = None,
) -> None:
    """Execute recalculation pipeline inside one atomic SQLite transaction."""
    enabled = set(tables if tables is not None else TABLES_TO_RECALCULATE)

    print("=" * 80)
    print(f" {msg('banner_start', overwrite=overwrite)}")
    print("=" * 80)

    if not settings.db_path.is_file():
        print(msg("db_missing", db=settings.db_path))
        return

    print(msg("tables_selected", tables=sorted(enabled)))

    try:
        with get_db_connection() as conn:
            if "period_link_stats" in enabled:
                recalculate_period_link_stats(conn, overwrite=overwrite)
            else:
                print(msg("table_skipped", table="period_link_stats"))

            if "table_sensor_data" in enabled:
                recalculate_sensor_data(conn, overwrite=overwrite)
            else:
                print(msg("table_skipped", table="table_sensor_data"))

            if "gas_table" in enabled:
                recalculate_gas_table(conn, overwrite=overwrite)
            else:
                print(msg("table_skipped", table="gas_table"))

    except Exception as exc:
        log.error("Initial database calculations failed: %s", exc, exc_info=True)
        print(msg("fatal_error", error=exc))
        raise

    print("\n" + "=" * 80)
    print(f" {msg('banner_end')}")
    print("=" * 80)


def main() -> None:
    run_initial_calculations()


if __name__ == "__main__":
    main()
