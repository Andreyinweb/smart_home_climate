# run/run_program.py

import os
import sqlite3
from datetime import datetime
from pathlib import Path
from dotenv import load_dotenv

# Загрузка переменных окружения из файла .env
load_dotenv()

PROJECT_DIR: str = Path.cwd()
DATA_DIR: str = str(os.environ.get("DB_DIR", PROJECT_DIR))
DATA_FILE: str = str(os.environ.get("DB_NAME", "climate_data.sqlite3"))
backup_dir: str = str(os.environ.get("BACKUP", f"{PROJECT_DIR}/backup"))
database_file = DATA_DIR + "/" + DATA_FILE


def check_or_create_database(db_file):
    if not os.path.exists(db_file):
        print(f"Файл базы данных '{db_file}' не найден. Создаем новый...")
        try:
            dir_path = os.path.dirname(db_file) or "."
            if dir_path and not os.path.exists(dir_path):
                os.makedirs(dir_path, exist_ok=True)
            if dir_path and not os.access(dir_path, os.W_OK):
                raise PermissionError(f"Нет прав на запись в директорию: {dir_path}")
            open(db_file, "a").close()
            print(f"Файл '{db_file}' успешно создан.")
        except Exception as e:
            print(f"Ошибка при создании базы данных: {type(e).__name__}: {e}")
    else:
        print(f"Файл базы данных '{db_file}' уже существует.")


def create_table(db_path, table_name, fields):
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()
        cursor.execute("PRAGMA foreign_keys = ON;")

        cursor.execute(f"""
        SELECT count(*) FROM sqlite_master 
        WHERE type='table' AND name='{table_name}'
        """)

        if cursor.fetchone()[0] > 0:
            print(f"Таблица '{table_name}' уже существует в базе данных.")
            conn.close()
            return False

        cursor.executescript(f"""
            PRAGMA foreign_keys = ON;
            CREATE TABLE IF NOT EXISTS {table_name}
            {fields}
        """)

        conn.commit()
        conn.close()
        print(f"Таблица '{table_name}' успешно создана.")
        return True
    except sqlite3.Error as e:
        print(f"Ошибка при создании таблицы: {e}")
        return False
    except Exception as e:
        print(f"Неожиданная ошибка: {e}")
        return False


if __name__ == "__main__":

    check_or_create_database(database_file)

# Создаём таблицу settings_table    
    fields_db = """ (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp TEXT,
        mode TEXT,  
        interval_seconds INTEGER, 
        previous_interval_in_seconds INTEGER, 
        max_retries INTEGER,     
        website_return_time INTEGER,    
        absolute_humidity_tolerance REAL,  
        minimum_humidity  REAL, 
        target_rh REAL,   
        dangerous_humidity REAL,   
        price_gas REAL,   
        hot_water_per_hour REAL, 
        minimum_temperature  REAL, 
        target_temperature REAL,
        maximum_temperature REAL,
        hysteresis_temperature REAL,
        programmer_mode TEXT,
        humidity_programmer BOOLEAN
        ) """

    create_table(db_path=database_file, table_name="settings_table", fields=fields_db)

# Создаём таблицу name_sensor
    fields_db = """ (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        mac TEXT,
        room TEXT,
        height REAL NOT NULL DEFAULT 0.0,
        role TEXT NOT NULL DEFAULT 'monitor',
        is_real BOOLEAN NOT NULL DEFAULT 1,
        branch INTEGER NOT NULL DEFAULT 0,
        sort_order INTEGER NOT NULL DEFAULT 0,
        enabled BOOLEAN NOT NULL DEFAULT 1,
        updated_at TEXT
    ) """

    create_table(db_path=database_file, table_name="name_sensor", fields=fields_db)

# Создаём таблицу table_sensor_data
    fields_db = """ (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp TEXT NOT NULL,
        temp_1 REAL,
        humi_1 REAL,
        a_humi_1 REAL,
        dp_1 REAL,
        voltage_1 REAL,
        sensor_or_calc_1 BOOLEAN
    ) """

    create_table(
        db_path=database_file, table_name="table_sensor_data", fields=fields_db
    )

# Создаём таблицу gas_table
    fields_db = """ (
        id INTEGER PRIMARY KEY REFERENCES table_sensor_data(id) ON DELETE CASCADE,
        timestamp TEXT NOT NULL,
        start_of_month_gas_meter REAL,
        gas_meter REAL,
        gas_difference REAL,
        average_street_temp REAL,
        average_indoor_temp REAL,
        delta_T REAL,
        gas_per_hour REAL,
        gas_per_day REAL,
        gas_per_month REAL,
        gas_interval_hour REAL,
        gas_interval_day REAL,
        hot_water_per_month REAL,
        hot_water_per_hour REAL,
        coefficient_gas REAL,
        price_gas REAL,
        cost_of_gas REAL,
        gas_forecast REAL,
        projected_price REAL
    )  """

    create_table(db_path=database_file, table_name="gas_table", fields=fields_db)

# Создаём таблицу sensor_links
    fields_db = """ (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        target_sensor_id INTEGER NOT NULL,
        source_sensor_id INTEGER NOT NULL,
        link_type TEXT NOT NULL DEFAULT 'fallback',
        temp_offset REAL NOT NULL DEFAULT 0.0,
        temp_gradient_per_m REAL NOT NULL DEFAULT 0.0,
        ah_ratio REAL NOT NULL DEFAULT 1.0,
        priority INTEGER NOT NULL DEFAULT 1
    ) """
    create_table(db_path=database_file, table_name="sensor_links", fields=fields_db)

# Создаём таблицу ventilation_table
    fields_db = """ (
        id INTEGER PRIMARY KEY REFERENCES table_sensor_data(id) ON DELETE CASCADE,
        status_ventilation BOOLEAN NOT NULL,
        stop_vent_plus INTEGER
    ) """

    create_table(
        db_path=database_file, table_name="ventilation_table", fields=fields_db
    )

# Создаём таблицу history_of_heating
    fields_db = """ (
        id INTEGER PRIMARY KEY REFERENCES table_sensor_data(id) ON DELETE CASCADE,
        status_heating BOOLEAN,
        stop_heat_plus INTEGER,
        automation_start BOOLEAN,
        automation_stop BOOLEAN
        ) """

    create_table(db_path=database_file, table_name="history_of_heating", fields=fields_db)

# Создаём таблицу sensor_links
    fields_db = """ (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        target_sensor_id INTEGER NOT NULL,
        source_sensor_id INTEGER NOT NULL,
        link_type TEXT NOT NULL DEFAULT 'fallback',
        temp_offset REAL NOT NULL DEFAULT 0.0,
        temp_gradient_per_m REAL NOT NULL DEFAULT 0.0,
        ah_ratio REAL NOT NULL DEFAULT 1.0,
        priority INTEGER NOT NULL DEFAULT 1
    ) """

    create_table(db_path=database_file, table_name="sensor_links", fields=fields_db)

# Создаём таблицу period_link_stats
    fields_db = """ (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        period_kind TEXT NOT NULL,
        period_id INTEGER NOT NULL,
        link_id INTEGER NOT NULL REFERENCES sensor_links(id) ON DELETE CASCADE,
        real_pairs INTEGER NOT NULL DEFAULT 0,
        start_diff REAL,
        diff_before REAL,
        diff_median REAL,
        diff_end REAL,
        ah_ratio_median REAL,
        UNIQUE(period_kind, period_id, link_id)
    )  """

    create_table(db_path=database_file, table_name="period_link_stats", fields=fields_db)

# Таблица сырых данных с сайта (weather_site_table)
    fields_db = """ (
        id INTEGER PRIMARY KEY REFERENCES table_sensor_data(id) ON DELETE CASCADE,
        timestamp TEXT NOT NULL,
        site_temp REAL NOT NULL,
        site_humi REAL NOT NULL,
        site_ah REAL NOT NULL,
        name_site TEXT
    )
    """
    create_table(
        db_path=database_file, table_name="weather_site_table", fields=fields_db
    )

# Таблица часовых калибровочных коэффициентов (hourly_coefficients_table)
    fields_db = """ (
        hour INTEGER PRIMARY KEY,
        delta_temp REAL DEFAULT 0.0,
        delta_ah REAL DEFAULT 0.0,
        samples_count INTEGER DEFAULT 0,
        updated_at TEXT
    )
    """
    if create_table(
        db_path=database_file, table_name="hourly_coefficients_table", fields=fields_db
    ):
        try:
            conn = sqlite3.connect(database_file)
            cursor = conn.cursor()
            for h in range(24):
                cursor.execute(
                    "INSERT OR IGNORE INTO hourly_coefficients_table (hour, delta_temp, delta_ah, samples_count) VALUES (?, 0.0, 0.0, 0)",
                    (h,),
                )
            conn.commit()
            conn.close()
            print(
                "Инициализирована таблица 'hourly_coefficients_table' 24 часовыми записями."
            )
        except Exception as e:
            print(f"Ошибка заполнения hourly_coefficients_table: {e}")

# Создаём таблицу relay_table
    fields_db = """ (
        id INTEGER PRIMARY KEY,
        timestamp_start TEXT,
        timestamp_stop TEXT
        )
        """
    create_table(db_path=database_file, table_name="relay_table", fields=fields_db)

# Создаём таблицу heating_table
    fields_db = """ (
        id INTEGER PRIMARY KEY,
        period_end TEXT,
        temperature_start REAL,
        temperature_stop REAL,
        status_heating BOOLEAN,
        week_mode TEXT,
        now_id INTEGER,
        next_id INTEGER,
        humidity_min REAL,
        humidity_max REAL,
        updated_at TEXT
        )
        """
    create_table(db_path=database_file, table_name="heating_table", fields=fields_db)

# Создаём таблицу programmer_const
    fields_db = """ (
        id INTEGER PRIMARY KEY,
        const_min REAL,
        const_max REAL,
        updated_at TEXT
        ) """
    
    create_table(db_path=database_file, table_name="programmer_const", fields=fields_db)

# Создаём таблицу programmer_temporarily
    fields_db = """ (
        id INTEGER PRIMARY KEY,
        temporarily REAL,
        temporarily_time TEXT,
        updated_at TEXT
        )
        """
    create_table(
        db_path=database_file, table_name="programmer_temporarily", fields=fields_db
    )

# Создаём таблицу programmer_week.  ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su", "Mo_Su", "Mo_Fr", "Sa_Su"]
# day: ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"],
# weekdays_weekend: ["Mo_Fr", "Sa", "Su"],  weekdays: ["Mo_Fr", "Sa_Su"], week: ["Mo_Su"]
    fields_db = """ (
        id INTEGER PRIMARY KEY,
        week_mode TEXT,
        week_day TEXT,
        week_time TEXT,
        week_temperature REAL,
        updated_at TEXT       
        ) """
    
    create_table(db_path=database_file, table_name="programmer_week", fields=fields_db)

# Таблица programmer_week:  id INTEGER PRIMARY KEY, now_id INTEGER, next_id INTEGER, week_mode TEXT,
# week_day TEXT, week_time TEXT, week_temperature REAL,updated_at TEXT
# Она заполняется при старте.
# Логика таблицы: первая строка это системная строка, now_id программа которая сейчас выполняется,
# next_id программа которая выполняется следующей,
# week_mode может принимать значения day, weekdays, weekdays_weekend, week,
# week_day может принимать значения ["Mo", "Tu", "We", "Th", "Fr", "Mo", "Sa", "Mo_Su", "Mo_Fr", "Sa_Su"],
# week_time в первой строке дата время окончания текущего цикла, в других строках время начала цикла.


# Создаём таблицу programmer_humidity_const
    fields_db_humidity = """ (
        id INTEGER PRIMARY KEY,
        humidity_min REAL,
        humidity_max REAL,
        updated_at TEXT
        ) """
    
    create_table(db_path=database_file, table_name="programmer_humidity_const", fields=fields_db)