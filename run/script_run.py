# run/script_run.py
"""
Maintenance and one-off database preparation script executed from run/run.sh
after database creation/migration and before run/initial_calculations.py.

By default SCRIPT_ENABLED is False, so direct execution exits immediately
before any project/database imports. Importing this module remains safe.

Current tasks:
  1. Populate gas_table.name_id (full overwrite) by checking temperature readings
     in table_sensor_data (matching by row id) according to INDOOR_SENSOR_PRIORITY.
     Rows in gas_table that have no temperature reading in any priority sensor
     are deleted as non-informative.
  2. Deduplicate heating_branch_history ordered by id ASC: keep the first row and
     only rows where normalized active_branches changes compared to the previous
     kept row (ignoring heating_on and updated_at).
"""

# ==============================================================================
# 1. EXECUTION TOGGLE AND TASK SETTINGS (EDIT BEFORE RUNNING)
# ==============================================================================

# Set to True to enable execution; keep False to bypass this script on startup.
SCRIPT_ENABLED: bool = False

# Priority list of indoor sensor IDs (name_sensor.id):
#   3 = Спальня (Bedroom), 2 = Подвал (Basement), 4 = Кухня (Kitchen).
INDOOR_SENSOR_PRIORITY: list[int] = [4, 2, 5]

# Batch size for SQLite updates/deletes.
BATCH_SIZE: int = 500

if __name__ == "__main__" and not SCRIPT_ENABLED:
    raise SystemExit(0)

# ==============================================================================
# 2. IMPORTS (LOADED ONLY WHEN ENABLED OR IMPORTED AS A MODULE)
# ==============================================================================

import json
import logging
from pathlib import Path
import sqlite3
import sys
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Sequence, Tuple

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from app.core.config import settings
from app.core.languages import CURRENT_LANGUAGE, DEFAULT_LANGUAGE
from app.db.connection import get_db_connection

log = logging.getLogger("climat_app.script_run")

MESSAGES: Dict[str, Dict[str, str]] = {
    "en": {
        "banner_start": "STARTING MAINTENANCE SCRIPT (run/script_run.py)",
        "banner_end": "MAINTENANCE SCRIPT COMPLETED",
        "disabled": "[Skip] SCRIPT_ENABLED is False; script_run.py skipped.",
        "db_missing": "[Error] Database file not found: {db}",
        "table_missing": "[Skip] Required table {table} is missing.",
        "col_missing": "[Error] Column '{col}' is missing in {table}.",
        "gas_empty": "[Info] gas_table is empty; nothing to update.",
        "priority_info": "[Info] Priority indoor sensor IDs: {priority} (available temp columns: {available}).",
        "done": "[Done] gas_table: scanned {scanned} row(s), updated name_id in {updated}, deleted {deleted} without priority temperature.",
        "branch_history_empty": "[Info] heating_branch_history is empty; nothing to deduplicate.",
        "branch_history_done": "[Done] heating_branch_history: scanned {scanned} row(s), kept {kept}, deleted {deleted} unchanged row(s).",
        "fatal_error": "[Critical error] script_run.py failed and rolled back: {error}",
    },
    "ru": {
        "banner_start": "ЗАПУСК СЕРВИСНОГО СКРИПТА (run/script_run.py)",
        "banner_end": "СЕРВИСНЫЙ СКРИПТ ЗАВЕРШЁН",
        "disabled": "[Пропуск] SCRIPT_ENABLED = False; выполнение script_run.py отключено.",
        "db_missing": "[Ошибка] Файл базы данных не найден: {db}",
        "table_missing": "[Пропуск] Отсутствует необходимая таблица {table}.",
        "col_missing": "[Ошибка] В таблице {table} отсутствует колонка '{col}'.",
        "gas_empty": "[Инфо] Таблица gas_table пуста; обновлять нечего.",
        "priority_info": "[Инфо] Приоритет датчиков: {priority} (доступны колонки температур: {available}).",
        "done": "[Готово] gas_table: проверено {scanned} строк, обновлён name_id в {updated}, удалено {deleted} без температуры приоритетных датчиков.",
        "branch_history_empty": "[Инфо] Таблица heating_branch_history пуста; удалять нечего.",
        "branch_history_done": "[Готово] heating_branch_history: проверено {scanned} строк, оставлено {kept}, удалено {deleted} без изменения active_branches.",
        "fatal_error": "[Критическая ошибка] Выполнение script_run.py прервано и откачено: {error}",
    },
    "uk": {
        "banner_start": "ЗАПУСК СЕРВІСНОГО СКРИПТА (run/script_run.py)",
        "banner_end": "СЕРВІСНИЙ СКРИПТ ЗАВЕРШЕНО",
        "disabled": "[Пропуск] SCRIPT_ENABLED = False; виконання script_run.py вимкнено.",
        "db_missing": "[Помилка] Файл бази даних не знайдено: {db}",
        "table_missing": "[Пропуск] Відсутня необхідна таблиця {table}.",
        "col_missing": "[Помилка] У таблиці {table} відсутній стовпець '{col}'.",
        "gas_empty": "[Інфо] Таблиця gas_table порожня; оновлювати нічого.",
        "priority_info": "[Інфо] Пріоритет датчиків: {priority} (наявні стовпці температур: {available}).",
        "done": "[Готово] gas_table: перевірено {scanned} рядків, оновлено name_id у {updated}, видалено {deleted} без температури пріоритетних датчиків.",
        "branch_history_empty": "[Інфо] Таблиця heating_branch_history порожня; видаляти нічого.",
        "branch_history_done": "[Готово] heating_branch_history: перевірено {scanned} рядків, залишено {kept}, видалено {deleted} без зміни active_branches.",
        "fatal_error": "[Критична помилка] Виконання script_run.py перервано та відкочено: {error}",
    },
    "de": {
        "banner_start": "START DES WARTUNGSSKRIPTS (run/script_run.py)",
        "banner_end": "WARTUNGSSKRIPT ABGESCHLOSSEN",
        "disabled": "[Übersprungen] SCRIPT_ENABLED ist False; script_run.py übersprungen.",
        "db_missing": "[Fehler] Datenbankdatei nicht gefunden: {db}",
        "table_missing": "[Übersprungen] Erforderliche Tabelle {table} fehlt.",
        "col_missing": "[Fehler] Spalte '{col}' fehlt in {table}.",
        "gas_empty": "[Info] Tabelle gas_table ist leer; nichts zu aktualisieren.",
        "priority_info": "[Info] Sensorpriorität: {priority} (verfügbare Temperaturspalten: {available}).",
        "done": "[Fertig] gas_table: {scanned} Zeilen geprüft, name_id in {updated} aktualisiert, {deleted} ohne Prioritätstemperatur gelöscht.",
        "branch_history_empty": "[Info] Tabelle heating_branch_history ist leer; nichts zu bereinigen.",
        "branch_history_done": "[Fertig] heating_branch_history: {scanned} Zeilen geprüft, {kept} behalten, {deleted} unveränderte Zeilen gelöscht.",
        "fatal_error": "[Kritischer Fehler] script_run.py fehlgeschlagen und zurückgesetzt: {error}",
    },
}


def msg(key: str, **params: Any) -> str:
    template = MESSAGES.get(CURRENT_LANGUAGE, {}).get(key) or MESSAGES[DEFAULT_LANGUAGE].get(key, key)
    return template.format(**params)


def _table_columns(conn: sqlite3.Connection, table_name: str) -> List[str]:
    rows = conn.execute(f"PRAGMA table_info({table_name});").fetchall()
    return [str(r[1]) for r in rows if r[1]]


def _chunks(items: Sequence[Tuple[Any, ...]], size: int = BATCH_SIZE) -> Iterable[Sequence[Tuple[Any, ...]]]:
    for idx in range(0, len(items), size):
        yield items[idx : idx + size]


def _normalize_priority_ids(priority: Sequence[int]) -> List[int]:
    result: List[int] = []
    for raw in priority:
        if isinstance(raw, bool):
            continue
        try:
            sid = int(raw)
        except (TypeError, ValueError):
            continue
        if sid >= 2 and sid not in result:
            result.append(sid)
    return result


def populate_gas_sensor_ids(
    conn: sqlite3.Connection,
    priority: Optional[Sequence[int]] = None,
) -> Tuple[int, int, int]:
    """
    Fully populate gas_table.name_id from table_sensor_data using INDOOR_SENSOR_PRIORITY.
    Deletes gas_table rows where none of the priority sensors have a temperature reading.
    Returns (scanned_count, updated_count, deleted_count).
    """
    gas_cols = set(_table_columns(conn, "gas_table"))
    if not gas_cols:
        print(msg("table_missing", table="gas_table"))
        return 0, 0, 0
    if "name_id" not in gas_cols:
        raise RuntimeError(msg("col_missing", table="gas_table", col="name_id"))

    tsd_cols = set(_table_columns(conn, "table_sensor_data"))
    if not tsd_cols:
        print(msg("table_missing", table="table_sensor_data"))
        return 0, 0, 0

    total_row = conn.execute("SELECT COUNT(*) FROM gas_table;").fetchone()
    total_scanned = int(total_row[0]) if total_row else 0
    if total_scanned == 0:
        print(msg("gas_empty"))
        return 0, 0, 0

    ordered_ids = _normalize_priority_ids(
        priority if priority is not None else INDOOR_SENSOR_PRIORITY
    )
    available_ids = [sid for sid in ordered_ids if f"temp_{sid}" in tsd_cols]
    print(msg("priority_info", priority=ordered_ids, available=available_ids))

    if not available_ids:
        conn.execute("DELETE FROM gas_table;")
        print(msg("done", scanned=total_scanned, updated=0, deleted=total_scanned))
        return total_scanned, 0, total_scanned

    temp_select = ", ".join(f"tsd.temp_{sid} AS temp_{sid}" for sid in available_ids)
    rows = conn.execute(
        f"SELECT g.id AS gas_id, tsd.id AS tsd_id, {temp_select} "
        f"FROM gas_table AS g "
        f"LEFT JOIN table_sensor_data AS tsd ON tsd.id = g.id "
        f"ORDER BY g.id ASC;"
    ).fetchall()

    updates: List[Tuple[int, int]] = []
    deletes: List[Tuple[int]] = []

    for row in rows:
        gas_id = int(row["gas_id"])
        tsd_id = row["tsd_id"]
        chosen_id: Optional[int] = None

        if tsd_id is not None:
            for sid in available_ids:
                if row[f"temp_{sid}"] is not None:
                    chosen_id = sid
                    break

        if chosen_id is not None:
            updates.append((chosen_id, gas_id))
        else:
            deletes.append((gas_id,))

    for chunk in _chunks(deletes):
        conn.executemany("DELETE FROM gas_table WHERE id = ?;", chunk)

    for chunk in _chunks(updates):
        conn.executemany("UPDATE gas_table SET name_id = ? WHERE id = ?;", chunk)

    print(
        msg(
            "done",
            scanned=total_scanned,
            updated=len(updates),
            deleted=len(deletes),
        )
    )
    return total_scanned, len(updates), len(deletes)


def _parse_active_branches(raw: Any) -> FrozenSet[int]:
    """Parse stored active_branches JSON array into a normalized frozenset of positive branch IDs."""
    if raw is None:
        return frozenset()
    if isinstance(raw, (list, tuple, set, frozenset)):
        items: Any = raw
    else:
        text = str(raw).strip()
        if not text:
            return frozenset()
        try:
            items = json.loads(text)
        except (ValueError, TypeError):
            return frozenset()
        if not isinstance(items, list):
            return frozenset()

    out = set()
    for item in items:
        if isinstance(item, bool):
            continue
        try:
            val = int(item)
            if val > 0:
                out.add(val)
        except (TypeError, ValueError):
            continue
    return frozenset(out)


def deduplicate_heating_branch_history(
    conn: sqlite3.Connection,
) -> Tuple[int, int, int]:
    """
    Delete consecutive rows in heating_branch_history where normalized active_branches
    did not change compared to the previous kept row (ordered by id ASC).
    Always keeps the first row as the baseline state. Ignores heating_on and updated_at.
    Returns (scanned_count, kept_count, deleted_count).
    """
    cols = set(_table_columns(conn, "heating_branch_history"))
    if not cols:
        print(msg("table_missing", table="heating_branch_history"))
        return 0, 0, 0
    if "active_branches" not in cols:
        raise RuntimeError(
            msg("col_missing", table="heating_branch_history", col="active_branches")
        )

    rows = conn.execute(
        "SELECT id, active_branches FROM heating_branch_history ORDER BY id ASC;"
    ).fetchall()
    total_scanned = len(rows)
    if total_scanned == 0:
        print(msg("branch_history_empty"))
        return 0, 0, 0

    prev_state: Optional[FrozenSet[int]] = None
    deletes: List[Tuple[int]] = []
    kept = 0

    for row in rows:
        row_id = int(row[0])
        state = _parse_active_branches(row[1])
        if prev_state is None or state != prev_state:
            prev_state = state
            kept += 1
        else:
            deletes.append((row_id,))

    for chunk in _chunks(deletes):
        conn.executemany(
            "DELETE FROM heating_branch_history WHERE id = ?;", chunk
        )

    print(
        msg(
            "branch_history_done",
            scanned=total_scanned,
            kept=kept,
            deleted=len(deletes),
        )
    )
    return total_scanned, kept, len(deletes)


def main(force: bool = False) -> int:
    if not force and not SCRIPT_ENABLED:
        print(msg("disabled"))
        return 0

    print("=" * 80)
    print(f" {msg('banner_start')}")
    print("=" * 80)

    if not settings.db_path.is_file():
        print(msg("db_missing", db=settings.db_path))
        return 1

    try:
        with get_db_connection() as conn:
            populate_gas_sensor_ids(conn)
            deduplicate_heating_branch_history(conn)
    except Exception as exc:
        log.error("script_run.py failed: %s", exc, exc_info=True)
        print(msg("fatal_error", error=exc))
        raise

    print("=" * 80)
    print(f" {msg('banner_end')}")
    print("=" * 80)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
