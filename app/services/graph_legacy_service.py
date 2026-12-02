# app/services/graph_legacy_service.py

import asyncio
from datetime import datetime
import logging
import math
import os
import re
from typing import Any, Dict, List, Optional

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt

from app.core.languages import t
from app.db import crud, queries
from app.db.connection import get_db_connection
from app.services.graph_service import (
    GAS_GRAPH_TYPES,
    get_graph_payload,
    normalize_graph_type,
    parse_dt,
    resolve_date_range,
)

work_log = logging.getLogger("climat_app.services.graph_legacy")

LEGACY_GRAPHS_DIR = os.path.join("static", "graphs")
_SAFE_FILENAME_RE = re.compile(r"[^a-zA-Z0-9_-]")
_graph_lock = asyncio.Lock()


def build_legacy_filename(graph_type: str, cache_suffix: str) -> str:
    """Build deterministic, path-safe PNG filename for legacy graph cache."""
    gtype = normalize_graph_type(graph_type)
    clean_suffix = _SAFE_FILENAME_RE.sub("_", cache_suffix.strip())
    if not clean_suffix or clean_suffix == "24h":
        return f"{gtype}.png"
    return f"{gtype}_{clean_suffix}.png"


def _get_max_db_ts_in_range_sync(
    graph_type: str, start_ts: str, end_ts: str
) -> Optional[datetime]:
    """Return latest DB timestamp inside [start_ts, end_ts], or None if empty."""
    gtype = normalize_graph_type(graph_type)
    sql = (
        queries.GAS_MAX_TS_IN_RANGE
        if gtype in GAS_GRAPH_TYPES
        else queries.SENSOR_MAX_TS_IN_RANGE
    )
    with get_db_connection() as conn:
        rows = crud.query_sync(sql, (start_ts, end_ts), conn=conn, log_to_api=False)
    raw = rows[0].get("max_ts") if rows else None
    return parse_dt(raw)


def _is_cache_fresh_sync(
    graph_type: str,
    file_path: str,
    start_ts: str,
    end_ts: str,
) -> bool:
    """
    Determine whether cached PNG is newer than the latest DB record in range.

    Replaces api_table ID tracking: past closed days/months remain cached, while
    current 24h / today / current month caches rebuild automatically on new data.
    """
    latest_db_dt = _get_max_db_ts_in_range_sync(graph_type, start_ts, end_ts)
    if latest_db_dt is None:
        return True  # Nothing in DB to render.

    if not os.path.exists(file_path):
        return False

    try:
        file_mtime = datetime.fromtimestamp(os.path.getmtime(file_path))
    except OSError:
        return False

    return file_mtime >= latest_db_dt


def _render_png_sync(payload: Dict[str, Any], output_path: str) -> None:
    """Render stacked Matplotlib PNG panels atomically."""
    timestamps_raw: List[str] = payload.get("timestamps") or []
    series_list: List[Dict[str, Any]] = payload.get("series") or []
    if not timestamps_raw or not series_list:
        return

    timestamps = [parse_dt(ts) or datetime.now() for ts in timestamps_raw]
    vent_spans = [
        (parse_dt(s), parse_dt(e))
        for s, e in (payload.get("vent_spans") or [])
        if parse_dt(s) and parse_dt(e)
    ]
    heat_spans = [
        (parse_dt(s), parse_dt(e))
        for s, e in (payload.get("heat_spans") or [])
        if parse_dt(s) and parse_dt(e)
    ]

    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    n_panels = len(series_list)
    fig, axes = plt.subplots(
        n_panels,
        1,
        figsize=(11, 3 * n_panels),
        sharex=True,
        gridspec_kw={"hspace": 0.45},
    )
    if n_panels == 1:
        axes = [axes]

    start_str = timestamps[0].strftime("%d.%m.%Y %H:%M")
    end_str = timestamps[-1].strftime("%d.%m.%Y %H:%M")
    fig.suptitle(
        f"{payload['title']} [{len(timestamps)} {t('graphs.points_short')}]\n"
        f"{t('graphs.period_prefix')} {start_str} — {end_str}",
        fontsize=12,
        fontweight="bold",
    )

    date_fmt = mdates.DateFormatter("%d.%m\n%H:%M")
    locator = mdates.AutoDateLocator(minticks=6, maxticks=10)

    try:
        for ax, ser in zip(axes, series_list):
            color = ser.get("color") or "#2980b9"
            unit = ser.get("unit") or ""
            label = ser.get("name") or ""
            decimals = int(ser.get("decimals") or 1)
            raw_vals = ser.get("values") or []
            values = [float(v) if v is not None else float("nan") for v in raw_vals]

            ax.plot(
                timestamps,
                values,
                color=color,
                linewidth=1.8,
                label=label,
                marker="o",
                markersize=3,
            )
            ax.set_title(
                f"{t('graphs.metric_prefix')} {label}",
                fontsize=10,
                loc="left",
                color=color,
                fontweight="bold",
            )
            if unit:
                ax.set_ylabel(unit)

            min_lim = ser.get("min_limit")
            max_lim = ser.get("max_limit")
            if min_lim is not None:
                ax.axhline(
                    y=float(min_lim),
                    color="#3498db",
                    linestyle="--",
                    linewidth=1.5,
                    zorder=5,
                )
            if max_lim is not None:
                ax.axhline(
                    y=float(max_lim),
                    color="#e74c3c",
                    linestyle="--",
                    linewidth=1.5,
                    zorder=5,
                )

            for v_start, v_end in vent_spans:
                ax.axvspan(v_start, v_end, color="#3498db", alpha=0.2)
            for h_start, h_end in heat_spans:
                ax.axvspan(h_start, h_end, color="#e67e22", alpha=0.22)

            latest_idx = next(
                (i for i in range(len(values) - 1, -1, -1) if not math.isnan(values[i])),
                None,
            )
            if latest_idx is not None:
                last_dt = timestamps[latest_idx]
                last_val = values[latest_idx]
                ax.plot(
                    last_dt,
                    last_val,
                    marker="*",
                    markersize=9,
                    color=color,
                    zorder=6,
                )
                ax.annotate(
                    f"{last_val:.{decimals}f}{unit}",
                    xy=(last_dt, last_val),
                    xytext=(-15, 8),
                    textcoords="offset points",
                    fontsize=8,
                    fontweight="bold",
                    bbox=dict(
                        boxstyle="round,pad=0.2",
                        fc="#ffffff",
                        ec="#7f8c8d",
                        alpha=0.9,
                    ),
                )

            ax.tick_params(labelbottom=True)
            ax.xaxis.set_major_formatter(date_fmt)
            ax.xaxis.set_major_locator(locator)
            ax.grid(True, linestyle=":", alpha=0.6)
            ax.tick_params(axis="x", rotation=0, labelsize=8)

        tmp_path = output_path + ".tmp"
        fig.savefig(tmp_path, format="png", dpi=105, bbox_inches="tight")
        os.replace(tmp_path, output_path)
        work_log.info("Legacy graph rendered: %s", output_path)
    finally:
        plt.close(fig)


async def update_legacy_graph_cache(
    graph_type: str = "temperature",
    *,
    period: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    target_date: Optional[str] = None,
    target_month: Optional[str] = None,
) -> bool:
    """Rebuild legacy PNG file when missing or older than DB records in range."""
    if _graph_lock.locked():
        return False

    async with _graph_lock:
        try:
            gtype = normalize_graph_type(graph_type)
            table = "gas_table" if gtype in GAS_GRAPH_TYPES else "table_sensor_data"

            def _latest_ts() -> Optional[str]:
                sql = (
                    queries.LATEST_GAS_TIMESTAMP
                    if table == "gas_table"
                    else queries.LATEST_SENSOR_TIMESTAMP
                )
                with get_db_connection() as conn:
                    rows = crud.query_sync(sql, (), conn=conn, log_to_api=False)
                return str(rows[0]["timestamp"]) if rows and rows[0].get("timestamp") else None

            latest_ts = await asyncio.to_thread(_latest_ts)
            bounds = resolve_date_range(
                gtype,
                period=period,
                date_from=date_from,
                date_to=date_to,
                target_date=target_date,
                target_month=target_month,
                latest_db_ts=latest_ts,
            )

            filename = build_legacy_filename(gtype, bounds["cache_suffix"])
            file_path = os.path.join(LEGACY_GRAPHS_DIR, filename)

            fresh = await asyncio.to_thread(
                _is_cache_fresh_sync,
                gtype,
                file_path,
                bounds["start_ts"],
                bounds["end_ts"],
            )
            if fresh:
                return False

            payload = await get_graph_payload(
                gtype,
                period=period,
                date_from=date_from,
                date_to=date_to,
                target_date=target_date,
                target_month=target_month,
                max_points=205,
                legacy_mode=True,
            )
            if not payload.get("timestamps") or not payload.get("series"):
                return False

            await asyncio.to_thread(_render_png_sync, payload, file_path)
            return True
        except Exception as exc:
            work_log.exception("Failed updating legacy graph (%s): %s", graph_type, exc)
            return False

