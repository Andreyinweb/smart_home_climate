# run/run_program.py
"""
Database initialisation module (run from the project root by run/run.sh, independent of the application code).

It creates the SQLite database file and the tables that are missing. Existing databases and existing tables
are never changed. No rows are inserted: the tables stay empty. Nothing is printed on import.

Messages are printed in the language from the environment variable APP_LANGUAGE (ru, uk, de, en), which run.sh
sets. Without run.sh the language is taken from APP_LANGUAGE in .env. Any other language means English.
run.sh redirects the output of this module to the run_log.log journal.

The names database_file and backup_dir are used by run/migrator.py.
"""

import os
import sqlite3
from contextlib import closing
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    def load_dotenv(*_args, **_kwargs):
        return False

# Load variables from the .env file (values already set in the environment are kept)
load_dotenv()

# Project folder: run.sh is always started from it
PROJECT_DIR: Path = Path.cwd()

# Folder and name of the database file, folder of the database backups
DATA_DIR: str = str(os.environ.get("DB_DIR", PROJECT_DIR))
DATA_FILE: str = str(os.environ.get("DB_NAME", "climate_data.sqlite3"))
backup_dir: str = str(os.environ.get("BACKUP", f"{PROJECT_DIR}/backup"))
database_file = DATA_DIR + "/" + DATA_FILE


####################################### Language / Мова #######################################

SUPPORTED_LANGUAGES = ("ru", "uk", "de", "en")
DEFAULT_LANGUAGE = "en"


def normalize_language(value) -> str:
    """Language value -> ru / uk / de / en (default 'en')."""
    code = str(value or "").split(":")[0].strip().lower()[:2]
    if code == "uk":
        code = "uk"
    return code if code in SUPPORTED_LANGUAGES else DEFAULT_LANGUAGE


def detect_language() -> str:
    """Detect language from APP_LANGUAGE environment variable."""
    return normalize_language(os.environ.get("APP_LANGUAGE", ""))


CURRENT_LANGUAGE = detect_language()

MESSAGES = {
    "en": {
        "db_not_found": "Database file '{file}' not found. Creating a new one...",
        "db_created": "File '{file}' created successfully.",
        "db_exists": "Database file '{file}' already exists.",
        "db_error": "Error creating the database: {kind}: {error}",
        "no_write_permission": "No write permission for the folder: {dir}",
        "table_exists": "Table '{table}' already exists in the database.",
        "table_created": "Table '{table}' created successfully.",
        "table_sqlite_error": "Error creating the table: {error}",
        "table_unexpected_error": "Unexpected error: {error}",
    },
    "ru": {
        "db_not_found": "Файл базы данных '{file}' не найден. Создаём новый...",
        "db_created": "Файл '{file}' успешно создан.",
        "db_exists": "Файл базы данных '{file}' уже существует.",
        "db_error": "Ошибка при создании базы данных: {kind}: {error}",
        "no_write_permission": "Нет прав на запись в папку: {dir}",
        "table_exists": "Таблица '{table}' уже существует в базе данных.",
        "table_created": "Таблица '{table}' успешно создана.",
        "table_sqlite_error": "Ошибка при создании таблицы: {error}",
        "table_unexpected_error": "Неожиданная ошибка: {error}",
    },
    "uk": {
        "db_not_found": "Файл бази даних '{file}' не знайдено. Створюємо новий...",
        "db_created": "Файл '{file}' успішно створено.",
        "db_exists": "Файл бази даних '{file}' уже існує.",
        "db_error": "Помилка під час створення бази даних: {kind}: {error}",
        "no_write_permission": "Немає прав на запис у папку: {dir}",
        "table_exists": "Таблиця '{table}' уже існує в базі даних.",
        "table_created": "Таблицю '{table}' успішно створено.",
        "table_sqlite_error": "Помилка під час створення таблиці: {error}",
        "table_unexpected_error": "Неочікувана помилка: {error}",
    },
    "de": {
        "db_not_found": "Datenbankdatei '{file}' nicht gefunden. Es wird eine neue erstellt...",
        "db_created": "Datei '{file}' erfolgreich erstellt.",
        "db_exists": "Datenbankdatei '{file}' existiert bereits.",
        "db_error": "Fehler beim Erstellen der Datenbank: {kind}: {error}",
        "no_write_permission": "Keine Schreibrechte für den Ordner: {dir}",
        "table_exists": "Tabelle '{table}' existiert bereits in der Datenbank.",
        "table_created": "Tabelle '{table}' erfolgreich erstellt.",
        "table_sqlite_error": "Fehler beim Erstellen der Tabelle: {error}",
        "table_unexpected_error": "Unerwarteter Fehler: {error}",
    },
}


def t(key: str, **params) -> str:
    """Message text in CURRENT_LANGUAGE with parameters formatted (fallback: English)."""
    template = MESSAGES.get(CURRENT_LANGUAGE, {}).get(key) or MESSAGES[DEFAULT_LANGUAGE].get(key, key)
    return template.format(**params)


################################## Table fields / Поля таблиць ##################################

SETTINGS_TABLE = [
    "id INTEGER PRIMARY KEY AUTOINCREMENT",
    "timestamp TEXT",
    "interval_seconds INTEGER",
    "previous_interval_in_seconds INTEGER",
    "max_retries INTEGER",
    "website_return_time INTEGER",
    "absolute_humidity_tolerance REAL",
    "minimum_humidity REAL",
    "target_rh REAL",
    "dangerous_humidity REAL",
    "price_gas REAL",
    "hot_water_per_hour REAL",
    "minimum_temperature REAL",
    "target_temperature REAL",
    "maximum_temperature REAL",
    "hysteresis_temperature REAL",
    "programmer_mode TEXT",
    "humidity_programmer BOOLEAN",
    "language TEXT DEFAULT 'en'",
]

NAME_SENSOR_TABLE = [
    "id INTEGER PRIMARY KEY",
    "name TEXT NOT NULL",
    "mac TEXT",
    "room TEXT",
    "height REAL NOT NULL DEFAULT 0.0",
    "role TEXT NOT NULL DEFAULT 'monitor'",
    "is_real BOOLEAN NOT NULL DEFAULT 1",
    "branch INTEGER NOT NULL DEFAULT 0",
    "sort_order INTEGER NOT NULL DEFAULT 0",
    "enabled BOOLEAN NOT NULL DEFAULT 1",
    "updated_at TEXT",
]

TABLE_SENSOR_DATA_TABLE = [
    "id INTEGER PRIMARY KEY AUTOINCREMENT",
    "timestamp TEXT NOT NULL",
    "temp_1 REAL",
    "humi_1 REAL",
    "a_humi_1 REAL",
    "dp_1 REAL",
    "voltage_1 REAL",
    "sensor_or_calc_1 BOOLEAN",
]

GAS_TABLE = [
    "id INTEGER PRIMARY KEY REFERENCES table_sensor_data(id) ON DELETE CASCADE",
    "timestamp TEXT NOT NULL",
    "start_of_month_gas_meter REAL",
    "gas_meter REAL",
    "coolant_temp REAL",
    "gas_difference REAL",
    "average_street_temp REAL",
    "average_indoor_temp REAL",
    "delta_T REAL",
    "gas_per_hour REAL",
    "gas_per_day REAL",
    "gas_per_month REAL",
    "boiler_hours_month REAL",
    "gas_per_boiler_hour REAL",
    "gas_interval_hour REAL",
    "gas_interval_day REAL",
    "boiler_hours_interval REAL",
    "gas_interval_boiler_hour REAL",
    "delta_T_interval REAL",
    "interval_coefficient_gas REAL",
    "hot_water_per_month REAL",
    "hot_water_per_hour REAL",
    "coefficient_gas REAL",
    "price_gas REAL",
    "cost_of_gas REAL",
    "gas_forecast REAL",
    "projected_price REAL",
]

SENSOR_LINKS_TABLE = [
    "id INTEGER PRIMARY KEY AUTOINCREMENT",
    "target_sensor_id INTEGER NOT NULL",
    "source_sensor_id INTEGER NOT NULL",
    "link_type TEXT NOT NULL DEFAULT 'fallback'",
    "temp_offset REAL NOT NULL DEFAULT 0.0",
    "temp_gradient_per_m REAL NOT NULL DEFAULT 0.0",
    "ah_ratio REAL NOT NULL DEFAULT 1.0",
    "priority INTEGER NOT NULL DEFAULT 1",
    "auto_calibrated_at TEXT",
    "calibration_pairs INTEGER NOT NULL DEFAULT 0",
]

MANUAL_SENSOR_READINGS_TABLE = [
    "id INTEGER PRIMARY KEY AUTOINCREMENT",
    "sensor_id INTEGER NOT NULL REFERENCES name_sensor(id) ON DELETE CASCADE",
    "timestamp TEXT NOT NULL",
    "cycle_id INTEGER REFERENCES table_sensor_data(id) ON DELETE SET NULL",
    "temp REAL NOT NULL",
    "humi REAL",
    "a_humi REAL",
    "system_state TEXT NOT NULL DEFAULT 'rest'",
    "applied_calibration BOOLEAN NOT NULL DEFAULT 0",
    "notes TEXT",
    "created_at TEXT NOT NULL",
]

# Dynamic heating branches table (starts empty; users create branches as needed).
HEATING_BRANCHES_TABLE = [
    "id INTEGER PRIMARY KEY AUTOINCREMENT",
    "name TEXT NOT NULL",
    "is_active BOOLEAN NOT NULL DEFAULT 1",
    "heat_weight REAL NOT NULL DEFAULT 1.0",
    "loss_coeff_k REAL",
    "sort_order INTEGER NOT NULL DEFAULT 0",
    "updated_at TEXT",
]

# Cycle-by-cycle branch snapshot 1-to-1 with table_sensor_data(id).
HEATING_BRANCH_HISTORY_TABLE = [
    "id INTEGER PRIMARY KEY REFERENCES table_sensor_data(id) ON DELETE CASCADE",
    "active_branches TEXT NOT NULL DEFAULT '[]'",
    "heating_on BOOLEAN NOT NULL DEFAULT 0",
    "updated_at TEXT",
]

VENTILATION_TABLE = [
    "id INTEGER PRIMARY KEY REFERENCES table_sensor_data(id) ON DELETE CASCADE",
    "status_ventilation BOOLEAN NOT NULL",
    "stop_vent_plus INTEGER",
    "prev_programmer_mode TEXT",
    "prev_temporarily REAL",
    "prev_temporarily_time TEXT",
]

HISTORY_OF_HEATING_TABLE = [
    "id INTEGER PRIMARY KEY REFERENCES table_sensor_data(id) ON DELETE CASCADE",
    "status_heating BOOLEAN",
    "stop_heat_plus INTEGER",
    "automation_start BOOLEAN",
    "automation_stop BOOLEAN",
    "active_branches TEXT",
]

PERIOD_LINK_STATS_TABLE = [
    "id INTEGER PRIMARY KEY AUTOINCREMENT",
    "period_kind TEXT NOT NULL",
    "period_id INTEGER NOT NULL",
    "link_id INTEGER NOT NULL REFERENCES sensor_links(id) ON DELETE CASCADE",
    "branch_state TEXT NOT NULL DEFAULT 'both_on'",
    "real_pairs INTEGER NOT NULL DEFAULT 0",
    "start_diff REAL",
    "diff_before REAL",
    "diff_median REAL",
    "diff_end REAL",
    "ah_ratio_median REAL",
    "UNIQUE(period_kind, period_id, link_id, branch_state)",
]

WEATHER_SITE_TABLE = [
    "id INTEGER PRIMARY KEY REFERENCES table_sensor_data(id) ON DELETE CASCADE",
    "timestamp TEXT NOT NULL",
    "site_temp REAL NOT NULL",
    "site_humi REAL NOT NULL",
    "site_ah REAL NOT NULL",
    "name_site TEXT",
]

RELAY_TABLE = [
    "id INTEGER PRIMARY KEY",
    "timestamp_start TEXT",
    "timestamp_stop TEXT",
]

HEATING_TABLE = [
    "id INTEGER PRIMARY KEY",
    "name_id_temp INTEGER",
    "name_id_humi INTEGER",
    "period_end TEXT",
    "temperature_start REAL",
    "temperature_stop REAL",
    "status_heating BOOLEAN",
    "week_mode TEXT",
    "now_id INTEGER",
    "next_id INTEGER",
    "humidity_min REAL",
    "humidity_max REAL",
    "updated_at TEXT",
]

PROGRAMMER_CONST_TABLE = [
    "id INTEGER PRIMARY KEY",
    "name_id INTEGER",
    "const_min REAL",
    "const_max REAL",
    "updated_at TEXT",
]

PROGRAMMER_TEMPORARILY_TABLE = [
    "id INTEGER PRIMARY KEY",
    "name_id INTEGER",
    "temporarily REAL",
    "temporarily_time TEXT",
    "updated_at TEXT",
]

PROGRAMMER_WEEK_TABLE = [
    "id INTEGER PRIMARY KEY",
    "next_id INTEGER",
    "name_id INTEGER",
    "week_mode TEXT",
    "week_day TEXT",
    "week_time TEXT",
    "week_temperature REAL",
    "updated_at TEXT",
]

PROGRAMMER_HUMIDITY_CONST_TABLE = [
    "id INTEGER PRIMARY KEY",
    "name_id INTEGER",
    "humidity_min REAL",
    "humidity_max REAL",
    "updated_at TEXT",
]

# Tables in the order of creation. All tables stay empty on creation.
TABLES = (
    ("settings_table", SETTINGS_TABLE),
    ("heating_branches", HEATING_BRANCHES_TABLE),
    ("name_sensor", NAME_SENSOR_TABLE),
    ("table_sensor_data", TABLE_SENSOR_DATA_TABLE),
    ("gas_table", GAS_TABLE),
    ("sensor_links", SENSOR_LINKS_TABLE),
    ("manual_sensor_readings", MANUAL_SENSOR_READINGS_TABLE),
    ("heating_branch_history", HEATING_BRANCH_HISTORY_TABLE),
    ("ventilation_table", VENTILATION_TABLE),
    ("history_of_heating", HISTORY_OF_HEATING_TABLE),
    ("period_link_stats", PERIOD_LINK_STATS_TABLE),
    ("weather_site_table", WEATHER_SITE_TABLE),
    ("relay_table", RELAY_TABLE),
    ("heating_table", HEATING_TABLE),
    ("programmer_const", PROGRAMMER_CONST_TABLE),
    ("programmer_temporarily", PROGRAMMER_TEMPORARILY_TABLE),
    ("programmer_week", PROGRAMMER_WEEK_TABLE),
    ("programmer_humidity_const", PROGRAMMER_HUMIDITY_CONST_TABLE),
)


################################## Functions / Функції ##################################


def check_or_create_database(db_file):
    """Create an empty database file (and its folder) if it does not exist yet."""
    if not os.path.exists(db_file):
        print(t("db_not_found", file=db_file))
        try:
            dir_path = os.path.dirname(db_file) or "."
            if dir_path and not os.path.exists(dir_path):
                os.makedirs(dir_path, exist_ok=True)
            if dir_path and not os.access(dir_path, os.W_OK):
                raise PermissionError(t("no_write_permission", dir=dir_path))
            open(db_file, "a").close()
            print(t("db_created", file=db_file))
        except Exception as e:
            print(t("db_error", kind=type(e).__name__, error=e))
    else:
        print(t("db_exists", file=db_file))


def create_table(db_path, table_name, columns):
    """Create table if missing. Existing tables are never modified."""
    try:
        with closing(sqlite3.connect(db_path)) as conn:
            exists = conn.execute(
                "SELECT count(*) FROM sqlite_master WHERE type='table' AND name=?",
                (table_name,),
            ).fetchone()[0]

            if exists > 0:
                print(t("table_exists", table=table_name))
                return False

            body = ",\n    ".join(columns)
            conn.executescript(
                f"PRAGMA foreign_keys = ON;\n"
                f"CREATE TABLE IF NOT EXISTS {table_name} (\n    {body}\n);"
            )
            conn.commit()

        print(t("table_created", table=table_name))
        return True
    except sqlite3.Error as e:
        print(t("table_sqlite_error", error=e))
        return False
    except Exception as e:
        print(t("table_unexpected_error", error=e))
        return False


if __name__ == "__main__":
    check_or_create_database(database_file)
    for table_name, columns in TABLES:
        create_table(db_path=database_file, table_name=table_name, columns=columns)
