# run/migrator_3_to_4.py
"""
Autonomous database migration script from schema 3.x (legacy) to schema 4.0.0.
Can be run directly from the project root (python run/migrator_3_to_4.py)
or invoked by run/migrator.py for backup filenames starting with < 4 or a non-digit.

Автономный скрипт миграции базы данных из схемы 3.x в схему 4.0.0.
Может запускаться напрямую из корня проекта (python run/migrator_3_to_4.py)
или вызываться из run/migrator.py для файлов, чьё имя начинается на число < 4 или не с числа.
"""

import ast
import json
import math
import os
import re
import sqlite3
import statistics
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

try:
    from dotenv import load_dotenv
except ImportError:
    def load_dotenv(*_args: Any, **_kwargs: Any) -> bool:
        return False


# ==============================================================================
# 1. НАСТРОЙКИ МИГРАЦИИ: ДАТЧИКИ, СВЯЗИ, СПИСОК ТАБЛИЦ И СЛОВАРЬ ПОЛЕЙ (3.x -> 4.0)
# ==============================================================================

# MAC-адреса и параметры физических датчиков для заполнения таблицы name_sensor (4.0.0).
BASEMENT_MAC: str = ""  # Подвал ; комната: Синяя; крыло: 3 ; высота: 1.7
FLOOR_MAC: str = ""     # Пол ; комната: Синяя; крыло: 3 ; высота: 0.1

# Названия уличного датчика (#1) по языку APP_LANGUAGE.
STREET_SENSOR_NAMES: Dict[str, str] = {
    "ru": "Улица",
    "uk": "Вулиця",
    "de": "Straße",
    "en": "Street",
}

# Записи для таблицы name_sensor (заполняется только если таблица в целевой БД 4.0.0 пуста).
DEFAULT_SENSORS_CONFIG: List[Dict[str, Any]] = [
    {
        "id": 1,
        "name": None,  # Подставляется автоматически по CURRENT_LANGUAGE из STREET_SENSOR_NAMES
        "mac": None,
        "room": None,
        "height": 0.0,
        "role": "monitor",
        "is_real": 0,
        "branch": 0,
        "sort_order": 1,
        "enabled": 1,
    },
    {
        "id": 2,
        "name": "Подвал",
        "mac": BASEMENT_MAC,
        "room": "Синяя",
        "height": 1.7,
        "role": "temperature_humidity",
        "is_real": 1,
        "branch": 3,
        "sort_order": 2,
        "enabled": 1,
    },
    {
        "id": 3,
        "name": "Пол",
        "mac": FLOOR_MAC,
        "room": "Синяя",
        "height": 0.1,
        "role": "monitor",
        "is_real": 1,
        "branch": 3,
        "sort_order": 3,
        "enabled": 1,
    },
]

# Связи восстановления датчиков (sensor_links), заполняются если таблица в целевой БД пуста.
# Приоритет 1: Подвал (#2) <-> Пол (#3). Приоритет 2: Подвал (#2) <- Улица (#1).
DEFAULT_SENSOR_LINKS: List[Dict[str, Any]] = [
    {
        "target_sensor_id": 2,
        "source_sensor_id": 3,
        "link_type": "fallback",
        "temp_offset": 0.0,
        "temp_gradient_per_m": 0.0,
        "ah_ratio": 1.0,
        "priority": 1,
    },
    {
        "target_sensor_id": 3,
        "source_sensor_id": 2,
        "link_type": "fallback",
        "temp_offset": 0.0,
        "temp_gradient_per_m": 0.0,
        "ah_ratio": 1.0,
        "priority": 1,
    },
    {
        "target_sensor_id": 2,
        "source_sensor_id": 1,
        "link_type": "fallback",
        "temp_offset": 0.0,
        "temp_gradient_per_m": 0.0,
        "ah_ratio": 1.0,
        "priority": 2,
    },
]

# ID датчика помещения по умолчанию в 4.0.0 (в 3.0.0 отопление/влажность опирались на basement = #2).
DEFAULT_INDOOR_SENSOR_ID: int = 2

# Список таблиц для миграции. Закомментируйте (#) любую таблицу, которую НЕ нужно переносить.
TABLES_TO_MIGRATE: List[str] = [
    # --- Справочник датчиков и связей 4.0.0 (заполняются, если целевые таблицы пусты) ---
    "name_sensor",
    "sensor_links",

    # --- Конфигурационные таблицы (копируются из самого свежего старого бэкапа, если целевая таблица пуста) ---
    "settings_table",
    "relay_table",
    "heating_table",
    "programmer_const",
    "programmer_temporarily",
    "programmer_week",

    # --- Главная таблица показаний датчиков ---
    "table_sensor_data",
    # Точки росы (dp_street / dp_basement / dp_floor) из старой api_table -> dp_1 / dp_2 / dp_3 в table_sensor_data:
    "api_table",

    # --- Зависимые таблицы истории (хронологический перенос со связью по timestamp -> table_sensor_data.id) ---
    "gas_table",
    "ventilation_table",
    "history_of_heating",
    "weather_site_table",

    # --- Статистика/коэффициенты периодов из 3.x ventilation_table и history_of_heating -> period_link_stats ---
    "period_link_stats",
]

# Словарь соответствия полей: {имя_таблицы: {старое_поле_3_0: новое_поле_4_0_или_None}}.
# Значение None означает, что поле удалено в 4.0.0 и не переносится.
# При необходимости переименовать или отключить конкретное поле — правьте словарь здесь.
TABLE_FIELD_MAPPING: Dict[str, Dict[str, Optional[str]]] = {
    "settings_table": {
        "id": "id",
        "timestamp": "timestamp",
        "mode": None,  # Удалено в 4.0.0
        "interval_seconds": "interval_seconds",
        "previous_interval_in_seconds": "previous_interval_in_seconds",
        "max_retries": "max_retries",
        "website_return_time": "website_return_time",
        "t_floor_mac_diff": None,  # Удалено в 4.0.0
        "absolute_humidity_tolerance": "absolute_humidity_tolerance",
        "minimum_humidity": "minimum_humidity",
        "target_rh": "target_rh",
        "dangerous_humidity": "dangerous_humidity",
        "price_gas": "price_gas",
        "hot_water_per_hour": "hot_water_per_hour",
        "minimum_temperature": "minimum_temperature",
        "target_temperature": "target_temperature",
        "maximum_temperature": "maximum_temperature",
        "hysteresis_temperature": "hysteresis_temperature",
        "programmer_mode": "programmer_mode",
    },
    "table_sensor_data": {
        "timestamp": "timestamp",
        # Датчик #1 — Street (Улица)
        "street_temp": "temp_1",
        "street_humi": "humi_1",
        "a_street_humi": "a_humi_1",
        "street_voltage": "voltage_1",
        "sensor_or_calc_street": "sensor_or_calc_1",
        # Датчик #2 — Basement (Подвал)
        "basement_temp": "temp_2",
        "basement_humi": "humi_2",
        "a_basement_humi": "a_humi_2",
        "basement_voltage": "voltage_2",
        "sensor_or_calc_basement": "sensor_or_calc_2",
        # Датчик #3 — Floor (Пол)
        "floor_temp": "temp_3",
        "floor_humi": "humi_3",
        "a_floor_humi": "a_humi_3",
        "floor_voltage": "voltage_3",
        "sensor_or_calc_floor": "sensor_or_calc_3",
    },
    # В 3.0.0 точки росы лежали в api_table; в 4.0.0 они перенесены в table_sensor_data (dp_1..dp_3).
    "api_table": {
        "dp_street": "dp_1",
        "dp_basement": "dp_2",
        "dp_floor": "dp_3",
    },
    "gas_table": {
        "timestamp": "timestamp",
        "start_of_month_gas_meter": "start_of_month_gas_meter",
        "gas_meter": "gas_meter",
        "gas_difference": "gas_difference",
        "average_street_temp": "average_street_temp",
        "average_basement_temp": "average_indoor_temp",  # Переименовано в 4.0.0
        "delta_T": "delta_T",
        "gas_per_hour": "gas_per_hour",
        "gas_per_month": "gas_per_month",
        "hot_water_per_month": "hot_water_per_month",
        "hot_water_per_hour": "hot_water_per_hour",
        "coefficient_gas": "coefficient_gas",
        "price_gas": "price_gas",
        "cost_of_gas": "cost_of_gas",
        "gas_forecast": "gas_forecast",
        "projected_price": "projected_price",
    },
    "ventilation_table": {
        "timestamp": None,  # В 4.0.0 колонки timestamp нет, используется только для связи по id
        "status_ventilation": "status_ventilation",
        "stop_vent_plus": "stop_vent_plus",
        "diff_before": None,  # Переносится отдельно в period_link_stats
        "diff_median": None,
        "diff_end": None,
        "real_pairs": None,
        "basement_street_start": None,
        "ah_ratio_median": None,
    },
    "history_of_heating": {
        "timestamp": None,  # В 4.0.0 колонки timestamp нет, используется только для связи по id
        "status_heating": "status_heating",
        "stop_heat_plus": "stop_heat_plus",
        "automation_start": "automation_start",
        "automation_stop": "automation_stop",
        "diff_before": None,  # Переносится отдельно в period_link_stats
        "diff_median": None,
        "diff_end": None,
        "real_pairs": None,
        "basement_street_start": None,
        "ah_ratio_median": None,
        "floor_temp_rise": None,
    },
    # Соответствие старых колонок коэффициентов (из ventilation_table / history_of_heating 3.x) -> period_link_stats (4.0.0)
    "period_link_stats": {
        "real_pairs": "real_pairs",
        "basement_street_start": "start_diff",
        "diff_before": "diff_before",
        "diff_median": "diff_median",
        "diff_end": "diff_end",
        "ah_ratio_median": "ah_ratio_median",
    },
    "weather_site_table": {
        "timestamp": "timestamp",
        "site_temp": "site_temp",
        "site_humi": "site_humi",
        "site_ah": "site_ah",
        "name_site": "name_site",
    },
    "relay_table": {
        "id": "id",
        "timestamp_start": "timestamp_start",
        "timestamp_stop": "timestamp_stop",
    },
    "heating_table": {
        "id": "id",
        "temperature_start": "temperature_start",
        "temperature_stop": "temperature_stop",
        "status_heating": "status_heating",
        "updated_at": "updated_at",
    },
    "programmer_const": {
        "id": "id",
        "const_min": "const_min",
        "const_max": "const_max",
        "updated_at": "updated_at",
    },
    "programmer_temporarily": {
        "id": "id",
        "temporarily": "temporarily",
        "temporarily_time": "temporarily_time",
        "updated_at": "updated_at",
    },
    "programmer_week": {
        "id": "id",
        "next_id": "next_id",
        "week_mode": "week_mode",
        "week_day": "week_day",
        "week_time": "week_time",
        "week_temperature": "week_temperature",
        "updated_at": "updated_at",
        "now_id": None,  # Перенесено в heating_table в 4.0.0
    },
}

# Новые поля 4.0.0, которых не было в 3.0.0 (значения по умолчанию при копировании конфигов).
CONFIG_DEFAULT_VALUES: Dict[str, Dict[str, Any]] = {
    "settings_table": {
        "humidity_programmer": 0,
    },
    "heating_table": {
        "name_id_temp": DEFAULT_INDOOR_SENSOR_ID,
        "name_id_humi": DEFAULT_INDOOR_SENSOR_ID,
    },
    "programmer_const": {
        "name_id": DEFAULT_INDOOR_SENSOR_ID,
    },
    "programmer_temporarily": {
        "name_id": DEFAULT_INDOOR_SENSOR_ID,
    },
    "programmer_week": {
        "name_id": DEFAULT_INDOOR_SENSOR_ID,
    },
}


# ==============================================================================
# 2. КОНФИГУРАЦИЯ ОКРУЖЕНИЯ И ЯЗЫКА (АВТОНОМНО, БЕЗ ЗАВИСИМОСТИ ОТ run_program)
# ==============================================================================

load_dotenv()

SUPPORTED_LANGUAGES = ("ru", "uk", "de", "en")
DEFAULT_LANGUAGE = "en"


def normalize_language(value: Any) -> str:
    code = str(value or "").split(":")[0].strip().lower()[:2]
    return code if code in SUPPORTED_LANGUAGES else DEFAULT_LANGUAGE


CURRENT_LANGUAGE = normalize_language(os.environ.get("APP_LANGUAGE", ""))

MESSAGES: Dict[str, Dict[str, str]] = {
    "en": {
        "banner_start": "STARTING LEGACY 3.x -> 4.0.0 DATABASE MIGRATION",
        "banner_end": "LEGACY 3.x -> 4.0.0 MIGRATION COMPLETED",
        "backup_source_missing": "[Warning] Backup source not found, skipped: {source}",
        "backup_list_extra": "[Info] BACKUP_LIST extra sources: {count}",
        "no_legacy_files": "[Info] No legacy (< 4.x or unversioned) backup files found.",
        "legacy_files_found": "[Info] Legacy backup files to migrate ({count}): {files}",
        "skipped_v4_files": "[Info] Skipped {count} native 4.x+ backup file(s) in standalone 3->4 mode.",
        "target_missing": "[Error] Target 4.0.0 database not found: {db}. Run run/run_program.py first.",
        "db_critical_error": "[Critical error] Failed to connect to target database: {error}",
        "table_info_error": "[Error] Failed to read schema of table {table}: {error}",
        "config_section": "\n--- [3.x -> 4.0 Config tables] ---",
        "config_table_disabled": "[Disabled] Table {table} is commented out in TABLES_TO_MIGRATE.",
        "config_table_missing": "[Skip] Table {table} is missing in target database.",
        "config_table_not_empty": "[Skip] Table {table} already has {count} record(s).",
        "config_copied": "  [+] {table}: migrated {count} record(s) from {file}.",
        "config_no_data": "  [-] {table}: no suitable source data found in legacy backups.",
        "config_read_error": "  [Error] Reading {table} from {file}: {error}",
        "heating_schedule_synced": "  [+] heating_table: synced active schedule pointers from programmer_week system row.",
        "primary_section": "\n--- [3.x -> 4.0 Primary table] {table} ---",
        "primary_disabled": "[Disabled] {table} is excluded in TABLES_TO_MIGRATE.",
        "primary_missing": "[Skip] Table {table} is missing in target database.",
        "primary_existing": "[Info] Existing records in target {table}: {count}",
        "primary_col_added": "  [+] {table}: added sensor column '{column}' ({col_type}).",
        "primary_file_added": "  [+] {file}: migrated {count} new record(s).",
        "primary_file_skip_schema": "  [Skip] {file}: no 3.x sensor columns found in {table}.",
        "primary_file_error": "  [Error] Migrating {table} from {file}: {error}",
        "primary_summary": "[Summary {table}] Inserted: {inserted}, Skipped duplicates: {skipped}",
        "ts_map_ready": "[Info] Unified timestamp -> id map built ({count} entries).",
        "dependent_section": "\n--- [3.x -> 4.0 Dependent table] {table} ---",
        "dependent_disabled": "[Disabled] {table} is excluded in TABLES_TO_MIGRATE.",
        "dependent_missing": "[Skip] Table {table} is missing in target database.",
        "dependent_existing": "[Info] Existing records in {table}: {count}",
        "dependent_file_added": "  [+] {file}: migrated {count} new record(s).",
        "dependent_file_error": "  [Error] Migrating {table} from {file}: {error}",
        "dependent_summary": "[Summary {table}] Inserted: {inserted}, Skipped duplicates/unmatched ID: {skipped}",
        "sensors_section": "\n--- [3.x -> 4.0 Sensors & Links] ---",
        "sensors_disabled": "[Disabled] {table} is excluded in TABLES_TO_MIGRATE.",
        "sensors_missing": "[Skip] Table {table} is missing in target database.",
        "sensors_not_empty": "[Skip] Table {table} already has {count} record(s).",
        "sensors_seeded": "  [+] {table}: inserted {count} default record(s).",
        "links_no_sensors": "[Skip] Cannot seed sensor_links: required sensor IDs are missing in name_sensor.",
        "stats_section": "\n--- [3.x -> 4.0 Period link stats] {table} ---",
        "stats_disabled": "[Disabled] {table} is excluded in TABLES_TO_MIGRATE.",
        "stats_missing": "[Skip] Table {table} is missing in target database.",
        "stats_no_links": "[Skip] Table sensor_links is empty in target database; cannot migrate {table}.",
        "stats_existing": "[Info] Existing records in {table}: {count}",
        "stats_legacy_added": "  [+] {file} ({kind}): migrated {count} legacy coefficient row(s).",
        "stats_backfilled": "  [+] {table}: computed {count} missing stats row(s) from migrated sensor history.",
        "stats_summary": "[Summary {table}] Added total: {inserted}",
    },
    "ru": {
        "banner_start": "ЗАПУСК МИГРАЦИИ БАЗ ДАННЫХ 3.x -> 4.0.0",
        "banner_end": "МИГРАЦИЯ 3.x -> 4.0.0 УСПЕШНО ЗАВЕРШЕНА",
        "backup_source_missing": "[Предупреждение] Источник бэкапов не найден, пропущен: {source}",
        "backup_list_extra": "[Инфо] BACKUP_LIST: дополнительных источников: {count}",
        "no_legacy_files": "[Инфо] Старых файлов БД (< 4 или имя не с числа) для миграции не найдено.",
        "legacy_files_found": "[Инфо] Найдено старых файлов БД для конвертации ({count}): {files}",
        "skipped_v4_files": "[Инфо] Пропущено {count} файл(ов) версии 4.x+ в автономном режиме 3->4.",
        "target_missing": "[Ошибка] Целевая БД 4.0.0 не найдена: {db}. Сначала запустите run/run_program.py.",
        "db_critical_error": "[Критическая ошибка] Ошибка подключения к целевой БД: {error}",
        "table_info_error": "[Ошибка] Не удалось прочитать структуру таблицы {table}: {error}",
        "config_section": "\n--- [Конфигурационные таблицы 3.x -> 4.0] ---",
        "config_table_disabled": "[Отключено] Таблица {table} исключена в TABLES_TO_MIGRATE.",
        "config_table_missing": "[Пропуск] Таблица {table} отсутствует в целевой БД.",
        "config_table_not_empty": "[Пропуск] Таблица {table} уже содержит записи ({count} шт.).",
        "config_copied": "  [+] {table}: перенесено {count} записей из {file}.",
        "config_no_data": "  [-] {table}: подходящих данных в старых бэкапах не найдено.",
        "config_read_error": "  [Ошибка] Чтение {table} из {file}: {error}",
        "heating_schedule_synced": "  [+] heating_table: перенесены week_mode/now_id/next_id/period_end из системной строки programmer_week.",
        "primary_section": "\n--- [Главная таблица 3.x -> 4.0] {table} ---",
        "primary_disabled": "[Отключено] Таблица {table} исключена в TABLES_TO_MIGRATE.",
        "primary_missing": "[Пропуск] Таблица {table} отсутствует в целевой БД.",
        "primary_existing": "[Инфо] Существующих записей в целевой {table}: {count}",
        "primary_col_added": "  [+] {table}: добавлена колонка датчика '{column}' ({col_type}).",
        "primary_file_added": "  [+] {file}: добавлено {count} новых записей.",
        "primary_file_skip_schema": "  [Пропуск] {file}: в {table} не найдены поля старой схемы 3.x.",
        "primary_file_error": "  [Ошибка] Миграция {table} из {file}: {error}",
        "primary_summary": "[Итог {table}] Добавлено: {inserted}, Пропущено дубликатов: {skipped}",
        "ts_map_ready": "[Инфо] Кэш timestamp -> ID сформирован ({count} записей).",
        "dependent_section": "\n--- [Зависимая таблица 3.x -> 4.0] {table} ---",
        "dependent_disabled": "[Отключено] Таблица {table} исключена в TABLES_TO_MIGRATE.",
        "dependent_missing": "[Пропуск] Таблица {table} отсутствует в целевой БД.",
        "dependent_existing": "[Инфо] Существующих записей в {table}: {count}",
        "dependent_file_added": "  [+] {file}: добавлено {count} новых записей.",
        "dependent_file_error": "  [Ошибка] Миграция {table} из {file}: {error}",
        "dependent_summary": "[Итог {table}] Добавлено: {inserted}, Пропущено дубликатов/без ID: {skipped}",
        "sensors_section": "\n--- [Датчики и связи 3.x -> 4.0] ---",
        "sensors_disabled": "[Отключено] Таблица {table} исключена в TABLES_TO_MIGRATE.",
        "sensors_missing": "[Пропуск] Таблица {table} отсутствует в целевой БД.",
        "sensors_not_empty": "[Пропуск] Таблица {table} уже содержит записи ({count} шт.).",
        "sensors_seeded": "  [+] {table}: добавлено {count} записей по умолчанию.",
        "links_no_sensors": "[Пропуск] Невозможно создать связи sensor_links: нужные датчики отсутствуют в name_sensor.",
        "stats_section": "\n--- [Коэффициенты периодов 3.x -> 4.0] {table} ---",
        "stats_disabled": "[Отключено] Таблица {table} исключена в TABLES_TO_MIGRATE.",
        "stats_missing": "[Пропуск] Таблица {table} отсутствует в целевой БД.",
        "stats_no_links": "[Пропуск] Таблица sensor_links в целевой БД пуста; перенос {table} невозможен.",
        "stats_existing": "[Инфо] Существующих записей в {table}: {count}",
        "stats_legacy_added": "  [+] {file} ({kind}): перенесено {count} записей старых коэффициентов.",
        "stats_backfilled": "  [+] {table}: рассчитано {count} недостающих записей статистики по перенесённой истории.",
        "stats_summary": "[Итог {table}] Всего добавлено: {inserted}",
    },
    "uk": {
        "banner_start": "ЗАПУСК МІГРАЦІЇ БАЗ ДАНИХ 3.x -> 4.0.0",
        "banner_end": "МІГРАЦІЮ 3.x -> 4.0.0 УСПІШНО ЗАВЕРШЕНО",
        "backup_source_missing": "[Попередження] Джерело резервних копій не знайдено, пропущено: {source}",
        "backup_list_extra": "[Інфо] BACKUP_LIST: додаткових джерел: {count}",
        "no_legacy_files": "[Інфо] Старих файлів БД (< 4 або імʼя не з числа) для міграції не знайдено.",
        "legacy_files_found": "[Інфо] Знайдено старих файлів БД для конвертації ({count}): {files}",
        "skipped_v4_files": "[Інфо] Пропущено {count} файл(ів) версії 4.x+ в автономному режимі 3->4.",
        "target_missing": "[Помилка] Цільову БД 4.0.0 не знайдено: {db}. Спочатку запустіть run/run_program.py.",
        "db_critical_error": "[Критична помилка] Помилка підключення до цільової БД: {error}",
        "table_info_error": "[Помилка] Не вдалося прочитати структуру таблиці {table}: {error}",
        "config_section": "\n--- [Конфігураційні таблиці 3.x -> 4.0] ---",
        "config_table_disabled": "[Вимкнено] Таблицю {table} виключено в TABLES_TO_MIGRATE.",
        "config_table_missing": "[Пропуск] Таблиця {table} відсутня в цільовій БД.",
        "config_table_not_empty": "[Пропуск] Таблиця {table} уже містить записи ({count} шт.).",
        "config_copied": "  [+] {table}: перенесено {count} записів із {file}.",
        "config_no_data": "  [-] {table}: відповідних даних у старих копіях не знайдено.",
        "config_read_error": "  [Помилка] Читання {table} із {file}: {error}",
        "heating_schedule_synced": "  [+] heating_table: перенесено week_mode/now_id/next_id/period_end із системного рядка programmer_week.",
        "primary_section": "\n--- [Головна таблиця 3.x -> 4.0] {table} ---",
        "primary_disabled": "[Вимкнено] Таблицю {table} виключено в TABLES_TO_MIGRATE.",
        "primary_missing": "[Пропуск] Таблиця {table} відсутня в цільовій БД.",
        "primary_existing": "[Інфо] Наявних записів у цільовій {table}: {count}",
        "primary_col_added": "  [+] {table}: додано стовпець датчика '{column}' ({col_type}).",
        "primary_file_added": "  [+] {file}: додано {count} нових записів.",
        "primary_file_skip_schema": "  [Пропуск] {file}: у {table} не знайдено полів старої схеми 3.x.",
        "primary_file_error": "  [Помилка] Міграція {table} із {file}: {error}",
        "primary_summary": "[Підсумок {table}] Додано: {inserted}, Пропущено дублікатів: {skipped}",
        "ts_map_ready": "[Інфо] Кеш timestamp -> ID сформовано ({count} записів).",
        "dependent_section": "\n--- [Залежна таблиця 3.x -> 4.0] {table} ---",
        "dependent_disabled": "[Вимкнено] Таблицю {table} виключено в TABLES_TO_MIGRATE.",
        "dependent_missing": "[Пропуск] Таблиця {table} відсутня в цільовій БД.",
        "dependent_existing": "[Інфо] Наявних записів у {table}: {count}",
        "dependent_file_added": "  [+] {file}: додано {count} нових записів.",
        "dependent_file_error": "  [Помилка] Міграція {table} із {file}: {error}",
        "dependent_summary": "[Підсумок {table}] Додано: {inserted}, Пропущено дублікатів/без ID: {skipped}",
        "sensors_section": "\n--- [Датчики та звʼязки 3.x -> 4.0] ---",
        "sensors_disabled": "[Вимкнено] Таблицю {table} виключено в TABLES_TO_MIGRATE.",
        "sensors_missing": "[Пропуск] Таблиця {table} відсутня в цільовій БД.",
        "sensors_not_empty": "[Пропуск] Таблиця {table} уже містить записи ({count} шт.).",
        "sensors_seeded": "  [+] {table}: додано {count} записів за замовчуванням.",
        "links_no_sensors": "[Пропуск] Неможливо створити звʼязки sensor_links: потрібні датчики відсутні в name_sensor.",
        "stats_section": "\n--- [Коефіцієнти періодів 3.x -> 4.0] {table} ---",
        "stats_disabled": "[Вимкнено] Таблицю {table} виключено в TABLES_TO_MIGRATE.",
        "stats_missing": "[Пропуск] Таблиця {table} відсутня в цільовій БД.",
        "stats_no_links": "[Пропуск] Таблиця sensor_links у цільовій БД порожня; перенесення {table} неможливе.",
        "stats_existing": "[Інфо] Наявних записів у {table}: {count}",
        "stats_legacy_added": "  [+] {file} ({kind}): перенесено {count} записів старих коефіцієнтів.",
        "stats_backfilled": "  [+] {table}: розраховано {count} відсутніх записів статистики за перенесеною історією.",
        "stats_summary": "[Підсумок {table}] Усього додано: {inserted}",
    },
    "de": {
        "banner_start": "START DER DATENBANKMIGRATION 3.x -> 4.0.0",
        "banner_end": "MIGRATION 3.x -> 4.0.0 ERFOLGREICH ABGESCHLOSSEN",
        "backup_source_missing": "[Warnung] Sicherungsquelle nicht gefunden, übersprungen: {source}",
        "backup_list_extra": "[Info] BACKUP_LIST zusätzliche Quellen: {count}",
        "no_legacy_files": "[Info] Keine alten (< 4 oder ohne führende Ziffer) Sicherungsdateien gefunden.",
        "legacy_files_found": "[Info] Gefundene alte Datenbankdateien ({count}): {files}",
        "skipped_v4_files": "[Info] {count} 4.x+-Datei(en) im eigenständigen Modus 3->4 übersprungen.",
        "target_missing": "[Fehler] Zieldatenbank 4.0.0 nicht gefunden: {db}. Zuerst run/run_program.py ausführen.",
        "db_critical_error": "[Kritischer Fehler] Verbindung zur Zieldatenbank fehlgeschlagen: {error}",
        "table_info_error": "[Fehler] Tabellenstruktur {table} konnte nicht gelesen werden: {error}",
        "config_section": "\n--- [Konfigurationstabellen 3.x -> 4.0] ---",
        "config_table_disabled": "[Deaktiviert] Tabelle {table} ist in TABLES_TO_MIGRATE deaktiviert.",
        "config_table_missing": "[Übersprungen] Tabelle {table} fehlt in der Zieldatenbank.",
        "config_table_not_empty": "[Übersprungen] Tabelle {table} enthält bereits {count} Einträge.",
        "config_copied": "  [+] {table}: {count} Einträge aus {file} übertragen.",
        "config_no_data": "  [-] {table}: keine passenden Daten in alten Sicherungen gefunden.",
        "config_read_error": "  [Fehler] Lesen von {table} aus {file}: {error}",
        "heating_schedule_synced": "  [+] heating_table: week_mode/now_id/next_id/period_end aus programmer_week übertragen.",
        "primary_section": "\n--- [Haupttabelle 3.x -> 4.0] {table} ---",
        "primary_disabled": "[Deaktiviert] {table} ist in TABLES_TO_MIGRATE ausgeschlossen.",
        "primary_missing": "[Übersprungen] Tabelle {table} fehlt in der Zieldatenbank.",
        "primary_existing": "[Info] Vorhandene Einträge in {table}: {count}",
        "primary_col_added": "  [+] {table}: Sensorspalte '{column}' ({col_type}) hinzugefügt.",
        "primary_file_added": "  [+] {file}: {count} neue Einträge übertragen.",
        "primary_file_skip_schema": "  [Übersprungen] {file}: keine 3.x-Sensorspalten in {table}.",
        "primary_file_error": "  [Fehler] Migration von {table} aus {file}: {error}",
        "primary_summary": "[Ergebnis {table}] Hinzugefügt: {inserted}, Duplikate übersprungen: {skipped}",
        "ts_map_ready": "[Info] Einheitliche timestamp -> ID-Zuordnung erstellt ({count} Einträge).",
        "dependent_section": "\n--- [Abhängige Tabelle 3.x -> 4.0] {table} ---",
        "dependent_disabled": "[Deaktiviert] {table} ist in TABLES_TO_MIGRATE ausgeschlossen.",
        "dependent_missing": "[Übersprungen] Tabelle {table} fehlt in der Zieldatenbank.",
        "dependent_existing": "[Info] Vorhandene Einträge in {table}: {count}",
        "dependent_file_added": "  [+] {file}: {count} neue Einträge übertragen.",
        "dependent_file_error": "  [Fehler] Migration von {table} aus {file}: {error}",
        "dependent_summary": "[Ergebnis {table}] Hinzugefügt: {inserted}, Duplikate/ohne ID übersprungen: {skipped}",
        "sensors_section": "\n--- [Sensoren und Verknüpfungen 3.x -> 4.0] ---",
        "sensors_disabled": "[Deaktiviert] {table} ist in TABLES_TO_MIGRATE ausgeschlossen.",
        "sensors_missing": "[Übersprungen] Tabelle {table} fehlt in der Zieldatenbank.",
        "sensors_not_empty": "[Übersprungen] Tabelle {table} enthält bereits {count} Einträge.",
        "sensors_seeded": "  [+] {table}: {count} Standardeinträge hinzugefügt.",
        "links_no_sensors": "[Übersprungen] sensor_links konnte nicht erstellt werden: Sensoren fehlen in name_sensor.",
        "stats_section": "\n--- [Perioden-Koeffizienten 3.x -> 4.0] {table} ---",
        "stats_disabled": "[Deaktiviert] {table} ist in TABLES_TO_MIGRATE ausgeschlossen.",
        "stats_missing": "[Übersprungen] Tabelle {table} fehlt in der Zieldatenbank.",
        "stats_no_links": "[Übersprungen] sensor_links in der Zieldatenbank ist leer; {table} nicht migrierbar.",
        "stats_existing": "[Info] Vorhandene Einträge in {table}: {count}",
        "stats_legacy_added": "  [+] {file} ({kind}): {count} alte Koeffizienten-Einträge übertragen.",
        "stats_backfilled": "  [+] {table}: {count} fehlende Statistiken aus migrierten Verlaufsdaten berechnet.",
        "stats_summary": "[Ergebnis {table}] Gesamt hinzugefügt: {inserted}",
    },
}


def t(key: str, **params: Any) -> str:
    template = MESSAGES.get(CURRENT_LANGUAGE, {}).get(key) or MESSAGES[DEFAULT_LANGUAGE].get(key, key)
    return template.format(**params)


# ==============================================================================
# 3. ВСПОМОГАТЕЛЬНЫЕ КОНСТАНТЫ И ФУНКЦИИ
# ==============================================================================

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
_LEADING_INT = re.compile(r"^(\d+)")

CONFIG_TABLE_ORDER: Tuple[str, ...] = (
    "settings_table",
    "relay_table",
    "heating_table",
    "programmer_const",
    "programmer_temporarily",
    "programmer_week",
)

DEPENDENT_TABLE_ORDER: Tuple[str, ...] = (
    "gas_table",
    "ventilation_table",
    "history_of_heating",
    "weather_site_table",
)

WEEK_MODE_DAY_ORDER: Dict[str, Tuple[str, ...]] = {
    "week": ("Mo_Su",),
    "weekdays": ("Mo_Fr", "Sa_Su"),
    "weekdays_weekend": ("Mo_Fr", "Sa", "Su"),
    "day": ("Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"),
}


def resolve_default_paths() -> Tuple[Path, List[Path]]:
    """Resolve target DB path and backup sources independently from run_program.py."""
    project_dir = Path.cwd()
    data_dir = Path(os.environ.get("DB_DIR") or project_dir)

    db_name = (os.environ.get("DB_NAME") or "").strip()
    if not db_name:
        version = (os.environ.get("VERSION") or "").strip()
        if version:
            db_name = f"{version.replace('.', '_')}_climate_data.sqlite3"
        else:
            db_name = "climate_data.sqlite3"

    target_db = data_dir / db_name
    backup_dir = Path(os.environ.get("BACKUP") or (project_dir / "backup"))
    sources = [backup_dir]
    extra = parse_backup_list(os.environ.get("BACKUP_LIST"))
    if extra:
        print(t("backup_list_extra", count=len(extra)))
        sources.extend(extra)
    return target_db, sources


def is_legacy_v3_filename(filename: str) -> bool:
    """Return True if filename starts with an integer < 4 or does not start with a digit."""
    match = _LEADING_INT.match(filename)
    if not match:
        return True
    return int(match.group(1)) < 4


def get_db_connection(path_db: str | Path, read_only: bool = False) -> sqlite3.Connection:
    if read_only:
        conn = sqlite3.connect(f"{Path(path_db).resolve().as_uri()}?mode=ro", uri=True)
    else:
        conn = sqlite3.connect(path_db)
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def open_db(path_db: str | Path, read_only: bool = False):
    conn = get_db_connection(path_db, read_only=read_only)
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def parse_backup_list(raw: Optional[str]) -> List[Path]:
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
    try:
        cursor = conn.cursor()
        cursor.execute(f"PRAGMA table_info('{table_name}');")
        return [row[1] for row in cursor.fetchall()]
    except sqlite3.Error as e:
        print(t("table_info_error", table=table_name, error=e))
        return []


def ensure_mapped_sensor_columns(
    target_conn: sqlite3.Connection,
    candidate_columns: Iterable[str],
    table_name: str = "table_sensor_data",
) -> List[str]:
    """Create missing dynamic columns (e.g. *_2, *_3) in target table_sensor_data."""
    target_columns = get_table_columns(target_conn, table_name)
    existing = set(target_columns)

    added = False
    for col in candidate_columns:
        if not col or col in existing:
            continue
        match = SENSOR_COLUMN_PATTERN.match(col)
        if not match:
            continue
        col_type = SENSOR_COLUMN_TYPES[match.group(1)]
        target_conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {col} {col_type};")
        existing.add(col)
        target_columns.append(col)
        added = True
        print(t("primary_col_added", table=table_name, column=col, col_type=col_type))

    if added:
        target_conn.commit()
    return target_columns


def get_existing_dates(
    conn: sqlite3.Connection, table_name: str, date_col: str = "timestamp"
) -> Set[Any]:
    cursor = conn.cursor()
    cursor.execute(f"SELECT {date_col} FROM {table_name} WHERE {date_col} IS NOT NULL")
    return {row[0] for row in cursor.fetchall()}


def get_existing_ids(conn: sqlite3.Connection, table_name: str) -> Set[int]:
    cursor = conn.cursor()
    cursor.execute(f"SELECT id FROM {table_name} WHERE id IS NOT NULL")
    return {row[0] for row in cursor.fetchall()}


def get_timestamp_to_id_map(conn: sqlite3.Connection) -> Dict[str, int]:
    cursor = conn.cursor()
    cursor.execute(
        "SELECT timestamp, id FROM table_sensor_data WHERE timestamp IS NOT NULL"
    )
    return {row[0]: row[1] for row in cursor.fetchall()}


def _build_field_pairs(
    table_name: str,
    backup_columns: List[str],
    target_columns: List[str],
    exclude_target: Set[str] = frozenset(),
) -> List[Tuple[str, str]]:
    """Return ordered list of (old_col, new_col) pairs active for both backup and target."""
    mapping = TABLE_FIELD_MAPPING.get(table_name, {})
    backup_set = set(backup_columns)
    target_set = set(target_columns)

    pairs: List[Tuple[str, str]] = []
    seen_targets: Set[str] = set()
    for old_col, new_col in mapping.items():
        if not new_col or new_col in exclude_target or new_col in seen_targets:
            continue
        if old_col in backup_set and new_col in target_set:
            pairs.append((old_col, new_col))
            seen_targets.add(new_col)
    return pairs


# ==============================================================================
# 4. МИГРАЦИЯ КОНФИГУРАЦИОННЫХ ТАБЛИЦ И ПРОГРАММАТОРА
# ==============================================================================


def _relink_week_rows(records: List[Dict[str, Any]], old_to_new: Dict[int, int]) -> None:
    """Assign valid 4.0.0 next_id links for each week_mode in programmer_week."""
    by_mode: Dict[str, List[Dict[str, Any]]] = {}
    for rec in records:
        mode = str(rec.get("week_mode") or "week")
        by_mode.setdefault(mode, []).append(rec)

    for mode, mode_rows in by_mode.items():
        allowed_days = WEEK_MODE_DAY_ORDER.get(mode, ())
        mode_ids = {int(r["id"]) for r in mode_rows}
        mode_rows.sort(
            key=lambda r: (
                allowed_days.index(r["week_day"])
                if r.get("week_day") in allowed_days
                else len(allowed_days),
                str(r.get("week_time") or ""),
                int(r["id"]),
            )
        )
        n = len(mode_rows)
        for idx, row in enumerate(mode_rows):
            mapped_next = old_to_new.get(row.get("_old_next_id"))
            if mapped_next in mode_ids and (n == 1 or mapped_next != int(row["id"])):
                row["next_id"] = mapped_next
            else:
                row["next_id"] = mode_rows[(idx + 1) % n]["id"]


def _migrate_programmer_week_from_backup(
    target_conn: sqlite3.Connection,
    backup_conn: sqlite3.Connection,
    target_columns: List[str],
    backup_columns: List[str],
    sync_heating: bool,
) -> int:
    """
    Convert 3.x programmer_week (where id=1 was a system row) into 4.0.0 programmer_week
    (rows start at id=1 without system row) and optionally populate heating_table pointers.
    """
    b_cursor = backup_conn.cursor()
    b_cursor.execute("SELECT * FROM programmer_week ORDER BY id ASC;")
    raw_rows = [dict(r) for r in b_cursor.fetchall()]
    if not raw_rows:
        return 0

    system_row: Optional[Dict[str, Any]] = None
    schedule_raw: List[Dict[str, Any]] = []
    for row in raw_rows:
        is_sys = int(row.get("id") or 0) == 1 and (
            row.get("week_temperature") is None or not row.get("week_day")
        )
        if is_sys and system_row is None:
            system_row = row
        else:
            schedule_raw.append(row)

    if not schedule_raw:
        return 0

    old_to_new: Dict[int, int] = {}
    converted: List[Dict[str, Any]] = []
    for new_id, row in enumerate(schedule_raw, start=1):
        old_id = int(row["id"])
        old_to_new[old_id] = new_id
        converted.append(
            {
                "id": new_id,
                "next_id": None,
                "name_id": DEFAULT_INDOOR_SENSOR_ID,
                "week_mode": row.get("week_mode"),
                "week_day": row.get("week_day"),
                "week_time": row.get("week_time"),
                "week_temperature": row.get("week_temperature"),
                "updated_at": row.get("updated_at"),
                "_old_next_id": row.get("next_id"),
            }
        )

    _relink_week_rows(converted, old_to_new)

    mapping = TABLE_FIELD_MAPPING.get("programmer_week", {})
    allowed_targets = {v for v in mapping.values() if v}
    if "name_id" in target_columns:
        allowed_targets.add("name_id")

    insert_cols = [col for col in target_columns if col in allowed_targets]
    if not insert_cols:
        return 0

    cols_str = ", ".join(insert_cols)
    placeholders = ", ".join(["?"] * len(insert_cols))
    target_conn.executemany(
        f"INSERT INTO programmer_week ({cols_str}) VALUES ({placeholders})",
        [tuple(rec.get(col) for col in insert_cols) for rec in converted],
    )

    if sync_heating and system_row is not None:
        heat_cols = set(get_table_columns(target_conn, "heating_table"))
        if heat_cols:
            t_cur = target_conn.cursor()
            t_cur.execute("SELECT * FROM heating_table WHERE id = 1;")
            h_row = t_cur.fetchone()
            if h_row:
                h_dict = dict(h_row)
                updates: Dict[str, Any] = {}
                sys_mode = system_row.get("week_mode")
                if "week_mode" in heat_cols and not h_dict.get("week_mode") and sys_mode:
                    updates["week_mode"] = sys_mode
                if "period_end" in heat_cols and not h_dict.get("period_end") and system_row.get("week_time"):
                    updates["period_end"] = system_row.get("week_time")
                if "now_id" in heat_cols and h_dict.get("now_id") is None:
                    mapped_now = old_to_new.get(system_row.get("now_id"))
                    if mapped_now is not None:
                        updates["now_id"] = mapped_now
                if "next_id" in heat_cols and h_dict.get("next_id") is None:
                    mapped_next = old_to_new.get(system_row.get("next_id"))
                    if mapped_next is not None:
                        updates["next_id"] = mapped_next
                if updates:
                    assign_sql = ", ".join(f"{k} = ?" for k in updates)
                    target_conn.execute(
                        f"UPDATE heating_table SET {assign_sql} WHERE id = 1",
                        tuple(updates.values()),
                    )
                    print(t("heating_schedule_synced"))

    target_conn.commit()
    return len(converted)


def migrate_config_tables(
    target_conn: sqlite3.Connection,
    legacy_files: List[Path],
    enabled_tables: Set[str],
) -> None:
    print(t("config_section"))
    sorted_desc = sorted(legacy_files, key=backup_sort_key, reverse=True)
    cursor = target_conn.cursor()

    for table_name in CONFIG_TABLE_ORDER:
        if table_name not in enabled_tables:
            print(t("config_table_disabled", table=table_name))
            continue

        target_columns = get_table_columns(target_conn, table_name)
        if not target_columns:
            print(t("config_table_missing", table=table_name))
            continue

        cursor.execute(f"SELECT COUNT(*) FROM {table_name};")
        target_count = cursor.fetchone()[0]
        if target_count > 0:
            print(t("config_table_not_empty", table=table_name, count=target_count))
            continue

        copied = False
        for backup_path in sorted_desc:
            try:
                with open_db(backup_path, read_only=True) as backup_conn:
                    backup_columns = get_table_columns(backup_conn, table_name)
                    if not backup_columns:
                        continue

                    b_cur = backup_conn.cursor()
                    b_cur.execute(f"SELECT COUNT(*) FROM {table_name};")
                    if b_cur.fetchone()[0] == 0:
                        continue

                    if table_name == "programmer_week":
                        count = _migrate_programmer_week_from_backup(
                            target_conn=target_conn,
                            backup_conn=backup_conn,
                            target_columns=target_columns,
                            backup_columns=backup_columns,
                            sync_heating=("heating_table" in enabled_tables),
                        )
                        if count > 0:
                            print(t("config_copied", table=table_name, count=count, file=backup_path.name))
                            copied = True
                            break
                        continue

                    pairs = _build_field_pairs(table_name, backup_columns, target_columns)
                    if not pairs:
                        continue

                    select_cols = ", ".join(old_c for old_c, _ in pairs)
                    insert_cols = [new_c for _, new_c in pairs]

                    defaults: Dict[str, Any] = dict(CONFIG_DEFAULT_VALUES.get(table_name, {}))
                    if table_name == "settings_table":
                        defaults["language"] = CURRENT_LANGUAGE

                    extra_cols: List[Tuple[str, Any]] = [
                        (col, val)
                        for col, val in defaults.items()
                        if col in target_columns and col not in insert_cols
                    ]
                    all_insert_cols = insert_cols + [c for c, _ in extra_cols]
                    placeholders = ", ".join(["?"] * len(all_insert_cols))

                    b_cur.execute(f"SELECT {select_cols} FROM {table_name};")
                    rows = b_cur.fetchall()
                    if rows:
                        extra_vals = tuple(v for _, v in extra_cols)
                        target_conn.executemany(
                            f"INSERT INTO {table_name} ({', '.join(all_insert_cols)}) VALUES ({placeholders})",
                            [tuple(row) + extra_vals for row in rows],
                        )
                        target_conn.commit()
                        print(t("config_copied", table=table_name, count=len(rows), file=backup_path.name))
                        copied = True
                        break

            except sqlite3.Error as e:
                target_conn.rollback()
                print(t("config_read_error", table=table_name, file=backup_path.name, error=e))

        if not copied:
            print(t("config_no_data", table=table_name))


# ==============================================================================
# 5. МИГРАЦИЯ ИСТОРИИ ДАТЧИКОВ И ЗАВИСИМЫХ ТАБЛИЦ
# ==============================================================================


def migrate_primary_table_v3(
    target_conn: sqlite3.Connection,
    legacy_files: List[Path],
    enabled_tables: Set[str],
    table_name: str = "table_sensor_data",
) -> None:
    print(t("primary_section", table=table_name))
    if table_name not in enabled_tables:
        print(t("primary_disabled", table=table_name))
        return

    target_columns = get_table_columns(target_conn, table_name)
    if not target_columns:
        print(t("primary_missing", table=table_name))
        return

    # Создаём в 4.0.0 недостающие динамические колонки для датчиков #2 и #3 из словаря соответствия
    candidate_cols: List[str] = [
        v for v in TABLE_FIELD_MAPPING.get(table_name, {}).values() if v
    ]
    if "api_table" in enabled_tables:
        candidate_cols.extend(
            v for v in TABLE_FIELD_MAPPING.get("api_table", {}).values() if v
        )
    target_columns = ensure_mapped_sensor_columns(target_conn, candidate_cols, table_name)

    existing_dates = get_existing_dates(target_conn, table_name, "timestamp")
    print(t("primary_existing", table=table_name, count=len(existing_dates)))

    total_inserted = 0
    total_skipped = 0

    for backup_path in legacy_files:
        try:
            with open_db(backup_path, read_only=True) as backup_conn:
                backup_cols = get_table_columns(backup_conn, table_name)
                if not backup_cols or "timestamp" not in backup_cols:
                    continue

                tsd_pairs = _build_field_pairs(
                    table_name, backup_cols, target_columns, exclude_target={"id"}
                )
                # Если в бэкапе нет ни одной 3.x колонки (кроме timestamp) — это не схема 3.x
                non_ts_pairs = [(o, n) for o, n in tsd_pairs if n != "timestamp"]
                if not non_ts_pairs:
                    print(t("primary_file_skip_schema", file=backup_path.name, table=table_name))
                    continue

                api_pairs: List[Tuple[str, str]] = []
                use_api = False
                if "api_table" in enabled_tables:
                    api_cols = get_table_columns(backup_conn, "api_table")
                    if api_cols and "id" in api_cols and "id" in backup_cols:
                        already_mapped = {n for _, n in tsd_pairs}
                        api_pairs = _build_field_pairs(
                            "api_table",
                            api_cols,
                            target_columns,
                            exclude_target=already_mapped | {"id", "timestamp"},
                        )
                        use_api = bool(api_pairs)

                select_exprs = [f"tsd.{old_c}" for old_c, _ in tsd_pairs]
                insert_cols = [new_c for _, new_c in tsd_pairs]

                if use_api:
                    select_exprs.extend(f"api.{old_c}" for old_c, _ in api_pairs)
                    insert_cols.extend(new_c for _, new_c in api_pairs)

                ts_idx = insert_cols.index("timestamp")
                join_sql = (
                    "LEFT JOIN api_table AS api ON api.id = tsd.id "
                    if use_api
                    else ""
                )
                query = (
                    f"SELECT {', '.join(select_exprs)} "
                    f"FROM {table_name} AS tsd "
                    f"{join_sql}"
                    f"WHERE tsd.timestamp IS NOT NULL "
                    f"ORDER BY tsd.timestamp ASC"
                )

                b_cur = backup_conn.cursor()
                b_cur.execute(query)
                rows = b_cur.fetchall()

                rows_to_insert: List[Tuple[Any, ...]] = []
                for row in rows:
                    row_tuple = tuple(row)
                    row_ts = row_tuple[ts_idx]
                    if row_ts in existing_dates:
                        total_skipped += 1
                    else:
                        rows_to_insert.append(row_tuple)
                        existing_dates.add(row_ts)

                if rows_to_insert:
                    placeholders = ", ".join(["?"] * len(insert_cols))
                    target_conn.executemany(
                        f"INSERT INTO {table_name} ({', '.join(insert_cols)}) VALUES ({placeholders})",
                        rows_to_insert,
                    )
                    target_conn.commit()
                    inserted = len(rows_to_insert)
                    total_inserted += inserted
                    print(t("primary_file_added", file=backup_path.name, count=inserted))

        except sqlite3.Error as e:
            target_conn.rollback()
            print(t("primary_file_error", table=table_name, file=backup_path.name, error=e))

    print(t("primary_summary", table=table_name, inserted=total_inserted, skipped=total_skipped))


def migrate_dependent_table_v3(
    target_conn: sqlite3.Connection,
    legacy_files: List[Path],
    table_name: str,
    ts_to_id: Dict[str, int],
    enabled_tables: Set[str],
) -> None:
    print(t("dependent_section", table=table_name))
    if table_name not in enabled_tables:
        print(t("dependent_disabled", table=table_name))
        return

    target_columns = get_table_columns(target_conn, table_name)
    if not target_columns:
        print(t("dependent_missing", table=table_name))
        return

    has_target_ts = "timestamp" in target_columns
    has_id_col = "id" in target_columns
    existing_dates = get_existing_dates(target_conn, table_name, "timestamp") if has_target_ts else set()
    existing_ids = get_existing_ids(target_conn, table_name) if has_id_col else set()
    existing_count = len(existing_dates) if has_target_ts else len(existing_ids)
    print(t("dependent_existing", table=table_name, count=existing_count))

    total_inserted = 0
    total_skipped = 0

    for backup_path in legacy_files:
        try:
            with open_db(backup_path, read_only=True) as backup_conn:
                backup_cols = get_table_columns(backup_conn, table_name)
                if not backup_cols:
                    continue

                has_backup_ts = "timestamp" in backup_cols
                has_backup_id = "id" in backup_cols
                tsd_cols = get_table_columns(backup_conn, "table_sensor_data")
                can_join_tsd = has_backup_id and ("timestamp" in tsd_cols)

                if not has_backup_ts and not can_join_tsd:
                    continue

                pairs = _build_field_pairs(
                    table_name,
                    backup_cols,
                    target_columns,
                    exclude_target={"id", "timestamp"},
                )
                if not pairs:
                    continue

                insert_cols: List[str] = []
                if has_id_col:
                    insert_cols.append("id")
                if has_target_ts:
                    insert_cols.append("timestamp")
                insert_cols.extend(new_c for _, new_c in pairs)

                if has_backup_ts and can_join_tsd:
                    ts_expr = "COALESCE(tbl.timestamp, tsd.timestamp)"
                    join_sql = "LEFT JOIN table_sensor_data AS tsd ON tsd.id = tbl.id "
                elif has_backup_ts:
                    ts_expr = "tbl.timestamp"
                    join_sql = ""
                else:
                    ts_expr = "tsd.timestamp"
                    join_sql = "INNER JOIN table_sensor_data AS tsd ON tsd.id = tbl.id "

                select_fields = ", ".join(f"tbl.{old_c}" for old_c, _ in pairs)
                query = (
                    f"SELECT {ts_expr} AS __ts__, {select_fields} "
                    f"FROM {table_name} AS tbl "
                    f"{join_sql}"
                    f"WHERE {ts_expr} IS NOT NULL "
                    f"ORDER BY {ts_expr} ASC"
                )

                b_cur = backup_conn.cursor()
                b_cur.execute(query)
                rows = b_cur.fetchall()

                rows_to_insert: List[Tuple[Any, ...]] = []
                for row in rows:
                    row_vals = tuple(row)
                    row_ts = row_vals[0]
                    payload_vals = row_vals[1:]

                    if has_target_ts and row_ts in existing_dates:
                        total_skipped += 1
                        continue

                    new_row: List[Any] = []
                    if has_id_col:
                        new_id = ts_to_id.get(row_ts)
                        if new_id is None or new_id in existing_ids:
                            total_skipped += 1
                            continue
                        new_row.append(new_id)
                        existing_ids.add(new_id)

                    if has_target_ts:
                        new_row.append(row_ts)
                        existing_dates.add(row_ts)

                    new_row.extend(payload_vals)
                    rows_to_insert.append(tuple(new_row))

                if rows_to_insert:
                    placeholders = ", ".join(["?"] * len(insert_cols))
                    target_conn.executemany(
                        f"INSERT INTO {table_name} ({', '.join(insert_cols)}) VALUES ({placeholders})",
                        rows_to_insert,
                    )
                    target_conn.commit()
                    inserted = len(rows_to_insert)
                    total_inserted += inserted
                    print(t("dependent_file_added", file=backup_path.name, count=inserted))

        except sqlite3.Error as e:
            target_conn.rollback()
            print(t("dependent_file_error", table=table_name, file=backup_path.name, error=e))

    print(t("dependent_summary", table=table_name, inserted=total_inserted, skipped=total_skipped))


# ==============================================================================
# 6. ЗАПОЛНЕНИЕ name_sensor, sensor_links И МИГРАЦИЯ КОЭФФИЦИЕНТОВ В period_link_stats
# ==============================================================================


def seed_name_sensor_table(
    target_conn: sqlite3.Connection,
    enabled_tables: Set[str],
) -> None:
    """
    Populate name_sensor (4.0.0) from DEFAULT_SENSORS_CONFIG when empty and ensure
    matching per-sensor columns (*_1, *_2, *_3) exist in table_sensor_data.
    """
    print(t("sensors_section"))
    table_name = "name_sensor"
    if table_name not in enabled_tables:
        print(t("sensors_disabled", table=table_name))
        return

    target_columns = get_table_columns(target_conn, table_name)
    if not target_columns:
        print(t("sensors_missing", table=table_name))
        return

    cursor = target_conn.cursor()
    cursor.execute(f"SELECT COUNT(*) FROM {table_name};")
    existing_count = cursor.fetchone()[0]
    if existing_count > 0:
        print(t("sensors_not_empty", table=table_name, count=existing_count))
    else:
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        street_default = STREET_SENSOR_NAMES.get(CURRENT_LANGUAGE, STREET_SENSOR_NAMES["en"])
        rows_to_insert: List[Dict[str, Any]] = []
        for item in DEFAULT_SENSORS_CONFIG:
            rec = dict(item)
            if int(rec["id"]) == 1 and not rec.get("name"):
                rec["name"] = street_default
            rec["updated_at"] = now_str
            rows_to_insert.append(rec)

        insert_cols = [col for col in target_columns if col in rows_to_insert[0]]
        placeholders = ", ".join(["?"] * len(insert_cols))
        target_conn.executemany(
            f"INSERT INTO {table_name} ({', '.join(insert_cols)}) VALUES ({placeholders})",
            [tuple(r.get(c) for c in insert_cols) for r in rows_to_insert],
        )
        target_conn.commit()
        print(t("sensors_seeded", table=table_name, count=len(rows_to_insert)))

    # Гарантируем наличие динамических колонок в table_sensor_data для всех датчиков из name_sensor
    if get_table_columns(target_conn, "table_sensor_data"):
        cursor.execute("SELECT id FROM name_sensor ORDER BY id ASC;")
        sensor_ids = [int(r[0]) for r in cursor.fetchall()]
        sensor_cols: List[str] = []
        for sid in sensor_ids:
            for prefix in SENSOR_COLUMN_TYPES:
                sensor_cols.append(f"{prefix}_{sid}")
        ensure_mapped_sensor_columns(target_conn, sensor_cols, "table_sensor_data")


def seed_sensor_links_table(
    target_conn: sqlite3.Connection,
    enabled_tables: Set[str],
) -> None:
    """Populate sensor_links (4.0.0) from DEFAULT_SENSOR_LINKS when empty."""
    table_name = "sensor_links"
    if table_name not in enabled_tables:
        print(t("sensors_disabled", table=table_name))
        return

    target_columns = get_table_columns(target_conn, table_name)
    if not target_columns:
        print(t("sensors_missing", table=table_name))
        return

    cursor = target_conn.cursor()
    cursor.execute(f"SELECT COUNT(*) FROM {table_name};")
    existing_count = cursor.fetchone()[0]
    if existing_count > 0:
        print(t("sensors_not_empty", table=table_name, count=existing_count))
        return

    if not get_table_columns(target_conn, "name_sensor"):
        print(t("links_no_sensors"))
        return

    cursor.execute("SELECT id FROM name_sensor;")
    known_sensor_ids = {int(r[0]) for r in cursor.fetchall()}
    valid_links = [
        lk
        for lk in DEFAULT_SENSOR_LINKS
        if int(lk["target_sensor_id"]) in known_sensor_ids
        and int(lk["source_sensor_id"]) in known_sensor_ids
        and int(lk["target_sensor_id"]) != int(lk["source_sensor_id"])
    ]
    if not valid_links:
        print(t("links_no_sensors"))
        return

    insert_cols = [col for col in target_columns if col != "id" and col in valid_links[0]]
    placeholders = ", ".join(["?"] * len(insert_cols))
    target_conn.executemany(
        f"INSERT INTO {table_name} ({', '.join(insert_cols)}) VALUES ({placeholders})",
        [tuple(lk.get(c) for c in insert_cols) for lk in valid_links],
    )
    target_conn.commit()
    print(t("sensors_seeded", table=table_name, count=len(valid_links)))


def _calc_ah(temp: Optional[float], humi: Optional[float]) -> Optional[float]:
    if temp is None or humi is None:
        return None
    try:
        a, b = (21.875, 265.5) if temp < 0 else (17.67, 243.5)
        es = 6.112 * math.exp((a * temp) / (temp + b))
        e = es * (humi / 100.0)
        return round((216.7 * e) / (temp + 273.15), 2)
    except (ValueError, ZeroDivisionError, OverflowError):
        return None


def _match_legacy_link_id(
    target_conn: sqlite3.Connection,
    period_id: int,
    links_by_pair: Dict[Tuple[int, int], int],
    legacy_start_diff: Any,
    legacy_diff_median: Any,
) -> int:
    """
    Pick the sensor_links.id that best matches a 3.x row's stored diff coefficients
    by comparing against temperatures at table_sensor_data.id == period_id.
    """
    ref_val = legacy_diff_median if legacy_diff_median is not None else legacy_start_diff
    if ref_val is not None:
        try:
            ref_float = float(ref_val)
            cur = target_conn.cursor()
            cur.execute("SELECT * FROM table_sensor_data WHERE id = ?", (period_id,))
            row = cur.fetchone()
            if row:
                row_dict = dict(row)
                best_link_id: Optional[int] = None
                best_err: Optional[float] = None
                for (tgt_id, src_id), lid in links_by_pair.items():
                    t_tgt = row_dict.get(f"temp_{tgt_id}")
                    t_src = row_dict.get(f"temp_{src_id}")
                    if t_tgt is None or t_src is None:
                        continue
                    err = abs((float(t_tgt) - float(t_src)) - ref_float)
                    if best_err is None or err < best_err:
                        best_err = err
                        best_link_id = lid
                if best_link_id is not None:
                    return best_link_id
        except (TypeError, ValueError, sqlite3.Error):
            pass

    for fallback_pair in ((2, 1), (2, 3), (3, 2)):
        if fallback_pair in links_by_pair:
            return links_by_pair[fallback_pair]
    return next(iter(links_by_pair.values()))


def _compute_stats_from_history(
    target_conn: sqlite3.Connection,
    kind: str,
    start_id: int,
    end_id: int,
    link: Dict[str, Any],
) -> Dict[str, Any]:
    """Compute period_link_stats values from migrated table_sensor_data rows [start_id, end_id]."""
    target_id = int(link["target_sensor_id"])
    source_id = int(link["source_sensor_id"])
    link_id = int(link["id"])

    stats: Dict[str, Any] = {
        "period_kind": kind,
        "period_id": start_id,
        "link_id": link_id,
        "real_pairs": 0,
        "start_diff": None,
        "diff_before": None,
        "diff_median": None,
        "diff_end": None,
        "ah_ratio_median": None,
    }

    t_tgt_col = f"temp_{target_id}"
    t_src_col = f"temp_{source_id}"
    h_tgt_col = f"humi_{target_id}"
    h_src_col = f"humi_{source_id}"
    ah_tgt_col = f"a_humi_{target_id}"
    ah_src_col = f"a_humi_{source_id}"
    f_tgt_col = f"sensor_or_calc_{target_id}"
    f_src_col = f"sensor_or_calc_{source_id}"

    tsd_cols = set(get_table_columns(target_conn, "table_sensor_data"))
    if not {t_tgt_col, t_src_col, h_tgt_col, h_src_col, f_tgt_col, f_src_col}.issubset(tsd_cols):
        return stats

    has_ah = {ah_tgt_col, ah_src_col}.issubset(tsd_cols)
    cur = target_conn.cursor()

    def _extract_pairs(rows: List[sqlite3.Row]) -> List[Tuple[int, float, Optional[float]]]:
        extracted: List[Tuple[int, float, Optional[float]]] = []
        for r in rows:
            rd = dict(r)
            tt, ts = rd.get(t_tgt_col), rd.get(t_src_col)
            ht, hs = rd.get(h_tgt_col), rd.get(h_src_col)
            if tt is None or ts is None or ht is None or hs is None:
                continue
            ah_t = rd.get(ah_tgt_col) if has_ah else None
            ah_s = rd.get(ah_src_col) if has_ah else None
            if ah_t is None:
                ah_t = _calc_ah(float(tt), float(ht))
            if ah_s is None:
                ah_s = _calc_ah(float(ts), float(hs))
            ratio: Optional[float] = None
            if ah_t and ah_s and float(ah_s) > 0:
                val = float(ah_t) / float(ah_s)
                if 0.5 <= val <= 2.0:
                    ratio = val
            extracted.append((int(rd["id"]), float(tt) - float(ts), ratio))
        return extracted

    cur.execute(
        f"SELECT * FROM table_sensor_data "
        f"WHERE id BETWEEN ? AND ? AND {f_tgt_col} = 1 AND {f_src_col} = 1 "
        f"ORDER BY id ASC",
        (start_id, end_id),
    )
    pairs = _extract_pairs(cur.fetchall())
    stats["real_pairs"] = len(pairs)

    cur.execute("SELECT * FROM table_sensor_data WHERE id = ?", (start_id,))
    start_row = cur.fetchall()
    start_pairs = _extract_pairs(start_row)
    if start_pairs:
        stats["start_diff"] = round(start_pairs[0][1], 2)

    if len(pairs) < 3:
        return stats

    stats["diff_median"] = round(float(statistics.median([p[1] for p in pairs])), 2)
    stats["diff_end"] = round(pairs[-1][1], 2)
    ratios = [p[2] for p in pairs if p[2] is not None]
    if ratios:
        stats["ah_ratio_median"] = round(float(statistics.median(ratios)), 3)

    cur.execute(
        f"SELECT * FROM table_sensor_data "
        f"WHERE id < ? AND {f_tgt_col} = 1 AND {f_src_col} = 1 "
        f"ORDER BY id DESC LIMIT 18",
        (start_id,),
    )
    before_pairs = _extract_pairs(cur.fetchall())[:6]
    if before_pairs:
        stats["diff_before"] = round(float(statistics.median([p[1] for p in before_pairs])), 2)

    return stats


def migrate_period_link_stats_v3(
    target_conn: sqlite3.Connection,
    legacy_files: List[Path],
    ts_to_id: Dict[str, int],
    enabled_tables: Set[str],
) -> None:
    """
    Preserve historical period coefficients from 3.x ventilation_table and history_of_heating
    into 4.0.0 period_link_stats, then backfill missing link entries from migrated sensor history.
    """
    table_name = "period_link_stats"
    print(t("stats_section", table=table_name))
    if table_name not in enabled_tables:
        print(t("stats_disabled", table=table_name))
        return

    target_columns = get_table_columns(target_conn, table_name)
    if not target_columns:
        print(t("stats_missing", table=table_name))
        return

    cursor = target_conn.cursor()
    cursor.execute("SELECT id, target_sensor_id, source_sensor_id, link_type FROM sensor_links ORDER BY id ASC;")
    links = [dict(r) for r in cursor.fetchall()]
    if not links:
        print(t("stats_no_links", table=table_name))
        return

    links_by_pair: Dict[Tuple[int, int], int] = {
        (int(lk["target_sensor_id"]), int(lk["source_sensor_id"])): int(lk["id"])
        for lk in links
    }

    cursor.execute(f"SELECT period_kind, period_id, link_id FROM {table_name};")
    existing_keys: Set[Tuple[str, int, int]] = {
        (str(r[0]), int(r[1]), int(r[2])) for r in cursor.fetchall()
    }
    print(t("stats_existing", table=table_name, count=len(existing_keys)))

    stat_mapping = TABLE_FIELD_MAPPING.get(table_name, {})
    insert_sql = (
        "INSERT INTO period_link_stats "
        "(period_kind, period_id, link_id, real_pairs, start_diff, "
        "diff_before, diff_median, diff_end, ah_ratio_median) "
        "VALUES (:period_kind, :period_id, :link_id, :real_pairs, :start_diff, "
        ":diff_before, :diff_median, :diff_end, :ah_ratio_median);"
    )

    period_sources = (
        ("ventilation", "ventilation_table", "status_ventilation", "stop_vent_plus"),
        ("heating", "history_of_heating", "status_heating", "stop_heat_plus"),
    )

    total_added = 0

    # 1. Переносим коэффициенты, сохранённые непосредственно в таблицах 3.x
    for backup_path in legacy_files:
        try:
            with open_db(backup_path, read_only=True) as backup_conn:
                tsd_cols = get_table_columns(backup_conn, "table_sensor_data")
                has_tsd_ts = "timestamp" in tsd_cols

                for kind, src_table, status_col, stop_col in period_sources:
                    if src_table not in enabled_tables:
                        continue
                    src_cols = get_table_columns(backup_conn, src_table)
                    if not src_cols or status_col not in src_cols or stop_col not in src_cols:
                        continue

                    legacy_stat_cols = [c for c in stat_mapping if c in src_cols and stat_mapping[c]]
                    if not legacy_stat_cols:
                        continue

                    has_src_ts = "timestamp" in src_cols
                    has_src_id = "id" in src_cols
                    can_join_tsd = has_src_id and has_tsd_ts
                    if not has_src_ts and not can_join_tsd:
                        continue

                    if has_src_ts and can_join_tsd:
                        ts_expr = "COALESCE(tbl.timestamp, tsd.timestamp)"
                        join_sql = "LEFT JOIN table_sensor_data AS tsd ON tsd.id = tbl.id "
                    elif has_src_ts:
                        ts_expr = "tbl.timestamp"
                        join_sql = ""
                    else:
                        ts_expr = "tsd.timestamp"
                        join_sql = "INNER JOIN table_sensor_data AS tsd ON tsd.id = tbl.id "

                    sel_stats = ", ".join(f"tbl.{c}" for c in legacy_stat_cols)
                    b_cur = backup_conn.cursor()
                    b_cur.execute(
                        f"SELECT {ts_expr} AS __ts__, tbl.{status_col} AS __status__, "
                        f"tbl.{stop_col} AS __stop__, {sel_stats} "
                        f"FROM {src_table} AS tbl "
                        f"{join_sql}"
                        f"WHERE {ts_expr} IS NOT NULL "
                        f"ORDER BY {ts_expr} ASC"
                    )

                    rows_to_insert: List[Dict[str, Any]] = []
                    for row in b_cur.fetchall():
                        rd = dict(row)
                        if int(rd.get("__status__") or 0) != 0 or int(rd.get("__stop__") or 0) <= 0:
                            continue

                        new_period_id = ts_to_id.get(rd["__ts__"])
                        if new_period_id is None:
                            continue

                        has_any_val = any(rd.get(c) is not None for c in legacy_stat_cols)
                        if not has_any_val:
                            continue

                        mapped_row: Dict[str, Any] = {
                            "real_pairs": 0,
                            "start_diff": None,
                            "diff_before": None,
                            "diff_median": None,
                            "diff_end": None,
                            "ah_ratio_median": None,
                        }
                        for old_c in legacy_stat_cols:
                            new_c = stat_mapping[old_c]
                            if new_c:
                                mapped_row[new_c] = rd.get(old_c)

                        if mapped_row["real_pairs"] is None:
                            mapped_row["real_pairs"] = 0
                        if mapped_row["ah_ratio_median"] is not None:
                            try:
                                if float(mapped_row["ah_ratio_median"]) <= 0:
                                    mapped_row["ah_ratio_median"] = None
                            except (TypeError, ValueError):
                                mapped_row["ah_ratio_median"] = None

                        matched_link_id = _match_legacy_link_id(
                            target_conn,
                            new_period_id,
                            links_by_pair,
                            mapped_row.get("start_diff"),
                            mapped_row.get("diff_median"),
                        )
                        key = (kind, new_period_id, matched_link_id)
                        if key in existing_keys:
                            continue

                        mapped_row["period_kind"] = kind
                        mapped_row["period_id"] = new_period_id
                        mapped_row["link_id"] = matched_link_id
                        rows_to_insert.append(mapped_row)
                        existing_keys.add(key)

                    if rows_to_insert:
                        target_conn.executemany(insert_sql, rows_to_insert)
                        target_conn.commit()
                        total_added += len(rows_to_insert)
                        print(t("stats_legacy_added", file=backup_path.name, kind=kind, count=len(rows_to_insert)))

        except sqlite3.Error as e:
            target_conn.rollback()
            print(t("dependent_file_error", table=table_name, file=backup_path.name, error=e))

    # 2. Досчитываем недостающую статистику для остальных связей (например, #2 <-> #3) по перенесённой истории
    cursor.execute("SELECT MAX(id) FROM table_sensor_data;")
    max_tsd_row = cursor.fetchone()
    last_id = int(max_tsd_row[0]) if max_tsd_row and max_tsd_row[0] is not None else 0

    backfill_rows: List[Dict[str, Any]] = []
    if last_id > 0:
        for kind, target_tbl, status_col, stop_col in period_sources:
            if not get_table_columns(target_conn, target_tbl):
                continue
            cursor.execute(
                f"SELECT id, {stop_col} FROM {target_tbl} "
                f"WHERE {status_col} = 0 AND IFNULL({stop_col}, 0) > 0 ORDER BY id ASC;"
            )
            for p_row in cursor.fetchall():
                start_id = int(p_row[0])
                end_id = start_id + int(p_row[1] or 0)
                if start_id <= 0 or end_id > last_id:
                    continue
                for lk in links:
                    key = (kind, start_id, int(lk["id"]))
                    if key in existing_keys:
                        continue
                    backfill_rows.append(_compute_stats_from_history(target_conn, kind, start_id, end_id, lk))
                    existing_keys.add(key)

    if backfill_rows:
        target_conn.executemany(insert_sql, backfill_rows)
        target_conn.commit()
        total_added += len(backfill_rows)
        print(t("stats_backfilled", table=table_name, count=len(backfill_rows)))

    print(t("stats_summary", table=table_name, inserted=total_added))


# ==============================================================================
# 7. ТОЧКА ВХОДА ДЛЯ АВТОНОМНОГО ЗАПУСКА И ВЫЗОВА ИЗ migrator.py
# ==============================================================================


def migrate_v3_files(
    target_db_path: str | Path,
    backup_files: List[Path],
    tables_to_migrate: Optional[Iterable[str]] = None,
) -> None:
    """Migrate a list of legacy 3.x/unversioned SQLite databases into target 4.0.0 DB."""
    enabled_tables = set(tables_to_migrate if tables_to_migrate is not None else TABLES_TO_MIGRATE)

    print("=" * 80)
    print(f" {t('banner_start')}")
    print("=" * 80)

    if not Path(target_db_path).exists():
        print(t("target_missing", db=target_db_path))
        return

    if not backup_files:
        print(t("no_legacy_files"))
        return

    ordered_files = sorted(backup_files, key=backup_sort_key)
    print(t("legacy_files_found", count=len(ordered_files), files=[p.name for p in ordered_files]))

    try:
        with open_db(target_db_path) as target_conn:
            # 1. Заполняем name_sensor (#1 Улица, #2 Подвал, #3 Пол) и создаём колонки *_1..*_3 в table_sensor_data
            seed_name_sensor_table(target_conn, enabled_tables)

            # 2. Заполняем связи восстановления датчиков в sensor_links
            seed_sensor_links_table(target_conn, enabled_tables)

            # 3. Конфигурационные таблицы (если целевые пусты)
            migrate_config_tables(target_conn, ordered_files, enabled_tables)

            # 4. Главная таблица показаний (table_sensor_data + dp_* из api_table)
            migrate_primary_table_v3(target_conn, ordered_files, enabled_tables, "table_sensor_data")

            # 5. Карта timestamp -> id для зависимых таблиц
            ts_to_id = get_timestamp_to_id_map(target_conn)
            print(t("ts_map_ready", count=len(ts_to_id)))

            # 6. Зависимые таблицы истории
            for dep_table in DEPENDENT_TABLE_ORDER:
                migrate_dependent_table_v3(
                    target_conn, ordered_files, dep_table, ts_to_id, enabled_tables
                )

            # 7. Исторические коэффициенты из ventilation_table / history_of_heating -> period_link_stats
            migrate_period_link_stats_v3(target_conn, ordered_files, ts_to_id, enabled_tables)

    except sqlite3.Error as e:
        print(t("db_critical_error", error=e))

    print("\n" + "=" * 80)
    print(f" {t('banner_end')}")
    print("=" * 80)


def main() -> None:
    """Standalone entry point (python run/migrator_3_to_4.py)."""
    target_db_path, sources = resolve_default_paths()
    all_backups = collect_backup_files(sources, target_db_path)

    legacy_files = [p for p in all_backups if is_legacy_v3_filename(p.name)]
    v4_skipped = len(all_backups) - len(legacy_files)
    if v4_skipped > 0:
        print(t("skipped_v4_files", count=v4_skipped))

    migrate_v3_files(target_db_path=target_db_path, backup_files=legacy_files)


if __name__ == "__main__":
    main()
