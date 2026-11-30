# app/error_handlers.py

import logging
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.languages import t
from app.dependencies import get_templates, get_template_path

log = logging.getLogger("climat_app.errors")

_KNOWN_ERROR_CODES = (400, 403, 404, 405, 422, 500)


def _render(request: Request, status_code: int, message: str | None = None):
    title = (
        t(f"err.{status_code}")
        if status_code in _KNOWN_ERROR_CODES
        else t("err.default")
    )
    context = {
        "status_code": status_code,
        "title": title,
        "message": message,
    }
    try:
        return get_templates().TemplateResponse(
            request,
            get_template_path("error.html", request),
            context,
            status_code=status_code,
        )
    except Exception:
        # Fallback minimal HTML if error.html or base.html fails to render.
        log.exception("Failed to render error.html")
        return HTMLResponse(
            f"<h1>{status_code}</h1><p>{title}</p><a href='/'>{t('err.home')}</a>",
            status_code=status_code,
        )


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(StarletteHTTPException)
    async def http_exc_handler(request: Request, exc: StarletteHTTPException):
        return _render(request, exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def validation_exc_handler(request: Request, exc: RequestValidationError):
        log.warning(f"422 {request.method} {request.url.path}: {exc.errors()}")
        return _render(request, 422)

    @app.exception_handler(Exception)
    async def unhandled_exc_handler(request: Request, exc: Exception):
        log.error(f"500 {request.method} {request.url.path}: {exc}", exc_info=True)
        return _render(request, 500)
