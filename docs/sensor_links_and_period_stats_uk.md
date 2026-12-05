# Робота таблиць `sensor_links`, `period_link_stats`, гілок опалення, автокалібрування та відновлення датчиків

Цей документ описує актуальну архітектуру та алгоритми роботи підсистеми віртуальних і резервних датчиків, автокалібрування зв'язків, ручних замірів з не-BLE термометрів, обліку гілок опалення й моделі тепловтрат газу у проєкті `smart_home_climate`.

---

## 1. Таблиця `sensor_links` (правила зв'язків і автокалібрування)

`sensor_links` — це довідник правил відновлення. Кожен рядок вказує, з якого датчика-донора (`source`) можна обчислити показання цільового датчика (`target`).

### Структура полів

| Поле | Тип | Призначення |
| :--- | :--- | :--- |
| `id` | `INTEGER PK` | Унікальний ідентифікатор правила зв'язку. |
| `target_sensor_id` | `INTEGER` | `id` цільового датчика з `name_sensor`, значення якого потрібно відновити або розрахувати. |
| `source_sensor_id` | `INTEGER` | `id` датчика-джерела (донора) з `name_sensor`, показання якого беруться за основу. |
| `link_type` | `TEXT` | Тип зв'язку: `'fallback'` (підміна фізичного датчика при збої BLE) або `'virtual'` (постійний розрахунок віртуального датчика з `is_real = 0`). |
| `temp_offset` | `REAL` | Статичний (або автокалібрований) зсув температури цілі відносно джерела (°C): `temp_target - temp_source`. |
| `temp_gradient_per_m` | `REAL` | Вертикальний температурний градієнт (°C/м). Після програмного автокалібрування або EMA-корекції обнуляється в `0.0`, бо фактичний зсув повністю враховується у `temp_offset`. |
| `ah_ratio` | `REAL` | Відношення абсолютної вологості цілі до джерела (`a_humi_target / a_humi_source`), за замовчуванням `1.0` (обмежене межами `0.5 .. 2.0`). |
| `priority` | `INTEGER` | Пріоритет вибору правила для одного `target_sensor_id` (менше число перевіряється першим). |
| `auto_calibrated_at` | `TEXT` | Дата/час останнього автокалібрування або EMA-оновлення за ручним заміром (`NULL`, якщо не калібрувалось). |
| `calibration_pairs` | `INTEGER` | Кількість реальних пар спокою, за якими розраховано коефіцієнти (інкрементується при EMA-оновленнях). |

### Як працює формула резервних констант (`link_defaults`)

Якщо свіжих і 24-годинних реальних пар недостатньо (наприклад, після перенесення фізичного датчика в іншу кімнату), алгоритм використовує параметри з `sensor_links`:

```text
height_diff    = target.height - source.height
fallback_diff  = link.temp_offset + link.temp_gradient_per_m * height_diff
fallback_ratio = link.ah_ratio  (якщо > 0, інакше 1.0)
```

### Програмне автокалібрування (`calibrate_sensor_links_sync`)

Щоб після зняття фізичного датчика та спливу 24 годин (`REST_WINDOW_MINUTES = 1440`) система не відкочувалася до приблизних ручних констант, реалізовано автокалібрування за накопиченою історією:

1. Із останніх до `HISTORY_LIMIT = 600` циклів відбираються пари, де обидва датчики були живими (`sensor_or_calc = 1`) і система перебувала у стані спокою (`state == 'rest'`).
2. Мінімальний поріг готовності: **`MIN_CALIBRATION_PAIRS = 20`** (`get_calibration_readiness_sync()` показує статус готовності в інтерфейсі `/sensors`).
3. Обчислюються емпіричні медіани:
   - `temp_offset = median(temp_target - temp_source)`;
   - `temp_gradient_per_m = 0.0` (фактична різниця між поверхами/висотами вже входить у `temp_offset`);
   - `ah_ratio = clamp(median(a_humi_target / a_humi_source), 0.5, 2.0)`.
4. Результат записується в `sensor_links` разом із `auto_calibrated_at` та `calibration_pairs`. Автокалібрування запускається кнопкою на `/sensors`, автоматично перед перенесенням датчика, а також під час пакетного перерахунку `run/initial_calculations.py`.

---

## 2. Перенесення фізичного датчика у віртуальний (`transfer_physical_sensor_sync`)

Коли BLE-датчик фізично переносять зі старої кімнати в нову (сторінка `/sensors`, форма перенесення або `POST /api/sensors/transfer`), виконується атомарна транзакція:

1. **Автокалібрування старих зв'язків:** для всіх зв'язків у `sensor_links`, де `target_sensor_id = old_sensor_id`, запускається `calibrate_sensor_links_sync`, якщо накопичено `>= 20` пар спокою.
2. **Створення нового фізичного датчика (`new_id`):** у `name_sensor` створюється новий рядок (`is_real = 1`, новий `mac`, кімната, висота, роль, гілка `branch`), а в `table_sensor_data` додаються стовпці `temp_<new_id>`, `humi_<new_id>`, `a_humi_<new_id>`, `dp_<new_id>`, `voltage_<new_id>`, `sensor_or_calc_<new_id>`.
3. **Переведення старого місця у віртуальний режим:** у `name_sensor` для `old_sensor_id` встановлюються `is_real = 0` та `mac = NULL`, при цьому зберігаються його `id`, історія в `table_sensor_data` і прив'язані графіки.
4. **Віртуальний зв'язок (опційно):** створюється правило `sensor_links`: `target = old_sensor_id`, `source = new_id`, `link_type = 'virtual'`.
5. **Оновлення головного датчика опалення (опційно):** якщо `heating_table.name_id_temp` або `name_id_humi` вказували на `old_sensor_id`, вказівники переводяться на `new_id`.

---

## 3. Ручні заміри зі звичайних термометрів і гігрометрів (`manual_sensor_readings`)

Для віртуальних кімнатних датчиків (`is_real = 0, id >= 2`) на сторінці `/sensors` (`POST /api/sensors/manual-reading`) можна вносити контрольні показання зі звичайного (не-BLE) термометра або гігрометра. Вологість не обов'язкова — замер може містити лише температуру.

### Таблиця `manual_sensor_readings`

| Поле | Тип | Призначення |
| :--- | :--- | :--- |
| `id` | `INTEGER PK` | Унікальний ідентифікатор ручного заміру. |
| `sensor_id` | `INTEGER FK` | Посилання на віртуальний датчик у `name_sensor` (`ON DELETE CASCADE`). |
| `timestamp` | `TEXT` | Час заміру (за замовчуванням — час останнього циклу опитування). |
| `cycle_id` | `INTEGER FK` | Найближчий цикл `table_sensor_data(id)` для точного порівняння з донорами. |
| `temp` | `REAL` | Температура за контрольним термометром (°C). |
| `humi` | `REAL` | Відносна вологість (%) або `NULL`, якщо вимірювалась лише температура. |
| `a_humi` | `REAL` | Розрахована абсолютна вологість (г/м³) або `NULL`. |
| `system_state` | `TEXT` | Стан системи в циклі `cycle_id`: `'rest'`, `'heating'`, `'ventilation'`, `'both'` або `'tail'`. |
| `applied_calibration` | `BOOLEAN` | `1`, якщо було оновлено зсуви `sensor_links` через EMA; `0`, якщо замер лише зафіксовано в журналі. |
| `notes` | `TEXT` | Довільний коментар користувача. |

### Правило EMA-калібрування (лише у стані спокою)

- Таблиця `table_sensor_data` **ніколи не перезаписується** ручними замірами — вона лишається чистим журналом циклів.
- Якщо в циклі `cycle_id` система перебувала у стані **`rest`**, функція `record_manual_reading_sync()` оновлює всі зв'язки `sensor_links` для `sensor_id` (за наявності температури донора `temp_<source>` у цьому циклі) за формулою експоненціального згладжування:

```text
measured_diff = manual_temp - cycle.temp_<source>
temp_offset   = 0.7 * old_temp_offset + 0.3 * measured_diff
temp_gradient_per_m = 0.0
```

- Якщо в ручному замері передано `humi` (і в циклі є `humi_<source>`), додатково оновлюється `ah_ratio` (у межах `0.5 .. 2.0`):

```text
measured_ratio = manual_ah / cycle_source_ah
ah_ratio       = 0.7 * old_ah_ratio + 0.3 * measured_ratio
```

- Якщо система в момент заміру перебувала у стані `heating`, `ventilation`, `both` або `tail`, замер зберігається в `manual_sensor_readings` з `applied_calibration = 0`, не спотворюючи базовий зсув спокою.

---

## 4. Динамічні гілки опалення (`heating_branches`, `heating_branch_history`) і `period_link_stats`

Система підтримує довільну кількість незалежних гілок опалення (радіаторних контурів / поверхів).

### Таблиці гілок і історії

- **`heating_branches`** (створюється **повністю порожньою** при ініціалізації БД; користувач додає гілки самостійно на сторінці `/sensors` і перемикає їх стан на сторінці `/heating`):
  - `id`, `name`, `is_active` (`1` = активна, `0` = вимкнена), `heat_weight` (апріорна вага потужності, за замовчуванням `1.0`), `loss_coeff_k` (`K_i`, м³/доба·°C — розраховані тепловтрати гілки), `sort_order`, `updated_at`.
  - До кожної гілки прив'язуються датчики через поле `name_sensor.branch` (`0` = не прив'язаний до окремої гілки).
  - **Захист видалення:** гілку **заборонено видаляти**, якщо її `id` вже зустрічається в `heating_branch_history`, `history_of_heating.active_branches` або для неї розраховано `loss_coeff_k`. Якщо статистики ще немає, видалення дозволене й автоматично скидає `name_sensor.branch = 0`.
- **`heating_branch_history`**: знімок 1-до-1 для кожного циклу `table_sensor_data(id)` з полями `active_branches` (JSON-масив активних ID, наприклад `"[1, 2]"`) та `heating_on` (`0/1`).
- **`history_of_heating.active_branches`**: фіксує активні гілки на старті періоду опалення.

### Стани пари гілок (`branch_state`)

Коли у двох пов'язаних датчиків (`target` і `source`) різні гілки опалення (наприклад, один поверх перекритий, а інший гріється), температурна різниця `temp_target - temp_source` під час опалення кардинально змінюється. Функція `pair_branch_state()` визначає один із 4 станів:

| `branch_state` | Умова (`t_on` = гілка цілі активна, `s_on` = гілка джерела активна при `heating_on`) |
| :--- | :--- |
| `'both_on'` | Активні обидві гілки (`t_on` і `s_on`) або обидва датчики мають `branch = 0`. |
| `'source_only'` | Гріється лише джерело (`s_on`, а ціль перекрита `not t_on`). |
| `'target_only'` | Гріється лише ціль (`t_on`, а джерело перекрите `not s_on`). |
| `'both_off'` | Обидві гілки вимкнені або опалення вимкнене (`not t_on` і `not s_on`). |

*(Датчик із `branch = 0` слідує за загальним прапорцем `heating_on`.)*

### Таблиця `period_link_stats` (статистика за закриті періоди й стани гілок)

| Поле | Тип | Призначення |
| :--- | :--- | :--- |
| `id` | `INTEGER PK` | Унікальний ідентифікатор запису статистики. |
| `period_kind` | `TEXT` | `'ventilation'` (`ventilation_table`) або `'heating'` (`history_of_heating`). |
| `period_id` | `INTEGER` | `id` початку періоду (відповідає `table_sensor_data.id`). |
| `link_id` | `INTEGER FK` | Посилання на `sensor_links.id` (`ON DELETE CASCADE`). |
| `branch_state` | `TEXT` | Стан гілок усередині періоду (`'both_on'`, `'source_only'`, `'target_only'`, `'both_off'`). За замовчуванням `'both_on'`. |
| `real_pairs` | `INTEGER` | Кількість циклів з обома живими датчиками (`sensor_or_calc = 1`) у даному `branch_state`. |
| `start_diff` | `REAL` | Різниця температур на старті періоду. |
| `diff_before` | `REAL` | Медіана різниці за до `6` реальних пар **до** старту періоду. |
| `diff_median` | `REAL` | Медіана `temp_target - temp_source` за цикли даного `branch_state` у періоді (при `real_pairs >= 3`). |
| `diff_end` | `REAL` | Остання реальна різниця у групі (для плавного переходу `tail_blend`). |
| `ah_ratio_median` | `REAL` | Медіана `a_humi_target / a_humi_source` у групі (фільтр `0.5 .. 2.0`). |

> Обмеження **`UNIQUE(period_kind, period_id, link_id, branch_state)`** дозволяє одному періоду опалення зберігати окрему статистику для кожного стану гілок, якщо контури перемикалися під час циклу. Мінімальний поріг довіри: `MIN_PAIRS = 3`.

---

## 5. Модель тепловтрат по гілках `K_i` і розрахунок газу (`gas_service.py`)

- **Жилова зона як якір:** середня внутрішня температура `average_indoor_temp` та інтервальна різниця `delta_T_interval` для коефіцієнтів газу **завжди** беруться строго за головним датчиком опалення (`heating_table.name_id_temp`), щоб головний коефіцієнт газу лишався прозорим показником основної житлової зони.
- **Розрахунок `K_i` (`fit_branch_loss_coeffs_sync`):** за інтервальними записами `gas_table` (`gas_interval_day > 0`, `delta_T_interval > 0.5`) та погодинними знімками `heating_branch_history` будується система лінійних рівнянь:

```text
y_t = gas_interval_day_t / delta_T_interval_t ≈ Σ (share_{i,t} * K_i)
```

  де `share_{i,t}` — частка циклів інтервалу, в яких гілка `i` була активна (при перекритих циклах зважена за `heat_weight`). Невід'ємна ridge-регресія (`_solve_nonnegative_ridge`) із м'яким апріором за `heat_weight` підбирає невід'ємний коефіцієнт тепловтрат `K_i` (м³/доба·°C) для кожної гілки й записує його в `heating_branches.loss_coeff_k`.
- **Коригування прогнозу газу (`compute_branch_forecast_adjustment_sync`):** порівнює сумарні тепловтрати поточно увімкнених гілок `Σ(K_active)` із середньоісторичним базовим навантаженням `Σ(share_i * K_i)`. Поправочний коефіцієнт (`0.25 .. 2.5`) масштабує `gas_forecast` і `projected_price`, а аналітика по гілках виводиться на сторінках `/gas` і `/gas/table`.

---

## 6. Алгоритм відновлення датчиків (`build_sensor_record`)

### Крок 1. Прямі показання
1. Для всіх активних датчиків (`enabled = 1` у `name_sensor`):
   - фізичні датчики (`is_real = 1`), що відповіли по BLE, записуються напряму з `sensor_or_calc_<id> = 1`;
   - віртуальний датчик №1 «Вулиця» (`is_real = 0, id = 1`) бере дані з сайту погоди.
2. Датчики без обох показань (`temp` і `humi`) переходять у чергу відновлення.

### Крок 2. Визначення стану системи й гілок
1. Ліниво дораховуються закриті періоди у `period_link_stats` (`refresh_period_stats`).
2. `_state_at()` визначає режим: `'both'`, `'ventilation'`, `'heating'`, `'tail'` (`TAIL_RECORDS = 6` циклів після завершення періоду) або `'rest'`.
3. Поточний `branch_state` обчислюється через `pair_branch_state()` за активними гілками `heating_branches`.

### Крок 3. Пошук донора та вибір поправки (`_choose_diff_for_link`)
Правила `sensor_links` переглядаються за зростанням `priority`. Береться перший донор, для якого вже є дані в поточному циклі (підтримуються каскади `A -> B -> C`). Для завантажених до `600` реальних пар пріоритет вибору такий:

1. **`fresh_pair`** — остання реальна пара у тому ж стані (для `heating`/`both` — переважно в тому ж `branch_state`) не старша за `10 хв` (`FRESH_PAIR_MINUTES = 10`).
2. **`recent_pairs`** — медіана за від `3` до `6` реальних пар за останні `60 хв` (`RECENT_PAIRS_MINUTES = 60`).
3. **Статистика режиму:**
   - для `ventilation` або `heating` (`period_stats`): медіана з останніх до `5` закритих періодів у `period_link_stats` (`real_pairs >= 3`). Для `heating` спочатку шукаються рядки з точним збігом **`branch_state`**, і лише за їхньої відсутності алгоритм робить fallback до будь-якого `branch_state` для `(link_id, 'heating')`;
   - для `tail` (`tail_blend`): лінійне згладжування на 6 кроків від `diff_end` завершеного періоду (пріоритетно для поточного `branch_state`) до базового спокою (`rest_24h` або `link_defaults`): `w = tail_step / 6`, `diff = diff_end + (base.diff - diff_end) * w`.
4. **`rest_24h`** — медіана реальних пар у стані `rest` за останні `24 години` (`REST_WINDOW_MINUTES = 1440`).
5. **`link_defaults`** — збережені у `sensor_links` коефіцієнти (`temp_offset + temp_gradient_per_m * height_diff` і `ah_ratio`), автоматично відкалібровані за історією або скориговані ручними замірами через EMA.

### Крок 4. Обмеження кроку й запис результату
1. `temp = t_source + choice.diff` обмежується по кроку `_limit_step` (95-й перцентиль історії або `DEFAULT_STEP_LIMITS`: `rest = 0.5`, `ventilation = 1.5`, `heating = 1.5`, `both = 2.0`, `tail = 1.0` °C за цикл) і округлюється до `0.01 °C`.
2. `ah_target = _abs_humi(t_source, h_source) * choice.ratio` -> `humi_target = _rel_humi(temp, ah_target)`.
3. Виставляється `sensor_or_calc_<id> = 0`. Якщо жоден донор не відповів, повторюються значення попереднього рядка `table_sensor_data` (`_fill_sensor_from_previous`).

---

## 7. Приклади роботи системи

### Приклад 1. Ветко-залежне відновлення під час опалення (`source_only` vs `both_on`)
- **Датчик №2 (1 поверх, `branch = 1`)** — живий донор: `temp_2 = 22.00 °C`, `humi_2 = 48.00 %`.
- **Датчик №3 (2 поверх, `branch = 2`)** — віртуальний (`is_real = 0`), правило `3 <- 2`.
- У закритому періоді `period_link_stats` збережено два рядки для цього зв'язку:
  - при `branch_state = 'both_on'` (обидва поверхи гріють): `diff_median = +0.50 °C`, `ah_ratio_median = 0.990`;
  - при `branch_state = 'source_only'` (2 поверх перекрито чекбоксом на `/heating`): `diff_median = -3.00 °C`, `ah_ratio_median = 0.940`.
- Коли на `/heating` вимкнено 2-й поверх (`is_active = 0`), активується `branch_state = 'source_only'`, і алгоритм відновлює `temp_3 = 22.00 + (-3.00) = 19.00 °C` замість помилкових `22.50 °C`.

### Приклад 2. Перенесення датчика та корекція ручним термометром
1. Фізичний датчик №3 («Спальня») переносять у «Кабінет». Майстер перенесення фіксує автокалібрування `temp_offset = -1.50 °C`, `temp_gradient_per_m = 0.0` (за 25 парами спокою), створює фізичний №4 у «Кабінеті», переводить №3 у віртуальний режим і додає зв'язок `3 <- 4`.
2. Через тиждень у стані спокою (`rest`) на `/sensors` вводиться контрольний замір звичайним ртутним термометром: `19.5 °C` (без вологості), тоді як донор показує `22.0 °C` (`measured_diff = -2.5 °C`).
3. Функція `record_manual_reading_sync` записує рядок у `manual_sensor_readings`, обчислює `new_offset = 0.7 * (-1.50) + 0.3 * (-2.50) = -1.80 °C`, оновлює `sensor_links` і не торкається `table_sensor_data`.

---

## 8. Пакетний перерахунок `run/initial_calculations.py`

Скрипт пакетного перерахунку (`run/run.sh -calc`) адаптовано під збереження первинних даних:
1. **`recalculate_period_link_stats()`** — перераховує закриті періоди з розбиттям за `branch_state` (`heating_branch_history`) і збереженням у `period_link_stats`.
2. **`recalculate_sensor_data()` (тільки Крок C + автокалібрування)** — очищення і повторне відновлення `temp_<id>`, `humi_<id>`, `sensor_or_calc_<id>` повністю вимкнено. Скрипт **лише** обчислює `a_humi_<id>` та `dp_<id>` за вже наявними в БД `temp_<id>` і `humi_<id>`, а також оновлює автокалібрування `sensor_links` за реальними парами спокою (`>= 20`).
3. **`recalculate_gas_table()`** — перераховує похідні колонки газу (не змінює первинний `gas_meter` та залишає `NULL` у `start_of_month_gas_meter`, якщо воно там було), після чого викликає `fit_branch_loss_coeffs_sync()` для оновлення `heating_branches.loss_coeff_k`.

---

## 9. Файли проєкту, де реалізовано функціонал

| Файл | Роль |
| :--- | :--- |
| `app/services/climate_service.py` | Онлайн-відновлення (`build_sensor_record`, `_choose_diff_for_link`, `pair_branch_state`), статистика `period_link_stats`, автокалібрування (`calibrate_sensor_links_sync`), перенесення (`transfer_physical_sensor_sync`), ручні заміри з EMA (`record_manual_reading_sync`). |
| `app/services/branch_service.py` | CRUD гілок `heating_branches`, перевірка заборони видалення при накопиченій статистиці, фіксація знімків `heating_branch_history`. |
| `app/services/gas_service.py` | Розрахунок газу з якорем на `heating_table.name_id_temp`, регресія `K_i` по гілках (`fit_branch_loss_coeffs_sync`) та поправка прогнозу (`compute_branch_forecast_adjustment_sync`). |
| `app/routers/sensors_router.py` | Сторінка `/sensors`: створення/редагування/видалення датчиків і гілок опалення (`/api/sensors/branches/*`), `sensor_links`, автокалібрування, майстер перенесення й форма ручних замірів. |
| `app/routers/heating_router.py` | Сторінка `/heating`: керування опаленням і швидке вимкнення/ввімкнення гілок (`/api/heating/branches/{id}/toggle`). |
| `app/routers/gas_router.py` | Передача аналітики `loss_coeff_k` та поправки прогнозу на `/gas` і `/gas/table`. |
| `app/main.py` | Робочий цикл опитування BLE, запис знімків `heating_branch_history` та передача активних гілок при старті опалення. |
| `run/initial_calculations.py` | Пакетний перерахунок `period_link_stats` (із `branch_state`), Крок C (`a_humi`/`dp`), автокалібрування зв'язків і перерахунок `gas_table` + `K_i`. |
| `run/run_program.py` | Створення схеми БД, включно з порожньою `heating_branches`, `heating_branch_history`, `manual_sensor_readings`, полями калібрування `sensor_links` і `branch_state` у `period_link_stats`. |
| `run/migrator.py` | Міграція старих БД із коректним перенесенням `period_link_stats` (`branch_state = 'both_on'`) та підтримкою нових таблиць. |
| `app/schemas/climate_schema.py`, `app/schemas/sensor_schema.py` | Pydantic-схеми валідації зв'язків, датчиків, перенесення та ручних замірів. |
