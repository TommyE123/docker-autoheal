"""
Unit tests for the engine's alert webhook (``MonitoringEngine._send_alert``).

The webhook is an external contract: receivers parse the payload keys, and an unexpected
status must be reported rather than logged as a success.
"""

import logging
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.config.config_manager import AutoHealEvent
from app.monitor.monitoring_engine import MonitoringEngine
from app.tests.unit.conftest import FakeDockerClient

WEBHOOK = "https://alerts.invalid/hook"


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


@pytest.mark.asyncio
async def test_alert_posts_the_documented_payload_with_a_timeout(engine, monkeypatch):
    calls: list[tuple[tuple, dict]] = []

    def fake_post(*args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(status_code=200)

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
        (200, (logging.INFO, "Alert sent successfully for web")),
        (500, (logging.WARNING, "Alert webhook returned status 500")),
        (204, (logging.WARNING, "Alert webhook returned status 204")),
    ],
)
async def test_alert_reports_the_webhook_status(engine, monkeypatch, caplog, status, expected):
    monkeypatch.setattr("requests.post", lambda *a, **k: SimpleNamespace(status_code=status))

    with caplog.at_level(logging.INFO):
        await engine._send_alert(_event())

    assert [(r.levelno, r.getMessage()) for r in caplog.records if "lert" in r.getMessage()] == [
        expected
    ]


@pytest.mark.asyncio
async def test_alert_failure_logs_only_the_exception_type(engine, monkeypatch, caplog):

    def boom(*args, **kwargs):
        raise ConnectionError(f"cannot reach {WEBHOOK}?token=secret")

    monkeypatch.setattr("requests.post", boom)

    with caplog.at_level(logging.INFO):
        await engine._send_alert(_event())

    assert "Failed to send alert: ConnectionError" in caplog.text
    assert "secret" not in caplog.text
