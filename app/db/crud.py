# app/db/crud.py

"""
Universal SQLite data access layer.

Six functions work with any table. Behavior is determined by the passed
parameters. Each function has a synchronous core (`*_sync`) and an async
wrapper built on top of it via `asyncio.to_thread`.

Public interface:
- get(table, pk=None, pk_col="id", where=None, start=None, stop=None, order_col=None, order_asc=True, limit=None, offset=None, conn=None, log_to_api=False) -> List[Dict[str, Any]]: Select rows. Always returns a list of dicts.
- upsert(table, rows, pk_col="id", conn=None, log_to_api=False) -> int: Insert or update a list of rows. Returns the number of affected rows.
- update(table, rows, pk_col="id", conn=None, log_to_api=False) -> int: Update existing rows only (no INSERT). Returns the number of updated rows.
- delete(table, pk=None, pk_col="id", where=None, conn=None, log_to_api=False) -> int: Delete by key, list of keys, or condition. Returns the number of deleted rows.
- add_columns(table, columns, conn=None, log_to_api=False) -> Union[List[str], bool]: Add missing columns to a table. Returns a list of added column names, or False if nothing was added.
- query(sql, params=(), conn=None, log_to_api=False) -> List[Dict[str, Any]]: Any SQL statement (queries live in app/db/queries.py).

Transactions: pass the same connection to multiple calls.

    with get_db_connection() as conn:
        upsert_sync("table_a", rows_a, conn=conn)
        delete_sync("table_b", pk=[1, 2], conn=conn)
    # Single commit on exit; full rollback on error.

If `conn` is provided, the function does not commit or close the connection.
If omitted, it opens its own connection via get_db_connection() (commit per call).

Security:
- Values are passed only via "?" or ":name" placeholders.
- Table and column names are validated against allowed identifier characters (_check_identifier).
- SQL in query() must come only from application code, never from user input.
"""

import asyncio
import logging
import re
import sqlite3
from contextlib import contextmanager
from typing import Any, Dict, Generator, List, Optional, Tuple, Union

from app.db.connection import get_db_connection

work_log = logging.getLogger("climat_app.crud")
api_log = logging.getLogger("api_app.crud")

_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_FORBIDDEN_SQL_TOKENS = (";", "--", "/*", "*/", "\n", "\r")
_LIST_TYPES = (list, tuple, set, frozenset)


# --- Internal helpers ---


def _logger(log_to_api: bool) -> logging.Logger:
    """Return api_log (True) or work_log (False)."""
    return api_log if log_to_api else work_log


def _check_identifier(name: str) -> str:
    """
    Validate a table or column name and return it unchanged.

    :param name: Table or column name.
    :return: The same name if valid.
    :raises ValueError: If the name contains disallowed characters.
    """
    if not isinstance(name, str) or not _IDENTIFIER_RE.fullmatch(name):
        raise ValueError(f"Invalid table or column name: {name!r}")
    return name


def _check_column_def(col_def: str) -> str:
    """
    Validate a column SQL type/definition string for ALTER TABLE ADD COLUMN.

    :param col_def: SQL column type and optional constraints (e.g. "REAL", "BOOLEAN NOT NULL DEFAULT 1").
    :return: Normalized definition string.
    :raises ValueError: If the definition is empty or contains unsafe SQL tokens.
    """
    if not isinstance(col_def, str):
        raise ValueError(f"Column definition must be a string: {col_def!r}")
    cleaned = col_def.strip()
    if not cleaned or any(tok in cleaned for tok in _FORBIDDEN_SQL_TOKENS):
        raise ValueError(f"Invalid column definition: {col_def!r}")
    first_token = cleaned.split(None, 1)[0].split("(", 1)[0]
    if not _IDENTIFIER_RE.fullmatch(first_token):
        raise ValueError(f"Invalid column type in definition: {col_def!r}")
    return cleaned


@contextmanager
def _use_conn(
    conn: Optional[sqlite3.Connection],
) -> Generator[sqlite3.Connection, None, None]:
    """
    Yield the passed connection or open a managed one.

    An external connection is neither committed nor closed by this helper.
    """
    if conn is not None:
        yield conn
    else:
        with get_db_connection() as own_conn:
            yield own_conn


def _conditions(
    pk: Any, pk_col: str, where: Optional[Dict[str, Any]]
) -> Tuple[List[str], List[Any]]:
    """
    Build WHERE clauses from a primary key (scalar or sequence) and an equality dict.

    :param pk: Key value, sequence of values, or None.
    :param pk_col: Primary key column name.
    :param where: Dict of {column: value}. None produces `IS NULL`.
    :return: Tuple of (condition strings, bound parameters).
    """
    conds: List[str] = []
    params: List[Any] = []

    if pk is not None:
        col = _check_identifier(pk_col)
        if isinstance(pk, _LIST_TYPES):
            values = list(pk)
            if values:
                conds.append(f"{col} IN ({', '.join('?' * len(values))})")
                params.extend(values)
            else:
                conds.append("1 = 0")  # Empty key list matches nothing.
        else:
            conds.append(f"{col} = ?")
            params.append(pk)

    for key, value in (where or {}).items():
        col = _check_identifier(key)
        if value is None:
            conds.append(f"{col} IS NULL")
        else:
            conds.append(f"{col} = ?")
            params.append(value)

    return conds, params


# --- Synchronous core ---


def get_sync(
    table: str,
    pk: Any = None,
    pk_col: str = "id",
    where: Optional[Dict[str, Any]] = None,
    start: Any = None,
    stop: Any = None,
    order_col: Optional[str] = None,
    order_asc: bool = True,
    limit: Optional[int] = None,
    offset: Optional[int] = None,
    conn: Optional[sqlite3.Connection] = None,
    log_to_api: bool = False,
) -> List[Dict[str, Any]]:
    """
    Synchronously select rows from a table. Always returns a list of dicts.

    Mode is determined by parameters:
    - no pk, where, start, stop: latest row by order_col (defaults to pk_col),
      ordered DESC; limit=N returns the last N rows;
    - pk: row by key, or rows by a sequence of keys (IN);
    - where: equality filter on columns (None produces IS NULL);
    - start / stop: inclusive range on order_col;
    - conditions are combined with AND; without limit all matching rows are returned.

    :param table: Table name.
    :param pk: Key value or sequence of values.
    :param pk_col: Primary key column name.
    :param where: Dict of {column: value}.
    :param start: Lower inclusive bound on order_col.
    :param stop: Upper inclusive bound on order_col.
    :param order_col: Sort and range column (defaults to pk_col).
    :param order_asc: Sort ASC (True) or DESC (False). Latest mode always uses DESC.
    :param limit: Maximum number of rows.
    :param offset: Row offset (for pagination).
    :param conn: External connection for a shared transaction.
    :param log_to_api: Use api_log (True) or work_log (False).
    :return: List of dicts, or an empty list if no rows match.
    """
    logger = _logger(log_to_api)
    table = _check_identifier(table)
    order = _check_identifier(order_col or pk_col)

    conds, params = _conditions(pk, pk_col, where)
    if start is not None:
        conds.append(f"{order} >= ?")
        params.append(start)
    if stop is not None:
        conds.append(f"{order} <= ?")
        params.append(stop)

    latest_mode = not conds
    direction = "DESC" if (latest_mode or not order_asc) else "ASC"
    if latest_mode and limit is None:
        limit = 1

    sql = f"SELECT * FROM {table}"
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    sql += f" ORDER BY {order} {direction}"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(int(limit))
    elif offset is not None:
        sql += " LIMIT -1"  # SQLite requires LIMIT before OFFSET.
    if offset is not None:
        sql += " OFFSET ?"
        params.append(int(offset))

    with _use_conn(conn) as c:
        rows = [dict(r) for r in c.execute(sql, tuple(params)).fetchall()]
    # logger.debug(f"get '{table}': {len(rows)} rows.")
    return rows


def upsert_sync(
    table: str,
    rows: List[Dict[str, Any]],
    pk_col: str = "id",
    conn: Optional[sqlite3.Connection] = None,
    log_to_api: bool = False,
) -> int:
    """
    Synchronously insert rows or update them on pk_col conflict (UPSERT).

    Column names are taken from the first dict; all other dicts must have the same
    set of keys. If dicts contain only pk_col, conflicts do nothing.

    :param table: Table name.
    :param rows: List of {column: value} dicts.
    :param pk_col: Conflict target column.
    :param conn: External connection for a shared transaction.
    :param log_to_api: Use api_log (True) or work_log (False).
    :return: Number of affected rows (0 if rows is empty).
    :raises TypeError: If rows is not a list of dicts.
    :raises ValueError: If dicts have mismatched column sets.
    """
    logger = _logger(log_to_api)
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise TypeError("rows must be a list of dicts.")
    if not rows:
        return 0

    table = _check_identifier(table)
    pk = _check_identifier(pk_col)
    cols = list(rows[0].keys())
    if not cols:
        return 0
    for name in cols:
        _check_identifier(name)
    if any(set(r.keys()) != set(cols) for r in rows):
        raise ValueError("All dicts in rows must have the same set of keys.")

    placeholders = ", ".join(f":{c}" for c in cols)
    update_cols = [c for c in cols if c != pk]
    if update_cols:
        update_str = ", ".join(f"{c} = excluded.{c}" for c in update_cols)
        conflict = f"DO UPDATE SET {update_str}"
    else:
        conflict = "DO NOTHING"
    sql = (
        f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({placeholders}) "
        f"ON CONFLICT({pk}) {conflict};"
    )

    with _use_conn(conn) as c:
        count = c.executemany(sql, rows).rowcount
    logger.debug(f"upsert '{table}': {count} rows.")
    return count


def update_sync(
    table: str,
    rows: List[Dict[str, Any]],
    pk_col: str = "id",
    conn: Optional[sqlite3.Connection] = None,
    log_to_api: bool = False,
) -> int:
    """
    Synchronously update EXISTING rows by pk_col (plain UPDATE, never INSERT).

    Unlike upsert, rows that are missing in the table are skipped, and NOT NULL
    columns that are not passed are irrelevant. Each dict must contain pk_col
    and at least one more column; all dicts must have the same set of keys.
    All rows are written by one executemany (one transaction).

    :param table: Table name.
    :param rows: List of {column: value} dicts, each with pk_col.
    :param pk_col: Column used in WHERE.
    :param conn: External connection for a shared transaction.
    :param log_to_api: Use api_log (True) or work_log (False).
    :return: Number of updated rows (0 if rows is empty).
    :raises TypeError: If rows is not a list of dicts.
    :raises ValueError: If pk_col is missing, there is nothing to update,
        or dicts have mismatched column sets.
    """
    logger = _logger(log_to_api)
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise TypeError("rows must be a list of dicts.")
    if not rows:
        return 0

    table = _check_identifier(table)
    pk = _check_identifier(pk_col)
    cols = list(rows[0].keys())
    for name in cols:
        _check_identifier(name)
    if pk not in cols:
        raise ValueError(f"Each dict in rows must contain pk_col '{pk}'.")
    if any(set(r.keys()) != set(cols) for r in rows):
        raise ValueError("All dicts in rows must have the same set of keys.")
    set_cols = [c for c in cols if c != pk]
    if not set_cols:
        raise ValueError("Nothing to update: only pk_col was passed.")

    set_str = ", ".join(f"{c} = :{c}" for c in set_cols)
    sql = f"UPDATE {table} SET {set_str} WHERE {pk} = :{pk};"

    with _use_conn(conn) as c:
        count = c.executemany(sql, rows).rowcount
    if count < len(rows):
        logger.warning(
            f"update '{table}': {len(rows) - count} of {len(rows)} rows not found, skipped."
        )
    logger.debug(f"update '{table}': {count} rows.")
    return count


def delete_sync(
    table: str,
    pk: Any = None,
    pk_col: str = "id",
    where: Optional[Dict[str, Any]] = None,
    conn: Optional[sqlite3.Connection] = None,
    log_to_api: bool = False,
) -> int:
    """
    Synchronously delete rows by key, sequence of keys, or equality filter.

    Conditions pk and where are combined with AND. Calling without both pk and
    where is rejected to prevent accidental full-table deletion.

    :param table: Table name.
    :param pk: Key value or sequence of values.
    :param pk_col: Primary key column name.
    :param where: Dict of {column: value} (None produces IS NULL).
    :param conn: External connection for a shared transaction.
    :param log_to_api: Use api_log (True) or work_log (False).
    :return: Number of deleted rows.
    :raises ValueError: If neither pk nor where is provided.
    """
    logger = _logger(log_to_api)
    table = _check_identifier(table)
    conds, params = _conditions(pk, pk_col, where)
    if not conds:
        raise ValueError("delete requires pk or where.")

    sql = f"DELETE FROM {table} WHERE " + " AND ".join(conds) + ";"
    with _use_conn(conn) as c:
        count = c.execute(sql, tuple(params)).rowcount
    logger.debug(f"delete '{table}': {count} rows.")
    return count


def add_columns_sync(
    table: str,
    columns: Dict[str, str],
    conn: Optional[sqlite3.Connection] = None,
    log_to_api: bool = False,
) -> Union[List[str], bool]:
    """
    Synchronously add missing columns to any existing SQLite table.

    Existing columns (compared case-insensitively) are skipped without errors.

    :param table: Target table name.
    :param columns: Dict of {column_name: sql_type_definition}.
    :param conn: External connection for a shared transaction.
    :param log_to_api: Use api_log (True) or work_log (False).
    :return: List of actually added column names, or False if no columns were added.
    :raises TypeError: If columns is not a dict.
    :raises ValueError: If the table does not exist or any identifier/definition is invalid.
    """
    logger = _logger(log_to_api)
    if not isinstance(columns, dict):
        raise TypeError("columns must be a dict of {column_name: sql_definition}.")
    if not columns:
        return False

    table = _check_identifier(table)
    validated = [
        (_check_identifier(col_name), _check_column_def(col_def))
        for col_name, col_def in columns.items()
    ]

    with _use_conn(conn) as c:
        table_info = c.execute(f"PRAGMA table_info({table});").fetchall()
        if not table_info:
            raise ValueError(f"Table '{table}' does not exist.")

        existing = {row[1].lower() for row in table_info}
        added: List[str] = []

        for col_name, col_def in validated:
            if col_name.lower() in existing:
                continue
            c.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def};")
            existing.add(col_name.lower())
            added.append(col_name)

    if added:
        logger.info(f"add_columns '{table}': added {added}.")
        return added
    return False


def query_sync(
    sql: str,
    params: Any = (),
    conn: Optional[sqlite3.Connection] = None,
    log_to_api: bool = False,
) -> List[Dict[str, Any]]:
    """
    Synchronously execute any single SQL statement.

    Accepts SELECT, WITH, INSERT, UPDATE, DELETE, PRAGMA, etc. Each call runs a
    single statement; pass the same conn across calls for multi-step operations.
    SQL text must come only from code (app/db/queries.py), never from user input.

    :param sql: SQL statement with "?" or ":name" placeholders.
    :param params: Tuple/dict of parameters for execute, or list of tuples for executemany.
    :param conn: External connection for a shared transaction.
    :param log_to_api: Use api_log (True) or work_log (False).
    :return: List of dicts if the statement returns rows, otherwise an empty list.
    """
    logger = _logger(log_to_api)
    with _use_conn(conn) as c:
        if isinstance(params, list):
            cursor = c.executemany(sql, params)
        else:
            cursor = c.execute(sql, params)
        rows = (
            [dict(r) for r in cursor.fetchall()]
            if cursor.description is not None
            else []
        )
    logger.debug(f"query: {len(rows)} rows.")
    return rows


# --- Async wrappers ---


async def get(
    table: str,
    pk: Any = None,
    pk_col: str = "id",
    where: Optional[Dict[str, Any]] = None,
    start: Any = None,
    stop: Any = None,
    order_col: Optional[str] = None,
    order_asc: bool = True,
    limit: Optional[int] = None,
    offset: Optional[int] = None,
    conn: Optional[sqlite3.Connection] = None,
    log_to_api: bool = False,
) -> List[Dict[str, Any]]:
    """Async wrapper over get_sync (same parameters and behavior)."""
    return await asyncio.to_thread(
        get_sync,
        table,
        pk,
        pk_col,
        where,
        start,
        stop,
        order_col,
        order_asc,
        limit,
        offset,
        conn,
        log_to_api,
    )


async def upsert(
    table: str,
    rows: List[Dict[str, Any]],
    pk_col: str = "id",
    conn: Optional[sqlite3.Connection] = None,
    log_to_api: bool = False,
) -> int:
    """Async wrapper over upsert_sync (same parameters and behavior)."""
    return await asyncio.to_thread(upsert_sync, table, rows, pk_col, conn, log_to_api)


async def update(
    table: str,
    rows: List[Dict[str, Any]],
    pk_col: str = "id",
    conn: Optional[sqlite3.Connection] = None,
    log_to_api: bool = False,
) -> int:
    """Async wrapper over update_sync (same parameters and behavior)."""
    return await asyncio.to_thread(update_sync, table, rows, pk_col, conn, log_to_api)


async def delete(
    table: str,
    pk: Any = None,
    pk_col: str = "id",
    where: Optional[Dict[str, Any]] = None,
    conn: Optional[sqlite3.Connection] = None,
    log_to_api: bool = False,
) -> int:
    """Async wrapper over delete_sync (same parameters and behavior)."""
    return await asyncio.to_thread(
        delete_sync, table, pk, pk_col, where, conn, log_to_api
    )


async def add_columns(
    table: str,
    columns: Dict[str, str],
    conn: Optional[sqlite3.Connection] = None,
    log_to_api: bool = False,
) -> Union[List[str], bool]:
    """Async wrapper over add_columns_sync (same parameters and behavior)."""
    return await asyncio.to_thread(
        add_columns_sync, table, columns, conn, log_to_api
    )


async def query(
    sql: str,
    params: Any = (),
    conn: Optional[sqlite3.Connection] = None,
    log_to_api: bool = False,
) -> List[Dict[str, Any]]:
    """Async wrapper over query_sync (same parameters and behavior)."""
    return await asyncio.to_thread(query_sync, sql, params, conn, log_to_api)
# app/db/crud.py

"""
Universal SQLite data access layer.

Six functions work with any table. Behavior is determined by the passed
parameters. Each function has a synchronous core (`*_sync`) and an async
wrapper built on top of it via `asyncio.to_thread`.

Public interface:
- get(table, pk=None, pk_col="id", where=None, start=None, stop=None, order_col=None, order_asc=True, limit=None, offset=None, conn=None, log_to_api=False) -> List[Dict[str, Any]]: Select rows. Always returns a list of dicts.
- upsert(table, rows, pk_col="id", conn=None, log_to_api=False) -> int: Insert or update a list of rows. Returns the number of affected rows.
- update(table, rows, pk_col="id", conn=None, log_to_api=False) -> int: Update existing rows only (no INSERT). Returns the number of updated rows.
- delete(table, pk=None, pk_col="id", where=None, conn=None, log_to_api=False) -> int: Delete by key, list of keys, or condition. Returns the number of deleted rows.
- add_columns(table, columns, conn=None, log_to_api=False) -> Union[List[str], bool]: Add missing columns to a table. Returns a list of added column names, or False if nothing was added.
- query(sql, params=(), conn=None, log_to_api=False) -> List[Dict[str, Any]]: Any SQL statement (queries live in app/db/queries.py).

Transactions: pass the same connection to multiple calls.

    with get_db_connection() as conn:
        upsert_sync("table_a", rows_a, conn=conn)
        delete_sync("table_b", pk=[1, 2], conn=conn)
    # Single commit on exit; full rollback on error.

If `conn` is provided, the function does not commit or close the connection.
If omitted, it opens its own connection via get_db_connection() (commit per call).

Security:
- Values are passed only via "?" or ":name" placeholders.
- Table and column names are validated against allowed identifier characters (_check_identifier).
- SQL in query() must come only from application code, never from user input.
"""

import asyncio
import logging
import re
import sqlite3
from contextlib import contextmanager
from typing import Any, Dict, Generator, List, Optional, Tuple, Union

from app.db.connection import get_db_connection

work_log = logging.getLogger("climat_app.crud")
api_log = logging.getLogger("api_app.crud")

_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_FORBIDDEN_SQL_TOKENS = (";", "--", "/*", "*/", "\n", "\r")
_LIST_TYPES = (list, tuple, set, frozenset)


# --- Internal helpers ---


def _logger(log_to_api: bool) -> logging.Logger:
    """Return api_log (True) or work_log (False)."""
    return api_log if log_to_api else work_log


def _check_identifier(name: str) -> str:
    """
    Validate a table or column name and return it unchanged.

    :param name: Table or column name.
    :return: The same name if valid.
    :raises ValueError: If the name contains disallowed characters.
    """
    if not isinstance(name, str) or not _IDENTIFIER_RE.fullmatch(name):
        raise ValueError(f"Invalid table or column name: {name!r}")
    return name


def _check_column_def(col_def: str) -> str:
    """
    Validate a column SQL type/definition string for ALTER TABLE ADD COLUMN.

    :param col_def: SQL column type and optional constraints (e.g. "REAL", "BOOLEAN NOT NULL DEFAULT 1").
    :return: Normalized definition string.
    :raises ValueError: If the definition is empty or contains unsafe SQL tokens.
    """
    if not isinstance(col_def, str):
        raise ValueError(f"Column definition must be a string: {col_def!r}")
    cleaned = col_def.strip()
    if not cleaned or any(tok in cleaned for tok in _FORBIDDEN_SQL_TOKENS):
        raise ValueError(f"Invalid column definition: {col_def!r}")
    first_token = cleaned.split(None, 1)[0].split("(", 1)[0]
    if not _IDENTIFIER_RE.fullmatch(first_token):
        raise ValueError(f"Invalid column type in definition: {col_def!r}")
    return cleaned


@contextmanager
def _use_conn(
    conn: Optional[sqlite3.Connection],
) -> Generator[sqlite3.Connection, None, None]:
    """
    Yield the passed connection or open a managed one.

    An external connection is neither committed nor closed by this helper.
    """
    if conn is not None:
        yield conn
    else:
        with get_db_connection() as own_conn:
            yield own_conn


def _conditions(
    pk: Any, pk_col: str, where: Optional[Dict[str, Any]]
) -> Tuple[List[str], List[Any]]:
    """
    Build WHERE clauses from a primary key (scalar or sequence) and an equality dict.

    :param pk: Key value, sequence of values, or None.
    :param pk_col: Primary key column name.
    :param where: Dict of {column: value}. None produces `IS NULL`.
    :return: Tuple of (condition strings, bound parameters).
    """
    conds: List[str] = []
    params: List[Any] = []

    if pk is not None:
        col = _check_identifier(pk_col)
        if isinstance(pk, _LIST_TYPES):
            values = list(pk)
            if values:
                conds.append(f"{col} IN ({', '.join('?' * len(values))})")
                params.extend(values)
            else:
                conds.append("1 = 0")  # Empty key list matches nothing.
        else:
            conds.append(f"{col} = ?")
            params.append(pk)

    for key, value in (where or {}).items():
        col = _check_identifier(key)
        if value is None:
            conds.append(f"{col} IS NULL")
        else:
            conds.append(f"{col} = ?")
            params.append(value)

    return conds, params


# --- Synchronous core ---


def get_sync(
    table: str,
    pk: Any = None,
    pk_col: str = "id",
    where: Optional[Dict[str, Any]] = None,
    start: Any = None,
    stop: Any = None,
    order_col: Optional[str] = None,
    order_asc: bool = True,
    limit: Optional[int] = None,
    offset: Optional[int] = None,
    conn: Optional[sqlite3.Connection] = None,
    log_to_api: bool = False,
) -> List[Dict[str, Any]]:
    """
    Synchronously select rows from a table. Always returns a list of dicts.

    Mode is determined by parameters:
    - no pk, where, start, stop: latest row by order_col (defaults to pk_col),
      ordered DESC; limit=N returns the last N rows;
    - pk: row by key, or rows by a sequence of keys (IN);
    - where: equality filter on columns (None produces IS NULL);
    - start / stop: inclusive range on order_col;
    - conditions are combined with AND; without limit all matching rows are returned.

    :param table: Table name.
    :param pk: Key value or sequence of values.
    :param pk_col: Primary key column name.
    :param where: Dict of {column: value}.
    :param start: Lower inclusive bound on order_col.
    :param stop: Upper inclusive bound on order_col.
    :param order_col: Sort and range column (defaults to pk_col).
    :param order_asc: Sort ASC (True) or DESC (False). Latest mode always uses DESC.
    :param limit: Maximum number of rows.
    :param offset: Row offset (for pagination).
    :param conn: External connection for a shared transaction.
    :param log_to_api: Use api_log (True) or work_log (False).
    :return: List of dicts, or an empty list if no rows match.
    """
    logger = _logger(log_to_api)
    table = _check_identifier(table)
    order = _check_identifier(order_col or pk_col)

    conds, params = _conditions(pk, pk_col, where)
    if start is not None:
        conds.append(f"{order} >= ?")
        params.append(start)
    if stop is not None:
        conds.append(f"{order} <= ?")
        params.append(stop)

    latest_mode = not conds
    direction = "DESC" if (latest_mode or not order_asc) else "ASC"
    if latest_mode and limit is None:
        limit = 1

    sql = f"SELECT * FROM {table}"
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    sql += f" ORDER BY {order} {direction}"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(int(limit))
    elif offset is not None:
        sql += " LIMIT -1"  # SQLite requires LIMIT before OFFSET.
    if offset is not None:
        sql += " OFFSET ?"
        params.append(int(offset))

    with _use_conn(conn) as c:
        rows = [dict(r) for r in c.execute(sql, tuple(params)).fetchall()]
    # logger.debug(f"get '{table}': {len(rows)} rows.")
    return rows


def upsert_sync(
    table: str,
    rows: List[Dict[str, Any]],
    pk_col: str = "id",
    conn: Optional[sqlite3.Connection] = None,
    log_to_api: bool = False,
) -> int:
    """
    Synchronously insert rows or update them on pk_col conflict (UPSERT).

    Column names are taken from the first dict; all other dicts must have the same
    set of keys. If dicts contain only pk_col, conflicts do nothing.

    :param table: Table name.
    :param rows: List of {column: value} dicts.
    :param pk_col: Conflict target column.
    :param conn: External connection for a shared transaction.
    :param log_to_api: Use api_log (True) or work_log (False).
    :return: Number of affected rows (0 if rows is empty).
    :raises TypeError: If rows is not a list of dicts.
    :raises ValueError: If dicts have mismatched column sets.
    """
    logger = _logger(log_to_api)
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise TypeError("rows must be a list of dicts.")
    if not rows:
        return 0

    table = _check_identifier(table)
    pk = _check_identifier(pk_col)
    cols = list(rows[0].keys())
    if not cols:
        return 0
    for name in cols:
        _check_identifier(name)
    if any(set(r.keys()) != set(cols) for r in rows):
        raise ValueError("All dicts in rows must have the same set of keys.")

    placeholders = ", ".join(f":{c}" for c in cols)
    update_cols = [c for c in cols if c != pk]
    if update_cols:
        update_str = ", ".join(f"{c} = excluded.{c}" for c in update_cols)
        conflict = f"DO UPDATE SET {update_str}"
    else:
        conflict = "DO NOTHING"
    sql = (
        f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({placeholders}) "
        f"ON CONFLICT({pk}) {conflict};"
    )

    with _use_conn(conn) as c:
        count = c.executemany(sql, rows).rowcount
    logger.debug(f"upsert '{table}': {count} rows.")
    return count


def update_sync(
    table: str,
    rows: List[Dict[str, Any]],
    pk_col: str = "id",
    conn: Optional[sqlite3.Connection] = None,
    log_to_api: bool = False,
) -> int:
    """
    Synchronously update EXISTING rows by pk_col (plain UPDATE, never INSERT).

    Unlike upsert, rows that are missing in the table are skipped, and NOT NULL
    columns that are not passed are irrelevant. Each dict must contain pk_col
    and at least one more column; all dicts must have the same set of keys.
    All rows are written by one executemany (one transaction).

    :param table: Table name.
    :param rows: List of {column: value} dicts, each with pk_col.
    :param pk_col: Column used in WHERE.
    :param conn: External connection for a shared transaction.
    :param log_to_api: Use api_log (True) or work_log (False).
    :return: Number of updated rows (0 if rows is empty).
    :raises TypeError: If rows is not a list of dicts.
    :raises ValueError: If pk_col is missing, there is nothing to update,
        or dicts have mismatched column sets.
    """
    logger = _logger(log_to_api)
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise TypeError("rows must be a list of dicts.")
    if not rows:
        return 0

    table = _check_identifier(table)
    pk = _check_identifier(pk_col)
    cols = list(rows[0].keys())
    for name in cols:
        _check_identifier(name)
    if pk not in cols:
        raise ValueError(f"Each dict in rows must contain pk_col '{pk}'.")
    if any(set(r.keys()) != set(cols) for r in rows):
        raise ValueError("All dicts in rows must have the same set of keys.")
    set_cols = [c for c in cols if c != pk]
    if not set_cols:
        raise ValueError("Nothing to update: only pk_col was passed.")

    set_str = ", ".join(f"{c} = :{c}" for c in set_cols)
    sql = f"UPDATE {table} SET {set_str} WHERE {pk} = :{pk};"

    with _use_conn(conn) as c:
        count = c.executemany(sql, rows).rowcount
    if count < len(rows):
        logger.warning(
            f"update '{table}': {len(rows) - count} of {len(rows)} rows not found, skipped."
        )
    logger.debug(f"update '{table}': {count} rows.")
    return count


def delete_sync(
    table: str,
    pk: Any = None,
    pk_col: str = "id",
    where: Optional[Dict[str, Any]] = None,
    conn: Optional[sqlite3.Connection] = None,
    log_to_api: bool = False,
) -> int:
    """
    Synchronously delete rows by key, sequence of keys, or equality filter.

    Conditions pk and where are combined with AND. Calling without both pk and
    where is rejected to prevent accidental full-table deletion.

    :param table: Table name.
    :param pk: Key value or sequence of values.
    :param pk_col: Primary key column name.
    :param where: Dict of {column: value} (None produces IS NULL).
    :param conn: External connection for a shared transaction.
    :param log_to_api: Use api_log (True) or work_log (False).
    :return: Number of deleted rows.
    :raises ValueError: If neither pk nor where is provided.
    """
    logger = _logger(log_to_api)
    table = _check_identifier(table)
    conds, params = _conditions(pk, pk_col, where)
    if not conds:
        raise ValueError("delete requires pk or where.")

    sql = f"DELETE FROM {table} WHERE " + " AND ".join(conds) + ";"
    with _use_conn(conn) as c:
        count = c.execute(sql, tuple(params)).rowcount
    logger.debug(f"delete '{table}': {count} rows.")
    return count


def add_columns_sync(
    table: str,
    columns: Dict[str, str],
    conn: Optional[sqlite3.Connection] = None,
    log_to_api: bool = False,
) -> Union[List[str], bool]:
    """
    Synchronously add missing columns to any existing SQLite table.

    Existing columns (compared case-insensitively) are skipped without errors.

    :param table: Target table name.
    :param columns: Dict of {column_name: sql_type_definition}.
    :param conn: External connection for a shared transaction.
    :param log_to_api: Use api_log (True) or work_log (False).
    :return: List of actually added column names, or False if no columns were added.
    :raises TypeError: If columns is not a dict.
    :raises ValueError: If the table does not exist or any identifier/definition is invalid.
    """
    logger = _logger(log_to_api)
    if not isinstance(columns, dict):
        raise TypeError("columns must be a dict of {column_name: sql_definition}.")
    if not columns:
        return False

    table = _check_identifier(table)
    validated = [
        (_check_identifier(col_name), _check_column_def(col_def))
        for col_name, col_def in columns.items()
    ]

    with _use_conn(conn) as c:
        table_info = c.execute(f"PRAGMA table_info({table});").fetchall()
        if not table_info:
            raise ValueError(f"Table '{table}' does not exist.")

        existing = {row[1].lower() for row in table_info}
        added: List[str] = []

        for col_name, col_def in validated:
            if col_name.lower() in existing:
                continue
            c.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def};")
            existing.add(col_name.lower())
            added.append(col_name)

    if added:
        logger.info(f"add_columns '{table}': added {added}.")
        return added
    return False


def query_sync(
    sql: str,
    params: Any = (),
    conn: Optional[sqlite3.Connection] = None,
    log_to_api: bool = False,
) -> List[Dict[str, Any]]:
    """
    Synchronously execute any single SQL statement.

    Accepts SELECT, WITH, INSERT, UPDATE, DELETE, PRAGMA, etc. Each call runs a
    single statement; pass the same conn across calls for multi-step operations.
    SQL text must come only from code (app/db/queries.py), never from user input.

    :param sql: SQL statement with "?" or ":name" placeholders.
    :param params: Tuple/dict of parameters for execute, or list of tuples for executemany.
    :param conn: External connection for a shared transaction.
    :param log_to_api: Use api_log (True) or work_log (False).
    :return: List of dicts if the statement returns rows, otherwise an empty list.
    """
    logger = _logger(log_to_api)
    with _use_conn(conn) as c:
        if isinstance(params, list):
            cursor = c.executemany(sql, params)
        else:
            cursor = c.execute(sql, params)
        rows = (
            [dict(r) for r in cursor.fetchall()]
            if cursor.description is not None
            else []
        )
    logger.debug(f"query: {len(rows)} rows.")
    return rows


# --- Async wrappers ---


async def get(
    table: str,
    pk: Any = None,
    pk_col: str = "id",
    where: Optional[Dict[str, Any]] = None,
    start: Any = None,
    stop: Any = None,
    order_col: Optional[str] = None,
    order_asc: bool = True,
    limit: Optional[int] = None,
    offset: Optional[int] = None,
    conn: Optional[sqlite3.Connection] = None,
    log_to_api: bool = False,
) -> List[Dict[str, Any]]:
    """Async wrapper over get_sync (same parameters and behavior)."""
    return await asyncio.to_thread(
        get_sync,
        table,
        pk,
        pk_col,
        where,
        start,
        stop,
        order_col,
        order_asc,
        limit,
        offset,
        conn,
        log_to_api,
    )


async def upsert(
    table: str,
    rows: List[Dict[str, Any]],
    pk_col: str = "id",
    conn: Optional[sqlite3.Connection] = None,
    log_to_api: bool = False,
) -> int:
    """Async wrapper over upsert_sync (same parameters and behavior)."""
    return await asyncio.to_thread(upsert_sync, table, rows, pk_col, conn, log_to_api)


async def update(
    table: str,
    rows: List[Dict[str, Any]],
    pk_col: str = "id",
    conn: Optional[sqlite3.Connection] = None,
    log_to_api: bool = False,
) -> int:
    """Async wrapper over update_sync (same parameters and behavior)."""
    return await asyncio.to_thread(update_sync, table, rows, pk_col, conn, log_to_api)


async def delete(
    table: str,
    pk: Any = None,
    pk_col: str = "id",
    where: Optional[Dict[str, Any]] = None,
    conn: Optional[sqlite3.Connection] = None,
    log_to_api: bool = False,
) -> int:
    """Async wrapper over delete_sync (same parameters and behavior)."""
    return await asyncio.to_thread(
        delete_sync, table, pk, pk_col, where, conn, log_to_api
    )


async def add_columns(
    table: str,
    columns: Dict[str, str],
    conn: Optional[sqlite3.Connection] = None,
    log_to_api: bool = False,
) -> Union[List[str], bool]:
    """Async wrapper over add_columns_sync (same parameters and behavior)."""
    return await asyncio.to_thread(
        add_columns_sync, table, columns, conn, log_to_api
    )


async def query(
    sql: str,
    params: Any = (),
    conn: Optional[sqlite3.Connection] = None,
    log_to_api: bool = False,
) -> List[Dict[str, Any]]:
    """Async wrapper over query_sync (same parameters and behavior)."""
    return await asyncio.to_thread(query_sync, sql, params, conn, log_to_api)
