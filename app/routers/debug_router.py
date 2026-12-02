# app/routers/debug_router.py

import asyncio
from collections import deque
import logging
from pathlib import Path
from typing import Any, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from app.core.config import AppEnv, settings
from app.core.db_settings import get_settings_db
from app.core.languages import t
from app.dependencies import get_template_path, get_templates

api_log = logging.getLogger("api_app.routers.debug_router")

LOG_LINES_LIMIT = 100

router = APIRouter(
    prefix="/debug",
    tags=["Debug & Logs"],
)


def verify_development_mode() -> None:
    """Allow access only in non-production environments."""
    if settings.app_env == AppEnv.PRODUCTION:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=t("err.404"),
        )


def read_last_lines(file_path: Optional[Path], max_lines: int = 300) -> List[str]:
    """Read the last N lines from a log file."""
    if max_lines <= 0:
        return []
    if not file_path or not file_path.is_file():
        return [f"Log file not found: {file_path}"]

    try:
        with open(file_path, "r", encoding="utf-8", errors="replace") as f:
            return list(deque(f, maxlen=max_lines))
    except Exception as exc:
        return [f"Failed to read log file: {exc}"]


async def render_log_page(
    request: Request,
    templates: Jinja2Templates,
    *,
    log_path: Optional[Path],
    log_title: str,
    default_name: str,
    log_url: str,
) -> Any:
    """Render the last LOG_LINES_LIMIT lines of a log file using logs.html."""
    sys_settings = await get_settings_db(log_to_api=True)
    website_return_time = getattr(
        sys_settings, "website_return_time", settings.website_return_time
    )

    log_lines = await asyncio.to_thread(read_last_lines, log_path, LOG_LINES_LIMIT)

    context = {
        "website_return_time": website_return_time,
        "log_title": log_title,
        "log_file_name": log_path.name if log_path else default_name,
        "log_content": "".join(log_lines),
        "lines_count": len(log_lines),
        "log_url": log_url,
    }

    return templates.TemplateResponse(
        request=request,
        name=get_template_path("logs.html", request),
        context=context,
    )


@router.get(
    "/work-log",
    response_class=HTMLResponse,
    dependencies=[Depends(verify_development_mode)],
    summary="View Work Log",
)
async def get_work_log(
    request: Request,
    templates: Jinja2Templates = Depends(get_templates),
) -> Any:
    """Render the last 100 lines of work_log.log."""
    api_log.info("GET /debug/work-log -> opening main worker log")
    return await render_log_page(
        request,
        templates,
        log_path=settings.work_log,
        log_title="Work Log (climat_app)",
        default_name="work_log.log",
        log_url="/debug/work-log",
    )


@router.get(
    "/api-log",
    response_class=HTMLResponse,
    dependencies=[Depends(verify_development_mode)],
    summary="View API Log",
)
async def get_api_log(
    request: Request,
    templates: Jinja2Templates = Depends(get_templates),
) -> Any:
    """Render the last 100 lines of api_log.log."""
    api_log.info("GET /debug/api-log -> opening web server log")
    return await render_log_page(
        request,
        templates,
        log_path=settings.api_log,
        log_title="API Log (api_app)",
        default_name="api_log.log",
        log_url="/debug/api-log",
    )
