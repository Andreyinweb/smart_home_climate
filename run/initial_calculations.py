# run/initial_calculations.py
"""
Database recalculation and backfill script (invoked manually or via run/run.sh -calc).

Recalculates and fills empty cells across:
  1. period_link_stats  (closed ventilation/heating link statistics)
  2. table_sensor_data  (virtual sensor restoration for is_real=0, absolute humidity,
                         dew point, and relative humidity when temp + a_humi exist)
  3. gas_table          (all monthly cumulative and interval consumption metrics)

Uses existing project modules (config, database connection/crud, climate_service,
GasEngineService) and preserves primary measurements and historical gas tariffs.
Nothing is executed on import.
"""

from bisect import bisect_left, bisect_right
import logging
import math
from pathlib import Path
import sqlite3
import statistics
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
from app.services import climate_service
from app.services.gas_service import GasEngineService


# ==============================================================================
# 1. НАСТРОЙКИ ПЕРЕСЧЁТА (МЕНЯТЬ ПЕРЕД ЗАПУСКОМ ПРИ НЕОБХОДИМОСТИ)
# ==============================================================================

# True  -> удалить имеющиеся расчётные данные (установить NULL / очистить period_link_stats)
#          и пересчитать таблицы полностью заново (первичные измерения и тарифы сохраняются).
# False -> заполнять только пустые (NULL) ячейки и недостающие строки period_link_stats.
OVERWRITE_EXISTING: bool = False

# Таблицы, участвующие в пересчёте. Закомментируйте (#) любую, чтобы пропустить её.
TABLES_TO_RECALCULATE: List[str] = [
    "table_sensor_data",
    "period_link_stats",
    "gas_table",
]

# Размер батча (количество строк на один executemany) для экономии ОЗУ и снижения нагрузки на CPU.
BATCH_SIZE: int = 500


# ==============================================================================
# 2. ЛОКАЛИЗАЦИЯ СООБЩЕНИЙ СКРИПТА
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
        "sensor_cleared": "  [-] Cleared existing calculated columns (OVERWRITE_EXISTING=True).",
        "sensor_done": "  [+] table_sensor_data: scanned {total} row(s), updated {updated} row(s), virtual sensors restored {restored} time(s).",
        "gas_section": "\n--- [3/3 gas_table] ---",
        "gas_empty": "  [Info] gas_table is empty.",
        "gas_cleared": "  [-] Cleared calculated columns in gas_table (OVERWRITE_EXISTING=True).",
        "gas_skip_null_meter": "  [Warning] Row id={id} skipped: gas_meter is NULL.",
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
        "sensor_cleared": "  [-] Очищены расчётные поля table_sensor_data (OVERWRITE_EXISTING=True).",
        "sensor_done": "  [+] table_sensor_data: проверено {total} строк, обновлено {updated} строк, восстановлено значений виртуальных датчиков: {restored}.",
        "gas_section": "\n--- [3/3 gas_table] ---",
        "gas_empty": "  [Инфо] Таблица gas_table пуста.",
        "gas_cleared": "  [-] Очищены расчётные поля gas_table (OVERWRITE_EXISTING=True).",
        "gas_skip_null_meter": "  [Предупреждение] Строка id={id} пропущена: gas_meter равен NULL.",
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
        "sensor_cleared": "  [-] Очищено розрахункові поля table_sensor_data (OVERWRITE_EXISTING=True).",
        "sensor_done": "  [+] table_sensor_data: перевірено {total} рядків, оновлено {updated} рядків, відновлено значень віртуальних датчиків: {restored}.",
        "gas_section": "\n--- [3/3 gas_table] ---",
        "gas_empty": "  [Інфо] Таблиця gas_table порожня.",
        "gas_cleared": "  [-] Очищено розрахункові поля gas_table (OVERWRITE_EXISTING=True).",
        "gas_skip_null_meter": "  [Попередження] Рядок id={id} пропущено: gas_meter дорівнює NULL.",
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
        "sensor_cleared": "  [-] Berechnete Felder in table_sensor_data zurückgesetzt (OVERWRITE_EXISTING=True).",
        "sensor_done": "  [+] table_sensor_data: {total} Zeilen geprüft, {updated} aktualisiert, virtuelle Sensoren {restored}x wiederhergestellt.",
        "gas_section": "\n--- [3/3 gas_table] ---",
        "gas_empty": "  [Info] Tabelle gas_table ist leer.",
        "gas_cleared": "  [-] Berechnete Felder in gas_table zurückgesetzt (OVERWRITE_EXISTING=True).",
        "gas_skip_null_meter": "  [Warnung] Zeile id={id} übersprungen: gas_meter ist NULL.",
        "gas_done": "  [+] gas_table: {total} Zeilen geprüft, {updated} aktualisiert, {skipped} übersprungen.",
        "fatal_error": "[Kritischer Fehler] Neuberechnung fehlgeschlagen und zurückgesetzt: {error}",
    },
}


def msg(key: str, **params: Any) -> str:
    template = MESSAGES.get(CURRENT_LANGUAGE, {}).get(key) or MESSAGES[DEFAULT_LANGUAGE].get(key, key)
    return template.format(**params)


# ==============================================================================
# 3. ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ДЛЯ БД И ПАКЕТИРОВАНИЯ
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
    "gas_interval_hour",
    "gas_interval_day",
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


def _load_all_periods(conn: sqlite3.Connection) -> List[climate_service._Period]:
    """Load ALL ventilation and heating periods sorted chronologically (unlike runtime limit)."""
    periods: List[climate_service._Period] = []
    for kind, (table, status_col, stop_col) in climate_service._PERIOD_TABLES.items():
        if not _table_columns(conn, table):
            continue
        rows = crud.get_sync(table, start=1, order_col="id", order_asc=True, conn=conn)
        for i, row in enumerate(rows):
            start = int(row["id"])
            if row.get(status_col):
                end = int(rows[i + 1]["id"]) - 1 if i + 1 < len(rows) else None
            else:
                stop_val = int(row.get(stop_col) or 0)
                if stop_val <= 0:
                    continue
                end = start + stop_val
            periods.append(climate_service._Period(start, end, kind, row))
    return periods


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
# 4. ПЕРЕСЧЁТ period_link_stats (ШАГ 1)
# ==============================================================================


def recalculate_period_link_stats(
    conn: sqlite3.Connection, overwrite: bool
) -> None:
    """Recalculate or backfill period_link_stats for all closed ventilation & heating periods."""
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

    existing_map: Dict[Tuple[str, int, int], Dict[str, Any]] = {}
    if not overwrite:
        for r in crud.query_sync("SELECT * FROM period_link_stats;", conn=conn):
            key = (str(r["period_kind"]), int(r["period_id"]), int(r["link_id"]))
            existing_map[key] = r

    closed_periods: List[Tuple[str, int, int]] = []
    for kind, (table, status_col, stop_col) in climate_service._PERIOD_TABLES.items():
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
        for lk in links:
            lid = int(lk["id"])
            key = (kind, start, lid)
            existing = existing_map.get(key)

            if existing is not None and not overwrite:
                # Check if an existing row has NULL cells that can be backfilled.
                rp = existing.get("real_pairs")
                needs_backfill = (
                    rp is None
                    or existing.get("start_diff") is None
                    or (
                        int(rp) >= climate_service.MIN_PAIRS
                        and any(
                            existing.get(col) is None
                            for col in ("diff_before", "diff_median", "diff_end")
                        )
                    )
                )
                if not needs_backfill:
                    continue

                fresh = climate_service._compute_period_link_stats(conn, kind, start, end, lk)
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
                fresh = climate_service._compute_period_link_stats(conn, kind, start, end, lk)
                to_upsert.append(fresh)
                periods_touched.add((kind, start))

    written = 0
    if to_upsert:
        sql = (
            "INSERT INTO period_link_stats "
            "(period_kind, period_id, link_id, real_pairs, start_diff, "
            "diff_before, diff_median, diff_end, ah_ratio_median) "
            "VALUES (:period_kind, :period_id, :link_id, :real_pairs, :start_diff, "
            ":diff_before, :diff_median, :diff_end, :ah_ratio_median) "
            "ON CONFLICT(period_kind, period_id, link_id) DO UPDATE SET "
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
# 5. ПЕРЕСЧЁТ table_sensor_data (ШАГ 2)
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
    virtual_ids: Set[int],
    tsd_cols: List[str],
) -> List[str]:
    """Add missing a_humi_<id> / dp_<id> (and base cols for virtual sensors) if absent."""
    col_set = set(tsd_cols)
    to_add: Dict[str, str] = {}
    for sid in sensor_ids:
        has_any_base = (
            f"temp_{sid}" in col_set
            or f"humi_{sid}" in col_set
            or sid in virtual_ids
        )
        if not has_any_base:
            continue
        if sid in virtual_ids:
            for col_name, sql_def in (
                (f"temp_{sid}", "REAL"),
                (f"humi_{sid}", "REAL"),
                (f"voltage_{sid}", "REAL"),
                (f"sensor_or_calc_{sid}", "BOOLEAN"),
            ):
                if col_name not in col_set:
                    to_add[col_name] = sql_def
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


def _choose_diff_cached(
    row_id: int,
    pairs_window: List[climate_service._Pair],
    state: str,
    tail_step: int,
    last_ended: Optional[climate_service._Period],
    now_ts: Any,
    link: Dict[str, Any],
    fallback_diff: float,
    fallback_ratio: float,
    link_stats_by_key: Dict[Tuple[str, int, int], Dict[str, Any]],
    link_stats_by_link_kind: Dict[Tuple[int, str], List[Dict[str, Any]]],
    period_end_by_key: Dict[Tuple[str, int], Optional[int]],
) -> climate_service._Choice:
    """In-memory equivalent of climate_service._choose_diff_for_link over chronological history."""
    same = [p for p in pairs_window if p.state == state]
    if same:
        last = same[-1]
        if climate_service._age_minutes(now_ts, last.ts) <= climate_service.FRESH_PAIR_MINUTES:
            return climate_service._Choice(last.diff, last.ratio or fallback_ratio, "fresh_pair")
        recent = [
            p
            for p in same
            if climate_service._age_minutes(now_ts, p.ts) <= climate_service.RECENT_PAIRS_MINUTES
        ][-climate_service.RECENT_PAIRS_MAX :]
        if len(recent) >= climate_service.MIN_PAIRS:
            return climate_service._Choice(
                float(statistics.median([p.diff for p in recent])),
                climate_service._median_ratio(recent, fallback_ratio),
                "recent_pairs",
            )

    base = (
        climate_service._rest_choice(pairs_window, now_ts, fallback_ratio)
        or climate_service._Choice(fallback_diff, fallback_ratio, "link_defaults")
    )
    link_id = int(link["id"])

    if state in (climate_service.STATE_VENT, climate_service.STATE_HEAT):
        candidates = []
        for r in link_stats_by_link_kind.get((link_id, state), ()):
            if (r.get("real_pairs") or 0) < climate_service.MIN_PAIRS or r.get("diff_median") is None:
                continue
            pid = int(r["period_id"])
            p_end = period_end_by_key.get((state, pid))
            if pid < row_id and (p_end is None or p_end < row_id):
                candidates.append(r)
        stats_rows = candidates[-climate_service.PERIODS_FOR_STATS :]
        if stats_rows:
            return climate_service._Choice(
                float(statistics.median([r["diff_median"] for r in stats_rows])),
                climate_service._median_or(
                    [r.get("ah_ratio_median") for r in stats_rows], fallback_ratio
                ),
                "period_stats",
            )
    elif state == climate_service.STATE_TAIL and last_ended is not None:
        stat_row = link_stats_by_key.get((last_ended.kind, int(last_ended.id), link_id))
        if (
            stat_row
            and (stat_row.get("real_pairs") or 0) >= climate_service.MIN_PAIRS
            and stat_row.get("diff_end") is not None
        ):
            w = tail_step / climate_service.TAIL_RECORDS
            end_ratio = stat_row.get("ah_ratio_median") or base.ratio
            return climate_service._Choice(
                float(stat_row["diff_end"]) + (base.diff - float(stat_row["diff_end"])) * w,
                float(end_ratio) + (base.ratio - float(end_ratio)) * w,
                "tail_blend",
            )

    return base


def _backfill_rel_humi_from_ah(conn: sqlite3.Connection) -> int:
    """
    Fast pre-pass: if any row has temp_<id> and a_humi_<id> while humi_<id> is NULL,
    recover humi_<id> before computing period_link_stats and sensor metrics.
    """
    tsd_cols = _table_columns(conn, "table_sensor_data")
    if not tsd_cols:
        return 0
    col_set = set(tsd_cols)
    sensors = crud.get_sync("name_sensor", start=1, order_col="id", order_asc=True, conn=conn)
    sensor_ids = _discover_sensor_ids(sensors, tsd_cols)

    candidate_sids = [
        sid
        for sid in sensor_ids
        if f"temp_{sid}" in col_set and f"humi_{sid}" in col_set and f"a_humi_{sid}" in col_set
    ]
    if not candidate_sids:
        return 0

    null_cond = " OR ".join(
        f"(temp_{sid} IS NOT NULL AND a_humi_{sid} IS NOT NULL AND humi_{sid} IS NULL)"
        for sid in candidate_sids
    )
    rows = crud.query_sync(
        f"SELECT * FROM table_sensor_data WHERE {null_cond} ORDER BY id ASC;",
        conn=conn,
    )
    if not rows:
        return 0

    updates: List[Dict[str, Any]] = []
    for r in rows:
        patch: Dict[str, Any] = {"id": int(r["id"])}
        for sid in candidate_sids:
            if r.get(f"humi_{sid}") is None and r.get(f"temp_{sid}") is not None and r.get(f"a_humi_{sid}") is not None:
                rec_h = climate_service._rel_humi(float(r[f"temp_{sid}"]), float(r[f"a_humi_{sid}"]))
                if rec_h is not None:
                    patch[f"humi_{sid}"] = rec_h
        if len(patch) > 1:
            updates.append(patch)

    return _flush_updates_grouped(conn, "table_sensor_data", updates)


def recalculate_sensor_data(conn: sqlite3.Connection, overwrite: bool) -> None:
    """
    Recalculate or backfill table_sensor_data:
      - Restore missing temp/humi ONLY for virtual sensors (is_real=0),
        using weather_site_table for virtual street (#1) when present, otherwise sensor_links.
      - Never restore missing readings of real sensors (is_real=1).
      - Fill humi_<id> when temp_<id> and a_humi_<id> exist but humi_<id> is NULL.
      - Compute/recalculate a_humi_<id> and dp_<id> whenever temp_<id> and humi_<id> exist.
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
    sensors.sort(key=lambda r: (int(r.get("sort_order", 0) or 0), int(r["id"])))
    sensor_by_id: Dict[int, Dict[str, Any]] = {int(s["id"]): s for s in sensors}
    virtual_ids: Set[int] = {
        int(s["id"])
        for s in sensors
        if not bool(s.get("is_real", 1))
    }

    sensor_ids = _discover_sensor_ids(sensors, tsd_cols)
    tsd_cols = _ensure_sensor_calc_columns(conn, sensor_ids, virtual_ids, tsd_cols)
    tsd_col_set = set(tsd_cols)

    # 1) When overwrite=True, clear calculated columns in DB before recalculating.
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

        # Clear previously calculated/restored temp/humi for virtual sensors ONLY
        # (preserve rows where sensor_or_calc_<sid> = 1 from legacy physical history).
        for sid in sorted(virtual_ids):
            if f"temp_{sid}" in tsd_col_set and f"humi_{sid}" in tsd_col_set:
                if f"sensor_or_calc_{sid}" in tsd_col_set:
                    crud.query_sync(
                        f"UPDATE table_sensor_data SET temp_{sid} = NULL, humi_{sid} = NULL "
                        f"WHERE sensor_or_calc_{sid} = 0 OR sensor_or_calc_{sid} IS NULL;",
                        conn=conn,
                    )
                else:
                    crud.query_sync(
                        f"UPDATE table_sensor_data SET temp_{sid} = NULL, humi_{sid} = NULL;",
                        conn=conn,
                    )
        print(msg("sensor_cleared"))

    # 2) Preload weather_site_table (for virtual #1 street), sensor_links, periods, stats.
    weather_by_id: Dict[int, Dict[str, Any]] = {}
    if virtual_ids and _table_columns(conn, "weather_site_table"):
        for wr in crud.query_sync(
            "SELECT id, site_temp, site_humi, site_ah FROM weather_site_table;", conn=conn
        ):
            weather_by_id[int(wr["id"])] = wr

    link_rows = (
        crud.get_sync("sensor_links", start=1, order_col="priority", order_asc=True, conn=conn)
        if virtual_ids
        else []
    )
    link_rows.sort(key=lambda r: (int(r.get("priority", 1) or 1), int(r["id"])))
    links_by_target: Dict[int, List[Dict[str, Any]]] = {}
    for lk in link_rows:
        links_by_target.setdefault(int(lk["target_sensor_id"]), []).append(lk)

    all_periods = _load_all_periods(conn) if virtual_ids else []
    period_end_by_key: Dict[Tuple[str, int], Optional[int]] = {
        (p.kind, p.id): p.end for p in all_periods
    }
    link_stats_by_key: Dict[Tuple[str, int, int], Dict[str, Any]] = {}
    link_stats_by_link_kind: Dict[Tuple[int, str], List[Dict[str, Any]]] = {}
    if virtual_ids and _table_columns(conn, "period_link_stats"):
        for sr in crud.query_sync(
            "SELECT * FROM period_link_stats ORDER BY period_id ASC;", conn=conn
        ):
            key = (str(sr["period_kind"]), int(sr["period_id"]), int(sr["link_id"]))
            link_stats_by_key[key] = sr
            link_stats_by_link_kind.setdefault(
                (int(sr["link_id"]), str(sr["period_kind"])), []
            ).append(sr)

    # Maintain rolling real-pair buffers for links targeting virtual sensors.
    virtual_pair_history: Dict[int, List[climate_service._Pair]] = {
        int(lk["id"]): []
        for sid in virtual_ids
        for lk in links_by_target.get(sid, ())
    }

    rows = crud.query_sync(
        "SELECT * FROM table_sensor_data ORDER BY timestamp ASC, id ASC;", conn=conn
    )

    pending_updates: List[Dict[str, Any]] = []
    prev_row: Optional[Dict[str, Any]] = None
    updated_count = 0
    restored_count = 0

    for row in rows:
        row_id = int(row["id"])
        row_ts = row.get("timestamp")
        now_dt = climate_service._to_dt(row_ts)
        working = dict(row)
        row_patch: Dict[str, Any] = {"id": row_id}

        # Step A: for non-virtual or already populated rows, recover missing humi if temp + a_humi exist.
        for sid in sensor_ids:
            t_col = f"temp_{sid}"
            h_col = f"humi_{sid}"
            ah_col = f"a_humi_{sid}"
            t_val = working.get(t_col)
            h_val = working.get(h_col)
            ah_val = working.get(ah_col)
            if t_val is not None and h_val is None and ah_val is not None:
                recovered_h = climate_service._rel_humi(float(t_val), float(ah_val))
                if recovered_h is not None:
                    working[h_col] = recovered_h
                    row_patch[h_col] = recovered_h

        # Step B: restore ONLY virtual sensors (is_real=0) that lack temp or humi.
        if virtual_ids:
            available_values: Dict[int, Tuple[float, float]] = {}
            missing_virtual: List[int] = []

            for sid in sensor_ids:
                t_val = working.get(f"temp_{sid}")
                h_val = working.get(f"humi_{sid}")
                is_virtual = sid in virtual_ids

                if t_val is not None and h_val is not None:
                    available_values[sid] = (float(t_val), float(h_val))
                    continue

                if not is_virtual:
                    continue

                sensor_meta = sensor_by_id.get(sid, {})
                is_street = sid == 1 or sensor_meta.get("role") == "street"
                wr = weather_by_id.get(row_id) if is_street else None
                if wr and wr.get("site_temp") is not None and wr.get("site_humi") is not None:
                    s_t = round(float(wr["site_temp"]), 2)
                    s_h = round(float(wr["site_humi"]), 2)
                    working[f"temp_{sid}"] = s_t
                    working[f"humi_{sid}"] = s_h
                    row_patch[f"temp_{sid}"] = s_t
                    row_patch[f"humi_{sid}"] = s_h
                    if f"sensor_or_calc_{sid}" in tsd_col_set and _values_differ(
                        row.get(f"sensor_or_calc_{sid}"), 0
                    ):
                        working[f"sensor_or_calc_{sid}"] = 0
                        row_patch[f"sensor_or_calc_{sid}"] = 0
                    available_values[sid] = (s_t, s_h)
                    restored_count += 1
                else:
                    missing_virtual.append(sid)

            # Resolve remaining missing virtual sensors via sensor_links (supporting chains).
            if missing_virtual:
                state, tail_step, last_ended = climate_service._state_at(row_id, all_periods)
                remaining = list(missing_virtual)

                while remaining:
                    progressed = False
                    still_missing: List[int] = []
                    for sid in remaining:
                        chosen_link: Optional[Dict[str, Any]] = None
                        for lk in links_by_target.get(sid, ()):
                            src_id = int(lk["source_sensor_id"])
                            if src_id in available_values and src_id in sensor_by_id:
                                chosen_link = lk
                                break
                        if chosen_link is None:
                            still_missing.append(sid)
                            continue

                        target_meta = sensor_by_id[sid]
                        src_id = int(chosen_link["source_sensor_id"])
                        source_meta = sensor_by_id[src_id]
                        t_src, h_src = available_values[src_id]

                        height_diff = float(target_meta.get("height") or 0.0) - float(
                            source_meta.get("height") or 0.0
                        )
                        fallback_diff = float(chosen_link.get("temp_offset") or 0.0) + float(
                            chosen_link.get("temp_gradient_per_m") or 0.0
                        ) * height_diff
                        raw_ratio = float(chosen_link.get("ah_ratio") or 1.0)
                        fallback_ratio = raw_ratio if raw_ratio > 0 else 1.0

                        pairs_window = virtual_pair_history.get(int(chosen_link["id"]), [])
                        if prev_row is None:
                            choice = climate_service._Choice(
                                fallback_diff, fallback_ratio, "link_defaults_no_history"
                            )
                            limit = None
                        else:
                            choice = _choose_diff_cached(
                                row_id=row_id,
                                pairs_window=pairs_window,
                                state=state,
                                tail_step=tail_step,
                                last_ended=last_ended,
                                now_ts=now_dt or row_ts,
                                link=chosen_link,
                                fallback_diff=fallback_diff,
                                fallback_ratio=fallback_ratio,
                                link_stats_by_key=link_stats_by_key,
                                link_stats_by_link_kind=link_stats_by_link_kind,
                                period_end_by_key=period_end_by_key,
                            )
                            limit = climate_service._step_limits(pairs_window)[state]

                        t_restored = t_src + choice.diff
                        if prev_row is not None and limit is not None:
                            minutes = climate_service._minutes_between(
                                now_dt or row_ts, prev_row.get("timestamp")
                            )
                            steps = (
                                round(minutes / climate_service.NOMINAL_STEP_MINUTES)
                                if minutes is not None and minutes > 0
                                else 1
                            )
                            t_restored = climate_service._limit_step(
                                t_restored, prev_row.get(f"temp_{sid}"), limit, steps
                            )
                        t_restored = round(t_restored, 2)

                        h_restored: Optional[float] = None
                        ah_source = climate_service._abs_humi(t_src, h_src)
                        if ah_source is not None:
                            h_restored = climate_service._rel_humi(
                                t_restored, ah_source * choice.ratio
                            )
                        if h_restored is None and prev_row is not None:
                            prev_h = prev_row.get(f"humi_{sid}")
                            h_restored = round(float(prev_h), 2) if prev_h is not None else None

                        if row.get(f"temp_{sid}") is None and t_restored is not None:
                            working[f"temp_{sid}"] = t_restored
                            row_patch[f"temp_{sid}"] = t_restored
                        if row.get(f"humi_{sid}") is None and h_restored is not None:
                            working[f"humi_{sid}"] = h_restored
                            row_patch[f"humi_{sid}"] = h_restored
                        if f"sensor_or_calc_{sid}" in tsd_col_set and _values_differ(
                            row.get(f"sensor_or_calc_{sid}"), 0
                        ):
                            working[f"sensor_or_calc_{sid}"] = 0
                            row_patch[f"sensor_or_calc_{sid}"] = 0
                        if f"voltage_{sid}" in tsd_col_set and working.get(f"voltage_{sid}") is None:
                            working[f"voltage_{sid}"] = 0.0
                            row_patch[f"voltage_{sid}"] = 0.0

                        if working.get(f"temp_{sid}") is not None and working.get(f"humi_{sid}") is not None:
                            available_values[sid] = (
                                float(working[f"temp_{sid}"]),
                                float(working[f"humi_{sid}"]),
                            )
                        restored_count += 1
                        progressed = True

                    remaining = still_missing
                    if not progressed:
                        break

                # Fallback to previous row if no source was available in this cycle.
                for sid in remaining:
                    if prev_row is None:
                        continue
                    prev_t = prev_row.get(f"temp_{sid}")
                    prev_h = prev_row.get(f"humi_{sid}")
                    if prev_t is None and prev_h is None:
                        continue
                    changed_fb = False
                    if row.get(f"temp_{sid}") is None and prev_t is not None:
                        working[f"temp_{sid}"] = round(float(prev_t), 2)
                        row_patch[f"temp_{sid}"] = working[f"temp_{sid}"]
                        changed_fb = True
                    if row.get(f"humi_{sid}") is None and prev_h is not None:
                        working[f"humi_{sid}"] = round(float(prev_h), 2)
                        row_patch[f"humi_{sid}"] = working[f"humi_{sid}"]
                        changed_fb = True
                    if changed_fb:
                        if f"sensor_or_calc_{sid}" in tsd_col_set and _values_differ(
                            row.get(f"sensor_or_calc_{sid}"), 0
                        ):
                            working[f"sensor_or_calc_{sid}"] = 0
                            row_patch[f"sensor_or_calc_{sid}"] = 0
                        restored_count += 1

            # Update rolling real-pair buffers for future rows if this row holds real pairs.
            for sid in virtual_ids:
                for lk in links_by_target.get(sid, ()):
                    src_id = int(lk["source_sensor_id"])
                    if (
                        working.get(f"sensor_or_calc_{sid}") == 1
                        and working.get(f"sensor_or_calc_{src_id}") == 1
                    ):
                        pair = climate_service._pair_from_row(working, sid, src_id)
                        if pair is not None:
                            st, tail_s, _ = climate_service._state_at(row_id, all_periods)
                            buf = virtual_pair_history[int(lk["id"])]
                            buf.append(pair._replace(state=st, tail_step=tail_s))
                            if len(buf) > climate_service.HISTORY_LIMIT:
                                del buf[: len(buf) - climate_service.HISTORY_LIMIT]

        # Step C: compute/backfill a_humi_<id> and dp_<id> for all sensors with valid temp & humi.
        for sid in sensor_ids:
            t_val = working.get(f"temp_{sid}")
            h_val = working.get(f"humi_{sid}")
            if t_val is None or h_val is None:
                continue

            t_num = float(t_val)
            h_num = float(h_val)

            ah_col = f"a_humi_{sid}"
            if ah_col in tsd_col_set and (overwrite or row.get(ah_col) is None):
                calc_ah = climate_service._abs_humi(t_num, h_num)
                if calc_ah is not None and _values_differ(row.get(ah_col), calc_ah):
                    working[ah_col] = calc_ah
                    row_patch[ah_col] = calc_ah

            dp_col = f"dp_{sid}"
            if dp_col in tsd_col_set and h_num > 0 and (overwrite or row.get(dp_col) is None):
                calc_dp = climate_service.calculate_dew_point(t_num, h_num)
                if _values_differ(row.get(dp_col), calc_dp):
                    working[dp_col] = calc_dp
                    row_patch[dp_col] = calc_dp

        if len(row_patch) > 1:
            pending_updates.append(row_patch)
            updated_count += 1
            if len(pending_updates) >= BATCH_SIZE:
                _flush_updates_grouped(conn, "table_sensor_data", pending_updates)
                pending_updates.clear()

        prev_row = working

    _flush_updates_grouped(conn, "table_sensor_data", pending_updates)
    print(
        msg(
            "sensor_done",
            total=total_rows,
            updated=updated_count,
            restored=restored_count,
        )
    )


# ==============================================================================
# 6. ПЕРЕСЧЁТ gas_table (ШАГ 3)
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
    Historical price_gas and hot_water_per_hour already present on a row are preserved;
    NULL values fall back to settings_table / config defaults.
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
    if overwrite:
        cols_to_clear = [c for c in _GAS_CALCULATED_COLS if c in gas_col_set]
        if cols_to_clear:
            clear_sql = ", ".join(f"{c} = NULL" for c in cols_to_clear)
            crud.query_sync(f"UPDATE gas_table SET {clear_sql};", conn=conn)
            print(msg("gas_cleared"))

    default_price, default_hw, default_start_meter = _read_default_gas_params(conn)
    street_id, indoor_id = GasEngineService._resolve_sensor_ids_sync(conn)
    tsd_col_set = set(_table_columns(conn, "table_sensor_data"))
    street_idx = _build_temp_index(conn, tsd_col_set, street_id)
    indoor_idx = _build_temp_index(conn, tsd_col_set, indoor_id)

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

        # Resolve start_of_month_gas_meter cleanly.
        if row.get("start_of_month_gas_meter") is not None:
            start_gas = float(row["start_of_month_gas_meter"])
            month_start_cache.setdefault(ym, start_gas)
        elif ym in month_start_cache:
            start_gas = month_start_cache[ym]
        elif prev_row is not None and prev_row.get("gas_meter") is not None:
            start_gas = float(prev_row["gas_meter"])
            month_start_cache[ym] = start_gas
        else:
            start_gas = default_start_meter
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

        full_record = GasEngineService.calculate_full_record(
            record_id=row_id,
            timestamp_str=ts_str,
            gas_meter=gas_meter,
            start_of_month_gas_meter=start_gas,
            price_gas=row_price,
            hot_water_per_hour=row_hw,
            avg_street_temp=avg_street,
            avg_indoor_temp=avg_indoor,
            prev_gas_meter=prev_meter,
            prev_timestamp_str=prev_ts,
            interval_street_temp=int_street,
            interval_indoor_temp=int_indoor,
        )

        row_patch: Dict[str, Any] = {"id": row_id}
        for col, new_val in full_record.items():
            if col in ("id", "timestamp", "gas_meter") or col not in gas_col_set:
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
    print(
        msg(
            "gas_done",
            total=total_rows,
            updated=updated_count,
            skipped=skipped_count,
        )
    )


# ==============================================================================
# 7. ТОЧКА ВХОДА (ВЫЗОВ ИЗ run/run.sh -calc ИЛИ НАПРЯМУЮ)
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
            # Recover missing relative humidity from (temp, a_humi) first so real-pair stats are complete,
            # then compute period_link_stats (used by virtual sensor restoration), then table_sensor_data,
            # and finally gas_table (which reads temperature history from table_sensor_data).
            if "table_sensor_data" in enabled:
                _backfill_rel_humi_from_ah(conn)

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
