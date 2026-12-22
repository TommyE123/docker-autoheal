"""
Redirect handling of the Gotify sender, against real local HTTP and HTTPS servers.

aiohttp drops ``Authorization`` when a redirect changes origin but forwards ``X-Gotify-Key``,
so these tests check what the redirect target receives. A fake session can't show that,
because it does not perform redirects.
"""

import logging
import ssl
import subprocess
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
lazy from collections.abc import AsyncIterator
lazy from pathlib import Path

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from yarl import URL

from app.config.config_manager import NotificationService
from app.notifications.notification_manager import NotificationManager, _refuse_unsafe_redirects

_TOKEN = "GOTIFY-SECRET"
_TARGET_PATH = "/redirect-target-path"
_REFUSED = "Gotify redirected the request instead of accepting it"


class _Server:
    """A local server that records each request and redirects the paths in ``redirects``."""

    def __init__(self, ssl_context: ssl.SSLContext | None = None) -> None:
        self.redirects: dict[str, tuple[int, str]] = {}
        self.received: list[dict[str, Any]] = []
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", self._handle)
        self._ssl_context = ssl_context
        self._server = TestServer(app, host="127.0.0.1")

    async def _handle(self, request: web.Request) -> web.Response:
        self.received.append(
            {
                "path": request.path,
                "method": request.method,
                "token": request.headers.get("X-Gotify-Key"),
                "title": (await request.json())["title"] if request.can_read_body else None,
            }
        )
        if request.path in self.redirects:
            status, location = self.redirects[request.path]
            return web.Response(status=status, headers={"Location": location})
        return web.Response()

    async def __aenter__(self) -> _Server:
        await self._server.start_server(ssl=self._ssl_context)
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self._server.close()

    def url(self, host: str = "localhost", path: str = "") -> str:
        return f"{self._server.scheme}://{host}:{self._server.port}{path}"


def _delivered(path: str) -> dict[str, Any]:
    return {"path": path, "method": "POST", "token": _TOKEN, "title": "🧪 Test Notification"}


@pytest.fixture(scope="module")
def certificate(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """A throwaway self-signed certificate and key, valid for both hostnames the tests use."""
    folder = tmp_path_factory.mktemp("tls")
    cert, key = folder / "cert.pem", folder / "key.pem"
    command = "openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=localhost"
    subprocess.run(  # noqa: S603 - fixed command
        [
            *command.split(),
            "-addext",
            "subjectAltName=DNS:localhost,IP:127.0.0.1",
            "-out",
            cert,
            "-keyout",
            key,
        ],
        check=True,
        capture_output=True,
    )
    return cert, key


@pytest_asyncio.fixture
async def http_server() -> AsyncIterator[_Server]:
    async with _Server() as server:
        yield server


@pytest_asyncio.fixture
async def other_server() -> AsyncIterator[_Server]:
    async with _Server() as server:
        yield server


@pytest_asyncio.fixture
async def https_server(certificate: tuple[Path, Path]) -> AsyncIterator[_Server]:
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(*certificate)
    async with _Server(context) as server:
        yield server


@pytest_asyncio.fixture
async def manager(certificate: tuple[Path, Path]) -> AsyncIterator[NotificationManager]:
    """A manager with a real aiohttp session that trusts the test certificate."""
    context = ssl.create_default_context(cafile=certificate[0])
    instance = NotificationManager()
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=context)) as session:
        instance._session = session
        yield instance


async def _send(manager: NotificationManager, server: _Server) -> dict[str, Any]:
    return await manager.send_test(
        NotificationService(
            name="g", type="gotify", enabled=True, server_url=server.url(), app_token=_TOKEN
        )
    )


def _assert_refused(result: dict[str, Any], log: str) -> None:
    assert result == {"success": False, "message": f"Test notification to 'g' failed: {_REFUSED}"}
    assert "Gotify request was redirected" in log
    assert _TARGET_PATH not in log
    assert _TOKEN not in log


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_redirect_to_another_host_is_refused_before_it_is_sent(
    status, caplog, manager, http_server, other_server
):
    http_server.redirects["/message"] = (status, other_server.url("127.0.0.1", _TARGET_PATH))

    with caplog.at_level(logging.INFO, logger="app"):
        result = await _send(manager, http_server)

    assert other_server.received == []
    assert http_server.received == [_delivered("/message")]
    _assert_refused(result, caplog.text)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [307, 308])
async def test_upgrade_to_https_on_the_same_host_is_delivered(
    status, manager, http_server, https_server
):
    http_server.redirects["/message"] = (status, https_server.url(path="/message"))

    assert (await _send(manager, http_server))["success"] is True
    assert https_server.received == [_delivered("/message")]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [307, 308])
async def test_redirect_within_the_same_origin_is_delivered(status, manager, http_server):
    http_server.redirects["/message"] = (status, "/gotify/message")

    assert (await _send(manager, http_server))["success"] is True
    assert http_server.received == [_delivered("/message"), _delivered("/gotify/message")]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [301, 302, 303])
async def test_same_origin_redirect_that_becomes_a_get_is_refused(
    status, caplog, manager, http_server
):
    http_server.redirects["/message"] = (status, _TARGET_PATH)

    result = await _send(manager, http_server)

    assert http_server.received == [_delivered("/message")]
    _assert_refused(result, caplog.text)


@pytest.mark.asyncio
async def test_upgrade_to_https_on_another_host_is_refused(
    caplog, manager, http_server, https_server
):
    http_server.redirects["/message"] = (307, https_server.url("127.0.0.1", _TARGET_PATH))

    result = await _send(manager, http_server)

    assert https_server.received == []
    _assert_refused(result, caplog.text)


@pytest.mark.asyncio
async def test_another_port_without_an_upgrade_is_refused(
    caplog, manager, http_server, other_server
):
    http_server.redirects["/message"] = (307, other_server.url(path=_TARGET_PATH))

    result = await _send(manager, http_server)

    assert other_server.received == []
    _assert_refused(result, caplog.text)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [307, 308])
async def test_downgrade_to_http_is_refused(status, caplog, manager, http_server, https_server):
    https_server.redirects["/message"] = (status, http_server.url(path=_TARGET_PATH))

    result = await _send(manager, https_server)

    assert http_server.received == []
    _assert_refused(result, caplog.text)


@pytest.mark.asyncio
async def test_every_hop_is_checked_against_the_one_before_it(
    caplog, manager, http_server, https_server
):
    """Going back to the configured http origin after an upgrade is still a downgrade."""
    http_server.redirects["/message"] = (307, https_server.url(path="/message"))
    https_server.redirects["/message"] = (307, http_server.url(path=_TARGET_PATH))

    result = await _send(manager, http_server)

    assert https_server.received == [_delivered("/message")]
    assert http_server.received == [_delivered("/message")]
    _assert_refused(result, caplog.text)


@pytest.mark.asyncio
async def test_a_target_aiohttp_rejects_is_not_logged(caplog, manager, http_server):
    """aiohttp raises its own error for a non-HTTP target, with the target in its text."""
    http_server.redirects["/message"] = (307, f"mailto:{_TARGET_PATH}")

    _assert_refused(await _send(manager, http_server), caplog.text)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("http://g.invalid:80/message", "http://g.invalid/x/message"),
        ("https://g.invalid/message", "https://g.invalid:443/x/message"),
    ],
)
async def test_an_explicit_default_port_is_the_same_origin(first, second):
    """Called directly, because a test server can't rely on binding port 80 or 443."""
    check: Any = _refuse_unsafe_redirects()
    handler = AsyncMock()

    for url in (first, second):
        await check(SimpleNamespace(method="POST", url=URL(url)), handler)

    assert handler.await_count == 2
