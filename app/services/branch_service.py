# app/services/branch_service.py

"""
Dynamic heating branch management, switch-event history, and deletion safety checks.

`heating_branches` starts completely empty (0 rows) and is populated dynamically
by the user. `heating_branch_history` records ONLY branch switch events aligned to
the latest `table_sensor_data(id)` (ignoring reverted changes within one polling cycle).
Branches that already appear in `heating_branch_history`, `history_of_heating`,
or have a fitted `loss_coeff_k` cannot be deleted.
"""

import asyncio
import json
import logging
import sqlite3
from datetime import datetime
from typing import Any, Dict, List, Optional, Set

from app.core.languages import t
from app.db import crud
from app.db.connection import get_db_connection

work_log = logging.getLogger("climat_app.branches")
api_log = logging.getLogger("api_app.services.branches")


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def parse_active_branches_json(raw: Any) -> Set[int]:
    """Parse stored JSON array string (or list) into a set of integer branch IDs."""
    if raw is None:
        return set()
    if isinstance(raw, (list, tuple, set)):
        out: Set[int] = set()
        for item in raw:
            try:
                val = int(item)
                if val > 0:
                    out.add(val)
            except (TypeError, ValueError):
                continue
        return out
    text = str(raw).strip()
    if not text:
        return set()
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):
        return set()
    if not isinstance(parsed, list):
        return set()
    result: Set[int] = set()
    for item in parsed:
        try:
            val = int(item)
            if val > 0:
                result.add(val)
        except (TypeError, ValueError):
            continue
    return result


def list_branches_sync(
    conn: Optional[sqlite3.Connection] = None,
    active_only: bool = False,
) -> List[Dict[str, Any]]:
    """Return heating branches sorted by (sort_order, id). Returns [] if table missing."""
    try:
        where = {"is_active": 1} if active_only else None
        rows = crud.get_sync(
            "heating_branches",
            where=where,
            start=1 if not active_only else None,
            order_col="sort_order",
            order_asc=True,
            conn=conn,
        )
        rows.sort(key=lambda r: (int(r.get("sort_order", 0) or 0), int(r["id"])))
        result: List[Dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["id"] = int(item["id"])
            item["is_active"] = bool(item.get("is_active", 1))
            item["heat_weight"] = float(item.get("heat_weight", 1.0) or 1.0)
            item["loss_coeff_k"] = (
                float(item["loss_coeff_k"])
                if item.get("loss_coeff_k") is not None
                else None
            )
            item["sort_order"] = int(item.get("sort_order", 0) or 0)
            result.append(item)
        return result
    except sqlite3.OperationalError:
        return []


def get_active_branch_ids_sync(conn: Optional[sqlite3.Connection] = None) -> List[int]:
    """Return sorted IDs of currently active heating branches."""
    branches = list_branches_sync(conn=conn, active_only=True)
    return sorted(int(b["id"]) for b in branches)


def get_active_branches_json_sync(conn: Optional[sqlite3.Connection] = None) -> str:
    """Serialize currently active heating branch IDs as canonical JSON array."""
    return json.dumps(get_active_branch_ids_sync(conn=conn))


def branch_has_accumulated_stats_sync(
    branch_id: int, conn: Optional[sqlite3.Connection] = None
) -> bool:
    """
    Return True if branch_id has accumulated history or fitted statistics:
    - fitted loss_coeff_k is non-NULL in heating_branches, OR
    - branch_id appears in heating_branch_history.active_branches, OR
    - branch_id appears in history_of_heating.active_branches.
    """
    own_conn = conn is None
    if own_conn:
        with get_db_connection() as c:
            return branch_has_accumulated_stats_sync(branch_id, conn=c)

    try:
        rows = crud.get_sync("heating_branches", pk=branch_id, pk_col="id", conn=conn)
        if rows and rows[0].get("loss_coeff_k") is not None:
            return True
    except sqlite3.OperationalError:
        pass

    try:
        hist_rows = crud.query_sync(
            "SELECT DISTINCT active_branches FROM heating_branch_history WHERE active_branches IS NOT NULL;",
            conn=conn,
        )
        for r in hist_rows:
            if branch_id in parse_active_branches_json(r.get("active_branches")):
                return True
    except sqlite3.OperationalError:
        pass

    try:
        heat_rows = crud.query_sync(
            "SELECT DISTINCT active_branches FROM history_of_heating WHERE active_branches IS NOT NULL;",
            conn=conn,
        )
        for r in heat_rows:
            if branch_id in parse_active_branches_json(r.get("active_branches")):
                return True
    except sqlite3.OperationalError:
        pass

    return False


def get_branch_stats_flags_sync(
    conn: Optional[sqlite3.Connection] = None,
) -> Dict[int, bool]:
    """Compute {branch_id: has_accumulated_stats} in one pass across all branches."""
    if conn is None:
        with get_db_connection() as c:
            return get_branch_stats_flags_sync(conn=c)

    branches = list_branches_sync(conn=conn)
    if not branches:
        return {}

    used_ids: Set[int] = {
        int(b["id"]) for b in branches if b.get("loss_coeff_k") is not None
    }

    for table in ("heating_branch_history", "history_of_heating"):
        try:
            rows = crud.query_sync(
                f"SELECT DISTINCT active_branches FROM {table} WHERE active_branches IS NOT NULL;",
                conn=conn,
            )
            for r in rows:
                used_ids.update(parse_active_branches_json(r.get("active_branches")))
        except sqlite3.OperationalError:
            continue

    return {int(b["id"]): (int(b["id"]) in used_ids) for b in branches}


def create_branch_sync(
    name: str,
    heat_weight: float = 1.0,
    is_active: bool = True,
    sort_order: Optional[int] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> Dict[str, Any]:
    """Create a new heating branch."""
    clean_name = str(name or "").strip()
    if not clean_name:
        raise ValueError(t("heat.err_branch_name"))

    weight = float(heat_weight or 1.0)
    if weight <= 0:
        weight = 1.0

    def _run(c: sqlite3.Connection) -> Dict[str, Any]:
        existing = list_branches_sync(conn=c)
        order = (
            int(sort_order)
            if sort_order is not None
            else (max((b["sort_order"] for b in existing), default=0) + 1)
        )
        now = _now_str()
        crud.query_sync(
            "INSERT INTO heating_branches (name, is_active, heat_weight, sort_order, updated_at) "
            "VALUES (?, ?, ?, ?, ?);",
            (clean_name, 1 if is_active else 0, weight, order, now),
            conn=c,
            log_to_api=True,
        )
        created = list_branches_sync(conn=c)
        new_row = max(created, key=lambda r: int(r["id"]))
        api_log.info(
            f"Created heating branch #{new_row['id']} ({clean_name}).",
            extra={
                "i18n_key": "log.branch_created",
                "i18n_params": {"id": new_row["id"], "name": clean_name},
            },
        )
        return new_row

    if conn is not None:
        return _run(conn)
    with get_db_connection() as c:
        return _run(c)


def update_branch_sync(
    branch_id: int,
    name: Optional[str] = None,
    heat_weight: Optional[float] = None,
    is_active: Optional[bool] = None,
    sort_order: Optional[int] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> Dict[str, Any]:
    """Update properties of an existing heating branch."""
    def _run(c: sqlite3.Connection) -> Dict[str, Any]:
        rows = crud.get_sync("heating_branches", pk=branch_id, pk_col="id", conn=c)
        if not rows:
            raise ValueError(t("heat.err_branch_not_found", id=branch_id))
        cur = dict(rows[0])
        if name is not None:
            clean = str(name).strip()
            if not clean:
                raise ValueError(t("heat.err_branch_name"))
            cur["name"] = clean
        if heat_weight is not None:
            w = float(heat_weight)
            if w <= 0:
                raise ValueError("heat_weight must be positive.")
            cur["heat_weight"] = w
        if is_active is not None:
            cur["is_active"] = bool(is_active)
        if sort_order is not None:
            cur["sort_order"] = int(sort_order)
        cur["updated_at"] = _now_str()
        crud.upsert_sync("heating_branches", [cur], pk_col="id", conn=c, log_to_api=True)
        return cur

    if conn is not None:
        return _run(conn)
    with get_db_connection() as c:
        return _run(c)


def _record_branch_switch_event_sync(c: sqlite3.Connection) -> None:
    """
    Persist a branch-switch event in heating_branch_history anchored to the latest
    table_sensor_data(id). If the resulting active set matches the state before the
    current cycle (user toggled back within one polling interval), remove the row.
    """
    try:
        tables = {
            r["name"]
            for r in crud.query_sync(
                "SELECT name FROM sqlite_master WHERE type='table';", conn=c
            )
        }
        if "heating_branch_history" not in tables or "table_sensor_data" not in tables:
            return

        latest_sensor = crud.query_sync(
            "SELECT id FROM table_sensor_data ORDER BY id DESC LIMIT 1;", conn=c
        )
        if not latest_sensor:
            return
        cur_id = int(latest_sensor[0]["id"])

        new_ids = get_active_branch_ids_sync(conn=c)
        new_set = set(new_ids)

        prev_rows = crud.query_sync(
            "SELECT active_branches FROM heating_branch_history WHERE id < ? ORDER BY id DESC LIMIT 1;",
            (cur_id,),
            conn=c,
        )
        if prev_rows and parse_active_branches_json(prev_rows[0].get("active_branches")) == new_set:
            crud.delete_sync(
                "heating_branch_history", pk=cur_id, pk_col="id", conn=c
            )
            return

        h_rows = crud.get_sync("heating_table", pk=1, pk_col="id", conn=c)
        is_heating = bool(h_rows[0].get("status_heating")) if h_rows else False
        payload = {
            "id": cur_id,
            "active_branches": json.dumps(new_ids),
            "heating_on": is_heating,
            "updated_at": _now_str(),
        }
        crud.upsert_sync("heating_branch_history", [payload], pk_col="id", conn=c)
    except sqlite3.OperationalError:
        return


def toggle_branch_sync(
    branch_id: int, conn: Optional[sqlite3.Connection] = None
) -> Dict[str, Any]:
    """Toggle is_active for branch_id, record switch event, and return updated row."""
    def _run(c: sqlite3.Connection) -> Dict[str, Any]:
        rows = crud.get_sync("heating_branches", pk=branch_id, pk_col="id", conn=c)
        if not rows:
            raise ValueError(t("heat.err_branch_not_found", id=branch_id))
        cur = dict(rows[0])
        new_active = not bool(cur.get("is_active", 1))
        cur["is_active"] = new_active
        cur["updated_at"] = _now_str()
        crud.upsert_sync("heating_branches", [cur], pk_col="id", conn=c, log_to_api=True)
        _record_branch_switch_event_sync(c)
        api_log.info(
            f"Heating branch #{branch_id} ({cur.get('name')}) set active={new_active}.",
            extra={
                "i18n_key": "log.branch_toggled",
                "i18n_params": {
                    "id": branch_id,
                    "name": cur.get("name"),
                    "active": new_active,
                },
            },
        )
        return cur

    if conn is not None:
        return _run(conn)
    with get_db_connection() as c:
        return _run(c)


def delete_branch_sync(
    branch_id: int, conn: Optional[sqlite3.Connection] = None
) -> None:
    """
    Delete branch_id ONLY if it has no accumulated stats or history.
    Resets name_sensor.branch = 0 for any sensors referencing this branch.
    """
    def _run(c: sqlite3.Connection) -> None:
        rows = crud.get_sync("heating_branches", pk=branch_id, pk_col="id", conn=c)
        if not rows:
            raise ValueError(t("heat.err_branch_not_found", id=branch_id))
        branch_name = rows[0].get("name")
        if branch_has_accumulated_stats_sync(branch_id, conn=c):
            raise ValueError(t("heat.err_branch_has_stats", id=branch_id))

        crud.query_sync(
            "UPDATE name_sensor SET branch = 0 WHERE branch = ?;",
            (branch_id,),
            conn=c,
            log_to_api=True,
        )
        crud.delete_sync("heating_branches", pk=branch_id, pk_col="id", conn=c, log_to_api=True)
        api_log.info(
            f"Deleted heating branch #{branch_id} ({branch_name}).",
            extra={
                "i18n_key": "log.branch_deleted",
                "i18n_params": {"id": branch_id, "name": branch_name},
            },
        )

    if conn is not None:
        _run(conn)
    else:
        with get_db_connection() as c:
            _run(c)


def record_cycle_branch_history_sync(
    cycle_id: int,
    heating_on: Optional[bool] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> Optional[Dict[str, Any]]:
    """
    Record a 1-to-1 snapshot in heating_branch_history for table_sensor_data.id = cycle_id.
    If heating_on is None, reads heating_table.status_heating.
    """
    def _run(c: sqlite3.Connection) -> Optional[Dict[str, Any]]:
        try:
            tables = {
                r["name"]
                for r in crud.query_sync(
                    "SELECT name FROM sqlite_master WHERE type='table';", conn=c
                )
            }
            if "heating_branch_history" not in tables:
                return None

            is_heating = heating_on
            if is_heating is None:
                h_rows = crud.get_sync("heating_table", pk=1, pk_col="id", conn=c)
                is_heating = bool(h_rows[0].get("status_heating")) if h_rows else False

            active_json = get_active_branches_json_sync(conn=c)
            payload = {
                "id": int(cycle_id),
                "active_branches": active_json,
                "heating_on": bool(is_heating),
                "updated_at": _now_str(),
            }
            crud.upsert_sync("heating_branch_history", [payload], pk_col="id", conn=c)
            return payload
        except sqlite3.OperationalError:
            return None

    if conn is not None:
        return _run(conn)
    with get_db_connection() as c:
        return _run(c)


# --- Async wrappers for FastAPI routers/services ---


async def list_branches(active_only: bool = False) -> List[Dict[str, Any]]:
    return await asyncio.to_thread(list_branches_sync, None, active_only)


async def get_branch_stats_flags() -> Dict[int, bool]:
    return await asyncio.to_thread(get_branch_stats_flags_sync, None)


async def create_branch(
    name: str, heat_weight: float = 1.0, is_active: bool = True
) -> Dict[str, Any]:
    return await asyncio.to_thread(create_branch_sync, name, heat_weight, is_active)


async def update_branch(
    branch_id: int,
    name: Optional[str] = None,
    heat_weight: Optional[float] = None,
    is_active: Optional[bool] = None,
) -> Dict[str, Any]:
    return await asyncio.to_thread(
        update_branch_sync, branch_id, name, heat_weight, is_active
    )


async def toggle_branch(branch_id: int) -> Dict[str, Any]:
    return await asyncio.to_thread(toggle_branch_sync, branch_id)


async def delete_branch(branch_id: int) -> None:
    await asyncio.to_thread(delete_branch_sync, branch_id)


async def record_cycle_branch_history(
    cycle_id: int, heating_on: Optional[bool] = None
) -> Optional[Dict[str, Any]]:
    return await asyncio.to_thread(record_cycle_branch_history_sync, cycle_id, heating_on)
