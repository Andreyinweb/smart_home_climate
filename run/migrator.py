# run/migrator.py
"""
Database migration module (run from the project root, uses paths and language settings from run/run_program.py).

Collects SQLite backups from BACKUP and optional BACKUP_LIST, copies missing configuration tables from the
newest backup, ensures dynamic sensor columns exist in table_sensor_data, and chronologically merges sensor
history and dependent tables without performing any calculations.

Messages are printed in the language from APP_LANGUAGE (ru, uk, de, en) detected by run_program.py.
Nothing is printed on import.

Модуль міграції бази даних (запускається з кореня проєкту, використовує шляхи та налаштування мови з
run/run_program.py).

Збирає резервні копії SQLite з BACKUP та необовʼязкового BACKUP_LIST, копіює відсутні таблиці налаштувань
з найсвіжішої копії, додає відсутні стовпці датчиків у table_sensor_data та хронологічно обʼєднує історію
показань і залежні таблиці без виконання будь-яких розрахунків.

Повідомлення виводяться мовою зі змінної APP_LANGUAGE (ru, uk, de, en), визначеною в run_program.py.
При імпорті нічого не виводиться.
"""

import ast
import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import run_program


####################################### Language / Мова #######################################

CURRENT_LANGUAGE = run_program.CURRENT_LANGUAGE
DEFAULT_LANGUAGE = run_program.DEFAULT_LANGUAGE

# Message texts. The placeholders in braces are filled by t(). A missing key falls back to English.
# Тексти повідомлень. Плейсхолдери у фігурних дужках підставляє t(). Відсутній ключ береться з англійської.
MESSAGES = {
    "en": {
        "banner_start": "STARTING DATA MIGRATION AND MERGE PROCESS",
        "banner_end": "MIGRATION COMPLETED SUCCESSFULLY",
        "backup_source_missing": "[Warning] Backup source not found, skipped: {source}",
        "backup_list_extra": "[Info] BACKUP_LIST: extra sources: {count}",
        "no_backup_files": "[Info] No backup files found to migrate.",
        "backups_found": "[Info] Backup files found: {count}",
        "tables_to_migrate": "[Info] Dependent history tables for chronological migration ({count}): {tables}",
        "ts_map_ready": "[Info] Cache timestamp -> ID built ({count} entries).",
        "db_critical_error": "[Critical error] Failed to connect to the target database: {error}",
        "table_info_error": "[Error] Failed to read schema of table {table}: {error}",
        "existing_dates_error": "[Error] Failed to read existing timestamps from {table}: {error}",
        "existing_ids_error": "[Error] Failed to read existing IDs from {table}: {error}",
        "ts_map_error": "[Error] Failed to build timestamp -> id map: {error}",
        "config_section": "\n--- [Configuration tables] Checking and copying settings ---",
        "config_table_missing": "[Skip] Table {table} is missing in the target database.",
        "config_count_error": "[Error] Failed to count rows in target table {table}: {error}",
        "config_table_not_empty": "[Skip] Table {table} already has records ({count}). Copying not required.",
        "config_copied": "  [+] {table}: copied {count} records from the newest backup {file}.",
        "config_read_error": "  [Error] Reading table {table} from backup {file}: {error}",
        "config_no_data": "  [-] {table}: target table is empty, no suitable data found in backups.",
        "primary_section": "\n--- [Primary table] Migration: {table} ---",
        "primary_table_missing": "[Skip] Table {table} is missing in the target database.",
        "primary_no_timestamp": "[Warning] Column '{col}' not found in {table}.",
        "primary_existing": "[Info] Existing records in target {table}: {count}",
        "primary_column_added": "  [+] {table}: added missing sensor column '{column}' ({col_type}).",
        "primary_file_added": "  [+] {file}: added {count} new records.",
        "primary_file_error": "  [Error] Reading/writing file {file}: {error}",
        "primary_summary": "[Summary for {table}] Inserted: {inserted}, Skipped duplicates: {skipped}",
        "dependent_section": "\n--- [Dependent table] Migration: {table} ---",
        "dependent_table_missing": "[Skip] Table {table} is missing in the target database.",
        "dependent_no_id_or_ts": "[Skip] Table {table} has neither '{col}' nor 'id' link.",
        "dependent_existing": "[Info] Existing records in {table}: {count}",
        "dependent_file_added": "  [+] {file}: added {count} new records.",
        "dependent_file_error": "  [Error] Reading/writing file {file}: {error}",
        "dependent_summary": "[Summary for {table}] Inserted: {inserted}, Skipped duplicates/unmatched ID: {skipped}",
        "stats_section": "\n--- [Period link stats] Migration: {table} ---",
        "stats_table_missing": "[Skip] Table {table} is missing in the target database.",
        "stats_no_links": "[Skip] Table sensor_links is empty in the target database; cannot link {table}.",
        "stats_existing": "[Info] Existing records in {table}: {count}",
        "stats_file_added": "  [+] {file}: added {count} new records.",
        "stats_file_error": "  [Error] Reading/writing file {file}: {error}",
        "stats_summary": "[Summary for {table}] Inserted: {inserted}, Skipped duplicates/unmatched links or periods: {skipped}",
    },
    "ru": {
        "banner_start": "ЗАПУСК ПРОЦЕССА МИГРАЦИИ И ОБЪЕДИНЕНИЯ ДАННЫХ",
        "banner_end": "МИГРАЦИЯ УСПЕШНО ЗАВЕРШЕНА",
        "backup_source_missing": "[Предупреждение] Источник бэкапов не найден, пропущен: {source}",
        "backup_list_extra": "[Инфо] BACKUP_LIST: дополнительных источников: {count}",
        "no_backup_files": "[Инфо] В директории резервных копий нет файлов для миграции.",
        "backups_found": "[Инфо] Найдено файлов резервных копий: {count}",
        "tables_to_migrate": "[Инфо] Зависимые таблицы истории для хронологической миграции ({count}): {tables}",
        "ts_map_ready": "[Инфо] Кэш timestamp -> ID сформирован ({count} записей в карте).",
        "db_critical_error": "[Критическая ошибка] Ошибка подключения к основной базе данных: {error}",
        "table_info_error": "[Ошибка] Не удалось получить структуру таблицы {table}: {error}",
        "existing_dates_error": "[Ошибка] Не удалось получить существующие даты из {table}: {error}",
        "existing_ids_error": "[Ошибка] Не удалось получить существующие ID из {table}: {error}",
        "ts_map_error": "[Ошибка] Не удалось построить карту timestamp -> id: {error}",
        "config_section": "\n--- [Конфигурационные таблицы] Проверка и копирование настроек ---",
        "config_table_missing": "[Пропуск] Таблица {table} отсутствует в целевой БД.",
        "config_count_error": "[Ошибка] Не удалось проверить количество записей в целевой таблице {table}: {error}",
        "config_table_not_empty": "[Пропуск] Таблица {table} уже содержит записи ({count} шт.). Копирование не требуется.",
        "config_copied": "  [+] {table}: скопировано {count} записей из самого свежего бэкапа {file}.",
        "config_read_error": "  [Ошибка] Чтение таблицы {table} из бэкапа {file}: {error}",
        "config_no_data": "  [-] {table}: целевая таблица пуста, но подходящих данных в бэкапах не найдено.",
        "primary_section": "\n--- [Главная таблица] Миграция: {table} ---",
        "primary_table_missing": "[Пропуск] Таблица {table} отсутствует в целевой БД.",
        "primary_no_timestamp": "[Предупреждение] Колонка '{col}' не найдена в {table}.",
        "primary_existing": "[Инфо] Существующих записей в основной БД ({table}): {count}",
        "primary_column_added": "  [+] {table}: добавлена недостающая колонка датчика '{column}' ({col_type}).",
        "primary_file_added": "  [+] {file}: добавлено {count} новых записей.",
        "primary_file_error": "  [Ошибка] Чтение/запись файла {file}: {error}",
        "primary_summary": "[Итог для {table}] Добавлено: {inserted}, Пропущено дубликатов: {skipped}",
        "dependent_section": "\n--- [Зависимая таблица] Миграция: {table} ---",
        "dependent_table_missing": "[Пропуск] Таблица {table} отсутствует в целевой БД.",
        "dependent_no_id_or_ts": "[Пропуск] В таблице {table} отсутствуют и '{col}', и связь по 'id'.",
        "dependent_existing": "[Инфо] Существующих записей в {table}: {count}",
        "dependent_file_added": "  [+] {file}: добавлено {count} новых записей.",
        "dependent_file_error": "  [Ошибка] Чтение/запись файла {file}: {error}",
        "dependent_summary": "[Итог для {table}] Добавлено: {inserted}, Пропущено дубликатов/без ID: {skipped}",
        "stats_section": "\n--- [Статистика связей по периодам] Миграция: {table} ---",
        "stats_table_missing": "[Пропуск] Таблица {table} отсутствует в целевой БД.",
        "stats_no_links": "[Пропуск] Таблица sensor_links в целевой БД пуста; перенос {table} невозможен.",
        "stats_existing": "[Инфо] Существующих записей в {table}: {count}",
        "stats_file_added": "  [+] {file}: добавлено {count} новых записей.",
        "stats_file_error": "  [Ошибка] Чтение/запись файла {file}: {error}",
        "stats_summary": "[Итог для {table}] Добавлено: {inserted}, Пропущено дубликатов/без связи или периода: {skipped}",
    },
    "uk": {
        "banner_start": "ЗАПУСК ПРОЦЕСУ МІГРАЦІЇ ТА ОБʼЄДНАННЯ ДАНИХ",
        "banner_end": "МІГРАЦІЮ УСПІШНО ЗАВЕРШЕНО",
        "backup_source_missing": "[Попередження] Джерело резервних копій не знайдено, пропущено: {source}",
        "backup_list_extra": "[Інфо] BACKUP_LIST: додаткових джерел: {count}",
        "no_backup_files": "[Інфо] У каталозі резервних копій немає файлів для міграції.",
        "backups_found": "[Інфо] Знайдено файлів резервних копій: {count}",
        "tables_to_migrate": "[Інфо] Залежні таблиці історії для хронологічної міграції ({count}): {tables}",
        "ts_map_ready": "[Інфо] Кеш timestamp -> ID сформовано ({count} записів у мапі).",
        "db_critical_error": "[Критична помилка] Помилка підключення до основної бази даних: {error}",
        "table_info_error": "[Помилка] Не вдалося отримати структуру таблиці {table}: {error}",
        "existing_dates_error": "[Помилка] Не вдалося отримати наявні дати з {table}: {error}",
        "existing_ids_error": "[Помилка] Не вдалося отримати наявні ID з {table}: {error}",
        "ts_map_error": "[Помилка] Не вдалося побудувати мапу timestamp -> id: {error}",
        "config_section": "\n--- [Конфігураційні таблиці] Перевірка та копіювання налаштувань ---",
        "config_table_missing": "[Пропуск] Таблиця {table} відсутня в цільовій БД.",
        "config_count_error": "[Помилка] Не вдалося перевірити кількість записів у цільовій таблиці {table}: {error}",
        "config_table_not_empty": "[Пропуск] Таблиця {table} уже містить записи ({count} шт.). Копіювання не потрібне.",
        "config_copied": "  [+] {table}: скопійовано {count} записів із найсвіжішої копії {file}.",
        "config_read_error": "  [Помилка] Читання таблиці {table} з копії {file}: {error}",
        "config_no_data": "  [-] {table}: цільова таблиця порожня, але відповідних даних у копіях не знайдено.",
        "primary_section": "\n--- [Головна таблиця] Міграція: {table} ---",
        "primary_table_missing": "[Пропуск] Таблиця {table} відсутня в цільовій БД.",
        "primary_no_timestamp": "[Попередження] Стовпець '{col}' не знайдено в {table}.",
        "primary_existing": "[Інфо] Наявних записів в основній БД ({table}): {count}",
        "primary_column_added": "  [+] {table}: додано відсутній стовпець датчика '{column}' ({col_type}).",
        "primary_file_added": "  [+] {file}: додано {count} нових записів.",
        "primary_file_error": "  [Помилка] Читання/запис файлу {file}: {error}",
        "primary_summary": "[Підсумок для {table}] Додано: {inserted}, Пропущено дублікатів: {skipped}",
        "dependent_section": "\n--- [Залежна таблиця] Міграція: {table} ---",
        "dependent_table_missing": "[Пропуск] Таблиця {table} відсутня в цільовій БД.",
        "dependent_no_id_or_ts": "[Пропуск] У таблиці {table} відсутні і '{col}', і звʼязок за 'id'.",
        "dependent_existing": "[Інфо] Наявних записів у {table}: {count}",
        "dependent_file_added": "  [+] {file}: додано {count} нових записів.",
        "dependent_file_error": "  [Помилка] Читання/запис файлу {file}: {error}",
        "dependent_summary": "[Підсумок для {table}] Додано: {inserted}, Пропущено дублікатів/без ID: {skipped}",
        "stats_section": "\n--- [Статистика звʼязків за періодами] Міграція: {table} ---",
        "stats_table_missing": "[Пропуск] Таблиця {table} відсутня в цільовій БД.",
        "stats_no_links": "[Пропуск] Таблиця sensor_links у цільовій БД порожня; перенесення {table} неможливе.",
        "stats_existing": "[Інфо] Наявних записів у {table}: {count}",
        "stats_file_added": "  [+] {file}: додано {count} нових записів.",
        "stats_file_error": "  [Помилка] Читання/запис файлу {file}: {error}",
        "stats_summary": "[Підсумок для {table}] Додано: {inserted}, Пропущено дублікатів/без звʼязку чи періоду: {skipped}",
    },
    "de": {
        "banner_start": "START DES DATENMIGRATIONS- UND ZUSAMMENFÜHRUNGSPROZESSES",
        "banner_end": "MIGRATION ERFOLGREICH ABGESCHLOSSEN",
        "backup_source_missing": "[Warnung] Sicherungsquelle nicht gefunden, übersprungen: {source}",
        "backup_list_extra": "[Info] BACKUP_LIST: zusätzliche Quellen: {count}",
        "no_backup_files": "[Info] Keine Sicherungsdateien für die Migration gefunden.",
        "backups_found": "[Info] Gefundene Sicherungsdateien: {count}",
        "tables_to_migrate": "[Info] Abhängige Verlaufstabellen für chronologische Migration ({count}): {tables}",
        "ts_map_ready": "[Info] Cache timestamp -> ID erstellt ({count} Einträge).",
        "db_critical_error": "[Kritischer Fehler] Verbindung zur Zieldatenbank fehlgeschlagen: {error}",
        "table_info_error": "[Fehler] Struktur der Tabelle {table} konnte nicht gelesen werden: {error}",
        "existing_dates_error": "[Fehler] Vorhandene Zeitstempel aus {table} konnten nicht gelesen werden: {error}",
        "existing_ids_error": "[Fehler] Vorhandene IDs aus {table} konnten nicht gelesen werden: {error}",
        "ts_map_error": "[Fehler] Karte timestamp -> id konnte nicht erstellt werden: {error}",
        "config_section": "\n--- [Konfigurationstabellen] Prüfung und Kopieren der Einstellungen ---",
        "config_table_missing": "[Übersprungen] Tabelle {table} fehlt in der Zieldatenbank.",
        "config_count_error": "[Fehler] Zeilenanzahl in Zieltabelle {table} konnte nicht geprüft werden: {error}",
        "config_table_not_empty": "[Übersprungen] Tabelle {table} enthält bereits Einträge ({count}). Kopieren nicht erforderlich.",
        "config_copied": "  [+] {table}: {count} Einträge aus der neuesten Sicherung {file} kopiert.",
        "config_read_error": "  [Fehler] Lesen der Tabelle {table} aus Sicherung {file}: {error}",
        "config_no_data": "  [-] {table}: Zieltabelle ist leer, keine passenden Daten in Sicherungen gefunden.",
        "primary_section": "\n--- [Haupttabelle] Migration: {table} ---",
        "primary_table_missing": "[Übersprungen] Tabelle {table} fehlt in der Zieldatenbank.",
        "primary_no_timestamp": "[Warnung] Spalte '{col}' in {table} nicht gefunden.",
        "primary_existing": "[Info] Vorhandene Einträge in Zieltabelle {table}: {count}",
        "primary_column_added": "  [+] {table}: fehlende Sensorspalte '{column}' ({col_type}) hinzugefügt.",
        "primary_file_added": "  [+] {file}: {count} neue Einträge hinzugefügt.",
        "primary_file_error": "  [Fehler] Lesen/Schreiben der Datei {file}: {error}",
        "primary_summary": "[Ergebnis für {table}] Hinzugefügt: {inserted}, Duplikate übersprungen: {skipped}",
        "dependent_section": "\n--- [Abhängige Tabelle] Migration: {table} ---",
        "dependent_table_missing": "[Übersprungen] Tabelle {table} fehlt in der Zieldatenbank.",
        "dependent_no_id_or_ts": "[Übersprungen] Tabelle {table} hat weder '{col}' noch eine 'id'-Verknüpfung.",
        "dependent_existing": "[Info] Vorhandene Einträge in {table}: {count}",
        "dependent_file_added": "  [+] {file}: {count} neue Einträge hinzugefügt.",
        "dependent_file_error": "  [Fehler] Lesen/Schreiben der Datei {file}: {error}",
        "dependent_summary": "[Ergebnis für {table}] Hinzugefügt: {inserted}, Duplikate/ohne ID übersprungen: {skipped}",
        "stats_section": "\n--- [Perioden-Verknüpfungsstatistik] Migration: {table} ---",
        "stats_table_missing": "[Übersprungen] Tabelle {table} fehlt in der Zieldatenbank.",
        "stats_no_links": "[Übersprungen] Tabelle sensor_links in der Zieldatenbank ist leer; {table} kann nicht verknüpft werden.",
        "stats_existing": "[Info] Vorhandene Einträge in {table}: {count}",
        "stats_file_added": "  [+] {file}: {count} neue Einträge hinzugefügt.",
        "stats_file_error": "  [Fehler] Lesen/Schreiben der Datei {file}: {error}",
        "stats_summary": "[Ergebnis für {table}] Hinzugefügt: {inserted}, Duplikate/ohne Verknüpfung oder Periode übersprungen: {skipped}",
    },
}


def t(key: str, **params) -> str:
    """
    Message text in the current language with the parameters filled in (fallback: English, then the key).

    Текст повідомлення поточною мовою з підставленими параметрами (запасний варіант: англійська, потім ключ).
    """
    template = MESSAGES.get(CURRENT_LANGUAGE, {}).get(key) or MESSAGES[DEFAULT_LANGUAGE].get(key, key)
    return template.format(**params)


################################## Table groups / Групи таблиць ##################################

# Configuration and directory tables copied from the newest non-empty backup only when target is empty.
# Order matters: name_sensor must be copied before sensor_links.
# Конфігураційні та довідникові таблиці, що копіюються з найсвіжішої непорожньої копії лише за умови,
# якщо цільова таблиця порожня. Порядок важливий: name_sensor має копіюватися перед sensor_links.
COPYING_TABLES: Tuple[str, ...] = (
    "settings_table",
    "name_sensor",
    "sensor_links",
    "relay_table",
    "heating_table",
    "programmer_const",
    "programmer_temporarily",
    "programmer_week",
    "programmer_humidity_const",
)

# Tables handled outside generic dependent-table chronological migration.
# Таблиці, що не беруть участі у загальній хронологічній міграції залежних таблиць.
NOT_MIGRATE_TABLES: Set[str] = {
    "table_sensor_data",
    "period_link_stats",
    "sqlite_sequence",
    *COPYING_TABLES,
}

# Pattern and SQL types for dynamic sensor columns in table_sensor_data.
# Шаблон та SQL-типи для динамічних стовпців датчиків у table_sensor_data.
SENSOR_COLUMN_PATTERN = re.compile(r"^(temp|humi|a_humi|dp|voltage|sensor_or_calc)_(\d+)$")
SENSOR_COLUMN_TYPES: Dict[str, str] = {
    "temp": "REAL",
    "humi": "REAL",
    "a_humi": "REAL",
    "dp": "REAL",
    "voltage": "REAL",
    "sensor_or_calc": "BOOLEAN",
}

_TS_IN_NAME = re.compile(r"_(\d{8})_(\d{6})$")


# # ==================== BEGIN LEGACY 3.x -> 4.0 MIGRATION CHECK ====================
# # Временная проверка имени файла резервной копии для старых БД (< 4.x или без числа в начале).
# # Чтобы в дальнейшем полностью убрать поддержку 3.x:
# #   1) удалите этот блок (от BEGIN до END),
# #   2) удалите блок LEGACY 3.x -> 4.0 MIGRATION SWITCH внутри main(),
# #   3) удалите файл run/migrator_3_to_4.py.
# _LEGACY_LEADING_INT = re.compile(r"^(\d+)")


# def is_legacy_v3_filename(filename: str) -> bool:
#     """True, если имя файла начинается не с числа или первое число меньше 4."""
#     match = _LEGACY_LEADING_INT.match(filename)
#     if not match:
#         return True
#     return int(match.group(1)) < 4


# def _load_legacy_v3_migrator():
#     """Импортирует автономный мигратор 3.x -> 4.0 (run/migrator_3_to_4.py)."""
#     try:
#         import migrator_3_to_4
#         return migrator_3_to_4
#     except ImportError:
#         from run import migrator_3_to_4
#         return migrator_3_to_4
# # ===================== END LEGACY 3.x -> 4.0 MIGRATION CHECK =====================


################################## Functions / Функції ##################################


def get_db_connection(path_db: str | Path, read_only: bool = False) -> sqlite3.Connection:
    """
    Create and return a SQLite connection with foreign keys enabled.
    read_only=True opens an existing database strictly for reading.

    Створює та повертає підключення до бази даних SQLite з увімкненою підтримкою Foreign Keys.
    read_only=True відкриває наявну базу даних лише для читання.
    """
    if read_only:
        conn = sqlite3.connect(f"{Path(path_db).resolve().as_uri()}?mode=ro", uri=True)
    else:
        conn = sqlite3.connect(path_db)
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def open_db(path_db: str | Path, read_only: bool = False):
    """
    Context manager: commit on success, rollback on error, and always close the connection.

    Контекстний менеджер: коміт при успіху, відкат при помилці та обовʼязкове закриття зʼєднання.
    """
    conn = get_db_connection(path_db, read_only=read_only)
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def parse_backup_list(raw: Optional[str]) -> List[Path]:
    """
    Parse the optional BACKUP_LIST environment variable (Python list, JSON array, or comma-separated).

    Розбирає необовʼязкову змінну BACKUP_LIST (список Python, масив JSON або рядок через кому).
    """
    if not raw or not raw.strip():
        return []
    raw = raw.strip()

    items: Optional[list] = None
    if raw.startswith("["):
        for parser in (ast.literal_eval, json.loads):
            try:
                value = parser(raw)
            except (ValueError, SyntaxError):
                continue
            if isinstance(value, (list, tuple)):
                items = list(value)
                break
    if items is None:
        items = raw.strip("[]").split(",")

    result: List[Path] = []
    for item in items:
        text = str(item).strip().strip("'\"").strip()
        if text:
            result.append(Path(text).expanduser())
    return result


def backup_sort_key(path: Path):
    """
    Freshness sort key: timestamp from backup filename (_YYYYMMDD_HHMMSS), otherwise file mtime.

    Ключ свіжості файлу: час із імені копії (_YYYYMMDD_HHMMSS), інакше час модифікації файлу.
    """
    match = _TS_IN_NAME.search(path.stem)
    if match:
        try:
            return (
                datetime.strptime(match.group(1) + match.group(2), "%Y%m%d%H%M%S"),
                path.name,
            )
        except ValueError:
            pass
    try:
        return datetime.fromtimestamp(path.stat().st_mtime), path.name
    except OSError:
        return datetime.min, path.name


def collect_backup_files(sources: List[Path], target_db: str | Path) -> List[Path]:
    """
    Collect database files from folders and/or file paths, excluding target_db and duplicates,
    sorted from oldest to newest.

    Збирає файли БД із папок та/або окремих файлів, виключаючи цільову БД і дублікати,
    відсортовані від старіших до новіших.
    """
    try:
        target = Path(target_db).resolve()
    except OSError:
        target = Path(target_db)

    found: Dict[Path, Path] = {}
    for source in sources:
        if not source.exists():
            print(t("backup_source_missing", source=source))
            continue
        if source.is_file():
            candidates = [source]
        else:
            candidates = [
                f
                for f in sorted(source.iterdir())
                if f.is_file() and f.suffix in (".sqlite3", ".db")
            ]
        for file in candidates:
            real = file.resolve()
            if real == target or real in found:
                continue
            found[real] = file
    return sorted(found.values(), key=backup_sort_key)


def get_table_columns(conn: sqlite3.Connection, table_name: str) -> List[str]:
    """
    Return the list of column names for the given table.

    Повертає список імен усіх стовпців указаної таблиці.
    """
    try:
        cursor = conn.cursor()
        cursor.execute(f"PRAGMA table_info('{table_name}');")
        return [row[1] for row in cursor.fetchall()]
    except sqlite3.Error as e:
        print(t("table_info_error", table=table_name, error=e))
        return []


def ensure_sensor_columns(
    target_conn: sqlite3.Connection,
    backup_conn: sqlite3.Connection,
    table_name: str = "table_sensor_data",
) -> List[str]:
    """
    Create missing dynamic sensor columns (<metric>_<id>) in target table_sensor_data before copying rows.
    Returns the updated list of target columns.

    Додає відсутні динамічні стовпці датчиків (<metric>_<id>) у цільову table_sensor_data перед перенесенням
    рядків. Повертає оновлений список стовпців цільової таблиці.
    """
    target_columns = get_table_columns(target_conn, table_name)
    backup_columns = get_table_columns(backup_conn, table_name)
    existing = set(target_columns)

    added = False
    for col in backup_columns:
        if col in existing:
            continue
        match = SENSOR_COLUMN_PATTERN.match(col)
        if not match:
            continue
        col_type = SENSOR_COLUMN_TYPES[match.group(1)]
        target_conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {col} {col_type};")
        existing.add(col)
        target_columns.append(col)
        added = True
        print(t("primary_column_added", table=table_name, column=col, col_type=col_type))

    if added:
        target_conn.commit()
    return target_columns


def get_existing_dates(
    conn: sqlite3.Connection, table_name: str, date_col: str = "timestamp"
) -> Set[Any]:
    """
    Extract all existing timestamp values from the target table for O(1) duplicate checks.

    Витягує всі наявні значення дати/часу з цільової таблиці для перевірки дублікатів за O(1).
    """
    try:
        cursor = conn.cursor()
        cursor.execute(f"SELECT {date_col} FROM {table_name} WHERE {date_col} IS NOT NULL")
        return {row[0] for row in cursor.fetchall()}
    except sqlite3.Error as e:
        print(t("existing_dates_error", table=table_name, error=e))
        return set()


def get_existing_ids(conn: sqlite3.Connection, table_name: str) -> Set[int]:
    """
    Extract all existing row IDs from a dependent table that does not store a timestamp column.

    Витягує всі наявні ідентифікатори рядків із залежної таблиці, яка не зберігає стовпець timestamp.
    """
    try:
        cursor = conn.cursor()
        cursor.execute(f"SELECT id FROM {table_name} WHERE id IS NOT NULL")
        return {row[0] for row in cursor.fetchall()}
    except sqlite3.Error as e:
        print(t("existing_ids_error", table=table_name, error=e))
        return set()


def get_timestamp_to_id_map(conn: sqlite3.Connection) -> Dict[str, int]:
    """
    Build a timestamp -> id mapping from the primary table table_sensor_data.

    Будує словник відповідностей timestamp -> id на основі головної таблиці table_sensor_data.
    """
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT timestamp, id FROM table_sensor_data WHERE timestamp IS NOT NULL"
        )
        return {row[0]: row[1] for row in cursor.fetchall()}
    except sqlite3.Error as e:
        print(t("ts_map_error", error=e))
        return {}


def copy_latest_config_tables(
    target_conn: sqlite3.Connection,
    backup_files: List[Path],
    copy_tables: Tuple[str, ...],
) -> None:
    """
    Copy configuration and directory tables from the newest non-empty backup if empty in the target DB.

    Копіює конфігураційні та довідникові таблиці з найсвіжішої непорожньої копії, якщо в цільовій БД
    вони порожні.
    """
    print(t("config_section"))

    sorted_backups = sorted(backup_files, key=backup_sort_key, reverse=True)
    cursor = target_conn.cursor()

    for table_name in copy_tables:
        target_columns = get_table_columns(target_conn, table_name)
        if not target_columns:
            print(t("config_table_missing", table=table_name))
            continue

        try:
            cursor.execute(f"SELECT COUNT(*) FROM {table_name};")
            target_count = cursor.fetchone()[0]
        except sqlite3.Error as e:
            print(t("config_count_error", table=table_name, error=e))
            continue

        if target_count > 0:
            print(t("config_table_not_empty", table=table_name, count=target_count))
            continue

        copied = False
        for backup_path in sorted_backups:
            try:
                with open_db(backup_path, read_only=True) as backup_conn:
                    backup_columns = get_table_columns(backup_conn, table_name)
                    if not backup_columns:
                        continue

                    b_cursor = backup_conn.cursor()
                    b_cursor.execute(f"SELECT COUNT(*) FROM {table_name};")
                    backup_count = b_cursor.fetchone()[0]
                    if backup_count == 0:
                        continue

                    common_columns = [
                        col for col in target_columns if col in backup_columns
                    ]
                    if not common_columns:
                        continue

                    cols_str = ", ".join(common_columns)
                    placeholders = ", ".join(["?"] * len(common_columns))

                    b_cursor.execute(f"SELECT {cols_str} FROM {table_name};")
                    rows = b_cursor.fetchall()

                    if rows:
                        insert_query = (
                            f"INSERT INTO {table_name} ({cols_str}) VALUES ({placeholders})"
                        )
                        target_conn.executemany(insert_query, [tuple(row) for row in rows])
                        target_conn.commit()
                        print(
                            t(
                                "config_copied",
                                table=table_name,
                                count=len(rows),
                                file=backup_path.name,
                            )
                        )
                        copied = True
                        break

            except sqlite3.Error as e:
                target_conn.rollback()
                print(
                    t(
                        "config_read_error",
                        table=table_name,
                        file=backup_path.name,
                        error=e,
                    )
                )

        if not copied:
            print(t("config_no_data", table=table_name))


def migrate_primary_table(
    target_conn: sqlite3.Connection,
    backup_files: List[Path],
    table_name: str = "table_sensor_data",
) -> None:
    """
    Migrate the primary sensor history table (table_sensor_data) from backups without any calculations.

    Мігрує головну таблицю показань датчиків (table_sensor_data) із резервних копій без жодних
    розрахунків.
    """
    print(t("primary_section", table=table_name))
    target_columns = get_table_columns(target_conn, table_name)
    if not target_columns:
        print(t("primary_table_missing", table=table_name))
        return

    date_col = "timestamp"
    if date_col not in target_columns:
        print(t("primary_no_timestamp", col=date_col, table=table_name))
        return

    existing_dates = get_existing_dates(target_conn, table_name, date_col)
    print(t("primary_existing", table=table_name, count=len(existing_dates)))

    total_inserted = 0
    total_skipped = 0

    for backup_path in backup_files:
        try:
            with open_db(backup_path, read_only=True) as backup_conn:
                backup_columns = get_table_columns(backup_conn, table_name)
                if not backup_columns or date_col not in backup_columns:
                    continue

                target_columns = ensure_sensor_columns(
                    target_conn, backup_conn, table_name
                )

                common_columns = [
                    col
                    for col in target_columns
                    if col in backup_columns and col.lower() != "id"
                ]
                if not common_columns:
                    continue

                cols_str = ", ".join(common_columns)
                placeholders = ", ".join(["?"] * len(common_columns))

                query = (
                    f"SELECT {cols_str} FROM {table_name} "
                    f"WHERE {date_col} IS NOT NULL ORDER BY {date_col} ASC"
                )
                cursor = backup_conn.cursor()
                cursor.execute(query)
                rows = cursor.fetchall()

                rows_to_insert = []
                for row in rows:
                    row_dict = dict(row)
                    row_date = row_dict[date_col]

                    if row_date in existing_dates:
                        total_skipped += 1
                    else:
                        rows_to_insert.append(
                            tuple(row_dict.get(col) for col in common_columns)
                        )
                        existing_dates.add(row_date)

                if rows_to_insert:
                    insert_query = (
                        f"INSERT INTO {table_name} ({cols_str}) VALUES ({placeholders})"
                    )
                    target_conn.executemany(insert_query, rows_to_insert)
                    target_conn.commit()
                    inserted_count = len(rows_to_insert)
                    total_inserted += inserted_count
                    print(
                        t(
                            "primary_file_added",
                            file=backup_path.name,
                            count=inserted_count,
                        )
                    )

        except sqlite3.Error as e:
            target_conn.rollback()
            print(t("primary_file_error", file=backup_path.name, error=e))

    print(
        t(
            "primary_summary",
            table=table_name,
            inserted=total_inserted,
            skipped=total_skipped,
        )
    )


def migrate_dependent_table(
    target_conn: sqlite3.Connection,
    backup_files: List[Path],
    table_name: str,
    ts_to_id: Dict[str, int],
) -> None:
    """
    Migrate dependent history tables linked to table_sensor_data by id.
    Supports both tables with a timestamp column (gas_table, weather_site_table) and tables without
    timestamp (ventilation_table, history_of_heating), resolving timestamps via JOIN with backup's
    table_sensor_data.

    Мігрує залежні таблиці історії, повʼязані з table_sensor_data за id.
    Підтримує як таблиці зі стовпцем timestamp (gas_table, weather_site_table), так і таблиці без
    timestamp (ventilation_table, history_of_heating), отримуючи час через JOIN із table_sensor_data
    у резервній копії.
    """
    print(t("dependent_section", table=table_name))
    target_columns = get_table_columns(target_conn, table_name)
    if not target_columns:
        print(t("dependent_table_missing", table=table_name))
        return

    date_col = "timestamp"
    has_target_ts = date_col in target_columns
    has_id_col = "id" in target_columns

    if not has_target_ts and not has_id_col:
        print(t("dependent_no_id_or_ts", table=table_name, col=date_col))
        return

    existing_dates = (
        get_existing_dates(target_conn, table_name, date_col) if has_target_ts else set()
    )
    existing_ids = get_existing_ids(target_conn, table_name) if has_id_col else set()
    existing_count = len(existing_dates) if has_target_ts else len(existing_ids)
    print(t("dependent_existing", table=table_name, count=existing_count))

    total_inserted = 0
    total_skipped = 0

    for backup_path in backup_files:
        try:
            with open_db(backup_path, read_only=True) as backup_conn:
                backup_columns = get_table_columns(backup_conn, table_name)
                if not backup_columns:
                    continue

                has_backup_ts = date_col in backup_columns
                has_backup_id = "id" in backup_columns
                backup_sensor_cols = (
                    get_table_columns(backup_conn, "table_sensor_data")
                    if not has_backup_ts
                    else []
                )
                can_join_sensor = has_backup_id and date_col in backup_sensor_cols

                if not has_backup_ts and not can_join_sensor:
                    continue

                common_non_id = [
                    col
                    for col in target_columns
                    if col in backup_columns and col.lower() != "id"
                ]
                if not common_non_id:
                    continue

                insert_columns = ["id"] + common_non_id if has_id_col else common_non_id
                select_prefixed = ", ".join(f"tbl.{col}" for col in common_non_id)
                insert_cols_str = ", ".join(insert_columns)
                placeholders = ", ".join(["?"] * len(insert_columns))

                if has_backup_ts:
                    query = (
                        f"SELECT tbl.{date_col} AS __ts__, {select_prefixed} "
                        f"FROM {table_name} AS tbl "
                        f"WHERE tbl.{date_col} IS NOT NULL "
                        f"ORDER BY tbl.{date_col} ASC"
                    )
                else:
                    query = (
                        f"SELECT tsd.{date_col} AS __ts__, {select_prefixed} "
                        f"FROM {table_name} AS tbl "
                        f"INNER JOIN table_sensor_data AS tsd ON tsd.id = tbl.id "
                        f"WHERE tsd.{date_col} IS NOT NULL "
                        f"ORDER BY tsd.{date_col} ASC"
                    )

                cursor = backup_conn.cursor()
                cursor.execute(query)
                rows = cursor.fetchall()

                rows_to_insert = []
                for row in rows:
                    row_dict = dict(row)
                    row_ts = row_dict["__ts__"]

                    if has_target_ts and row_ts in existing_dates:
                        total_skipped += 1
                        continue

                    if has_id_col:
                        row_id = ts_to_id.get(row_ts)
                        if row_id is None or row_id in existing_ids:
                            total_skipped += 1
                            continue
                        row_tuple = (row_id,) + tuple(row_dict[col] for col in common_non_id)
                        existing_ids.add(row_id)
                    else:
                        row_tuple = tuple(row_dict[col] for col in common_non_id)

                    if has_target_ts:
                        existing_dates.add(row_ts)
                    rows_to_insert.append(row_tuple)

                if rows_to_insert:
                    insert_query = (
                        f"INSERT INTO {table_name} ({insert_cols_str}) VALUES ({placeholders})"
                    )
                    target_conn.executemany(insert_query, rows_to_insert)
                    target_conn.commit()
                    inserted_count = len(rows_to_insert)
                    total_inserted += inserted_count
                    print(
                        t(
                            "dependent_file_added",
                            file=backup_path.name,
                            count=inserted_count,
                        )
                    )

        except sqlite3.Error as e:
            target_conn.rollback()
            print(t("dependent_file_error", file=backup_path.name, error=e))

    print(
        t(
            "dependent_summary",
            table=table_name,
            inserted=total_inserted,
            skipped=total_skipped,
        )
    )


def migrate_period_link_stats(
    target_conn: sqlite3.Connection,
    backup_files: List[Path],
    ts_to_id: Dict[str, int],
    table_name: str = "period_link_stats",
) -> None:
    """
    Migrate period_link_stats by resolving period_id timestamps via backup's table_sensor_data and
    matching link_id against target sensor_links. Deduplicates by (period_kind, period_id, link_id).

    Мігрує period_link_stats, отримуючи час для period_id через table_sensor_data у резервній копії та
    зіставляючи link_id із цільовою sensor_links. Дублікати відсіюються за (period_kind, period_id, link_id).
    """
    print(t("stats_section", table=table_name))
    target_columns = get_table_columns(target_conn, table_name)
    if not target_columns:
        print(t("stats_table_missing", table=table_name))
        return

    cursor = target_conn.cursor()
    target_links_by_key: Dict[Tuple[int, int, str], int] = {}
    target_link_ids: Set[int] = set()
    try:
        cursor.execute(
            "SELECT id, target_sensor_id, source_sensor_id, link_type FROM sensor_links"
        )
        for row in cursor.fetchall():
            target_link_ids.add(row[0])
            target_links_by_key[(row[1], row[2], row[3])] = row[0]
    except sqlite3.Error:
        pass

    if not target_link_ids:
        print(t("stats_no_links", table=table_name))
        return

    existing_keys: Set[Tuple[str, int, int]] = set()
    try:
        cursor.execute(
            f"SELECT period_kind, period_id, link_id FROM {table_name}"
        )
        existing_keys = {(row[0], row[1], row[2]) for row in cursor.fetchall()}
    except sqlite3.Error as e:
        print(t("existing_ids_error", table=table_name, error=e))
        return

    print(t("stats_existing", table=table_name, count=len(existing_keys)))

    total_inserted = 0
    total_skipped = 0

    for backup_path in backup_files:
        try:
            with open_db(backup_path, read_only=True) as backup_conn:
                backup_columns = get_table_columns(backup_conn, table_name)
                if not backup_columns:
                    continue

                backup_sensor_cols = get_table_columns(backup_conn, "table_sensor_data")
                if "timestamp" not in backup_sensor_cols:
                    continue

                required = {"period_kind", "period_id", "link_id"}
                if not required.issubset(backup_columns) or not required.issubset(
                    target_columns
                ):
                    continue

                # Build backup link_id -> target link_id map when sensor_links exists in backup.
                backup_link_map: Optional[Dict[int, int]] = None
                backup_link_cols = get_table_columns(backup_conn, "sensor_links")
                if {
                    "id",
                    "target_sensor_id",
                    "source_sensor_id",
                    "link_type",
                }.issubset(backup_link_cols):
                    backup_link_map = {}
                    b_cur = backup_conn.cursor()
                    b_cur.execute(
                        "SELECT id, target_sensor_id, source_sensor_id, link_type FROM sensor_links"
                    )
                    for row in b_cur.fetchall():
                        mapped = target_links_by_key.get((row[1], row[2], row[3]))
                        if mapped is not None:
                            backup_link_map[row[0]] = mapped

                common_non_id = [
                    col
                    for col in target_columns
                    if col in backup_columns and col.lower() != "id"
                ]
                select_prefixed = ", ".join(f"pls.{col}" for col in common_non_id)
                insert_cols_str = ", ".join(common_non_id)
                placeholders = ", ".join(["?"] * len(common_non_id))

                query = (
                    f"SELECT tsd.timestamp AS __ts__, {select_prefixed} "
                    f"FROM {table_name} AS pls "
                    f"INNER JOIN table_sensor_data AS tsd ON tsd.id = pls.period_id "
                    f"WHERE tsd.timestamp IS NOT NULL "
                    f"ORDER BY tsd.timestamp ASC"
                )
                b_cursor = backup_conn.cursor()
                b_cursor.execute(query)
                rows = b_cursor.fetchall()

                rows_to_insert = []
                for row in rows:
                    row_dict = dict(row)
                    new_period_id = ts_to_id.get(row_dict["__ts__"])
                    if new_period_id is None:
                        total_skipped += 1
                        continue

                    raw_link_id = row_dict["link_id"]
                    if backup_link_map is not None:
                        new_link_id = backup_link_map.get(raw_link_id)
                    else:
                        new_link_id = raw_link_id if raw_link_id in target_link_ids else None

                    if new_link_id is None:
                        total_skipped += 1
                        continue

                    unique_key = (row_dict["period_kind"], new_period_id, new_link_id)
                    if unique_key in existing_keys:
                        total_skipped += 1
                        continue

                    row_dict["period_id"] = new_period_id
                    row_dict["link_id"] = new_link_id
                    rows_to_insert.append(tuple(row_dict[col] for col in common_non_id))
                    existing_keys.add(unique_key)

                if rows_to_insert:
                    insert_query = (
                        f"INSERT INTO {table_name} ({insert_cols_str}) VALUES ({placeholders})"
                    )
                    target_conn.executemany(insert_query, rows_to_insert)
                    target_conn.commit()
                    inserted_count = len(rows_to_insert)
                    total_inserted += inserted_count
                    print(
                        t(
                            "stats_file_added",
                            file=backup_path.name,
                            count=inserted_count,
                        )
                    )

        except sqlite3.Error as e:
            target_conn.rollback()
            print(t("stats_file_error", file=backup_path.name, error=e))

    print(
        t(
            "stats_summary",
            table=table_name,
            inserted=total_inserted,
            skipped=total_skipped,
        )
    )


def main(
    not_migrate: Set[str],
    copy_tables: Tuple[str, ...],
) -> None:
    """
    Run the full migration workflow against run_program.database_file.

    Запускає повний цикл міграції для бази даних run_program.database_file.
    """
    print("=" * 80)
    print(f" {t('banner_start')}")
    print("=" * 80)

    target_db_path = run_program.database_file

    # Main BACKUP folder + optional BACKUP_LIST (directories or SQLite files).
    # Основна папка BACKUP + необовʼязковий BACKUP_LIST (папки або файли БД).
    sources = [Path(run_program.backup_dir)]
    extra_sources = parse_backup_list(os.environ.get("BACKUP_LIST"))
    if extra_sources:
        print(t("backup_list_extra", count=len(extra_sources)))
        sources.extend(extra_sources)

    backup_files = collect_backup_files(sources, target_db_path)

    if not backup_files:
        print(t("no_backup_files"))
        return

    print(t("backups_found", count=len(backup_files)))

    # # ==================== BEGIN LEGACY 3.x -> 4.0 MIGRATION SWITCH ====================
    # # Переключение на run/migrator_3_to_4.py для файлов, начинающихся с числа < 4 или не с числа.
    # # Для последующего удаления поддержки 3.x удалите этот блок, проверку выше и run/migrator_3_to_4.py.
    # legacy_files = [p for p in backup_files if is_legacy_v3_filename(p.name)]
    # if legacy_files:
    #     modern_files = [p for p in backup_files if not is_legacy_v3_filename(p.name)]
    #     legacy_migrator = _load_legacy_v3_migrator()
    #     if modern_files:
    #         with open_db(target_db_path) as target_conn:
    #             copy_latest_config_tables(target_conn, modern_files, copy_tables)
    #     legacy_migrator.migrate_v3_files(
    #         target_db_path=target_db_path,
    #         backup_files=legacy_files,
    #     )
    #     backup_files = modern_files
    #     if not backup_files:
    #         return
    # # ===================== END LEGACY 3.x -> 4.0 MIGRATION SWITCH =====================

    try:
        with open_db(target_db_path) as target_conn:
            cursor = target_conn.cursor()
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table';")
            target_tables = [row[0] for row in cursor.fetchall()]

            dependent_tables = [
                t_name
                for t_name in target_tables
                if t_name not in not_migrate
            ]
            print(
                t(
                    "tables_to_migrate",
                    count=len(dependent_tables),
                    tables=dependent_tables,
                )
            )

            # 1. Copy configuration and directory tables (name_sensor before sensor_links).
            copy_latest_config_tables(target_conn, backup_files, copy_tables)

            # 2. Migrate primary sensor history table (table_sensor_data).
            migrate_primary_table(target_conn, backup_files, "table_sensor_data")

            # 3. Build unified timestamp -> id map from target table_sensor_data.
            ts_to_id = get_timestamp_to_id_map(target_conn)
            print(t("ts_map_ready", count=len(ts_to_id)))

            # 4. Migrate dependent history tables (gas_table, ventilation_table, history_of_heating, weather_site_table).
            for table_name in dependent_tables:
                migrate_dependent_table(target_conn, backup_files, table_name, ts_to_id)

            # 5. Migrate period_link_stats linked to table_sensor_data(id) and sensor_links(id).
            migrate_period_link_stats(target_conn, backup_files, ts_to_id, "period_link_stats")

    except sqlite3.Error as e:
        print(t("db_critical_error", error=e))

    print("\n" + "=" * 80)
    print(f" {t('banner_end')}")
    print("=" * 80)


if __name__ == "__main__":
    main(NOT_MIGRATE_TABLES, COPYING_TABLES)
