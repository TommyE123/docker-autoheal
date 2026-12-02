"""UI serving: the built React app (via ``FastAPI.frontend()``) and its fallbacks."""

import logging
from pathlib import Path

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse

logger = logging.getLogger(__name__)

STATIC_DIR = Path("static")

router = APIRouter()

PLACEHOLDER_HTML = (
    "<h1>Docker Autoheal</h1>"
    "<p>React UI not found. Please build the frontend first:</p>"
    "<pre>cd frontend && npm install && npm run build</pre>"
    "<p>API documentation is available at <a href='/api/swagger'>/api/swagger</a></p>"
)


# A browser opening an unknown /api/... URL sends ``Accept: text/html``, which the frontend
# fallback would answer with index.html. Registered as a normal route so it wins, keeping
# those URLs a plain 404 as they were before the frontend was served by ``FastAPI.frontend()``.
@router.api_route("/api/{path:path}", methods=["GET", "HEAD"], include_in_schema=False)
async def unknown_api_path(path: str) -> None:  # noqa: ARG001
    """Return 404 for any /api/ path that no API route matched."""
    raise HTTPException(status_code=404, detail="Not Found")


def mount_ui(app: FastAPI, directory: Path = STATIC_DIR) -> None:
    """
    Serve the built UI from ``directory`` at the root of ``app``.

    ``FastAPI.frontend()`` checks API routes first, then serves files from the build
    (PWA manifest, service worker and icons included), and answers ``index.html`` for
    browser navigations to client-side routes. Without a build (backend-only development)
    a placeholder page explains how to build it, rather than failing at startup.
    """
    if (directory / "index.html").is_file():
        app.frontend("/", directory=directory)
        logger.debug("Serving the UI from %s", directory)
        return

    logger.warning("UI build not found in %s; serving a placeholder page", directory)

    @app.get("/{full_path:path}", response_class=HTMLResponse, include_in_schema=False)
    async def serve_placeholder(full_path: str, request: Request) -> HTMLResponse:  # noqa: ARG001
        """Explain how to build the UI, to browser navigations only (like the real fallback)."""
        if "text/html" not in request.headers.get("accept", ""):
            raise HTTPException(status_code=404, detail="Not Found")
        return HTMLResponse(content=PLACEHOLDER_HTML)
