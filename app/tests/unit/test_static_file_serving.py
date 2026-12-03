"""
Unit tests for UI serving in ``app/api/routes/ui.py``.

``mount_ui()`` hands the built frontend to ``FastAPI.frontend()``, so these tests
check the behaviour the app depends on, through a real ASGI call against an app with
the real routers and a temporary build directory: PWA root files are served,
client-side routes get ``index.html`` for browser navigations only, ``/api/`` paths
never fall through to the UI, and a missing build gets a placeholder page.
Requests use the in-process ASGI caller from ``test_api_routing.py`` rather than
``httpx``/``TestClient``, because the repository carries no test-only HTTP client.
"""

from typing import TYPE_CHECKING

import pytest
from fastapi import FastAPI

from app.api.routes import ui as ui_module
from app.api.routes.ui import PLACEHOLDER_HTML, mount_ui
from app.tests.unit.test_api_routing import EXPECTED_ROUTER_ORDER, _request

if TYPE_CHECKING:
    from pathlib import Path

NAVIGATION = {"Accept": "text/html,application/xhtml+xml"}
INDEX_HTML = b"<!doctype html><title>built app</title>"
SECRET = b"outside the build directory"


def _new_app() -> FastAPI:
    """An app wired like ``app.api.api`` (same routers, same order), without its global state."""
    app = FastAPI(docs_url="/api/swagger", redoc_url="/api/redoc", openapi_url="/api/openapi.json")
    for module in EXPECTED_ROUTER_ORDER:
        app.include_router(module.router)
    return app


@pytest.fixture
def build_dir(tmp_path) -> "Path":  # noqa: UP037 - Path is TYPE_CHECKING-only
    build = tmp_path / "static"
    (build / "assets").mkdir(parents=True)
    (build / "index.html").write_bytes(INDEX_HTML)
    (build / "manifest.json").write_bytes(b'{"name": "Docker Autoheal"}')
    (build / "sw.js").write_bytes(b"self.addEventListener('install', () => {});")
    (build / "assets" / "app-abc123.js").write_bytes(b"console.log('app');")
    (tmp_path / "secret.txt").write_bytes(SECRET)
    return build


@pytest.fixture
def ui_app(build_dir) -> FastAPI:
    app = _new_app()
    mount_ui(app, build_dir)
    return app


@pytest.mark.asyncio
class TestBuiltFrontend:
    @pytest.mark.parametrize("path", ["/", "/events", "/containers/web/details"])
    async def test_browser_navigation_gets_the_app_shell(self, ui_app, path):
        status, body, headers = await _request("GET", path, NAVIGATION, target_app=ui_app)

        assert status == 200
        assert headers["content-type"].startswith("text/html")
        assert body == INDEX_HTML

    async def test_missing_file_without_browser_accept_is_404(self, ui_app):
        status, body, _ = await _request("GET", "/does-not-exist.css", target_app=ui_app)

        assert status == 404
        assert b"<html" not in body.lower()

    @pytest.mark.parametrize(
        ("path", "content_type", "content"),
        [
            ("/sw.js", "javascript", b"self.addEventListener('install', () => {});"),
            ("/manifest.json", "json", b'{"name": "Docker Autoheal"}'),
            ("/assets/app-abc123.js", "javascript", b"console.log('app');"),
        ],
    )
    async def test_pwa_and_asset_files_are_served_as_files(
        self, ui_app, path, content_type, content
    ):
        status, body, headers = await _request("GET", path, target_app=ui_app)

        assert status == 200
        assert content_type in headers["content-type"]
        assert body == content

    async def test_repeated_request_gets_304_not_modified(self, ui_app):
        _, _, headers = await _request("GET", "/manifest.json", target_app=ui_app)

        status, body, _ = await _request(
            "GET", "/manifest.json", {"If-None-Match": headers["etag"]}, target_app=ui_app
        )

        assert status == 304
        assert body == b""

    @pytest.mark.parametrize("path", ["/../secret.txt", "/assets/../../secret.txt"])
    @pytest.mark.parametrize("headers", [None, NAVIGATION])
    async def test_paths_outside_the_build_directory_are_never_served(self, ui_app, path, headers):
        _, body, _ = await _request("GET", path, headers, target_app=ui_app)

        assert SECRET not in body

    async def test_api_route_still_wins_over_the_frontend(self, ui_app):
        status, body, _ = await _request("GET", "/api/maintenance/status", target_app=ui_app)

        assert status == 200
        assert b"maintenance_mode" in body

    async def test_docs_pages_are_served_under_api(self, ui_app):
        status, body, _ = await _request("GET", "/api/swagger", NAVIGATION, target_app=ui_app)

        assert status == 200
        assert b"/api/openapi.json" in body

    @pytest.mark.parametrize("headers", [None, NAVIGATION])
    async def test_unknown_api_path_is_404_not_the_app_shell(self, ui_app, headers):
        status, body, _ = await _request(
            "GET", "/api/definitely-not-a-route", headers, target_app=ui_app
        )

        assert status == 404
        assert INDEX_HTML not in body

    async def test_wrong_method_on_an_api_route_is_405(self, ui_app):
        status, _, _ = await _request("POST", "/api/events", target_app=ui_app)

        assert status == 405

    async def test_head_on_a_get_only_api_route_is_405_not_404(self, ui_app):
        # The /api/ 404 route is GET-only, so it must not shadow the method mismatch.
        status, _, _ = await _request("HEAD", "/api/maintenance/status", target_app=ui_app)

        assert status == 405

    @pytest.mark.parametrize("path", ["/docs", "/redoc"])
    async def test_legacy_docs_pages_are_ordinary_unknown_paths(self, ui_app, path):
        # No redirect and no docs: they get what any other unknown non-API path gets.
        status, body, _ = await _request("GET", path, NAVIGATION, target_app=ui_app)
        expected_status, expected_body, _ = await _request(
            "GET", "/not-a-real-page", NAVIGATION, target_app=ui_app
        )

        assert (status, body) == (expected_status, expected_body)

    async def test_legacy_schema_path_is_gone(self, ui_app):
        status, _, _ = await _request("GET", "/openapi.json", target_app=ui_app)

        assert status == 404


@pytest.mark.asyncio
class TestMissingFrontendBuild:
    @pytest.fixture
    def placeholder_app(self, tmp_path) -> FastAPI:
        app = _new_app()
        mount_ui(app, tmp_path / "no-build-here")
        return app

    @pytest.mark.parametrize("path", ["/", "/events"])
    async def test_browser_navigation_gets_the_placeholder(self, placeholder_app, path):
        status, body, headers = await _request("GET", path, NAVIGATION, target_app=placeholder_app)

        assert status == 200
        assert headers["content-type"].startswith("text/html")
        assert body.decode() == PLACEHOLDER_HTML
        assert "npm run build" in PLACEHOLDER_HTML
        assert "/api/swagger" in PLACEHOLDER_HTML

    @pytest.mark.parametrize("path", ["/", "/openapi.json", "/sw.js"])
    async def test_non_browser_request_is_404(self, placeholder_app, path):
        status, _, _ = await _request("GET", path, target_app=placeholder_app)

        assert status == 404

    async def test_api_routes_still_work(self, placeholder_app):
        status, _, _ = await _request(
            "GET", "/api/maintenance/status", NAVIGATION, target_app=placeholder_app
        )

        assert status == 200

    async def test_unknown_api_path_is_404_not_the_placeholder(self, placeholder_app):
        status, body, _ = await _request("GET", "/api/nope", NAVIGATION, target_app=placeholder_app)

        assert status == 404
        assert b"React UI not found" not in body


@pytest.mark.asyncio
async def test_directory_without_index_html_counts_as_missing_build(tmp_path):
    (tmp_path / "assets").mkdir()  # a build directory, but no index.html
    app = _new_app()

    mount_ui(app, tmp_path)

    status, body, _ = await _request("GET", "/", NAVIGATION, target_app=app)
    assert status == 200
    assert body.decode() == PLACEHOLDER_HTML


def test_default_directory_is_static():
    assert str(ui_module.STATIC_DIR) == "static"


def test_missing_build_logs_a_warning(tmp_path, caplog):
    missing = tmp_path / "no-build-here"

    with caplog.at_level("WARNING", logger=ui_module.logger.name):
        mount_ui(_new_app(), missing)

    (record,) = [r for r in caplog.records if r.name == ui_module.logger.name]
    assert record.levelname == "WARNING"
    assert record.getMessage() == (f"UI build not found in {missing}; serving a placeholder page")


def test_serving_a_build_logs_its_directory_at_debug(build_dir, caplog):
    with caplog.at_level("DEBUG", logger=ui_module.logger.name):
        mount_ui(_new_app(), build_dir)

    (record,) = [r for r in caplog.records if r.name == ui_module.logger.name]
    assert record.levelname == "DEBUG"
    assert record.getMessage() == f"Serving the UI from {build_dir}"
