# app/db/queries.py

"""
Custom application SQL queries.

Centralized location for non-trivial queries (JOINs, subqueries, computed flags).
Basic table CRUD stays in app/db/crud.py (get, upsert, delete).
"""

from typing import Iterable

_ALLOWED_METRIC_PREFIXES = frozenset({"temp", "humi", "a_humi"})

# Monthly gas records ordered chronologically by cycle ID.
GAS_RECORDS_BY_MONTH = (
    "SELECT * FROM gas_table WHERE timestamp LIKE ? ORDER BY id ASC;"
)

# Gas records within explicit timestamp bounds [start_ts, end_ts].
GAS_RECORDS_BY_RANGE = (
    "SELECT * FROM gas_table WHERE timestamp >= ? AND timestamp <= ? ORDER BY id ASC;"
)

# Strictly previous gas record prior to a given cycle ID.
GAS_PREVIOUS_RECORD = (
    "SELECT * FROM gas_table WHERE id < ? ORDER BY id DESC LIMIT 1;"
)

# Latest recorded timestamps for range anchoring and cache mtime validation.
LATEST_SENSOR_TIMESTAMP = (
    "SELECT id, timestamp FROM table_sensor_data ORDER BY id DESC LIMIT 1;"
)
LATEST_GAS_TIMESTAMP = (
    "SELECT id, timestamp FROM gas_table ORDER BY id DESC LIMIT 1;"
)
SENSOR_MAX_TS_IN_RANGE = (
    "SELECT MAX(timestamp) AS max_ts FROM table_sensor_data "
    "WHERE timestamp >= ? AND timestamp <= ?;"
)
GAS_MAX_TS_IN_RANGE = (
    "SELECT MAX(timestamp) AS max_ts FROM gas_table "
    "WHERE timestamp >= ? AND timestamp <= ?;"
)

# Ventilation and heating period rows up to max_id (sorted chronologically).
VENT_EVENTS_UP_TO = (
    "SELECT id, status_ventilation, stop_vent_plus "
    "FROM ventilation_table WHERE id > 0 AND id <= ? ORDER BY id ASC;"
)
HEAT_EVENTS_UP_TO = (
    "SELECT id, status_heating, stop_heat_plus "
    "FROM history_of_heating WHERE id > 0 AND id <= ? ORDER BY id ASC;"
)

# Branch history snapshots within a cycle ID interval (prev_id, cur_id].
BRANCH_HISTORY_INTERVAL = (
    "SELECT id, active_branches, heating_on "
    "FROM heating_branch_history WHERE id > ? AND id <= ? ORDER BY id ASC;"
)

# Manual thermometer/hygrometer readings with sensor info (latest first).
RECENT_MANUAL_READINGS = (
    "SELECT m.*, s.name AS sensor_name, s.room AS sensor_room "
    "FROM manual_sensor_readings AS m "
    "LEFT JOIN name_sensor AS s ON s.id = m.sensor_id "
    "ORDER BY m.id DESC LIMIT ?;"
)

# Manual thermometer/hygrometer readings for a specific date YYYY-MM-DD (latest first).
MANUAL_READINGS_BY_DATE = (
    "SELECT m.*, s.name AS sensor_name, s.room AS sensor_room "
    "FROM manual_sensor_readings AS m "
    "LEFT JOIN name_sensor AS s ON s.id = m.sensor_id "
    "WHERE m.timestamp LIKE ? "
    "ORDER BY m.timestamp DESC, m.id DESC;"
)


def build_sensor_graph_range_query(
    sensor_ids: Iterable[int], metric_prefix: str
) -> str:
    """Build a safe SELECT query returning id, timestamp, and <prefix>_<id> columns."""
    if metric_prefix not in _ALLOWED_METRIC_PREFIXES:
        raise ValueError(f"Unsupported graph metric prefix: {metric_prefix!r}")

    cols = []
    for sid in sensor_ids:
        if isinstance(sid, bool) or not isinstance(sid, int) or sid < 1:
            raise ValueError(f"Invalid sensor_id for graph query: {sid!r}")
        cols.append(f"{metric_prefix}_{sid}")

    if not cols:
        raise ValueError("sensor_ids must not be empty.")

    select_cols = ", ".join(["id", "timestamp", *cols])
    return (
        f"SELECT {select_cols} FROM table_sensor_data "
        f"WHERE timestamp >= ? AND timestamp <= ? ORDER BY id ASC;"
    )


def build_avg_temp_range_query(sensor_id: int, inclusive_start: bool = True) -> str:
    """Build a safe AVG(temp_<id>) SQL query over a timestamp range."""
    if isinstance(sensor_id, bool) or not isinstance(sensor_id, int) or sensor_id < 1:
        raise ValueError(f"Invalid sensor_id for temperature query: {sensor_id!r}")

    col = f"temp_{sensor_id}"
    start_op = ">=" if inclusive_start else ">"
    return (
        f"SELECT AVG({col}) AS res FROM table_sensor_data "
        f"WHERE {col} IS NOT NULL AND timestamp {start_op} ? AND timestamp <= ?;"
    )
