"""
Unit tests for the engine's alert webhook (``MonitoringEngine._send_alert``).

The webhook is an external contract: receivers parse the payload keys, and an alert that was not
accepted must be reported rather than logged as a success.
"""

import logging
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any, cast, override
lazy from collections.abc import Iterator

import pytest

from app.config.config_manager import AutoHealEvent
from app.monitor.monitoring_engine import MonitoringEngine
from app.tests.unit.conftest import FakeDockerClient

WEBHOOK = "https://alerts.invalid/hook"
_ENGINE_LOGGER = MonitoringEngine.__module__


def _event() -> AutoHealEvent:
    return AutoHealEvent(
        timestamp=datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
        container_id="abc123",
        container_name="web",
        event_type="restart",
        restart_count=2,
        status="success",
        message="restarted",
    )


@pytest.fixture
def engine(update_config) -> MonitoringEngine:
    """An engine whose alert webhook is configured."""
    update_config(lambda config: setattr(config.alerts, "webhook", WEBHOOK))
    return MonitoringEngine(FakeDockerClient())


def _response(status: int) -> SimpleNamespace:
    """What ``requests.post`` returns when no redirect changed the method."""
    return SimpleNamespace(status_code=status, request=SimpleNamespace(method="POST"))


class _WebhookServer(ThreadingHTTPServer):
    """Answers ``POST /hook`` with ``status``; a 3xx points at ``/landed``, which returns 200."""

    status = 200

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _WebhookHandler)
        self.received: list[tuple[str, str, bool]] = []


class _WebhookHandler(BaseHTTPRequestHandler):
    def _answer(self) -> None:
        server = cast("_WebhookServer", self.server)
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        server.received.append((self.command, self.path, bool(body)))
        status = 200 if self.path.startswith("/landed") else server.status
        self.send_response(status)
        if 300 <= status < 400:
            self.send_header("Location", "/landed?token=target-secret")
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = do_POST = _answer  # noqa: N815 - names http.server dispatches on

    @override
    def log_message(self, format: str, *args: object) -> None:
        """Keep the request line, which holds the path, out of stderr."""


@pytest.fixture
def webhook_server(engine, update_config, monkeypatch) -> Iterator[_WebhookServer]:
    """A real local webhook, so ``requests`` applies its own redirect rules."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    with _WebhookServer() as server:
        # ``shutdown()`` waits for the next poll, which is 0.5 s by default
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}/hook?token=url-secret"
        update_config(lambda config: setattr(config.alerts, "webhook", url))
        yield server
        server.shutdown()
        thread.join()


@pytest.mark.asyncio
async def test_alert_posts_the_documented_payload_with_a_timeout(engine, monkeypatch):
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def fake_post(*args, **kwargs):
        calls.append((args, kwargs))
        return _response(200)

    monkeypatch.setattr("requests.post", fake_post)

    await engine._send_alert(_event())

    assert calls == [
        (
            (WEBHOOK,),
            {
                "json": {
                    "timestamp": "2026-01-02T03:04:05+00:00",
                    "container_id": "abc123",
                    "container_name": "web",
                    "event_type": "restart",
                    "restart_count": 2,
                    "status": "success",
                    "message": "restarted",
                },
                "timeout": 5,
            },
        )
    ]


@pytest.mark.asyncio
async def test_alert_without_a_webhook_sends_nothing(engine, update_config, monkeypatch):
    update_config(lambda config: setattr(config.alerts, "webhook", ""))
    monkeypatch.setattr("requests.post", lambda *a, **k: pytest.fail("must not post"))

    await engine._send_alert(_event())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (200, logging.INFO),
        (201, logging.INFO),
        (202, logging.INFO),
        (204, logging.INFO),
        (299, logging.INFO),
        (300, logging.WARNING),
        (400, logging.WARNING),
        (500, logging.WARNING),
    ],
)
async def test_alert_reports_the_webhook_status(engine, monkeypatch, caplog, status, expected):
    monkeypatch.setattr("requests.post", lambda *a, **k: _response(status))

    with caplog.at_level(logging.INFO):
        await engine._send_alert(_event())

    assert [r.levelno for r in caplog.records if r.name == _ENGINE_LOGGER] == [expected]


_SENT = (logging.INFO, "Alert sent successfully for web")
_DROPPED = (logging.WARNING, "Alert delivery not confirmed: a redirect turned the POST into a GET")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "outcome"),
    [
        (204, (None, _SENT)),
        (500, (None, (logging.WARNING, "Alert webhook returned status 500"))),
        (301, ("GET", _DROPPED)),
        (302, ("GET", _DROPPED)),
        (303, ("GET", _DROPPED)),
        (307, ("POST", _SENT)),
        (308, ("POST", _SENT)),
    ],
)
async def test_alert_is_successful_only_if_the_post_arrives(
    engine, webhook_server, caplog, status, outcome
):
    redirected_as, expected = outcome
    webhook_server.status = status

    with caplog.at_level(logging.DEBUG):
        await engine._send_alert(_event())

    requests_seen = [("POST", "/hook?token=url-secret", True)]
    if redirected_as:
        requests_seen.append(
            (redirected_as, "/landed?token=target-secret", redirected_as == "POST")
        )
    assert webhook_server.received == requests_seen
    records = [r for r in caplog.records if r.name == _ENGINE_LOGGER]
    assert [(r.levelno, r.getMessage()) for r in records] == [expected]


@pytest.mark.asyncio
async def test_alert_failure_logs_only_the_exception_type(
    engine, update_config, monkeypatch, caplog
):
    url = f"{WEBHOOK}/SECRETTOKEN"
    update_config(lambda config: setattr(config.alerts, "webhook", url))

    def boom(*args, **kwargs):
        # The message carries the configured URL and path, and a redirect target that differs
        # from them.
        raise RuntimeError(
            f"Max retries exceeded with url: /moved/REDIRECTTOKEN (configured {url}, "
            "path /hook/SECRETTOKEN)"
        )

    monkeypatch.setattr("requests.post", boom)

    with caplog.at_level(logging.INFO):
        await engine._send_alert(_event())

    assert "Failed to send alert: RuntimeError" in caplog.text
    assert "TOKEN" not in caplog.text
