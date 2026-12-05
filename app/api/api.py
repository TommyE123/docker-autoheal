"""
FastAPI application - REST API endpoints for Docker Autoheal

Route handlers live in ``app/api/routes/`` (split from this module in issue
#321), grouped by domain: health/status, containers, maintenance, config,
health checks, events, Uptime-Kuma integration, notifications, and UI/static
file serving. The ``docker_client``/``monitoring_engine`` globals and
``init_api()`` that used to live here now live in ``app/api/state.py`` (see
that module's docstring for why - avoiding a circular import with the route
modules). This module owns app construction and wiring each router in.
"""

import logging

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.api.errors import register_exception_handlers
from app.api.state import init_api  # noqa: F401  (re-exported for app/main.py)

logger = logging.getLogger(__name__)

# Default request body limit (1 MiB); config import overrides it with a larger one. The API
# is unauthenticated, so an unbounded body could exhaust memory; real config and notification
# payloads are a few KB.
MAX_REQUEST_BODY_BYTES = 1024 * 1024

# Initialize FastAPI app. The API documentation lives under /api/, with the rest of the API.
app = FastAPI(
    title="Docker Autoheal",
    description=(
        "Automated container monitoring and healing service. "
        "Any request body over 1 MiB is rejected with HTTP 413 (config import allows 2 MiB)."
    ),
    version="2.11.0",  # x-release-please-version
    docs_url="/api/swagger",
    redoc_url="/api/redoc",
    openapi_url="/api/openapi.json",
    max_body_size=MAX_REQUEST_BODY_BYTES,
)

register_exception_handlers(app)

# No CORS middleware: the bundled UI is served by this same app (and the Vite
# dev server proxies /api and /health), so every legitimate browser request is
# same-origin. Granting cross-origin access would only let other websites drive
# this unauthenticated API from a user's browser.

# Mount static files for React build - MUST be done early
try:
    app.mount("/assets", StaticFiles(directory="static/assets"), name="assets")
    logger.debug("Static assets mounted")
except Exception as e:
    logger.warning("Assets directory not found: %s", e)

from app.api.routes import (  # noqa: E402
    config,
    containers,
    events,
    health,
    healthchecks,
    maintenance,
    notifications,
    ui,
    uptime_kuma,
)

# Registered in the same order the routes appeared in the pre-split module,
# so path matching precedence (notably `ui`'s catch-all, which must stay
# last) is unchanged.
for _router_module in (
    health,
    containers,
    maintenance,
    config,
    healthchecks,
    events,
    uptime_kuma,
    notifications,
    ui,
):
    app.include_router(_router_module.router)
