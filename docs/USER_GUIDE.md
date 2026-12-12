# Smart Home Climate — User Guide

## 1. Overview

Smart Home Climate is a web application for monitoring indoor and outdoor microclimate, controlling boiler heating and ventilation, scheduling target temperatures, tracking gas consumption, and reviewing weather forecasts.

The system works in regular polling cycles:
- Collects readings from configured sensors and outdoor weather data.
- Calculates climate metrics (temperature, relative humidity, absolute humidity, and dew point) and estimates missing virtual sensors when linked.
- Evaluates the active programmer schedule and safety limits to decide whether heating should turn on or off.
- Updates the web interface and top status header automatically.

---

## 2. Initial Setup and Demo Mode

When the system starts for the very first time (before indoor sensors are configured), every visit opens the **Initial Sensor Setup** screen.

### Demo Mode
At the top of the initial setup screen, you will find the **Demo Mode** panel with a **Start Demo Mode** button.

- **Purpose:** Lets you explore and test the entire web interface immediately without connecting physical Bluetooth sensors or a boiler USB relay.
- **How it works:**
  - Sensor readings are generated automatically using built-in simulated temperature, humidity, and battery values.
  - The boiler heating relay is replaced with a safe software stub, so no physical heating hardware is ever switched on.
  - A cycle warning banner is shown at the top of the interface as a reminder that the program is running in Demo Mode.
- **Starting Demo Mode:** Click **Start Demo Mode** in the startup header. The system automatically creates a default indoor demo sensor, initializes configuration, and redirects you to the main dashboard.

### Manual Initial Setup
If you have real sensors or want to define your own configuration from scratch:
1. Review **#1 Street** (set to *Virtual (weather site)* by default, or switch to *Physical (BLE)* and enter its MAC address).
2. Fill in at least one indoor sensor (**#2** or more) with its name, room, source (*Physical* with MAC address or *Virtual*), role, installation height, and optional heating branch.
3. Optionally create **Heating Branches** at the bottom of the page and assign sensors to them.
4. Click **Save sensors** to complete initial setup and start regular polling.

---

## 3. Header and Navigation

Every standard page shares the same top header and slide-out menu:

- **Top Bar:** Displays the timestamp of the last completed polling cycle and active status badges when **Ventilation** or **Heating** is currently running.
- **Climate Summary Panel:** Shows the primary indoor temperature sensor (current reading alongside active `From` / `To` heating thresholds), outdoor street temperature and humidity, and primary indoor humidity (color-coded by comfort/risk zone) plus any secondary humidity sensors.
- **Cycle Alerts Banner:** Appears below the header whenever a polling cycle reports a warning or error (including the Demo Mode notice).
- **Navigation Drawer (Menu button):**
  - Links to all main pages: **Home**, **Ventilation**, **Heating**, **Programmer**, **Graphs**, **Weather**, **Gas Table**, **Gas**, **Sensors** (with subpages **Sensor Links** and **Manual Readings**), and **Settings**.
  - **Theme switcher:** Choose *Auto*, *Dark*, or *Light* (saved in your browser).
  - **Language switcher:** Switch the interface between English, Ukrainian, German, and Russian.

---

## 4. Pages Guide

### Home (Dashboard) (`/`)
Provides a snapshot of the latest polling cycle:
- **Sensors Table:** Current temperature, relative humidity, absolute humidity, and dew point for all active sensors, indicating whether each value was measured directly or calculated.
- **Heating Branches:** Quick overview of which heating branches are currently active or inactive.
- **Recommendations:** Calculated advice on whether **Ventilation** would currently dry the indoor air (including estimated duration) and whether **Heating** is recommended.
- **Forecasts & Batteries:** Projected indoor conditions after ventilation or heating (when recommended), plus battery voltages for physical BLE sensors.

### Ventilation (`/ventilation`)
Controls and tracks ventilation sessions:
- **Manual Controls:** **Start** and **Stop** buttons to mark or manage a ventilation cycle.
- **Cycle Comparison:** Compares temperature, relative humidity, and absolute humidity at **Start** vs **Now** (or **Finish** for the most recent completed cycle), along with elapsed time and color-coded changes.
- **Initial Readings:** Shows sensor values recorded at the beginning of the cycle and the initial ventilation humidity potential.

### Heating (`/heating`)
Controls boiler heating and evaluates heating cycle efficiency:
- **Manual Controls:** **Start** and **Stop** buttons to turn heating on or off manually (in Demo Mode, state changes are simulated safely in software).
- **Heating Cycle Comparison:** Displays the cycle title, active branches during that cycle, and start/current (or finish)/duration timestamps in the card header. Below it, each active indoor sensor is grouped into three rows (**Start**, **Now/Finish**, and **Delta**) showing temperature, relative humidity, and absolute humidity changes.
- **Heating Branches Toggle:** Lets you quickly disable or re-enable individual heating branches directly from the heating page.

### Programmer (`/programmer`)
Configures automatic heating rules:
- **Target Sensor Selector:** Choose which indoor sensor drives temperature automation (with its room and branch shown).
- **Operating Modes:**
  - **Constant:** Maintains heating between fixed *Min* and *Max* temperatures.
  - **Temporarily:** Overrides either Constant or Weekly mode with a single target temperature until a specified end time, then automatically reverts.
  - **Weekly Schedule:** Defines time-of-day temperature targets grouped by all week, workdays/weekend, workdays/Sat/Sun, or individual days. Includes quick row-shifting tools to align a schedule slot to the current time.
- **Humidity Programmer:** Optional humidity control that can trigger heating when indoor humidity reaches an upper threshold and keep it running until humidity drops to the target minimum.

### Graphs (`/graphs`)
Visualizes historical climate and gas trends:
- **Chart Types:** *Temperature*, *Relative Humidity*, *Absolute Humidity*, *Gas (Monthly)*, and *Gas (Interval)*.
- **Time Range:** Quick presets (*24h*, *Day*, *Week*, *Month*) or custom *From* / *To* dates.
- **Display Tools:** Switch between *Panels* (separate chart per sensor) and *Combined* view, toggle individual sensors on/off, view shaded ventilation and heating intervals, and zoom/reset zoom directly on the chart.

### Weather (`/weather`)
Displays outdoor weather data and compares it with indoor conditions:
- **Provider Tabs:** Preview weather forecasts from supported weather providers, refresh data on demand, or change which provider is used during background polling cycles.
- **Current Conditions & House Comparison:** Shows current weather conditions, feels-like temperature, wind/pressure/precipitation details, and compares outdoor weather against your street and indoor sensors.
- **Ventilation Suitability & Forecast:** Summarizes whether outdoor air is drier than indoor air (good for ventilation), alongside an expandable multi-day and hourly forecast.

### Gas (`/gas`) and Gas Table (`/gas/table`)
Tracks gas usage, heating costs, and branch heat loss:
- **Gas Page (`/gas`):**
  - **Summary Cards:** Start-of-month meter reading, current reading, total gas consumed, estimated cost, coolant temperature, and boiler consumption rates (per interval and monthly average).
  - **Meter Input Form:** Enter a new gas meter value, coolant temperature, and optionally update the start-of-month baseline.
  - **Branch Heat-Loss Analytics:** Shows each heating branch's status, weight, estimated heat-loss coefficient, and share of boiler operation.
- **Gas Table (`/gas/table`):** Displays all fields from the latest calculated gas record in a clean key-value overview alongside the branch analytics table.

### Sensors (`/sensors`), Sensor Links (`/sensors/links`), and Manual Readings (`/sensors/manual`)
Manages all measurement sources and house topology:
- **Sensors (`/sensors`):** Configure the outdoor sensor (#1) and add, edit, reorder, or archive indoor sensors (#2+). Manage **Heating Branches** (create, rename, adjust weights, or delete unused branches).
- **Sensor Links (`/sensors/links`):** Define *fallback* or *virtual* links between target and source sensors so missing or virtual sensors can be estimated automatically from real neighbors. Supports automatic calibration from historical data.
- **Manual Readings (`/sensors/manual`):** Enter, filter by date, edit, or delete manual readings from non-BLE thermometers or hygrometers for virtual indoor sensors.

### Settings (`/settings`)
Configures global system behavior:
- **System & Polling:** Active programmer mode, humidity programmer toggle, interface language, polling interval, connection retries/timeouts, and page auto-refresh interval.
- **Humidity & Temperature Limits:** Global safety and comfort thresholds (*Min*, *Target*, *Dangerous* humidity; *Min*, *Target*, *Max* temperature; hysteresis; and absolute humidity tolerance).
- **Gas & Weather:** Gas price, baseline hot water consumption per hour, and default weather provider.
