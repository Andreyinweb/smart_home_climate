# app/routers/graphs_router.py

import logging
from typing import Any, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

from app.dependencies import get_template_path, get_templates
from app.services.graph_legacy_service import (
    build_legacy_filename,
    update_legacy_graph_cache,
)
from app.services.graph_service import (
    get_graph_payload,
    get_initial_page_bounds,
    normalize_graph_type,
)

api_log = logging.getLogger("api_app.routers.graphs_router")

router = APIRouter(tags=["Graphs"])


@router.get("/graphs", response_class=HTMLResponse, summary="Climate and gas graphs")
async def get_graphs_page(
    request: Request,
    background_tasks: BackgroundTasks,
    graph_type: str = Query(
        "temperature",
        description="Graph type: temperature, humidity, abs_humidity, gas_monthly, gas_interval",
    ),
    period: Optional[str] = Query(
        None,
        description="Quick range preset: 24h, day, week, month",
    ),
    date_from: Optional[str] = Query(None, description="Start date YYYY-MM-DD"),
    date_to: Optional[str] = Query(None, description="End date YYYY-MM-DD"),
    target_date: Optional[str] = Query(None, description="Legacy day filter YYYY-MM-DD"),
    target_month: Optional[str] = Query(None, description="Legacy month filter YYYY-MM"),
    templates: Jinja2Templates = Depends(get_templates),
) -> Any:
    """Render interactive ECharts page for web browsers or cached PNG page for legacy TVs."""
    gtype = normalize_graph_type(graph_type)
    bounds = await get_initial_page_bounds(
        gtype,
        period=period,
        date_from=date_from,
        date_to=date_to,
        target_date=target_date,
        target_month=target_month,
    )

    template_name = get_template_path("graph.html", request)
    if template_name.startswith("legacy/"):
        background_tasks.add_task(
            update_legacy_graph_cache,
            gtype,
            period=period,
            date_from=date_from,
            date_to=date_to,
            target_date=target_date,
            target_month=target_month,
        )
        filename = build_legacy_filename(gtype, bounds["cache_suffix"])
        return templates.TemplateResponse(
            request=request,
            name=template_name,
            context={
                "graph_url": f"/static/graphs/{filename}",
                "graph_type": gtype,
                "period": bounds["period"],
                "date_from": bounds["date_from"],
                "date_to": bounds["date_to"],
                "target_date": target_date or "",
                "target_month": target_month or "",
            },
        )

    # Omit website_return_time on web graphs so meta refresh does not reset user zoom.
    return templates.TemplateResponse(
        request=request,
        name=template_name,
        context={
            "graph_type": gtype,
            "period": bounds["period"],
            "date_from": bounds["date_from"],
            "date_to": bounds["date_to"],
        },
    )


@router.get("/api/graphs/data", summary="Graph time-series JSON data")
async def get_graphs_data_api(
    graph_type: str = Query("temperature"),
    period: Optional[str] = Query(None),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    target_date: Optional[str] = Query(None),
    target_month: Optional[str] = Query(None),
) -> JSONResponse:
    """Return downsampled time-series payload, thresholds, and event spans for client rendering."""
    payload = await get_graph_payload(
        graph_type,
        period=period,
        date_from=date_from,
        date_to=date_to,
        target_date=target_date,
        target_month=target_month,
        max_points=550,
        legacy_mode=False,
    )
    return JSONResponse(
        content=payload,
        headers={"Cache-Control": "no-store"},
    )

