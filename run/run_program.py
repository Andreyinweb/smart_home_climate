# run/run_program.py
"""
Database initialisation module (run from the project root by run/run.sh, independent of the application code).

It creates the SQLite database file and the tables that are missing. Existing databases and existing tables
are never changed. No rows are inserted: the tables stay empty. Nothing is printed on import.

Messages are printed in the language from the environment variable APP_LANGUAGE (ru, uk, de, en), which run.sh
sets. Without run.sh the language is taken from APP_LANGUAGE in .env. Any other language means English.
run.sh redirects the output of this module to the run_log.log journal.

The names database_file and backup_dir are used by run/migrator.py.

Модуль ініціалізації бази даних (запускається з кореня проєкту скриптом run/run.sh, не залежить від коду
застосунку).

Він створює файл бази даних SQLite та таблиці, яких бракує. Наявні бази даних і наявні таблиці ніколи не
змінюються. Рядки не додаються: таблиці залишаються порожніми. При імпорті нічого не виводиться.

Повідомлення виводяться мовою зі змінної оточення APP_LANGUAGE (ru, uk, de, en), яку задає run.sh.
Без run.sh мова береться з APP_LANGUAGE у .env. Будь-яка інша мова означає англійську.
run.sh перенаправляє вивід цього модуля в журнал run_log.log.

Імена database_file і backup_dir використовує run/migrator.py.
"""

import os
import sqlite3
from contextlib import closing
from pathlib import Path

from dotenv import load_dotenv

# Load variables from the .env file (values already set in the environment are kept)
# Завантаження змінних з файлу .env (значення, уже задані в оточенні, зберігаються)
load_dotenv()

# Project folder: run.sh is always started from it
# Папка проєкту: run.sh завжди запускається з неї
PROJECT_DIR: Path = Path.cwd()

# Folder and name of the database file, folder of the database backups
# Папка та імʼя файлу бази даних, папка резервних копій бази даних
DATA_DIR: str = str(os.environ.get("DB_DIR", PROJECT_DIR))
DATA_FILE: str = str(os.environ.get("DB_NAME", "climate_data.sqlite3"))
backup_dir: str = str(os.environ.get("BACKUP", f"{PROJECT_DIR}/backup"))
database_file = DATA_DIR + "/" + DATA_FILE


####################################### Language / Мова #######################################

# Supported languages of messages; the first one in the list is not special, English is the fallback
# Підтримувані мови повідомлень; англійська є мовою за замовчуванням
SUPPORTED_LANGUAGES = ("ru", "uk", "de", "en")
DEFAULT_LANGUAGE = "en"


def normalize_language(value) -> str:
    """
    Language value -> ru / uk / de / en. The forms ru_RU.UTF-8, ru_RU:ru and RU become ru, uk becomes uk,
    an unknown or empty language becomes en (the same rules as normalize_lang in run.sh).

    Значення мови -> ru / uk / de / en. Вигляд ru_RU.UTF-8, ru_RU:ru та RU стає ru, uk стає uk,
    невідома або порожня мова стає en (ті самі правила, що normalize_lang у run.sh).
    """
    code = str(value or "").split(":")[0].strip().lower()[:2]
    if code == "uk":
        code = "uk"
    return code if code in SUPPORTED_LANGUAGES else DEFAULT_LANGUAGE


def detect_language() -> str:
    """
    Language of the messages: APP_LANGUAGE from the environment (set by run.sh, or loaded from .env when
    the module is started without run.sh), otherwise English.

    Мова повідомлень: APP_LANGUAGE з оточення (задає run.sh, або завантажена з .env, коли модуль
    запущено без run.sh), інакше англійська.
    """
    return normalize_language(os.environ.get("APP_LANGUAGE", ""))


CURRENT_LANGUAGE = detect_language()

# Message texts. The placeholders in braces are filled by t(). A missing key falls back to English.
# Тексти повідомлень. Плейсхолдери у фігурних дужках підставляє t(). Відсутній ключ береться з англійської.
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
    """
    Message text in the current language with the parameters filled in (fallback: English, then the key).

    Текст повідомлення поточною мовою з підставленими параметрами (запасний варіант: англійська, потім ключ).
    """
    template = MESSAGES.get(CURRENT_LANGUAGE, {}).get(key) or MESSAGES[DEFAULT_LANGUAGE].get(key, key)
    return template.format(**params)


################################## Table fields / Поля таблиць ##################################
# Every table is a list of column definitions (SQL text). The comments above the lines are only for people:
# they are not written to the database. Do not change the definitions here without a database migration.
# Кожна таблиця — це список визначень стовпців (текст SQL). Коментарі над рядками лише для людей:
# вони не записуються в базу даних. Не змінюйте визначення тут без міграції бази даних.


# Table settings_table: settings of the climate system (one row is the current set of settings).
# Таблиця settings_table: налаштування кліматичної системи (один рядок — поточний набір налаштувань).
SETTINGS_TABLE = [
    # Row id.
    # Ідентифікатор рядка.
    "id INTEGER PRIMARY KEY AUTOINCREMENT",
    # Time when the settings were saved.
    # Час збереження налаштувань.
    "timestamp TEXT",
    # Sensor polling interval, seconds.
    # Інтервал опитування датчиків, секунди.
    "interval_seconds INTEGER",
    # Previous polling interval, seconds (before the last change).
    # Попередній інтервал опитування, секунди (до останньої зміни).
    "previous_interval_in_seconds INTEGER",
    # Maximum number of retries after a failed request.
    # Максимальна кількість повторів після невдалого запиту.
    "max_retries INTEGER",
    # Time parameter for returning to the weather site data after a failure.
    # Часовий параметр повернення до даних сайту погоди після збою.
    "website_return_time INTEGER",
    # Tolerance of the absolute humidity difference used for ventilation, g/m3.
    # Допуск різниці абсолютної вологості, що використовується для провітрювання, г/м3.
    "absolute_humidity_tolerance REAL",
    # Minimum allowed relative humidity, %.
    # Мінімально допустима відносна вологість, %.
    "minimum_humidity REAL",
    # Target relative humidity, %.
    # Цільова відносна вологість, %.
    "target_rh REAL",
    # Dangerous relative humidity (risk of mold and condensation), %.
    # Небезпечна відносна вологість (ризик цвілі та конденсату), %.
    "dangerous_humidity REAL",
    # Gas price per cubic meter.
    # Ціна газу за кубічний метр.
    "price_gas REAL",
    # Gas used for hot water per hour, m3/h.
    # Витрата газу на гарячу воду за годину, м3/год.
    "hot_water_per_hour REAL",
    # Minimum allowed temperature, °C.
    # Мінімально допустима температура, °C.
    "minimum_temperature REAL",
    # Target temperature, °C.
    # Цільова температура, °C.
    "target_temperature REAL",
    # Maximum allowed temperature, °C.
    # Максимально допустима температура, °C.
    "maximum_temperature REAL",
    # Temperature hysteresis (dead band) for switching the heating, °C.
    # Гістерезис температури (мертва зона) для перемикання опалення, °C.
    "hysteresis_temperature REAL",
    # Mode of the temperature programmer (constant, temporary or weekly schedule).
    # Режим програматора температури (постійний, тимчасовий або тижневий розклад).
    "programmer_mode TEXT",
    # Humidity programmer: 1 is on, 0 is off.
    # Програматор вологості: 1 — увімкнено, 0 — вимкнено.
    "humidity_programmer BOOLEAN",
    # Language of the system: ru, uk, de or en.
    # Мова системи: ru, uk, de або en.
    "language TEXT DEFAULT 'en'",
]

# Table name_sensor: directory of sensors, real (physical) and virtual (calculated).
# Таблиця name_sensor: довідник датчиків, справжніх (фізичних) і віртуальних (розрахункових).
NAME_SENSOR_TABLE = [
    # Sensor id. The number is used in the column names of table_sensor_data (temp_<id> and so on).
    # Ідентифікатор датчика. Число використовується в іменах стовпців table_sensor_data (temp_<id> тощо).
    "id INTEGER PRIMARY KEY",
    # Sensor name shown to the user.
    # Назва датчика, яку бачить користувач.
    "name TEXT NOT NULL",
    # Bluetooth MAC address (empty for a virtual sensor).
    # MAC-адреса Bluetooth (порожня для віртуального датчика).
    "mac TEXT",
    # Room where the sensor is installed.
    # Кімната, де встановлено датчик.
    "room TEXT",
    # Installation height, m.
    # Висота встановлення, м.
    "height REAL NOT NULL DEFAULT 0.0",
    # Role of the sensor in the system, 'monitor' by default.
    # Роль датчика в системі, за замовчуванням 'monitor'.
    "role TEXT NOT NULL DEFAULT 'monitor'",
    # 1 is a real (physical) sensor, 0 is a virtual (calculated) sensor.
    # 1 — справжній (фізичний) датчик, 0 — віртуальний (розрахунковий) датчик.
    "is_real BOOLEAN NOT NULL DEFAULT 1",
    # Branch (group) number of the sensor.
    # Номер гілки (групи) датчика.
    "branch INTEGER NOT NULL DEFAULT 0",
    # Position of the sensor in lists.
    # Позиція датчика в списках.
    "sort_order INTEGER NOT NULL DEFAULT 0",
    # 1 is active, 0 is switched off (archived).
    # 1 — активний, 0 — вимкнений (в архіві).
    "enabled BOOLEAN NOT NULL DEFAULT 1",
    # Time of the last change of the record.
    # Час останньої зміни запису.
    "updated_at TEXT",
]

# Table table_sensor_data: history of sensor readings, one row per polling cycle. The columns below belong
# to the sensor with id 1 (suffix _1); columns of other sensors have their id as the suffix.
# Таблиця table_sensor_data: історія показань датчиків, один рядок на цикл опитування. Стовпці нижче
# належать датчику з id 1 (суфікс _1); стовпці інших датчиків мають їхній id як суфікс.
TABLE_SENSOR_DATA_TABLE = [
    # Row id (polling cycle number). Other history tables refer to it.
    # Ідентифікатор рядка (номер циклу опитування). Інші таблиці історії посилаються на нього.
    "id INTEGER PRIMARY KEY AUTOINCREMENT",
    # Time of the polling cycle.
    # Час циклу опитування.
    "timestamp TEXT NOT NULL",
    # Temperature, °C.
    # Температура, °C.
    "temp_1 REAL",
    # Relative humidity, %.
    # Відносна вологість, %.
    "humi_1 REAL",
    # Absolute humidity, g/m3.
    # Абсолютна вологість, г/м3.
    "a_humi_1 REAL",
    # Dew point, °C.
    # Точка роси, °C.
    "dp_1 REAL",
    # Battery voltage, V.
    # Напруга батареї, В.
    "voltage_1 REAL",
    # 1 is a value from a live sensor, 0 is a calculated or restored value.
    # 1 — значення з живого датчика, 0 — розрахункове або відновлене значення.
    "sensor_or_calc_1 BOOLEAN",
]

# Table gas_table: gas consumption and cost, one row per polling cycle.
# Таблиця gas_table: витрата та вартість газу, один рядок на цикл опитування.
GAS_TABLE = [
    # Row id, the same as in table_sensor_data (the row is deleted together with it).
    # Ідентифікатор рядка, той самий, що в table_sensor_data (рядок видаляється разом з ним).
    "id INTEGER PRIMARY KEY REFERENCES table_sensor_data(id) ON DELETE CASCADE",
    # Time of the record.
    # Час запису.
    "timestamp TEXT NOT NULL",
    # Gas meter reading at the start of the month, m3.
    # Показання лічильника газу на початок місяця, м3.
    "start_of_month_gas_meter REAL",
    # Current gas meter reading, m3.
    # Поточне показання лічильника газу, м3.
    "gas_meter REAL",
    # Gas consumed since the start of the month, m3.
    # Спожито газу з початку місяця, м3.
    "gas_difference REAL",
    # Average outdoor temperature, °C.
    # Середня температура надворі, °C.
    "average_street_temp REAL",
    # Average indoor temperature, °C.
    # Середня температура в приміщенні, °C.
    "average_indoor_temp REAL",
    # Difference between the indoor and outdoor temperature, °C.
    # Різниця температур у приміщенні та надворі, °C.
    "delta_T REAL",
    # Cumulative average gas consumption per hour, m3/h.
    # Накопичена середня витрата газу за годину, м3/год.
    "gas_per_hour REAL",
    # Cumulative average gas consumption per day, m3/day.
    # Накопичена середня витрата газу за добу, м3/добу.
    "gas_per_day REAL",
    # Cumulative gas consumption per month, m3.
    # Накопичена витрата газу за місяць, м3.
    "gas_per_month REAL",
    # Gas consumption per hour in the last interval, m3/h.
    # Витрата газу за годину в останньому інтервалі, м3/год.
    "gas_interval_hour REAL",
    # Gas consumption per day in the last interval, m3/day.
    # Витрата газу за добу в останньому інтервалі, м3/добу.
    "gas_interval_day REAL",
    # Difference between the indoor and outdoor temperature in the last interval, °C.
    # Різниця температур у приміщенні та надворі в останньому інтервалі, °C.
    "delta_T_interval REAL",
    # Gas coefficient in the last interval.
    # Коефіцієнт газу в останньому інтервалі.
    "interval_coefficient_gas REAL",
    # Gas used for hot water per month, m3.
    # Витрата газу на гарячу воду за місяць, м3.
    "hot_water_per_month REAL",
    # Gas used for hot water per hour, m3/h.
    # Витрата газу на гарячу воду за годину, м3/год.
    "hot_water_per_hour REAL",
    # Gas coefficient used in the calculations and the forecast.
    # Коефіцієнт газу, що використовується в розрахунках і прогнозі.
    "coefficient_gas REAL",
    # Gas price per cubic meter at the time of the record.
    # Ціна газу за кубічний метр на момент запису.
    "price_gas REAL",
    # Cost of the gas consumed.
    # Вартість спожитого газу.
    "cost_of_gas REAL",
    # Forecast of gas consumption for the month, m3.
    # Прогноз витрати газу за місяць, м3.
    "gas_forecast REAL",
    # Projected cost of gas for the month.
    # Прогнозована вартість газу за місяць.
    "projected_price REAL",
]

# Table sensor_links: rules to restore the values of a sensor from another one (fallback or virtual sensor).
# Таблиця sensor_links: правила відновлення значень датчика з іншого датчика (запасний або віртуальний датчик).
SENSOR_LINKS_TABLE = [
    # Link id.
    # Ідентифікатор звʼязку.
    "id INTEGER PRIMARY KEY AUTOINCREMENT",
    # Sensor whose values are restored (name_sensor.id).
    # Датчик, значення якого відновлюються (name_sensor.id).
    "target_sensor_id INTEGER NOT NULL",
    # Sensor the values are taken from (name_sensor.id).
    # Датчик, з якого беруться значення (name_sensor.id).
    "source_sensor_id INTEGER NOT NULL",
    # Link type: 'fallback' (replaces a real sensor that does not answer) or 'virtual'.
    # Тип звʼязку: 'fallback' (замінює справжній датчик, що не відповідає) або 'virtual'.
    "link_type TEXT NOT NULL DEFAULT 'fallback'",
    # Temperature offset of the target relative to the source, °C.
    # Зсув температури цілі відносно джерела, °C.
    "temp_offset REAL NOT NULL DEFAULT 0.0",
    # Temperature change per meter of height difference, °C/m.
    # Зміна температури на метр різниці висот, °C/м.
    "temp_gradient_per_m REAL NOT NULL DEFAULT 0.0",
    # Ratio of the absolute humidity of the target to the source.
    # Відношення абсолютної вологості цілі до джерела.
    "ah_ratio REAL NOT NULL DEFAULT 1.0",
    # Priority of the link: a smaller number is used first.
    # Пріоритет звʼязку: менше число використовується першим.
    "priority INTEGER NOT NULL DEFAULT 1",
]

# Table ventilation_table: ventilation status for each polling cycle.
# Таблиця ventilation_table: стан провітрювання для кожного циклу опитування.
VENTILATION_TABLE = [
    # Row id, the same as in table_sensor_data (the row is deleted together with it).
    # Ідентифікатор рядка, той самий, що в table_sensor_data (рядок видаляється разом з ним).
    "id INTEGER PRIMARY KEY REFERENCES table_sensor_data(id) ON DELETE CASCADE",
    # Ventilation: 1 is on, 0 is off.
    # Провітрювання: 1 — увімкнено, 0 — вимкнено.
    "status_ventilation BOOLEAN NOT NULL",
    # Number of cycles counted after the ventilation stopped.
    # Кількість циклів, відрахованих після зупинки провітрювання.
    "stop_vent_plus INTEGER",
]

# Table history_of_heating: heating status for each polling cycle.
# Таблиця history_of_heating: стан опалення для кожного циклу опитування.
HISTORY_OF_HEATING_TABLE = [
    # Row id, the same as in table_sensor_data (the row is deleted together with it).
    # Ідентифікатор рядка, той самий, що в table_sensor_data (рядок видаляється разом з ним).
    "id INTEGER PRIMARY KEY REFERENCES table_sensor_data(id) ON DELETE CASCADE",
    # Heating: 1 is on, 0 is off.
    # Опалення: 1 — увімкнено, 0 — вимкнено.
    "status_heating BOOLEAN",
    # Number of cycles counted after the heating stopped.
    # Кількість циклів, відрахованих після зупинки опалення.
    "stop_heat_plus INTEGER",
    # 1 if the heating was started by the automation.
    # 1, якщо опалення запустила автоматика.
    "automation_start BOOLEAN",
    # 1 if the heating was stopped by the automation.
    # 1, якщо опалення зупинила автоматика.
    "automation_stop BOOLEAN",
]

# Table period_link_stats: statistics of the sensor links for the closed ventilation and heating periods.
# Таблиця period_link_stats: статистика звʼязків датчиків за закриті періоди провітрювання та опалення.
PERIOD_LINK_STATS_TABLE = [
    # Row id.
    # Ідентифікатор рядка.
    "id INTEGER PRIMARY KEY AUTOINCREMENT",
    # Kind of the period: ventilation or heating.
    # Вид періоду: провітрювання або опалення.
    "period_kind TEXT NOT NULL",
    # Id of the period.
    # Ідентифікатор періоду.
    "period_id INTEGER NOT NULL",
    # Link the statistics belong to (the row is deleted together with the link).
    # Звʼязок, до якого належить статистика (рядок видаляється разом зі звʼязком).
    "link_id INTEGER NOT NULL REFERENCES sensor_links(id) ON DELETE CASCADE",
    # Number of pairs of readings of two real sensors in the period.
    # Кількість пар показань двох справжніх датчиків за період.
    "real_pairs INTEGER NOT NULL DEFAULT 0",
    # Difference between the sensors at the start of the period.
    # Різниця між датчиками на початок періоду.
    "start_diff REAL",
    # Difference between the sensors before the period.
    # Різниця між датчиками перед періодом.
    "diff_before REAL",
    # Median difference between the sensors during the period.
    # Медіана різниці між датчиками протягом періоду.
    "diff_median REAL",
    # Difference between the sensors at the end of the period.
    # Різниця між датчиками наприкінці періоду.
    "diff_end REAL",
    # Median ratio of the absolute humidity during the period.
    # Медіана відношення абсолютної вологості протягом періоду.
    "ah_ratio_median REAL",
    # One row for each period and link.
    # Один рядок для кожного періоду та звʼязку.
    "UNIQUE(period_kind, period_id, link_id)",
]

# Table weather_site_table: raw data received from the weather site for each polling cycle.
# Таблиця weather_site_table: сирі дані, отримані із сайту погоди, для кожного циклу опитування.
WEATHER_SITE_TABLE = [
    # Row id, the same as in table_sensor_data (the row is deleted together with it).
    # Ідентифікатор рядка, той самий, що в table_sensor_data (рядок видаляється разом з ним).
    "id INTEGER PRIMARY KEY REFERENCES table_sensor_data(id) ON DELETE CASCADE",
    # Time of the record.
    # Час запису.
    "timestamp TEXT NOT NULL",
    # Outdoor temperature from the site, °C.
    # Температура надворі із сайту, °C.
    "site_temp REAL NOT NULL",
    # Outdoor relative humidity from the site, %.
    # Відносна вологість надворі із сайту, %.
    "site_humi REAL NOT NULL",
    # Outdoor absolute humidity calculated from the site data, g/m3.
    # Абсолютна вологість надворі, розрахована за даними сайту, г/м3.
    "site_ah REAL NOT NULL",
    # Name of the weather site.
    # Назва сайту погоди.
    "name_site TEXT",
]

# Table relay_table: periods when the relay was on.
# Таблиця relay_table: періоди, коли реле було увімкнене.
RELAY_TABLE = [
    # Row id.
    # Ідентифікатор рядка.
    "id INTEGER PRIMARY KEY",
    # Time when the relay was switched on.
    # Час увімкнення реле.
    "timestamp_start TEXT",
    # Time when the relay was switched off.
    # Час вимкнення реле.
    "timestamp_stop TEXT",
]

# Table heating_table: state of the heating control and the current program of the programmer.
# Таблиця heating_table: стан керування опаленням і поточна програма програматора.
HEATING_TABLE = [
    # Row id.
    # Ідентифікатор рядка.
    "id INTEGER PRIMARY KEY",
    # Id of the active temperature sensor (name_sensor.id). May equal name_id_humi.
    # Ідентифікатор активного датчика температури (name_sensor.id). Може збігатися з name_id_humi.
    "name_id_temp INTEGER",
    # Id of the active humidity sensor (name_sensor.id). May equal name_id_temp.
    # Ідентифікатор активного датчика вологості (name_sensor.id). Може збігатися з name_id_temp.
    "name_id_humi INTEGER",
    # Date and time when the current program cycle ends.
    # Дата й час завершення поточного циклу програми.
    "period_end TEXT",
    # Temperature at which the heating is switched on, °C.
    # Температура, за якої опалення вмикається, °C.
    "temperature_start REAL",
    # Temperature at which the heating is switched off, °C.
    # Температура, за якої опалення вимикається, °C.
    "temperature_stop REAL",
    # Heating: 1 is on, 0 is off.
    # Опалення: 1 — увімкнено, 0 — вимкнено.
    "status_heating BOOLEAN",
    # Week schedule mode: day, weekdays, weekdays_weekend or week.
    # Режим тижневого розкладу: day, weekdays, weekdays_weekend або week.
    "week_mode TEXT",
    # Id of the programmer_week row that runs now.
    # Ідентифікатор рядка programmer_week, що виконується зараз.
    "now_id INTEGER",
    # Id of the programmer_week row that runs next.
    # Ідентифікатор рядка programmer_week, що виконуватиметься наступним.
    "next_id INTEGER",
    # Minimum relative humidity of the current program, %.
    # Мінімальна відносна вологість поточної програми, %.
    "humidity_min REAL",
    # Maximum relative humidity of the current program, %.
    # Максимальна відносна вологість поточної програми, %.
    "humidity_max REAL",
    # Time of the last change of the record.
    # Час останньої зміни запису.
    "updated_at TEXT",
]

# Table programmer_const: constant temperature limits of the programmer.
# Таблиця programmer_const: постійні межі температури програматора.
PROGRAMMER_CONST_TABLE = [
    # Row id.
    # Ідентифікатор рядка.
    "id INTEGER PRIMARY KEY",
    # Sensor name id.
    # Ідентифікатор назви датчика.
    "name_id INTEGER",
    # Minimum temperature, °C.
    # Мінімальна температура, °C.
    "const_min REAL",
    # Maximum temperature, °C.
    # Максимальна температура, °C.
    "const_max REAL",
    # Time of the last change of the record.
    # Час останньої зміни запису.
    "updated_at TEXT",
]

# Table programmer_temporarily: temporary temperature of the programmer.
# Таблиця programmer_temporarily: тимчасова температура програматора.
PROGRAMMER_TEMPORARILY_TABLE = [
    # Row id.
    # Ідентифікатор рядка.
    "id INTEGER PRIMARY KEY",
    # Sensor name id.
    # Ідентифікатор назви датчика.
    "name_id INTEGER",
    # Temporary temperature, °C.
    # Тимчасова температура, °C.
    "temporarily REAL",
    # Time until which the temporary temperature is valid.
    # Час, до якого діє тимчасова температура.
    "temporarily_time TEXT",
    # Time of the last change of the record.
    # Час останньої зміни запису.
    "updated_at TEXT",
]

# Table programmer_week: weekly schedule of the programmer.
# week_mode: day, weekdays, weekdays_weekend, week.
# week_day for day: Mo, Tu, We, Th, Fr, Sa, Su; for weekdays_weekend: Mo_Fr, Sa, Su; for weekdays: Mo_Fr, Sa_Su;
# for week: Mo_Su.
# Таблиця programmer_week: тижневий розклад програматора.
# week_mode: day, weekdays, weekdays_weekend, week.
# week_day для day: Mo, Tu, We, Th, Fr, Sa, Su; для weekdays_weekend: Mo_Fr, Sa, Su; для weekdays: Mo_Fr, Sa_Su;
# для week: Mo_Su.
PROGRAMMER_WEEK_TABLE = [
    # Row id (program number).
    # Ідентифікатор рядка (номер програми).
    "id INTEGER PRIMARY KEY",
    # Next row id in the schedule chain.
    # Ідентифікатор наступного рядка в ланцюжку розкладу.
    "next_id INTEGER",
    # Sensor name id.
    # Ідентифікатор назви датчика.
    "name_id INTEGER",
    # Schedule mode: day, weekdays, weekdays_weekend or week.
    # Режим розкладу: day, weekdays, weekdays_weekend або week.
    "week_mode TEXT",
    # Day or group of days the program works on.
    # День або група днів, у які діє програма.
    "week_day TEXT",
    # Time when the program starts.
    # Час початку програми.
    "week_time TEXT",
    # Temperature of the program, °C.
    # Температура програми, °C.
    "week_temperature REAL",
    # Time of the last change of the record.
    # Час останньої зміни запису.
    "updated_at TEXT",
]

# Table programmer_humidity_const: constant humidity limits of the programmer.
# Таблиця programmer_humidity_const: постійні межі вологості програматора.
PROGRAMMER_HUMIDITY_CONST_TABLE = [
    # Row id.
    # Ідентифікатор рядка.
    "id INTEGER PRIMARY KEY",
    # Sensor name id.
    # Ідентифікатор назви датчика.
    "name_id INTEGER",
    # Minimum relative humidity, %.
    # Мінімальна відносна вологість, %.
    "humidity_min REAL",
    # Maximum relative humidity, %.
    # Максимальна відносна вологість, %.
    "humidity_max REAL",
    # Time of the last change of the record.
    # Час останньої зміни запису.
    "updated_at TEXT",
]

# Tables in the order of creation. The tables stay empty: nothing is inserted into them here.
# Таблиці в порядку створення. Таблиці залишаються порожніми: сюди нічого не додається.
TABLES = (
    ("settings_table", SETTINGS_TABLE),
    ("name_sensor", NAME_SENSOR_TABLE),
    ("table_sensor_data", TABLE_SENSOR_DATA_TABLE),
    ("gas_table", GAS_TABLE),
    ("sensor_links", SENSOR_LINKS_TABLE),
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
    """
    Create an empty database file (and its folder) if it does not exist yet. Errors are printed, not raised.

    Створює порожній файл бази даних (і його папку), якщо його ще немає. Помилки виводяться, а не викидаються.
    """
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
    """
    Create the table from the list of column definitions if it does not exist. An existing table is not changed.
    Returns True if the table was created, otherwise False.

    Створює таблицю зі списку визначень стовпців, якщо її немає. Наявна таблиця не змінюється.
    Повертає True, якщо таблицю створено, інакше False.
    """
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
    """
    Create the database file and all the missing tables.

    Створює файл бази даних і всі відсутні таблиці.
    """
    check_or_create_database(database_file)

    for table_name, columns in TABLES:
        create_table(db_path=database_file, table_name=table_name, columns=columns)
