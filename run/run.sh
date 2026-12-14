#!/usr/bin/env bash

# run/run.sh
#
# Usage from the project root:  bash run/run.sh [-new | -calc]
# Запуск з кореня проєкту:  bash run/run.sh [-new | -calc]
#   (no options)  normal start
#   (без параметрів)  звичайний запуск
#   -new            full reset to base settings: .env, database, backup files and logs are moved
#   -new            загальне скидання до базових налаштувань: .env, база даних, backup-файли та журнали
#                   to the archive backup/reset_<time>, then the start is as from scratch.
#                   переносяться в архів backup/reset_<час>, після чого старт як з нуля.
#                   The virtual environment is not touched. A terminal and typing the word NEW are required.
#                   Віртуальне середовище не чіпається. Потрібні термінал і введення слова NEW.
#   -calc           after preparation and migration run run/initial_calculations.py, then main.py starts as usual
#   -calc           після підготовки та міграції виконати run/initial_calculations.py, потім main.py запускається як зазвичай
#
# Value of each variable: environment -> .env -> run/env.txt -> default value.
# Значення кожної змінної: оточення → .env → run/env.txt → значення за замовчуванням.
# Only variables from run/env.txt BEFORE the separator line "##########..." are required (currently only VERSION).
# Обовʼязкові лише змінні з run/env.txt ДО рядка-роздільника «##########…» (зараз лише VERSION).
#
# Automatic mode (server): RUN_AUTO=true is set (the launcher does it) OR there is no terminal at all
# Автоматичний режим (сервер): задано RUN_AUTO=true (його ставить лаунчер) АБО терміналу немає взагалі
#   (the option -new is an exception: it always needs a terminal).
#   (параметр -new — виняток: йому завжди потрібен термінал).
#   All questions are answered "yes", python/pip are not installed (stop instead).
#   Усі питання отримують «так», python/pip не встановлюються (замість цього зупинка).
#   If the configuration comes from the environment (the launcher loads it from a file in /etc):
#   Якщо конфігурація приходить з оточення (лаунчер завантажує її з файлу в /etc):
#     - every optional variable must be set (APP_LANGUAGE may be empty), otherwise stop;
#     - кожна необовʼязкова змінна має бути задана (APP_LANGUAGE може бути порожньою), інакше зупинка;
#     - .env is not created or changed, run/env.txt is not cleared;
#     - .env не створюється і не змінюється, run/env.txt не очищається;
#     - wrong PROJECT_DIR or SITE_WEATHER stop the start instead of a silent fix.
#     - хибні PROJECT_DIR або SITE_WEATHER зупиняють старт замість тихого виправлення.
#   Configuration errors end with exit code 78 (EXIT_CONFIG): the launcher does not repeat the start after it.
#   Помилки налаштувань завершуються кодом 78 (EXIT_CONFIG): лаунчер після нього не повторює запуск.
# Normal mode (development): every action only with consent in the terminal.
# Звичайний режим (розробка): будь-яка дія лише зі згоди в терміналі.
#
# First start (no .env and no project variables in the environment): the list of actions is shown
# Перший старт (немає .env і немає змінних проєкту в оточенні): показується список дій
#   and one question is asked for the whole list. On "no" nothing is created.
#   і ставиться одне питання на весь список. При «ні» нічого не створюється.
# TODO: при старте в run.sh по умолчанию используется DEMO — режим демо
#   In automatic mode the answer is "yes": .env is created with defaults (APP_ENV=DEMO).
#   В автоматичному режимі відповідь «так»: .env створюється зі значеннями за замовчуванням (APP_ENV=DEMO).
#
# Terminal message language: APP_LANGUAGE (environment, .env, env.txt), otherwise the system language, otherwise English.
# Мова повідомлень у терміналі: APP_LANGUAGE (оточення, .env, env.txt), інакше мова системи, інакше англійська.
#   ru, uk, de, en are supported. The messages of run.sh itself in the run_log.log journal are always in English.
#   Підтримуються ru, uk, de, en. Повідомлення самого run.sh у журналі run_log.log завжди англійською.
#   APP_LANGUAGE is exported to child processes like the other variables. Their messages (run_program.py)
#   APP_LANGUAGE експортується дочірнім процесам, як і інші змінні. Їхні повідомлення (run_program.py)
#   go to the same journal in that language.
#   потрапляють у той самий журнал цією мовою.
#
# After .env is created, the values in run/env.txt are cleared (names, comments and VERSION stay),
# Після створення .env значення в run/env.txt очищаються (залишаються імена, коментарі та VERSION),
# so that the data does not end up in git.
# щоб дані не потрапили в git.
#
# APP_ENV (DEMO, DEVELOPMENT, STAGING, PRODUCTION): default is DEMO.
# APP_ENV (DEMO, DEVELOPMENT, STAGING, PRODUCTION): за замовчуванням DEMO.
#   run.sh does not touch the usbrelay relay: the application itself decides by APP_ENV
#   run.sh реле usbrelay не чіпає: застосунок сам вирішує за APP_ENV,
#   whether to use the real relay or to emulate it. With DEMO/DEVELOPMENT a warning is written to the journal.
#   використовувати справжнє реле чи імітувати його. При DEMO/DEVELOPMENT у журнал пишеться попередження.

set -Eeo pipefail

# Original streams: 3 = stdout, 4 = stderr (terminal), 5 = stdin
# Початкові потоки: 3 = stdout, 4 = stderr (термінал), 5 = stdin
exec 3>&1 4>&2 5<&0

DIR_PATH="$PWD"
ENV_FILE="$DIR_PATH/.env"
ENV_TXT="$DIR_PATH/run/env.txt"
SCRIPT_FILE="$DIR_PATH/run/script_run.py"
CALC_FILE="$DIR_PATH/run/initial_calculations.py"
SEP_LINE='########################## Optional variables / Необовʼязкові змінні ##########################'
RE_SEP='^[[:space:]]*#{10,}'
RE_VER='^[0-9]+(\.[0-9]+)*$'

# Exit code of configuration errors: the launcher does not repeat the start after it
# Код виходу при помилках налаштувань: лаунчер після нього не повторює запуск
EXIT_CONFIG=78
ENV_CONFIG=false     # true: values came from the environment (see detect_env_config) / true: значення прийшли з оточення

AUTO=false
case "${RUN_AUTO:-}" in
    1|true|TRUE|True|yes|YES|Yes) AUTO=true ;;
esac

MODE_NEW=false
MODE_CALC=false
IGNORE_ENV=false     # true after -new: environment variables are not used / true після -new: змінні оточення не використовуються
FORCE_FIRST=false    # true after -new: treat the start as the first one / true після -new: вважати старт першим
FIRST_START=false
PRECONSENT=false     # true after consent to the first-start list / true після згоди зі списком першого старту
HAVE_ENVF=false
FIXED=false
LANG_CODE="en"

declare -A M=() E=() TXT_VAL=() ENVF_VAL=() FINAL=() IS_OPT=()
REQ_NAMES=()
defaulted=()
NEW_SRC=()
NEW_CAT=()

#################################### Message texts / Тексти повідомлень ####################################
# Terminal: language LANG_CODE (M). Journal entries of run.sh: always English (E). Missing keys fall back to English.
# Термінал: мова LANG_CODE (M). Записи run.sh у журналі: завжди англійська (E). Відсутні ключі беруться з англійської.
# Strings are printf formats: %s inserts parameters, \n is a line break.
# Рядки — формат для printf: %s підставляє параметри, \n — перенесення рядка.

lang_en() {
    M[usage]='Usage: bash run/run.sh [-new | -calc]\n  (no options)  normal start\n  -new          full reset to base settings (everything is moved to backup/reset_<time>)\n  -calc         after preparation run run/initial_calculations.py and exit'
    M[bad_arg]='Unknown option: %s'
    M[both_modes]='Options -new and -calc cannot be used together.'
    M[new_auto]='-new does not work in automatic mode (RUN_AUTO): there is nobody to confirm.'
    M[need_tty]='-new needs a terminal for confirmation.'
    M[app_running]='The application is running (app.main). Stop it and try again.'
    M[calc_missing]='File %s not found.'
    M[no_env_txt]='File %s not found (run run.sh from the project root).'
    M[no_version_section]='The required part of %s must contain VERSION.'
    M[req_missing]='Required variable %s is empty (set it in the environment, .env or run/env.txt).'
    M[bad_version]="Invalid VERSION='%s' (expected something like 3.0.0)."
    M[first_title]='First start. The following actions will be performed:'
    M[first_python]='Python %s (installed with sudo if missing) and venv/pip packages'
    M[first_venv]='Virtual environment %s and packages from requirements.txt'
    M[first_env]='File .env (values are taken from run/env.txt, then run/env.txt is cleared)'
    M[first_logs]='Logs: %s'
    M[first_db]='Database: %s, backups folder: %s'
    M[first_ask]='Perform all of the above?'
    M[first_declined]='Cancelled. Nothing was created.'
    M[q_mkdir]='Create folder %s?'
    M[q_mkfile]='Create file %s?'
    M[q_pkg]="Install package '%s'?"
    M[q_python]='Install %s?'
    M[q_venv]='Create virtual environment %s?'
    M[q_envcreate]='File .env not found. Create it?'
    M[q_envrewrite]='.env lacks variables or values were corrected. Rewrite .env from the template (unknown variables will be removed)?'
    M[q_project_dir]="PROJECT_DIR='%s' but the project is in '%s'. Replace paths (%s) with defaults?"
    M[q_site]="SITE_WEATHER='%s' is unknown. Replace with MET_NO?"
    M[d_project_dir]="Paths point to another project ('%s'). Fix PROJECT_DIR or the paths."
    M[d_site]="Unknown SITE_WEATHER='%s' (allowed: OPENWEATHERMAP, TOMORROW, OPEN_METEO, MET_NO)."
    M[d_cfg_missing]='The configuration comes from the environment, but these variables are not set: %s'
    M[d_env_write]='Could not write %s'
    M[d_log]='Could not open the log %s'
    M[d_dir]='Folder %s was not created'
    M[d_file]='File %s was not created'
    M[d_pkg_auto]="Package '%s' is not installed. Packages are not installed in automatic mode."
    M[d_pkg]="Package '%s' is not installed."
    M[d_py_auto]='%s not found. Python is not installed in automatic mode.'
    M[d_py_cancel]='Installation of %s was cancelled.'
    M[d_pip]='pip is not installed.'
    M[d_venv_mod]='The venv module for %s is not installed.'
    M[d_new_mv]='Could not move %s to the archive.'
    M[err_trap]='run.sh: error (code %s), line %s. Details: %s'
    M[new_title]='RESET TO BASE SETTINGS. The following will be moved to the archive:'
    M[new_archive]='Archive folder: %s'
    M[new_keep]='The virtual environment (%s) is not touched.'
    M[new_confirm]='Type NEW to confirm (anything else cancels): '
    M[new_cancel]='Cancelled. Nothing was changed.'
    M[new_nothing]='Nothing to archive. Continuing as a first start.'
    M[new_done]='Moved to the archive: %s'
    M[yn_invalid]='Please enter y/n'
    M[calc_done]='Calculations finished.'
}

lang_ru() {
    M[usage]='Использование: bash run/run.sh [-new | -calc]\n  (без параметров)  обычный запуск\n  -new              общий сброс к базовым настройкам (всё переносится в backup/reset_<время>)\n  -calc             после подготовки выполнить run/initial_calculations.py и выйти'
    M[bad_arg]='Неизвестный параметр: %s'
    M[both_modes]='Параметры -new и -calc нельзя использовать вместе.'
    M[new_auto]='-new не работает в автоматическом режиме (RUN_AUTO): подтверждать некому.'
    M[need_tty]='Для -new нужен терминал, чтобы подтвердить сброс.'
    M[app_running]='Приложение запущено (app.main). Остановите его и повторите.'
    M[calc_missing]='Не найден файл %s.'
    M[no_env_txt]='Не найден файл %s (запускайте run.sh из корня проекта).'
    M[no_version_section]='В обязательной части %s должна быть переменная VERSION.'
    M[req_missing]='Обязательная переменная %s пуста (задайте её в окружении, .env или run/env.txt).'
    M[bad_version]="Некорректная VERSION='%s' (ожидается вид 3.0.0)."
    M[first_title]='Первый запуск. Будут выполнены действия:'
    M[first_python]='Python %s (установка через sudo, если его нет) и пакеты venv/pip'
    M[first_venv]='Виртуальное окружение %s и пакеты из requirements.txt'
    M[first_env]='Файл .env (значения берутся из run/env.txt, после чего run/env.txt очищается)'
    M[first_logs]='Журналы: %s'
    M[first_db]='База данных: %s, папка backup: %s'
    M[first_ask]='Выполнить все действия из списка?'
    M[first_declined]='Отменено. Ничего не создано.'
    M[q_mkdir]='Создать папку %s?'
    M[q_mkfile]='Создать файл %s?'
    M[q_pkg]="Установить пакет '%s'?"
    M[q_python]='Установить %s?'
    M[q_venv]='Создать виртуальное окружение %s?'
    M[q_envcreate]='Файл .env не найден. Создать его?'
    M[q_envrewrite]='В .env не хватает переменных или значения исправлены. Перезаписать .env по шаблону (неизвестные переменные будут удалены)?'
    M[q_project_dir]="PROJECT_DIR='%s', а проект в '%s'. Заменить пути (%s) на значения по умолчанию?"
    M[q_site]="SITE_WEATHER='%s' неизвестен. Заменить на MET_NO?"
    M[d_project_dir]="Пути указывают на другой проект ('%s'). Исправьте PROJECT_DIR или пути."
    M[d_site]="Неизвестный SITE_WEATHER='%s' (допустимо: OPENWEATHERMAP, TOMORROW, OPEN_METEO, MET_NO)."
    M[d_cfg_missing]='Конфигурация пришла из окружения, но не заданы переменные: %s'
    M[d_env_write]='Не удалось записать %s'
    M[d_log]='Не удалось открыть журнал %s'
    M[d_dir]='Папка %s не создана'
    M[d_file]='Файл %s не создан'
    M[d_pkg_auto]="Не установлен пакет '%s'. В автоматическом режиме пакеты не ставятся."
    M[d_pkg]="Пакет '%s' не установлен."
    M[d_py_auto]='%s не найден. В автоматическом режиме Python не устанавливается.'
    M[d_py_cancel]='Установка %s отменена.'
    M[d_pip]='pip не установлен.'
    M[d_venv_mod]='Модуль venv для %s не установлен.'
    M[d_new_mv]='Не удалось перенести %s в архив.'
    M[err_trap]='run.sh: ошибка (код %s), строка %s. Подробности: %s'
    M[new_title]='СБРОС К БАЗОВЫМ НАСТРОЙКАМ. В архив будет перенесено:'
    M[new_archive]='Папка архива: %s'
    M[new_keep]='Виртуальное окружение (%s) не затрагивается.'
    M[new_confirm]='Для подтверждения введите NEW (всё остальное — отмена): '
    M[new_cancel]='Отменено. Ничего не изменено.'
    M[new_nothing]='Архивировать нечего. Продолжаем как первый старт.'
    M[new_done]='Перенесено в архив: %s'
    M[yn_invalid]='Пожалуйста, введите y/n'
    M[calc_done]='Расчёт завершён.'
}

lang_uk() {
    M[usage]='Використання: bash run/run.sh [-new | -calc]\n  (без параметрів)  звичайний запуск\n  -new              загальне скидання до базових налаштувань (усе переноситься в backup/reset_<час>)\n  -calc             після підготовки виконати run/initial_calculations.py і вийти'
    M[bad_arg]='Невідомий параметр: %s'
    M[both_modes]='Параметри -new і -calc не можна використовувати разом.'
    M[new_auto]='-new не працює в автоматичному режимі (RUN_AUTO): підтверджувати нікому.'
    M[need_tty]='Для -new потрібен термінал, щоб підтвердити скидання.'
    M[app_running]='Застосунок запущено (app.main). Зупиніть його і повторіть.'
    M[calc_missing]='Не знайдено файл %s.'
    M[no_env_txt]='Не знайдено файл %s (запускайте run.sh з кореня проєкту).'
    M[no_version_section]='В обовʼязковій частині %s має бути змінна VERSION.'
    M[req_missing]='Обовʼязкова змінна %s порожня (задайте її в оточенні, .env або run/env.txt).'
    M[bad_version]="Некоректна VERSION='%s' (очікується вигляд 3.0.0)."
    M[first_title]='Перший запуск. Буде виконано дії:'
    M[first_python]='Python %s (встановлення через sudo, якщо його немає) і пакети venv/pip'
    M[first_venv]='Віртуальне середовище %s і пакети з requirements.txt'
    M[first_env]='Файл .env (значення беруться з run/env.txt, після чого run/env.txt очищається)'
    M[first_logs]='Журнали: %s'
    M[first_db]='База даних: %s, папка backup: %s'
    M[first_ask]='Виконати всі дії зі списку?'
    M[first_declined]='Скасовано. Нічого не створено.'
    M[q_mkdir]='Створити папку %s?'
    M[q_mkfile]='Створити файл %s?'
    M[q_pkg]="Встановити пакет '%s'?"
    M[q_python]='Встановити %s?'
    M[q_venv]='Створити віртуальне середовище %s?'
    M[q_envcreate]='Файл .env не знайдено. Створити його?'
    M[q_envrewrite]='В .env бракує змінних або значення виправлено. Перезаписати .env за шаблоном (невідомі змінні буде видалено)?'
    M[q_project_dir]="PROJECT_DIR='%s', а проєкт у '%s'. Замінити шляхи (%s) на значення за замовчуванням?"
    M[q_site]="SITE_WEATHER='%s' невідомий. Замінити на MET_NO?"
    M[d_project_dir]="Шляхи вказують на інший проєкт ('%s'). Виправте PROJECT_DIR або шляхи."
    M[d_site]="Невідомий SITE_WEATHER='%s' (допустимо: OPENWEATHERMAP, TOMORROW, OPEN_METEO, MET_NO)."
    M[d_cfg_missing]='Конфігурація прийшла з оточення, але не задано змінні: %s'
    M[d_env_write]='Не вдалося записати %s'
    M[d_log]='Не вдалося відкрити журнал %s'
    M[d_dir]='Папку %s не створено'
    M[d_file]='Файл %s не створено'
    M[d_pkg_auto]="Не встановлено пакет '%s'. В автоматичному режимі пакети не встановлюються."
    M[d_pkg]="Пакет '%s' не встановлено."
    M[d_py_auto]='%s не знайдено. В автоматичному режимі Python не встановлюється.'
    M[d_py_cancel]='Встановлення %s скасовано.'
    M[d_pip]='pip не встановлено.'
    M[d_venv_mod]='Модуль venv для %s не встановлено.'
    M[d_new_mv]='Не вдалося перенести %s в архів.'
    M[err_trap]='run.sh: помилка (код %s), рядок %s. Подробиці: %s'
    M[new_title]='СКИДАННЯ ДО БАЗОВИХ НАЛАШТУВАНЬ. В архів буде перенесено:'
    M[new_archive]='Папка архіву: %s'
    M[new_keep]='Віртуальне середовище (%s) не чіпається.'
    M[new_confirm]='Для підтвердження введіть NEW (усе інше — скасування): '
    M[new_cancel]='Скасовано. Нічого не змінено.'
    M[new_nothing]='Архівувати нічого. Продовжуємо як перший старт.'
    M[new_done]='Перенесено в архів: %s'
    M[yn_invalid]='Будь ласка, введіть y/n'
    M[calc_done]='Розрахунок завершено.'
}

lang_de() {
    M[usage]='Verwendung: bash run/run.sh [-new | -calc]\n  (ohne Optionen)  normaler Start\n  -new             vollständiges Zurücksetzen auf die Grundeinstellungen (alles wird nach backup/reset_<Zeit> verschoben)\n  -calc            nach der Vorbereitung run/initial_calculations.py ausführen und beenden'
    M[bad_arg]='Unbekannte Option: %s'
    M[both_modes]='Die Optionen -new und -calc können nicht zusammen verwendet werden.'
    M[new_auto]='-new funktioniert nicht im automatischen Modus (RUN_AUTO): niemand kann bestätigen.'
    M[need_tty]='-new benötigt ein Terminal zur Bestätigung.'
    M[app_running]='Die Anwendung läuft (app.main). Bitte beenden und erneut versuchen.'
    M[calc_missing]='Datei %s nicht gefunden.'
    M[no_env_txt]='Datei %s nicht gefunden (run.sh aus dem Projektordner starten).'
    M[no_version_section]='Der Pflichtteil von %s muss VERSION enthalten.'
    M[req_missing]='Pflichtvariable %s ist leer (in Umgebung, .env oder run/env.txt setzen).'
    M[bad_version]="Ungültige VERSION='%s' (erwartet z. B. 3.0.0)."
    M[first_title]='Erster Start. Folgende Aktionen werden ausgeführt:'
    M[first_python]='Python %s (wird bei Bedarf mit sudo installiert) und venv/pip-Pakete'
    M[first_venv]='Virtuelle Umgebung %s und Pakete aus requirements.txt'
    M[first_env]='Datei .env (Werte stammen aus run/env.txt, danach wird run/env.txt geleert)'
    M[first_logs]='Protokolle: %s'
    M[first_db]='Datenbank: %s, Backup-Ordner: %s'
    M[first_ask]='Alle genannten Aktionen ausführen?'
    M[first_declined]='Abgebrochen. Es wurde nichts angelegt.'
    M[q_mkdir]='Ordner %s anlegen?'
    M[q_mkfile]='Datei %s anlegen?'
    M[q_pkg]="Paket '%s' installieren?"
    M[q_python]='%s installieren?'
    M[q_venv]='Virtuelle Umgebung %s anlegen?'
    M[q_envcreate]='Datei .env nicht gefunden. Anlegen?'
    M[q_envrewrite]='In .env fehlen Variablen oder Werte wurden korrigiert. .env nach Vorlage neu schreiben (unbekannte Variablen werden entfernt)?'
    M[q_project_dir]="PROJECT_DIR='%s', das Projekt liegt aber in '%s'. Pfade (%s) auf Standardwerte setzen?"
    M[q_site]="SITE_WEATHER='%s' ist unbekannt. Durch MET_NO ersetzen?"
    M[d_project_dir]="Die Pfade zeigen auf ein anderes Projekt ('%s'). PROJECT_DIR oder die Pfade korrigieren."
    M[d_site]="Unbekannter SITE_WEATHER='%s' (erlaubt: OPENWEATHERMAP, TOMORROW, OPEN_METEO, MET_NO)."
    M[d_cfg_missing]='Die Konfiguration kommt aus der Umgebung, aber diese Variablen sind nicht gesetzt: %s'
    M[d_env_write]='%s konnte nicht geschrieben werden'
    M[d_log]='Protokoll %s konnte nicht geöffnet werden'
    M[d_dir]='Ordner %s wurde nicht angelegt'
    M[d_file]='Datei %s wurde nicht angelegt'
    M[d_pkg_auto]="Paket '%s' ist nicht installiert. Im automatischen Modus werden keine Pakete installiert."
    M[d_pkg]="Paket '%s' ist nicht installiert."
    M[d_py_auto]='%s nicht gefunden. Im automatischen Modus wird Python nicht installiert.'
    M[d_py_cancel]='Installation von %s abgebrochen.'
    M[d_pip]='pip ist nicht installiert.'
    M[d_venv_mod]='Das venv-Modul für %s ist nicht installiert.'
    M[d_new_mv]='%s konnte nicht ins Archiv verschoben werden.'
    M[err_trap]='run.sh: Fehler (Code %s), Zeile %s. Details: %s'
    M[new_title]='ZURÜCKSETZEN AUF GRUNDEINSTELLUNGEN. Folgendes wird ins Archiv verschoben:'
    M[new_archive]='Archivordner: %s'
    M[new_keep]='Die virtuelle Umgebung (%s) bleibt unberührt.'
    M[new_confirm]='Zum Bestätigen NEW eingeben (alles andere bricht ab): '
    M[new_cancel]='Abgebrochen. Nichts wurde geändert.'
    M[new_nothing]='Nichts zu archivieren. Weiter wie bei einem ersten Start.'
    M[new_done]='Ins Archiv verschoben: %s'
    M[yn_invalid]='Bitte y/n eingeben'
    M[calc_done]='Berechnung abgeschlossen.'
}

# Result in REPLY (no subprocesses): msg - in the terminal language, msg_en - English for the journal
# Результат у REPLY (без підпроцесів): msg — мовою терміналу, msg_en — англійською для журналу
msg() {
    local key="$1"
    shift
    printf -v REPLY -- "${M[$key]:-$key}" "$@"
}

msg_en() {
    local key="$1"
    shift
    printf -v REPLY -- "${E[$key]:-$key}" "$@"
}

set_language() {
    local k
    LANG_CODE="$1"
    M=()
    lang_en
    if [ "${#E[@]}" -eq 0 ]; then
        for k in "${!M[@]}"; do E[$k]="${M[$k]}"; done
    fi
    case "$LANG_CODE" in
        ru) lang_ru ;;
        uk) lang_uk ;;
        de) lang_de ;;
    esac
}

# Language value -> ru / uk / de / en (REPLY). Forms ru_RU.UTF-8, ru_RU:ru, RU -> ru; unknown language -> en
# Значення мови → ru / uk / de / en (REPLY). Вигляд ru_RU.UTF-8, ru_RU:ru, RU → ru; невідома мова → en
normalize_lang() {
    local v="${1%%:*}"
    v="${v,,}"
    v="${v:0:2}"
    case "$v" in
        ru) REPLY="ru" ;;
        uk) REPLY="uk" ;;
        de) REPLY="de" ;;
        *) REPLY="en" ;;
    esac
}

# System language (REPLY): LC_ALL -> LC_MESSAGES -> LANG
# Мова системи (REPLY): LC_ALL → LC_MESSAGES → LANG
locale_lang() {
    local v
    REPLY=""
    for v in "${LC_ALL:-}" "${LC_MESSAGES:-}" "${LANG:-}"; do
        if [ -n "$v" ]; then
            REPLY="$v"
            return 0
        fi
    done
    return 0
}

# Preliminary language: environment -> .env -> env.txt -> system
# Попередня мова: оточення → .env → env.txt → система
early_language() {
    local raw=""
    if [ "$IGNORE_ENV" != true ]; then raw="${APP_LANGUAGE:-}"; fi
    if [ -z "$raw" ]; then raw="${ENVF_VAL[APP_LANGUAGE]:-}"; fi
    if [ -z "$raw" ]; then raw="${TXT_VAL[APP_LANGUAGE]:-}"; fi
    if [ -z "$raw" ]; then
        locale_lang
        raw="$REPLY"
    fi
    normalize_lang "$raw"
    set_language "$REPLY"
}

#################################### Journal / Журнал ####################################
# Before the configuration is loaded LOG_DIR is unknown, so messages are collected in LOG_BUF
# До завантаження конфігурації LOG_DIR невідомий, тому повідомлення накопичуються в LOG_BUF
# and flushed to run_log.log right after it is opened. The journal is created only after consent to the first start.
# і скидаються в run_log.log одразу після його відкриття. Журнал створюється лише після згоди на перший старт.
LOG_READY=false
LOG_ALLOWED=false
LOG_BUF=""

note() {
    local ts
    printf -v ts '%(%Y-%m-%d %H:%M:%S)T' -1
    if [ "$LOG_READY" = true ]; then
        printf '%s: %s\n' "$ts" "$*" >> "$RUN_LOG"
    else
        LOG_BUF+="$ts: $*"$'\n'
    fi
}

open_log() {
    RUN_LOG="${RUN_LOG:-${LOG_DIR:-$DIR_PATH/logs}/run_log.log}"
    mkdir -p -- "${RUN_LOG%/*}" 2>/dev/null || return 1
    printf '%s' "$LOG_BUF" >> "$RUN_LOG" 2>/dev/null || return 1
    LOG_BUF=""
    LOG_READY=true
}

# Error before the journal is opened: terminal only
# Помилка до відкриття журналу: лише в термінал
fail() {
    local key="$1"
    shift
    msg "$key" "$@"
    printf '❌ %s\n' "$REPLY" >&4
    exit "$EXIT_CONFIG"
}

# Error: to the terminal (fd 4) and to the journal, then stop
# Помилка: у термінал (fd 4) і в журнал, потім зупинка
die() {
    local key="$1" text
    shift
    msg "$key" "$@"
    text="$REPLY"
    msg_en "$key" "$@"
    printf '❌ %s\n' "$text" >&4
    note "ERROR: $REPLY"
    if [ "$LOG_ALLOWED" = true ] && [ "$LOG_READY" != true ]; then open_log || true; fi
    exit "$EXIT_CONFIG"
}

on_err() {
    local rc="$1" line="$2" cmd="$3"
    note "ERROR (code $rc), line $line: $cmd"
    msg err_trap "$rc" "$line" "${RUN_LOG:-log not opened}"
    printf '❌ %s\n' "$REPLY" >&4
}

trap 'on_err "$?" "$LINENO" "$BASH_COMMAND"' ERR

#################################### Terminal, questions / Термінал, питання ####################################
has_terminal() {
    if ( : </dev/tty ) 2>/dev/null; then return 0; fi
    [ -t 5 ]
}

# Line from the terminal into REPLY. Code 1 means no terminal or input closed.
# Рядок з терміналу в REPLY. Код 1 — терміналу немає або ввід закрито.
tty_read() {
    local prompt="$1"
    REPLY=""
    if ( : </dev/tty ) 2>/dev/null; then
        printf '%s' "$prompt" > /dev/tty
        IFS= read -r REPLY < /dev/tty || return 1
    elif [ -t 5 ]; then
        printf '%s' "$prompt" >&3
        IFS= read -r REPLY <&5 || return 1
    else
        return 1
    fi
    return 0
}

# Line to the terminal (if there is no terminal, to the original stdout)
# Рядок у термінал (якщо терміналу немає — в початковий stdout)
tty_out() {
    if ( : </dev/tty ) 2>/dev/null; then
        printf '%s\n' "$1" > /dev/tty
    else
        printf '%s\n' "$1" >&3
    fi
}

# Yes/no question: $1 is the text key, then parameters. AUTO always means "yes"; no terminal means "no".
# Питання так/ні: $1 — ключ тексту, далі параметри. AUTO — завжди «так»; немає терміналу — «ні».
ask_confirm() {
    local key="$1" q en_q answer
    shift
    msg "$key" "$@"
    q="$REPLY"
    msg_en "$key" "$@"
    en_q="$REPLY"
    if [ "$AUTO" = true ]; then
        note "AUTO: \"$en_q\" -> yes"
        return 0
    fi
    while true; do
        if ! tty_read "$q [y/N]: "; then
            note "No terminal: \"$en_q\" -> no"
            return 1
        fi
        answer="$REPLY"
        case "$answer" in
            y|Y|yes|Yes|YES|д|Д|да|Да|ДА|так|Так|ТАК|т|Т|j|J|ja|Ja|JA) return 0 ;;
            n|N|no|No|NO|н|Н|нет|Нет|НЕТ|ні|Ні|НІ|nein|Nein|NEIN|"") return 1 ;;
            *)
                msg yn_invalid
                tty_out "$REPLY"
                ;;
        esac
    done
}

# Question for an action from the first-start list: not asked after the list was approved
# Питання щодо дії зі списку першого старту: після згоди зі списком не ставиться
ask_listed() {
    if [ "$PRECONSENT" = true ]; then
        msg_en "$@"
        note "Approved with the first-start list: \"$REPLY\""
        return 0
    fi
    ask_confirm "$@"
}

# Command with root rights: root runs it directly; AUTO uses sudo without a password (-n, to avoid hanging); otherwise plain sudo
# Команда з правами root: root — напряму; AUTO — sudo без пароля (-n, щоб не зависнути); інакше звичайний sudo
run_sudo() {
    if [ "$(id -u)" -eq 0 ]; then
        "$@"
    elif [ "$AUTO" = true ]; then
        sudo -n "$@"
    else
        sudo "$@"
    fi
}

install_package() {
    local package_name="$1" test_command="$2"
    if eval "$test_command" &>/dev/null; then
        echo "OK: package '$package_name' is already installed"
        return 0
    fi
    echo "Package '$package_name' is not installed"
    if [ "$AUTO" = true ]; then
        die d_pkg_auto "$package_name"
    fi
    ask_listed q_pkg "$package_name" || { echo "Installation of '$package_name' cancelled"; return 1; }
    echo "Updating package cache..."
    run_sudo apt update -q || return 1
    echo "Installing $package_name..."
    # shellcheck disable=SC2086
    run_sudo apt install -y $package_name || { echo "Error installing package '$package_name'!" >&2; return 1; }
    eval "$test_command" &>/dev/null || { echo "Package '$package_name' installed, but the check failed!" >&2; return 1; }
    echo "OK: package '$package_name' installed"
}

check_or_create_dir() {
    local dir_path="$1"
    if [ -d "$dir_path" ]; then
        echo "Folder $dir_path already exists."
        return 0
    fi
    echo "Folder $dir_path does not exist."
    if ask_listed q_mkdir "$dir_path"; then
        mkdir -p -- "$dir_path" || return 1
        echo "Folder $dir_path created."
        return 0
    fi
    echo "Creation of $dir_path cancelled."
    return 1
}

check_or_create_file() {
    local file_path="$1" template="$2"
    if [ ! -d "${file_path%/*}" ]; then
        echo "Folder '${file_path%/*}' does not exist: the file cannot be created"
        return 1
    fi
    if [ -f "$file_path" ]; then
        echo "File '$file_path' exists"
        return 0
    fi
    echo "File '$file_path' not found"
    if ask_listed q_mkfile "$file_path"; then
        if [ -n "$template" ] && [ -f "$template" ]; then
            cp -- "$template" "$file_path" || return 1
        else
            : > "$file_path" || return 1
        fi
        echo "File '$file_path' created"
        return 0
    fi
    echo "Creation of the file cancelled"
    return 1
}

# Whether the application is running (python -m app.main)
# Чи запущено застосунок (python -m app.main)
app_running() {
    if ! command -v pgrep &>/dev/null; then return 1; fi
    pgrep -f -- 'm app\.main' &>/dev/null
}

#################################### Parsing env files / Розбір env-файлів ####################################
# Line of the form:  NAME = 'value'  # comment   ->  P_NAME, P_VAL, P_TAIL (tail with the comment)
# Рядок вигляду:  NAME = 'value'  # коментар   →  P_NAME, P_VAL, P_TAIL (хвіст з коментарем)
P_NAME="" P_VAL="" P_TAIL=""
parse_assign() {
    local line="${1%$'\r'}" rest q="'"
    local re_name='^[[:space:]]*([A-Za-z_][A-Za-z0-9_]*)[[:space:]]*=(.*)$'
    local re_sq="^[[:space:]]*${q}([^${q}]*)${q}(.*)$"
    local re_dq='^[[:space:]]*"([^"]*)"(.*)$'
    [[ $line =~ $re_name ]] || return 1
    P_NAME="${BASH_REMATCH[1]}"
    rest="${BASH_REMATCH[2]}"
    if [[ $rest =~ $re_sq ]] || [[ $rest =~ $re_dq ]]; then
        P_VAL="${BASH_REMATCH[1]}"
        P_TAIL="${BASH_REMATCH[2]}"
    else
        P_TAIL=""
        if [[ $rest == *"#"* ]]; then
            P_TAIL="  #${rest#*#}"
            rest="${rest%%#*}"
        fi
        rest="${rest#"${rest%%[![:space:]]*}"}"
        rest="${rest%"${rest##*[![:space:]]}"}"
        P_VAL="$rest"
    fi
    return 0
}

# env.txt: names before the separator are required; all values are remembered
# env.txt: імена до роздільника — обовʼязкові; значення запамʼятовуємо всі
load_env_txt() {
    local line in_req=true
    while IFS= read -r line || [ -n "$line" ]; do
        if [[ $line =~ $RE_SEP ]]; then in_req=false; continue; fi
        parse_assign "$line" || continue
        if [ "$in_req" = true ]; then REQ_NAMES+=("$P_NAME"); fi
        TXT_VAL["$P_NAME"]="$P_VAL"
    done < "$ENV_TXT"
}

load_envf() {
    local line
    while IFS= read -r line || [ -n "$line" ]; do
        parse_assign "$line" || continue
        ENVF_VAL["$P_NAME"]="$P_VAL"
    done < "$ENV_FILE"
}

#################################### Optional variables and defaults / Необовʼязкові змінні та значення за замовчуванням ####################################
# Lines starting with "#" are comments for .env, the others are variable names (order = order in .env)
# Рядки на «#» — коментарі для .env, решта — імена змінних (порядок = порядок у .env)
OPT_SPEC=(
    $'# Language of run.sh and run_program.py messages (ru, uk, de, en). Empty = system language\n# Мова повідомлень run.sh і run_program.py (ru, uk, de, en). Порожньо — мова системи'
    APP_LANGUAGE
    $'# Weather site (OPENWEATHERMAP, TOMORROW, OPEN_METEO or MET_NO)\n# Сайт погоди (OPENWEATHERMAP, TOMORROW, OPEN_METEO або MET_NO)'
    SITE_WEATHER
    $'# City coordinates for the weather site:\n# Координати міста для сайту погоди:'
    LOCATION_LAT LOCATION_LON
    $'# Database (name = version + climate_data.sqlite3, computed from VERSION)\n# База даних (імʼя = версія + climate_data.sqlite3, обчислюється з VERSION)'
    DB_DIR DB_NAME
    $'# Virtual environment\n# Віртуальне середовище'
    VENV_DIR VENV_NAME
    $'# Logs: folder, files.\n# Журнали: папка, файли.'
    LOG_DIR WORK_LOG API_LOG
    $'# Folder for database backups\n# Папка збереження backup бази даних'
    BACKUP
    $'# Web server launch parameters\n# Параметри запуску веб-сервера'
    SERVER_HOST SERVER_PORT
    $'# Python version to install\n# Версія Python, яку потрібно встановити'
    PYTHON_VERSION
    # TODO: описание DEMO в .env — режим демо
    $'# Application mode: DEMO - demo (sensor generator + relay stub), DEVELOPMENT - development (relay stub), otherwise (STAGING, PRODUCTION) - real relay\n# Режим застосунку: DEMO — демо (генератор датчиків + заглушка реле), DEVELOPMENT — розробка (заглушка реле), інакше (STAGING, PRODUCTION) — справжнє реле'
    APP_ENV
    $'# Project location, for checking the env file\n# Розташування проєкту, для перевірки файлу env'
    PROJECT_DIR
    $'# USB Relay. Connected relay.\n# USB Relay. Підключене реле.'
    RELAY_ID RELAY_INVERTED RELAY_TIMEOUT RELAY_MAX_RETRIES
)
OPT_NAMES=()
for s in "${OPT_SPEC[@]}"; do
    case "$s" in
        "#"*) ;;
        *) OPT_NAMES+=("$s"); IS_OPT["$s"]=1 ;;
    esac
done
PATH_VARS=(DB_DIR VENV_DIR LOG_DIR WORK_LOG API_LOG BACKUP)

# Result in REPLY (no subprocesses)
# Результат у REPLY (без підпроцесів)
get_default() {
    case "$1" in
        APP_LANGUAGE)      locale_lang ;;
        SITE_WEATHER)      REPLY="MET_NO" ;;
        LOCATION_LAT)      REPLY="50.4501" ;;
        LOCATION_LON)      REPLY="30.5234" ;;
        DB_DIR)            REPLY="$DIR_PATH" ;;
        DB_NAME)           REPLY="${VERSION_PREFIX}climate_data.sqlite3" ;;
        VENV_DIR)          REPLY="$DIR_PATH/venv" ;;
        VENV_NAME)         REPLY="venv_smart_home_climate" ;;
        LOG_DIR)           REPLY="$DIR_PATH/logs" ;;
        WORK_LOG)          REPLY="${FINAL[LOG_DIR]}/work_log.log" ;;
        API_LOG)           REPLY="${FINAL[LOG_DIR]}/api_log.log" ;;
        BACKUP)            REPLY="$DIR_PATH/backup" ;;
        SERVER_HOST)       REPLY="0.0.0.0" ;;
        SERVER_PORT)       REPLY="8000" ;;
        PYTHON_VERSION)    REPLY="3.12" ;;
        # TODO: установка APP_ENV=DEMO по умолчанию при старте в run.sh — режим демо
        APP_ENV)           REPLY="DEMO" ;;
        PROJECT_DIR)       REPLY="$DIR_PATH" ;;
        RELAY_ID)          REPLY="959BI_1" ;;
        RELAY_INVERTED)    REPLY="false" ;;
        RELAY_TIMEOUT)     REPLY="2.0" ;;
        RELAY_MAX_RETRIES) REPLY="3" ;;
        *)                 REPLY="" ;;
    esac
}

# Writing .env: the required part comes from env.txt as is, the optional part from the table above.
# Запис .env: обовʼязкова частина — з env.txt як є, необовʼязкова — з таблиці вище.
# Values are taken from the final FINAL.
# Значення беруться з підсумкових FINAL.
write_env_file() {
    local tmp="$ENV_FILE.tmp" line v s
    (
        umask 077
        {
            while IFS= read -r line || [ -n "$line" ]; do
                if [[ $line =~ $RE_SEP ]]; then break; fi
                if parse_assign "$line"; then
                    v="${FINAL[$P_NAME]:-$P_VAL}"
                    printf "%s = '%s'%s\n" "$P_NAME" "$v" "$P_TAIL"
                else
                    printf '%s\n' "${line%$'\r'}"
                fi
            done < "$ENV_TXT"
            printf '%s\n' "$SEP_LINE"
            for s in "${OPT_SPEC[@]}"; do
                case "$s" in
                    "#"*) printf '\n%s\n' "$s" ;;
                    *)    printf "%s = '%s'\n" "$s" "${FINAL[$s]}" ;;
                esac
            done
        } > "$tmp"
    ) || return 1
    mv -f -- "$tmp" "$ENV_FILE"
}

# Check of the written .env: all variables are present and values match the final ones
# Перевірка записаного .env: усі змінні на місці, а значення збігаються з підсумковими
verify_env_file() {
    local line n ok=true
    local -A seen=()
    [ -f "$ENV_FILE" ] || return 1
    while IFS= read -r line || [ -n "$line" ]; do
        if parse_assign "$line"; then seen["$P_NAME"]="$P_VAL"; fi
    done < "$ENV_FILE"
    for n in "${REQ_NAMES[@]}" "${OPT_NAMES[@]}"; do
        if [ "${seen[$n]-__none__}" != "${FINAL[$n]-}" ]; then ok=false; fi
    done
    [ "$ok" = true ]
}

# Clearing env.txt: the required part (VERSION) stays as is, in the optional part values are zeroed,
# Очищення env.txt: в обовʼязковій частині (VERSION) усе як є, в необовʼязковій значення обнуляються,
# names and comments stay. The file is rewritten only if it contained values.
# імена та коментарі залишаються. Файл переписується, лише якщо в ньому були значення.
clear_env_txt() {
    local tmp="$ENV_TXT.tmp" line in_req=true changed=false
    {
        while IFS= read -r line || [ -n "$line" ]; do
            if [[ $line =~ $RE_SEP ]]; then
                in_req=false
                printf '%s\n' "${line%$'\r'}"
            elif [ "$in_req" = false ] && parse_assign "$line"; then
                if [ -n "$P_VAL" ]; then changed=true; fi
                printf "%s = ''%s\n" "$P_NAME" "$P_TAIL"
            else
                printf '%s\n' "${line%$'\r'}"
            fi
        done < "$ENV_TXT"
    } > "$tmp"
    if [ "$changed" = true ]; then
        chmod --reference="$ENV_TXT" -- "$tmp" 2>/dev/null || true
        if mv -f -- "$tmp" "$ENV_TXT"; then
            note "run/env.txt cleared (values moved to .env)"
        else
            rm -f -- "$tmp"
            note "Warning: could not clear run/env.txt"
        fi
    else
        rm -f -- "$tmp"
    fi
    return 0
}

#################################### Option -new: full reset / Параметр -new: загальне скидання ####################################
reset_add() {
    if [ -e "$2" ] || [ -L "$2" ]; then
        NEW_CAT+=("$1")
        NEW_SRC+=("$2")
    fi
}

do_reset() {
    local ver prefix db_dir db_name log_dir backup f base ts archive i n dest
    local work_log api_log

    if [ "$AUTO" = true ]; then fail new_auto; fi
    if ! has_terminal; then fail need_tty; fi
    if app_running; then fail app_running; fi

    # Paths are taken from .env as tolerantly as possible: with broken settings the reset must work too.
    # Шляхи беремо з .env максимально терпимо: при зіпсованих налаштуваннях скидання теж має працювати.
    ver="${ENVF_VAL[VERSION]:-${TXT_VAL[VERSION]:-}}"
    prefix=""
    if [[ $ver =~ $RE_VER ]]; then prefix="${ver//./_}_"; fi
    db_dir="${ENVF_VAL[DB_DIR]:-$DIR_PATH}"
    db_name="${ENVF_VAL[DB_NAME]:-${prefix}climate_data.sqlite3}"
    log_dir="${ENVF_VAL[LOG_DIR]:-$DIR_PATH/logs}"
    backup="${ENVF_VAL[BACKUP]:-$DIR_PATH/backup}"
    work_log="${ENVF_VAL[WORK_LOG]:-$log_dir/work_log.log}"
    api_log="${ENVF_VAL[API_LOG]:-$log_dir/api_log.log}"

    NEW_SRC=()
    NEW_CAT=()
    reset_add env "$ENV_FILE"
    for f in "$db_dir/$db_name" "$db_dir/$db_name-wal" "$db_dir/$db_name-shm" "$db_dir/$db_name-journal"; do
        reset_add db "$f"
    done
    for f in "$backup"/*; do
        [ -f "$f" ] || continue
        case "$f" in
            *.sqlite3|*.db) reset_add backup "$f" ;;
        esac
    done
    for base in "$work_log" "$api_log" "$log_dir/run_log.log"; do
        for f in "$base"*; do
            if [ -f "$f" ]; then reset_add logs "$f"; fi
        done
    done

    if [ "${#NEW_SRC[@]}" -eq 0 ]; then
        msg new_nothing
        tty_out "$REPLY"
    else
        printf -v ts '%(%Y%m%d_%H%M%S)T' -1
        archive="$backup/reset_$ts"
        msg new_title
        tty_out "$REPLY"
        for n in "${NEW_SRC[@]}"; do tty_out "  - $n"; done
        msg new_archive "$archive"
        tty_out "$REPLY"
        msg new_keep "${ENVF_VAL[VENV_DIR]:-$DIR_PATH/venv}/${ENVF_VAL[VENV_NAME]:-venv_smart_home_climate}"
        tty_out "$REPLY"

        msg new_confirm
        if ! tty_read "$REPLY" || [ "$REPLY" != "NEW" ]; then
            msg new_cancel
            tty_out "$REPLY"
            exit 0
        fi

        for i in "${!NEW_SRC[@]}"; do
            dest="$archive/${NEW_CAT[$i]}"
            if ! { mkdir -p -- "$dest" && mv -- "${NEW_SRC[$i]}" "$dest/"; }; then
                fail d_new_mv "${NEW_SRC[$i]}"
            fi
        done
        note "RESET: ${#NEW_SRC[@]} item(s) moved to $archive"
        msg new_done "$archive"
        tty_out "$REPLY"
    fi

    # From here the start is as from scratch: the environment and the old .env are not used
    # Далі старт як з нуля: оточення і старий .env не використовуються
    for n in "${REQ_NAMES[@]}" "${OPT_NAMES[@]}"; do unset "$n" || true; done
    IGNORE_ENV=true
    FORCE_FIRST=true
    ENVF_VAL=()
    HAVE_ENVF=false
}

#################################### Configuration from the environment / Конфігурація з оточення ####################################
# ENV_CONFIG=true if at least one project variable is set in the environment (the launcher loaded the config file)
# ENV_CONFIG=true, якщо в оточенні задано хоча б одну змінну проєкту (лаунчер завантажив файл конфігурації)
detect_env_config() {
    local n
    ENV_CONFIG=false
    if [ "$IGNORE_ENV" = true ]; then return 0; fi
    for n in "${REQ_NAMES[@]}" "${OPT_NAMES[@]}"; do
        if [ -n "${!n:-}" ]; then
            ENV_CONFIG=true
            return 0
        fi
    done
    return 0
}

#################################### Detecting the first start / Визначення першого старту ####################################
detect_first_start() {
    local n
    FIRST_START=false
    if [ "$FORCE_FIRST" = true ]; then
        FIRST_START=true
        return 0
    fi
    if [ -f "$ENV_FILE" ]; then return 0; fi
    for n in "${REQ_NAMES[@]}" "${OPT_NAMES[@]}"; do
        if [ -n "${!n:-}" ]; then return 0; fi
    done
    FIRST_START=true
    return 0
}

#################################### Final configuration / Підсумкова конфігурація ####################################
resolve_config() {
    local n cand site
    FINAL=()
    defaulted=()
    FIXED=false

    # 1. Required: environment -> .env -> env.txt
    # 1. Обовʼязкові: оточення → .env → env.txt
    for n in "${REQ_NAMES[@]}"; do
        cand=""
        if [ "$IGNORE_ENV" != true ] && [ -n "${!n:-}" ]; then
            cand="${!n}"
        else
            cand="${ENVF_VAL[$n]:-}"
            if [ -z "$cand" ]; then cand="${TXT_VAL[$n]:-}"; fi
        fi
        if [ -z "$cand" ]; then die req_missing "$n"; fi
        FINAL["$n"]="$cand"
    done

    # 2. VERSION -> database name prefix (3.0.0 -> 3_0_0_)
    # 2. VERSION → префікс імені БД (3.0.0 → 3_0_0_)
    VERSION="${FINAL[VERSION]}"
    [[ $VERSION =~ $RE_VER ]] || die bad_version "$VERSION"
    VERSION_PREFIX="${VERSION//./_}_"
    if [ -n "${TXT_VAL[VERSION]:-}" ] && [ "$VERSION" != "${TXT_VAL[VERSION]}" ]; then
        note "Warning: VERSION used ('$VERSION') differs from run/env.txt ('${TXT_VAL[VERSION]}'): the database name is built from VERSION"
    fi
    for n in "${!ENVF_VAL[@]}"; do
        if [ -z "${IS_OPT[$n]:-}" ] && [[ " ${REQ_NAMES[*]} " != *" $n "* ]]; then
            note "Warning: variable $n from .env is unknown and ignored"
        fi
    done

    # 2a. Server (AUTO) with a configuration from the environment: every optional variable must be set
    # 2a. Сервер (AUTO) з конфігурацією з оточення: кожна необовʼязкова змінна має бути задана
    if [ "$AUTO" = true ] && [ "$ENV_CONFIG" = true ]; then
        local miss=()
        for n in "${OPT_NAMES[@]}"; do
            if [ "$n" = "APP_LANGUAGE" ]; then continue; fi
            if [ -z "${!n:-}" ]; then miss+=("$n"); fi
        done
        if [ "${#miss[@]}" -gt 0 ]; then die d_cfg_missing "${miss[*]}"; fi
    fi

    # 3. Optional: environment -> .env -> env.txt -> default
    # 3. Необовʼязкові: оточення → .env → env.txt → за замовчуванням
    for n in "${OPT_NAMES[@]}"; do
        cand=""
        if [ "$IGNORE_ENV" != true ] && [ -n "${!n:-}" ]; then
            cand="${!n}"
        else
            cand="${ENVF_VAL[$n]:-}"
            if [ -z "$cand" ]; then cand="${TXT_VAL[$n]:-}"; fi
        fi
        if [ -z "$cand" ]; then
            get_default "$n"
            cand="$REPLY"
            defaulted+=("$n")
        fi
        FINAL["$n"]="$cand"
    done
    if [ "${#defaulted[@]}" -gt 0 ]; then note "Defaults used: ${defaulted[*]}"; fi

    # 3a. Language: ru, uk or en
    # 3a. Мова: ru, uk або en
    normalize_lang "${FINAL[APP_LANGUAGE]}"
    FINAL[APP_LANGUAGE]="$REPLY"
    set_language "$REPLY"

    # 4. PROJECT_DIR: .env/environment from another project -> reset only the paths
    # 4. PROJECT_DIR: .env/оточення від іншого проєкту → скидаємо лише шляхи
    if [ "${FINAL[PROJECT_DIR]}" != "$DIR_PATH" ]; then
        note "PROJECT_DIR='${FINAL[PROJECT_DIR]}' does not match the project folder '$DIR_PATH'"
        if [ "$AUTO" = true ]; then die d_project_dir "${FINAL[PROJECT_DIR]}"; fi
        if ask_confirm q_project_dir "${FINAL[PROJECT_DIR]}" "$DIR_PATH" "${PATH_VARS[*]}"; then
            FINAL[LOG_DIR]="$DIR_PATH/logs"
            for n in "${PATH_VARS[@]}"; do
                get_default "$n"
                FINAL["$n"]="$REPLY"
            done
            FIXED=true
            note "Paths reset to defaults"
        else
            die d_project_dir "${FINAL[PROJECT_DIR]}"
        fi
        FINAL[PROJECT_DIR]="$DIR_PATH"
    fi

    # 5. DB_NAME = VERSION prefix + base part of the name (the old version prefix is cut off)
    # 5. DB_NAME = префікс VERSION + базова частина імені (старий префікс версії відрізається)
    local db_base="${FINAL[DB_NAME]}" re_pref='^[0-9]+(_[0-9]+)+_'
    if [[ $db_base =~ $re_pref ]]; then db_base="${db_base#"${BASH_REMATCH[0]}"}"; fi
    if [ -z "$db_base" ] || [[ $db_base == */* ]]; then db_base="climate_data.sqlite3"; fi
    if [ "${FINAL[DB_NAME]}" != "${VERSION_PREFIX}${db_base}" ]; then
        note "DB_NAME corrected: '${FINAL[DB_NAME]}' -> '${VERSION_PREFIX}${db_base}'"
        FINAL[DB_NAME]="${VERSION_PREFIX}${db_base}"
        FIXED=true
    fi

    # 6. PYTHON_VERSION is substituted into commands - check the format
    # 6. PYTHON_VERSION підставляється в команди — перевіряємо формат
    local re_py='^3\.[0-9]+$'
    if ! [[ ${FINAL[PYTHON_VERSION]} =~ $re_py ]]; then
        note "PYTHON_VERSION='${FINAL[PYTHON_VERSION]}' is invalid, default used: 3.12"
        FINAL[PYTHON_VERSION]="3.12"
        FIXED=true
    fi

    # 7. Weather site. Keys are no longer needed here (OPEN_METEO and MET_NO work without a key).
    # 7. Сайт погоди. Ключі тут більше не потрібні (OPEN_METEO і MET_NO працюють без ключа).
    site="${FINAL[SITE_WEATHER]^^}"
    case "$site" in
        OPENWEATHERMAP|TOMORROW|OPEN_METEO|MET_NO)
            if [ "$site" != "${FINAL[SITE_WEATHER]}" ]; then FINAL[SITE_WEATHER]="$site"; FIXED=true; fi
            ;;
        *)
            note "SITE_WEATHER='${FINAL[SITE_WEATHER]}' is unknown (allowed: OPENWEATHERMAP, TOMORROW, OPEN_METEO, MET_NO)"
            if [ "$AUTO" = true ]; then die d_site "${FINAL[SITE_WEATHER]}"; fi
            if ask_confirm q_site "${FINAL[SITE_WEATHER]}"; then
                FINAL[SITE_WEATHER]="MET_NO"
                FIXED=true
            else
                die d_site "${FINAL[SITE_WEATHER]}"
            fi
            ;;
    esac

    # TODO: обработка APP_ENV=DEMO (и DEVELOPMENT) при запуске в run.sh — режим демо
    # 8. APP_ENV: case. DEMO = sensor generator + relay stub; DEVELOPMENT = relay stub (run.sh does not touch usbrelay)
    # 8. APP_ENV: регістр. DEMO = генератор датчиків + заглушка реле; DEVELOPMENT = заглушка реле (run.sh usbrelay не чіпає)
    FINAL[APP_ENV]="${FINAL[APP_ENV]^^}"
    if [ "${FINAL[APP_ENV]}" = "DEMO" ] || [ "${FINAL[APP_ENV]}" = "DEVELOPMENT" ]; then
        local env_default=false
        for n in "${defaulted[@]}"; do
            if [ "$n" = "APP_ENV" ]; then env_default=true; fi
        done
        if [ "${FINAL[APP_ENV]}" = "DEMO" ]; then
            if [ "$env_default" = true ]; then
                note "WARNING: APP_ENV is not set, DEMO by default: sensor generator is enabled and boiler relay is stubbed"
            else
                note "WARNING: APP_ENV=DEMO: sensor generator is enabled and boiler relay is stubbed"
            fi
            if [ "$AUTO" = true ]; then
                printf '⚠️  WARNING: APP_ENV=DEMO, sensors are generated and boiler relay is stubbed\n' >&4
            fi
        else
            if [ "$env_default" = true ]; then
                note "WARNING: APP_ENV is not set, DEVELOPMENT by default: the application emulates the relay"
            else
                note "WARNING: APP_ENV=DEVELOPMENT: the application emulates the relay"
            fi
            if [ "$AUTO" = true ]; then
                printf '⚠️  WARNING: APP_ENV=DEVELOPMENT, the relay is emulated by the application\n' >&4
            fi
        fi
    fi

    # 9. Export
    # 9. Експорт
    for n in "${OPT_NAMES[@]}"; do
        export "$n=${FINAL[$n]}"
    done
    export VERSION
    RUN_LOG="${RUN_LOG:-${FINAL[LOG_DIR]}/run_log.log}"
    export RUN_LOG
}

#################################### Consent to the first start / Згода на перший старт ####################################
confirm_first_start() {
    msg first_title;  tty_out "$REPLY"
    msg first_python "${FINAL[PYTHON_VERSION]}";               tty_out "  - $REPLY"
    msg first_venv "${FINAL[VENV_DIR]}/${FINAL[VENV_NAME]}";   tty_out "  - $REPLY"
    msg first_env;                                             tty_out "  - $REPLY"
    msg first_logs "${FINAL[LOG_DIR]}";                        tty_out "  - $REPLY"
    msg first_db "${FINAL[DB_DIR]}/${FINAL[DB_NAME]}" "${FINAL[BACKUP]}"; tty_out "  - $REPLY"
    note "First start: Python ${FINAL[PYTHON_VERSION]}, venv ${FINAL[VENV_DIR]}/${FINAL[VENV_NAME]}, .env, logs ${FINAL[LOG_DIR]}, database ${FINAL[DB_DIR]}/${FINAL[DB_NAME]}"
    if ask_confirm first_ask; then
        PRECONSENT=true
        note "First-start list approved"
        return 0
    fi
    msg first_declined
    printf '%s\n' "$REPLY" >&4
    exit 1
}

# .env after consent: create or update, verify and clear env.txt
# .env після згоди: створити або оновити, перевірити та очистити env.txt
finish_env_write() {
    HAVE_ENVF=true
    if verify_env_file; then
        clear_env_txt
    else
        note "Warning: the written .env failed verification, run/env.txt left unchanged"
    fi
}

handle_env_file() {
    local n need_update=false
    if [ "$HAVE_ENVF" = false ]; then
        if ask_listed q_envcreate; then
            write_env_file || die d_env_write "$ENV_FILE"
            note ".env created"
            finish_env_write
        else
            note ".env not created: values are used for this run only"
        fi
        return 0
    fi
    if [ "$FIXED" = true ]; then need_update=true; fi
    for n in "${REQ_NAMES[@]}" "${OPT_NAMES[@]}"; do
        if [ -z "${ENVF_VAL[$n]:-}" ]; then need_update=true; fi
    done
    if [ "$need_update" = true ]; then
        if [ "$AUTO" = true ]; then
            note "AUTO: .env lacks variables or they were corrected; the file is not changed, values are applied to this process"
        elif ask_confirm q_envrewrite; then
            write_env_file || die d_env_write "$ENV_FILE"
            note ".env updated"
            finish_env_write
        fi
    fi
    return 0
}

######################################## Start / Старт ########################################
# Language before reading the files: environment -> system
# Мова до читання файлів: оточення → система
early_language

for arg in "$@"; do
    case "$arg" in
        -new|--new)   MODE_NEW=true ;;
        -calc|--calc) MODE_CALC=true ;;
        -h|--help)
            msg usage
            printf '%s\n' "$REPLY" >&3
            exit 0
            ;;
        *)
            msg bad_arg "$arg"
            printf '❌ %s\n' "$REPLY" >&4
            msg usage
            printf '%s\n' "$REPLY" >&4
            exit 1
            ;;
    esac
done
if [ "$MODE_NEW" = true ] && [ "$MODE_CALC" = true ]; then fail both_modes; fi
if [ "$MODE_CALC" = true ]; then
    [ -f "$CALC_FILE" ] || fail calc_missing "$CALC_FILE"
    if app_running; then fail app_running; fi
fi

# No terminal means nobody can answer: automatic mode (-new is an exception, it needs a terminal)
# Немає терміналу — відповідати нікому: автоматичний режим (-new — виняток, йому потрібен термінал)
if [ "$AUTO" != true ] && [ "$MODE_NEW" != true ] && ! has_terminal; then
    AUTO=true
    note "No terminal: automatic mode (RUN_AUTO was not set)"
fi

note "RUN START"
if [ "$AUTO" = true ]; then note "Mode: automatic (server)"; else note "Mode: normal (questions in the terminal)"; fi

[ -f "$ENV_TXT" ] || fail no_env_txt "$ENV_TXT"
load_env_txt
case " ${REQ_NAMES[*]} " in
    *" VERSION "*) ;;
    *) fail no_version_section "$ENV_TXT" ;;
esac
if [ -f "$ENV_FILE" ]; then
    load_envf
    HAVE_ENVF=true
    note "Found $ENV_FILE"
else
    note "$ENV_FILE not found"
fi
early_language

if [ "$MODE_NEW" = true ]; then
    do_reset
    early_language
fi

detect_env_config
detect_first_start
if [ "$FIRST_START" != true ]; then LOG_ALLOWED=true; fi

resolve_config

if [ "$FIRST_START" = true ]; then
    confirm_first_start
    LOG_ALLOWED=true
fi

# Values came from the environment (server): .env is not created or changed, env.txt is not cleared
# Значення прийшли з оточення (сервер): .env не створюється і не змінюється, env.txt не очищається
if [ "$ENV_CONFIG" = true ]; then
    note ".env is not created or changed: the configuration comes from the environment"
else
    handle_env_file
fi

################################ Journal and output / Журнал і вивід ################################
open_log || die d_log "${RUN_LOG:-}"
exec 1>> "$RUN_LOG" 2>&1

LOG_DIR="${FINAL[LOG_DIR]}"
WORK_LOG="${FINAL[WORK_LOG]}"
API_LOG="${FINAL[API_LOG]}"
DB_DIR="${FINAL[DB_DIR]}"
BACKUP="${FINAL[BACKUP]}"
VENV_DIR="${FINAL[VENV_DIR]}"
VENV_NAME="${FINAL[VENV_NAME]}"
VENV_PATH="$VENV_DIR/$VENV_NAME"
PY="python${FINAL[PYTHON_VERSION]}"

############################ Folders and files of logs/DB / Папки та файли журналів/БД ############################
check_or_create_dir "$LOG_DIR"  || die d_dir "$LOG_DIR"
check_or_create_file "$WORK_LOG" "run/log.txt" || die d_file "$WORK_LOG"
check_or_create_file "$API_LOG"  "run/log.txt" || die d_file "$API_LOG"
check_or_create_dir "$DB_DIR"   || die d_dir "$DB_DIR"
check_or_create_dir "$BACKUP"   || die d_dir "$BACKUP"

########################### Python check / Перевірка Python ###########################
if command -v "$PY" &>/dev/null; then
    echo "OK: $PY is already installed."
else
    echo "$PY not found."
    if [ "$AUTO" = true ]; then
        die d_py_auto "$PY"
    fi
    ask_listed q_python "$PY" || die d_py_cancel "$PY"
    run_sudo apt-get update
    run_sudo apt-get install -y software-properties-common
    run_sudo add-apt-repository -y ppa:deadsnakes/ppa
    run_sudo apt-get update
    run_sudo apt-get install -y "$PY" "${PY}-venv" "${PY}-dev"
fi

############################ Package check / Перевірка пакетів ############################
install_package "python3-pip" "pip3 --version" || die d_pip
install_package "${PY}-venv ${PY}-dev" "$PY -c 'import ensurepip, venv'" || die d_venv_mod "$PY"

########################### Virtual environment / Віртуальне середовище ###########################
check_or_create_dir "$VENV_DIR" || die d_dir "$VENV_DIR"
if [ ! -f "$VENV_PATH/bin/activate" ]; then
    echo "Virtual environment $VENV_NAME does not exist."
    if ask_listed q_venv "$VENV_PATH"; then
        "$PY" -m venv "$VENV_PATH"
        echo "Virtual environment created in $VENV_PATH"
        # shellcheck disable=SC1091
        source "$VENV_PATH/bin/activate"
        if [ -f "requirements.txt" ]; then
            pip install -r requirements.txt
        fi
    else
        echo "Virtual environment not created."
    fi
else
    echo "Virtual environment $VENV_NAME already exists in $VENV_DIR"
fi

############################### Starting the application / Запуск застосунку ###############################
if [ -f "$VENV_PATH/bin/activate" ]; then
    # shellcheck disable=SC1091
    source "$VENV_PATH/bin/activate"
fi

note "RUN run_program.py"
echo "################################----------- run_program.py #############################"
"$PY" run/run_program.py

note "RUN migrator.py"
echo "################################----------- migrator.py #############################"
"$PY" run/migrator.py

note "RUN script_run.py"
echo "################################----------- script_run.py #############################"
PYTHONPATH="$DIR_PATH${PYTHONPATH:+:$PYTHONPATH}" "$PY" "$SCRIPT_FILE"

# Option -calc: calculation, then continue to main.py (no exit)
# Параметр -calc: розрахунок, потім продовження до main.py (без виходу)
if [ "$MODE_CALC" = true ]; then
    note "RUN initial_calculations.py"
    echo "################################----------- initial_calculations.py #############################"
    PYTHONPATH="$DIR_PATH${PYTHONPATH:+:$PYTHONPATH}" "$PY" "$CALC_FILE"
    note "initial_calculations.py finished"
fi

note "RUN main.py"
# Restoring standard streams (systemd / console)
# Відновлення стандартних потоків (systemd / консоль)
trap - ERR
exec 1>&3 2>&4 3>&- 4>&- 5<&-

echo "######################## Starting the main program: main.py ######################"
exec "$PY" -m app.main
