"""
Unit tests for NotificationManager: event filtering and webhook delivery.

Converted from the root-level `test_notifications.py` manual script, which
sent a real webhook to https://httpbin.org/post (an external network
dependency) and printed its findings instead of asserting on them. This
version fakes the aiohttp session so delivery is verified without any network
access, and drives `_process_notification` directly instead of sleeping while
the background worker drains the queue.
"""

import asyncio
import base64
import logging
from datetime import UTC, datetime
from typing import Any, override
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlsplit

import aiohttp
import pytest
import pytest_asyncio

from app.config.config_manager import AutoHealEvent, NotificationService
from app.notifications.notification_manager import (
    NotificationManager,
    NotificationPriority,
)

_ACCEPTED_BODY = {"ok": True, "status": 1}


class _FakeResponse:
    """Fake response; ``body`` may be an Exception, which ``json()`` raises.

    ``method`` is the method of the final request, i.e. after any redirects.
    """

    def __init__(self, status: int = 200, body: Any = _ACCEPTED_BODY, method: str = "POST"):
        self.status = status
        self._body = body
        self.method = method

    async def text(self) -> str:
        return ""

    async def json(self, content_type=None) -> Any:
        if isinstance(self._body, Exception):
            raise self._body
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


class _FakeSession:
    """Fake HTTP session satisfying the manager's session protocol.

    ``calls`` and ``closed`` are fake-only; use ``fake_session()`` to read them
    from a manager so they are typed on this class, not on the real session.
    """

    def __init__(self, status: int = 200, *, body: Any = _ACCEPTED_BODY, method: str = "POST"):
        self.status = status
        self.body = body
        self.method = method
        self.calls: list[dict[str, Any]] = []
        self.closed = False

    def post(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        return _FakeResponse(self.status, self.body, self.method)

    async def close(self) -> None:
        self.closed = True


def fake_session(manager: NotificationManager) -> _FakeSession:
    """Return the manager's session, narrowed to the fake installed by tests."""
    session = manager._session
    assert isinstance(session, _FakeSession)
    return session


@pytest.fixture
def manager() -> NotificationManager:
    """A standalone NotificationManager wired to a fake HTTP session."""
    instance = NotificationManager()
    instance._session = _FakeSession()
    return instance


def _make_event(event_type: str = "restart") -> AutoHealEvent:
    return AutoHealEvent(
        timestamp=datetime.now(UTC),
        container_id="test-container-123",
        container_name="nginx-test",
        event_type=event_type,
        restart_count=1,
        status="success",
        message=f"Test {event_type} event",
    )


def _configure_webhook(isolated_config_manager, event_filters=None, enabled=True):
    config = isolated_config_manager.get_config()
    config.notifications.enabled = enabled
    config.notifications.services = [
        NotificationService(
            name="Test Webhook",
            type="webhook",
            enabled=True,
            url="https://example.invalid/webhook",
        )
    ]
    config.notifications.event_filters = event_filters if event_filters is not None else []
    isolated_config_manager.update_config(config)
    return config


def _configure_service(isolated_config_manager, service, enabled=True):
    """Configure the global config with a single (arbitrary-type) service."""
    config = isolated_config_manager.get_config()
    config.notifications.enabled = enabled
    config.notifications.services = [service]
    isolated_config_manager.update_config(config)
    return config


class _FakeAiohttpSession(_FakeSession):
    """Stands in for aiohttp.ClientSession for start()/stop() lifecycle tests."""

    def __init__(self, *args, **kwargs):
        super().__init__()


def test_event_filters_restrict_which_events_notify(
    isolated_config_manager, manager: NotificationManager
):
    _configure_webhook(isolated_config_manager, event_filters=["restart", "quarantine"])

    assert manager._should_notify_for_event(_make_event("restart")) is True
    assert manager._should_notify_for_event(_make_event("quarantine")) is True
    assert manager._should_notify_for_event(_make_event("auto_monitor")) is False


def test_empty_event_filters_notify_for_every_event(
    isolated_config_manager, manager: NotificationManager
):
    _configure_webhook(isolated_config_manager, event_filters=[])

    assert manager._should_notify_for_event(_make_event("auto_monitor")) is True


@pytest.mark.asyncio
async def test_send_event_notification_queues_and_delivers_to_webhook(
    isolated_config_manager, manager
):
    _configure_webhook(isolated_config_manager, event_filters=["restart"])
    event = _make_event("restart")

    await manager.send_event_notification(event)
    assert manager._notification_queue.qsize() == 1

    queued_event = await manager._notification_queue.get()
    await manager._process_notification(queued_event)

    assert len(fake_session(manager).calls) == 1
    call = fake_session(manager).calls[0]
    assert call["url"] == "https://example.invalid/webhook"
    assert call["json"]["event"]["container_name"] == "nginx-test"
    assert call["json"]["event"]["type"] == "restart"


@pytest.mark.asyncio
async def test_send_event_notification_skips_filtered_out_event_types(
    isolated_config_manager, manager
):
    _configure_webhook(isolated_config_manager, event_filters=["restart", "quarantine"])

    await manager.send_event_notification(_make_event("auto_monitor"))

    assert manager._notification_queue.qsize() == 0


@pytest.mark.asyncio
async def test_send_event_notification_noop_when_notifications_disabled(
    isolated_config_manager, manager
):
    _configure_webhook(isolated_config_manager, event_filters=["restart"], enabled=False)

    await manager.send_event_notification(_make_event("restart"))

    assert manager._notification_queue.qsize() == 0


@pytest.mark.asyncio
async def test_disabled_service_is_not_sent_to(
    isolated_config_manager, manager: NotificationManager
):
    config = _configure_webhook(isolated_config_manager, event_filters=["restart"])
    config.notifications.services[0].enabled = False
    isolated_config_manager.update_config(config)

    await manager._process_notification(_make_event("restart"))

    assert fake_session(manager).calls == []


@pytest.mark.asyncio
async def test_test_notification_reports_success_and_sends_a_test_payload(
    isolated_config_manager, manager
):
    _configure_webhook(isolated_config_manager)

    result = await manager.test_notification("Test Webhook")

    assert result == {"success": True, "message": "Test notification sent successfully"}
    assert len(fake_session(manager).calls) == 1
    assert fake_session(manager).calls[0]["json"]["event"]["type"] == "test"


@pytest.mark.asyncio
async def test_test_notification_reports_failure_for_unknown_service(
    isolated_config_manager, manager
):
    _configure_webhook(isolated_config_manager)

    result = await manager.test_notification("Nonexistent Service")

    assert result == {
        "success": False,
        "message": "Service 'Nonexistent Service' not found",
    }
    assert fake_session(manager).calls == []


@pytest.mark.asyncio
async def test_send_test_sends_unsaved_service_without_persisting(isolated_config_manager, manager):
    service = NotificationService(
        name="Unsaved", type="webhook", enabled=True, url="https://example.invalid/unsaved"
    )

    result = await manager.send_test(service)

    assert result == {"success": True, "message": "Test notification sent successfully"}
    assert fake_session(manager).calls[0]["json"]["event"]["type"] == "test"
    assert isolated_config_manager.get_config().notifications.services == []


@pytest.mark.asyncio
async def test_send_test_rejects_unsupported_type_without_sending(manager):
    service = NotificationService(
        name="Unsaved", type="bogus", enabled=True, url="https://example.invalid/secret"
    )

    result = await manager.send_test(service)

    assert result["success"] is False
    assert "secret" not in result["message"]
    assert fake_session(manager).calls == []


@pytest.mark.asyncio
async def test_send_test_reports_failure_when_delivery_fails(manager, monkeypatch):
    monkeypatch.setattr(manager, "_send_webhook", AsyncMock(return_value=False))
    service = NotificationService(
        name="Unsaved", type="webhook", enabled=True, url="https://example.invalid/unsaved"
    )

    result = await manager.send_test(service)

    assert result == {
        "success": False,
        "message": "Test notification to 'Unsaved' was not delivered, see logs",
    }


@pytest.mark.asyncio
async def test_send_test_does_not_echo_exception_text(manager, monkeypatch):
    monkeypatch.setattr(
        manager,
        "_send_webhook",
        AsyncMock(side_effect=RuntimeError("bad url https://example.invalid/secret-token")),
    )
    service = NotificationService(
        name="Unsaved", type="webhook", enabled=True, url="https://example.invalid/secret-token"
    )

    result = await manager.send_test(service)

    assert result["success"] is False
    assert "secret-token" not in result["message"]


def test_format_notification_maps_event_type_to_title_and_priority(
    manager: NotificationManager,
):
    title, _message, priority = manager._format_notification(_make_event("unquarantine"))
    assert title == "Container Unquarantined"
    assert priority == NotificationPriority.NORMAL

    title, _message, priority = manager._format_notification(_make_event("unknown_event"))
    assert title == "Unknown Event"
    assert priority == NotificationPriority.NORMAL


@pytest.mark.parametrize(
    ("event_type", "title", "priority"),
    [
        ("restart", "Container Restarted", NotificationPriority.NORMAL),
        ("quarantine", "Container Quarantined", NotificationPriority.HIGH),
        ("unquarantine", "Container Unquarantined", NotificationPriority.NORMAL),
        ("auto_unquarantine", "Container Auto-Unquarantined", NotificationPriority.NORMAL),
        ("auto_monitor", "Container Auto-Monitored", NotificationPriority.LOW),
        ("health_check_skipped", "Health Check Skipped", NotificationPriority.NORMAL),
    ],
)
def test_format_notification_text_for_each_event_type(
    manager: NotificationManager, event_type, title, priority
):
    event = AutoHealEvent(
        # Day and month differ, so swapping them changes the text
        timestamp=datetime(2026, 3, 9, 8, 7, 6, tzinfo=UTC),
        container_id="abc123",
        container_name="web",
        event_type=event_type,
        restart_count=4,
        status="failure",
        message="Restart failed",
    )

    assert manager._format_notification(event) == (
        title,
        "**Container:** web\n"
        f"**Event:** {event_type}\n"
        "**Status:** failure\n"
        "**Restart Count:** 4\n"
        "**Time:** 2026-03-09 08:07:06 UTC\n"
        "**Message:** Restart failed",
        priority,
    )


@pytest.mark.asyncio
async def test_send_discord_builds_embed_payload(
    isolated_config_manager, manager: NotificationManager
):
    _configure_service(
        isolated_config_manager,
        NotificationService(
            name="Discord",
            type="discord",
            enabled=True,
            url="https://example.invalid/discord",
        ),
    )

    await manager._process_notification(_make_event("quarantine"))

    call = fake_session(manager).calls[0]
    assert call["url"] == "https://example.invalid/discord"
    embed = call["json"]["embeds"][0]
    assert embed["title"] == "Container Quarantined"
    assert "**" not in embed["description"]
    assert embed["color"] == 0xF39C12  # HIGH priority -> orange
    assert call["json"]["username"] == "Docker Autoheal"


@pytest.mark.asyncio
async def test_send_slack_builds_blocks_payload(
    isolated_config_manager, manager: NotificationManager
):
    _configure_service(
        isolated_config_manager,
        NotificationService(
            name="Slack",
            type="slack",
            enabled=True,
            url="https://example.invalid/slack",
        ),
    )

    await manager._process_notification(_make_event("restart"))

    call = fake_session(manager).calls[0]
    payload = call["json"]
    assert payload["text"] == "Container Restarted"
    section_text = payload["blocks"][1]["text"]["text"]
    assert "*Container:*" in section_text
    assert "**" not in section_text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("<!channel>", "&lt;!channel&gt;"),
        ("<@U012AB3CD>", "&lt;@U012AB3CD&gt;"),
        ("<https://example.com|click here>", "&lt;https://example.com|click here&gt;"),
        ("R&D", "R&amp;D"),
        ("&lt;", "&amp;lt;"),
        ("\"quoted\" 'text' **kept:**", "\"quoted\" 'text' **kept:**"),
    ],
)
async def test_send_slack_sends_event_text_as_written(
    manager: NotificationManager, text: str, expected: str
):
    event = _make_event("auto_monitor").model_copy(
        update={"container_name": f"web ({text})", "message": text}
    )
    title, message, priority = manager._format_notification(event)

    assert await manager._send_slack(_service_slack(), title, message, event, priority)

    section_text = fake_session(manager).calls[0]["json"]["blocks"][1]["text"]["text"]
    assert f"*Container:* web ({expected})\n" in section_text
    assert section_text.endswith(f"*Message:* {expected}")


@pytest.mark.asyncio
async def test_send_telegram_builds_message_and_url(
    isolated_config_manager, manager: NotificationManager
):
    _configure_service(
        isolated_config_manager,
        NotificationService(
            name="Telegram",
            type="telegram",
            enabled=True,
            bot_token="abc123",
            chat_id="999",
        ),
    )

    await manager._process_notification(_make_event("restart"))

    call = fake_session(manager).calls[0]
    assert call["url"] == "https://api.telegram.org/botabc123/sendMessage"
    payload = call["json"]
    assert payload["chat_id"] == "999"
    assert payload["parse_mode"] == "HTML"
    assert payload["text"].startswith("<b>Container Restarted</b>")
    assert "<b>Container:</b>" in payload["text"]
    assert "**" not in payload["text"]


@pytest.mark.asyncio
async def test_send_telegram_escapes_special_characters(
    isolated_config_manager, manager: NotificationManager
):
    _configure_service(
        isolated_config_manager,
        NotificationService(
            name="Telegram",
            type="telegram",
            enabled=True,
            bot_token="abc123",
            chat_id="999",
        ),
    )
    event = _make_event("restart")
    event.container_name = "my_app_*db*<x>&y"
    event.message = "exit <1> & `crash` _x_"

    await manager._process_notification(event)

    text = fake_session(manager).calls[0]["json"]["text"]
    assert "<b>Container:</b> my_app_*db*&lt;x&gt;&amp;y" in text
    assert "exit &lt;1&gt; &amp; `crash` _x_" in text


@pytest.mark.asyncio
async def test_send_telegram_skips_when_not_configured(
    isolated_config_manager, manager: NotificationManager
):
    _configure_service(
        isolated_config_manager,
        NotificationService(name="Telegram", type="telegram", enabled=True),
    )

    await manager._process_notification(_make_event("restart"))

    assert fake_session(manager).calls == []


@pytest.mark.asyncio
async def test_send_ntfy_builds_headers_with_auth(
    isolated_config_manager, manager: NotificationManager
):
    _configure_service(
        isolated_config_manager,
        NotificationService(
            name="Ntfy",
            type="ntfy",
            enabled=True,
            topic="alerts",
            server_url="https://ntfy.example.invalid",
            username="user",
            password="pass",
        ),
    )

    await manager._process_notification(_make_event("quarantine"))

    call = fake_session(manager).calls[0]
    assert call["url"] == "https://ntfy.example.invalid/alerts"
    assert call["headers"]["Priority"] == "4"  # HIGH priority
    assert call["headers"]["Authorization"] == "Basic " + base64.b64encode(b"user:pass").decode()
    assert "**" not in call["data"]


@pytest.mark.asyncio
async def test_send_ntfy_without_credentials_sends_no_authorization(
    isolated_config_manager, manager
):
    _configure_service(
        isolated_config_manager,
        NotificationService(name="Ntfy", type="ntfy", enabled=True, topic="alerts"),
    )

    await manager._process_notification(_make_event("health_check_failed"))

    assert "Authorization" not in fake_session(manager).calls[0]["headers"]


@pytest.mark.asyncio
async def test_send_ntfy_with_access_token_sends_bearer_header(
    isolated_config_manager, manager: NotificationManager
):
    _configure_service(
        isolated_config_manager,
        NotificationService(
            name="Ntfy",
            type="ntfy",
            enabled=True,
            topic="alerts",
            access_token="tk_secret",
        ),
    )

    await manager._process_notification(_make_event("health_check_failed"))

    assert fake_session(manager).calls[0]["headers"]["Authorization"] == "Bearer tk_secret"


@pytest.mark.asyncio
async def test_send_ntfy_access_token_takes_precedence_over_basic_auth(
    isolated_config_manager, manager
):
    _configure_service(
        isolated_config_manager,
        NotificationService(
            name="Ntfy",
            type="ntfy",
            enabled=True,
            topic="alerts",
            username="user",
            password="pass",
            access_token="tk_secret",
        ),
    )

    await manager._process_notification(_make_event("health_check_failed"))

    assert fake_session(manager).calls[0]["headers"]["Authorization"] == "Bearer tk_secret"


@pytest.mark.parametrize("status", [200, 500])
@pytest.mark.asyncio
async def test_send_ntfy_access_token_not_logged(
    caplog, isolated_config_manager, manager: NotificationManager, status
):
    manager._session = _FakeSession(status=status)
    _configure_service(
        isolated_config_manager,
        NotificationService(
            name="Ntfy",
            type="ntfy",
            enabled=True,
            topic="alerts",
            access_token="tk_secret",
        ),
    )

    with caplog.at_level(logging.DEBUG):
        await manager._process_notification(_make_event("restart"))

    assert "tk_secret" not in caplog.text


@pytest.mark.asyncio
async def test_send_ntfy_access_token_not_logged_on_exception(
    caplog, isolated_config_manager, manager
):
    class _RaisingSession:
        def post(self, url, **kwargs):
            raise RuntimeError("connection refused")

    manager._session = _RaisingSession()
    _configure_service(
        isolated_config_manager,
        NotificationService(
            name="Ntfy",
            type="ntfy",
            enabled=True,
            topic="alerts",
            access_token="tk_secret",
        ),
    )

    with caplog.at_level(logging.DEBUG):
        await manager._process_notification(_make_event("restart"))

    assert "Failed to send Ntfy notification" in caplog.text
    assert "tk_secret" not in caplog.text


@pytest.mark.asyncio
async def test_send_gotify_builds_payload(isolated_config_manager, manager: NotificationManager):
    _configure_service(
        isolated_config_manager,
        NotificationService(
            name="Gotify",
            type="gotify",
            enabled=True,
            server_url="https://gotify.example.invalid",
            app_token="tok123",
        ),
    )

    await manager._process_notification(_make_event("auto_monitor"))

    call = fake_session(manager).calls[0]
    assert call["url"] == "https://gotify.example.invalid/message"
    assert call["headers"]["X-Gotify-Key"] == "tok123"
    assert call["json"]["priority"] == 2  # LOW priority


@pytest.mark.asyncio
async def test_send_pushover_builds_form_payload(
    isolated_config_manager, manager: NotificationManager
):
    _configure_service(
        isolated_config_manager,
        NotificationService(
            name="Pushover",
            type="pushover",
            enabled=True,
            user_key="userkey",
            api_token="apitoken",
        ),
    )

    await manager._process_notification(_make_event("quarantine"))

    call = fake_session(manager).calls[0]
    assert call["url"] == "https://api.pushover.net/1/messages.json"
    assert call["data"]["user"] == "userkey"
    assert call["data"]["token"] == "apitoken"
    assert call["data"]["priority"] == 1  # HIGH priority


@pytest.mark.asyncio
async def test_send_pushover_critical_priority_avoids_emergency(
    isolated_config_manager, manager: NotificationManager
):
    service = _SERVICES_BY_LABEL["Pushover"]
    _configure_service(isolated_config_manager, service)

    delivered = await manager._send_pushover(
        service, "title", "message", _make_event("restart"), NotificationPriority.CRITICAL
    )

    assert delivered is True
    data = fake_session(manager).calls[0]["data"]
    assert data["priority"] == 1
    assert data["priority"] != 2 or ("retry" in data and "expire" in data)


@pytest.mark.asyncio
async def test_webhook_error_status_is_logged_not_raised(
    caplog, isolated_config_manager, manager: NotificationManager
):
    manager._session = _FakeSession(status=500)
    _configure_webhook(isolated_config_manager)

    with caplog.at_level(logging.ERROR):
        await manager._process_notification(_make_event("restart"))

    assert any("Webhook failed with status 500" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_webhook_exception_is_caught_and_logged(
    caplog, isolated_config_manager, manager: NotificationManager
):
    class _RaisingSession:
        def post(self, *args, **kwargs):
            raise ConnectionError("network unreachable")

        async def close(self) -> None:
            pass

    manager._session = _RaisingSession()
    _configure_webhook(isolated_config_manager)

    with caplog.at_level(logging.ERROR):
        await manager._process_notification(_make_event("restart"))

    assert any("Failed to send webhook notification" in r.message for r in caplog.records)


_SERVICES_BY_LABEL = {
    "webhook": NotificationService(
        name="svc", type="webhook", enabled=True, url="https://example.invalid/hook"
    ),
    "Discord": NotificationService(
        name="svc", type="discord", enabled=True, url="https://example.invalid/hook"
    ),
    "Slack": NotificationService(
        name="svc", type="slack", enabled=True, url="https://example.invalid/hook"
    ),
    "Telegram": NotificationService(
        name="svc", type="telegram", enabled=True, bot_token="abc", chat_id="1"
    ),
    "Ntfy": NotificationService(name="svc", type="ntfy", enabled=True, topic="alerts"),
    "Gotify": NotificationService(
        name="svc",
        type="gotify",
        enabled=True,
        server_url="https://gotify.example.invalid",
        app_token="tok",
    ),
    "Pushover": NotificationService(
        name="svc", type="pushover", enabled=True, api_token="tok", user_key="usr"
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("label", list(_SERVICES_BY_LABEL))
async def test_missing_session_is_logged_per_provider_and_does_not_raise(
    label, caplog, isolated_config_manager
):
    unstarted = NotificationManager()
    assert unstarted._session is None
    _configure_service(isolated_config_manager, _SERVICES_BY_LABEL[label])

    with caplog.at_level(logging.ERROR):
        await unstarted._process_notification(_make_event("restart"))

    messages = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert messages == [
        f"Failed to send {label} notification: notification manager has no active session"
    ]


@pytest.mark.asyncio
async def test_process_notification_dispatches_only_to_enabled_known_services(
    caplog, isolated_config_manager, manager
):
    config = isolated_config_manager.get_config()
    config.notifications.enabled = True
    config.notifications.services = [
        NotificationService(
            name="Webhook",
            type="webhook",
            enabled=True,
            url="https://example.invalid/webhook",
        ),
        NotificationService(
            name="Disabled",
            type="webhook",
            enabled=False,
            url="https://example.invalid/off",
        ),
        NotificationService(name="Unknown", type="carrier-pigeon", enabled=True),
    ]
    isolated_config_manager.update_config(config)

    with caplog.at_level(logging.WARNING):
        await manager._process_notification(_make_event("restart"))

    assert len(fake_session(manager).calls) == 1
    assert fake_session(manager).calls[0]["url"] == "https://example.invalid/webhook"
    assert "Unsupported notification type: carrier-pigeon" in [
        r.getMessage() for r in caplog.records
    ]


_NOTIFICATION_TYPES = ["webhook", "discord", "slack", "telegram", "ntfy", "gotify", "pushover"]


@pytest.mark.asyncio
@pytest.mark.parametrize("service_type", _NOTIFICATION_TYPES)
async def test_process_notification_dispatches_each_type_to_its_sender(
    monkeypatch, isolated_config_manager, manager, service_type
):
    """Each notification type must route to its own ``_send_<type>`` method."""
    # Built from the fixed list, not manager._senders(), so a type missing from
    # the sender map still has a mock that must be awaited.
    senders = {t: AsyncMock(return_value=True) for t in _NOTIFICATION_TYPES}
    for t, mock in senders.items():
        monkeypatch.setattr(manager, f"_send_{t}", mock)
    config = isolated_config_manager.get_config()
    config.notifications.enabled = True
    config.notifications.services = [
        NotificationService(name="Svc", type=service_type, enabled=True)
    ]
    isolated_config_manager.update_config(config)

    await manager._process_notification(_make_event("restart"))

    senders[service_type].assert_awaited_once()
    for t, mock in senders.items():
        if t != service_type:
            mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_test_notification_reports_failure_for_disabled_service(
    isolated_config_manager, manager
):
    config = _configure_webhook(isolated_config_manager)
    config.notifications.services[0].enabled = False
    isolated_config_manager.update_config(config)

    result = await manager.test_notification("Test Webhook")

    assert result == {"success": False, "message": "Service 'Test Webhook' is disabled"}
    assert fake_session(manager).calls == []


@pytest.mark.asyncio
async def test_test_notification_reports_failure_for_unsupported_type(
    isolated_config_manager, manager
):
    _configure_service(
        isolated_config_manager,
        NotificationService(name="Carrier Pigeon", type="carrier-pigeon", enabled=True),
    )

    result = await manager.test_notification("Carrier Pigeon")

    assert result == {
        "success": False,
        "message": "Unsupported notification type: carrier-pigeon",
    }


@pytest.mark.asyncio
async def test_lane_recovers_after_processing_error(
    caplog, monkeypatch, isolated_config_manager, manager
):
    """A failure processing one event must not stop the service's later events."""
    _configure_webhook(isolated_config_manager)

    calls: list[AutoHealEvent] = []
    real_process = manager._process_notification

    async def flaky_process(event, service_name):
        calls.append(event)
        if len(calls) == 1:
            raise RuntimeError("boom")
        await real_process(event, service_name)

    monkeypatch.setattr(manager, "_process_notification", flaky_process)

    manager._dispatch(_make_event("restart"))
    manager._dispatch(_make_event("restart"))
    with caplog.at_level(logging.ERROR):
        await asyncio.wait(manager._lane_tasks, timeout=5)

    assert len(calls) == 2
    assert len(fake_session(manager).calls) == 1
    (record,) = [r for r in caplog.records if r.getMessage() == "Error sending notification"]
    assert record.exc_info is not None
    assert record.exc_info[0] is RuntimeError
    assert manager._lanes == {}


@pytest.mark.asyncio
async def test_notification_worker_delivers_queued_events_then_exits_on_shutdown(
    caplog, isolated_config_manager, manager
):
    """A graceful queue shutdown lets the worker finish what is queued, then end."""
    _configure_webhook(isolated_config_manager)

    queue = manager._notification_queue
    await queue.put(_make_event("restart"))
    with caplog.at_level(logging.ERROR):
        worker = asyncio.create_task(manager._notification_worker(queue))
        queue.shutdown()
        await asyncio.wait_for(worker, timeout=5)
        await asyncio.wait(manager._lane_tasks, timeout=5)

    assert len(fake_session(manager).calls) == 1
    assert queue.empty()
    assert not any("Error in notification worker" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_notification_worker_processes_the_queue_argument(monkeypatch, manager):
    queue = asyncio.Queue()
    queued_event = _make_event("restart")
    manager_event = _make_event("quarantine")
    await queue.put(queued_event)
    await manager._notification_queue.put(manager_event)
    queue.shutdown()
    manager._notification_queue.shutdown()
    dispatch = MagicMock()
    monkeypatch.setattr(manager, "_dispatch", dispatch)

    await manager._notification_worker(queue)

    dispatch.assert_called_once_with(queued_event)
    assert queue.empty()
    assert manager._notification_queue.qsize() == 1
    manager._notification_queue.shutdown(immediate=True)


@pytest.mark.asyncio
async def test_start_stop_lifecycle_delivers_queued_notification(
    monkeypatch, isolated_config_manager
):
    monkeypatch.setattr(
        "app.notifications.notification_manager.aiohttp.ClientSession",
        _FakeAiohttpSession,
    )
    _configure_webhook(isolated_config_manager)

    instance = NotificationManager()
    await instance.start()
    assert instance._running is True
    assert instance._worker_task is not None
    assert instance._worker_task.get_name() == "notification-worker"
    started_session = fake_session(instance)

    await instance.send_event_notification(_make_event("restart"))

    for _ in range(200):
        if started_session.calls:
            break
        await asyncio.sleep(0.01)

    assert len(started_session.calls) == 1

    session = started_session
    await instance.stop()
    assert instance._running is False
    assert session.closed is True
    assert instance._session is None


class _GatedSession(_FakeAiohttpSession):
    """Fake session whose POST stays in flight until `release` is set.

    `started` records each POST that began; `completed` only those that ran to
    the end (a cancelled POST is started but never completed). With
    `hang=True` the POST never finishes on its own.
    """

    def __init__(self, hang: bool = False):
        super().__init__()
        self.hang = hang
        self.release = asyncio.Event()
        self.started: list[str] = []
        self.completed: list[str] = []

    @override
    def post(self, url, **kwargs) -> _FakeResponse:
        return _GatedResponse(self, kwargs["json"]["event"]["container_name"])


class _GatedResponse(_FakeResponse):
    def __init__(self, session: _GatedSession, name: str):
        super().__init__()
        self._session = session
        self._name = name

    @override
    async def __aenter__(self):
        self._session.started.append(self._name)
        if self._session.hang:
            await asyncio.Event().wait()
        await self._session.release.wait()
        self._session.completed.append(self._name)
        return self


def _named_event(name: str) -> AutoHealEvent:
    event = _make_event("restart")
    event.container_name = name
    return event


async def _started_manager(monkeypatch, isolated_config_manager, session: _GatedSession):
    monkeypatch.setattr(
        "app.notifications.notification_manager.aiohttp.ClientSession",
        lambda *args, **kwargs: session,
    )
    _configure_webhook(isolated_config_manager)
    instance = NotificationManager()
    await instance.start()
    return instance


async def _wait_until(predicate) -> None:
    for _ in range(200):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


class _HungHostSession(_GatedSession):
    """Sends to a host starting with "hung" wait for `release`; other hosts answer at once.

    `started` and `completed` hold ``"<host> <container name>"``.
    """

    @override
    def post(self, url, **kwargs) -> _FakeResponse:
        host = urlsplit(url).hostname or ""
        name = f"{host} {kwargs['json']['event']['container_name']}"
        if host.startswith("hung"):
            return _GatedResponse(self, name)
        self.completed.append(name)
        return _FakeResponse()


def _webhook(name: str, host: str) -> NotificationService:
    return NotificationService(name=name, type="webhook", url=f"https://{host}/")


def _set_services(isolated_config_manager, *services: NotificationService) -> None:
    config = isolated_config_manager.get_config()
    config.notifications.services = list(services)
    isolated_config_manager.update_config(config)


@pytest_asyncio.fixture
async def hung_and_ok(monkeypatch, isolated_config_manager):
    """A started manager with one hung and one working service, and its session."""
    session = _HungHostSession()
    instance = await _started_manager(monkeypatch, isolated_config_manager, session)
    monkeypatch.setattr(instance, "SHUTDOWN_DRAIN_TIMEOUT_SECONDS", 0.1)
    _set_services(isolated_config_manager, _webhook("hung", "hung"), _webhook("ok", "ok"))
    yield instance, session
    await instance.stop()


@pytest.mark.asyncio
async def test_hung_service_does_not_delay_others_and_each_keeps_its_order(hung_and_ok):
    """A service that never answers holds up only its own events (#538)."""
    instance, session = hung_and_ok
    for name in ("1", "2", "3"):
        await instance.send_event_notification(_named_event(name))

    await _wait_until(lambda: len(session.completed) == 3)
    assert session.completed == ["ok 1", "ok 2", "ok 3"]
    assert session.started == ["hung 1"]  # one send at a time
    assert {task.get_name() for task in instance._lane_tasks} == {"notification-lane"}

    session.release.set()
    await _wait_until(lambda: not instance._lanes)
    assert session.completed[3:] == ["hung 1", "hung 2", "hung 3"]


@pytest.mark.asyncio
async def test_stop_counts_only_the_hung_service_and_restart_works(caplog, hung_and_ok):
    instance, session = hung_and_ok
    for name in ("1", "2", "3"):
        await instance.send_event_notification(_named_event(name))
    with caplog.at_level(logging.WARNING):
        await asyncio.wait_for(instance.stop(), timeout=5)

    assert session.completed == ["ok 1", "ok 2", "ok 3"]
    assert "stopped with 3 undelivered notification(s) dropped" in caplog.text

    session.release.set()
    await instance.start()
    await instance.send_event_notification(_named_event("4"))
    await _wait_until(lambda: len(session.completed) == 5)
    assert sorted(session.completed[3:]) == ["hung 4", "ok 4"]


@pytest.mark.parametrize(
    ("services", "expected"),
    [
        ([], []),
        ([_webhook("hung", "hung").model_copy(update={"enabled": False})], []),
        ([_webhook("hung", "moved")], ["moved 2"]),
    ],
    ids=["removed", "disabled", "changed"],
)
@pytest.mark.asyncio
async def test_waiting_events_follow_service_changes(
    isolated_config_manager, hung_and_ok, services, expected
):
    instance, session = hung_and_ok
    _set_services(isolated_config_manager, _webhook("hung", "hung"))
    await instance.send_event_notification(_named_event("1"))
    await instance.send_event_notification(_named_event("2"))
    await _wait_until(lambda: session.started)

    _set_services(isolated_config_manager, *services)
    session.release.set()
    await _wait_until(lambda: not instance._lanes)

    assert session.completed == ["hung 1", *expected]


@pytest.mark.asyncio
async def test_service_added_while_another_is_hung_gets_new_events(
    isolated_config_manager, hung_and_ok
):
    instance, session = hung_and_ok
    _set_services(isolated_config_manager, _webhook("hung", "hung"))
    await instance.send_event_notification(_named_event("1"))
    await _wait_until(lambda: session.started)

    # Two services that share a name each get the event once
    added = [_webhook("new", "new-a"), _webhook("new", "new-b")]
    _set_services(isolated_config_manager, _webhook("hung", "hung"), *added)
    await instance.send_event_notification(_named_event("2"))
    await _wait_until(lambda: len(session.completed) == 2)

    assert session.completed == ["new-a 2", "new-b 2"]


@pytest.mark.asyncio
async def test_full_lane_drops_the_oldest_waiting_event(caplog, monkeypatch, hung_and_ok):
    instance, session = hung_and_ok
    monkeypatch.setattr(instance, "MAX_PENDING_PER_SERVICE", 3)
    with caplog.at_level(logging.WARNING):
        for name in ("1", "2", "3"):
            await instance.send_event_notification(_named_event(name))
        await _wait_until(lambda: len(session.completed) == 3)
        assert "Too many" not in caplog.text
        await instance.send_event_notification(_named_event("4"))
        await _wait_until(lambda: len(session.completed) == 4)

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings == ["Too many notifications waiting for 'hung'; dropped the oldest one"]
    session.release.set()
    await _wait_until(lambda: not instance._lanes)
    # "1" was already being sent, so "2" was the oldest one waiting
    assert session.completed[4:] == ["hung 1", "hung 3", "hung 4"]


@pytest.mark.asyncio
async def test_burst_starts_sending_the_first_event_before_adding_more(
    monkeypatch, isolated_config_manager, manager
):
    """A full lane keeps its first event, so that one must really be in progress by then."""
    _configure_webhook(isolated_config_manager)

    async def hang(*_args):
        await asyncio.Event().wait()

    process_notification = AsyncMock(side_effect=hang)
    monkeypatch.setattr(manager, "_process_notification", process_notification)
    started_before_dispatch: list[int] = []
    real_dispatch = manager._dispatch

    def recording_dispatch(event):
        started_before_dispatch.append(process_notification.call_count)
        real_dispatch(event)

    monkeypatch.setattr(manager, "_dispatch", recording_dispatch)
    for name in ("1", "2", "3"):
        await manager._notification_queue.put(_named_event(name))
    manager._notification_queue.shutdown()

    await asyncio.wait_for(manager._notification_worker(manager._notification_queue), timeout=5)
    for task in manager._lane_tasks:
        task.cancel()

    assert started_before_dispatch == [0, 1, 1]


@pytest.mark.asyncio
async def test_stop_delivers_notifications_queued_before_stop(
    caplog, monkeypatch, isolated_config_manager
):
    """Events queued but not yet picked up by the worker are sent, in order."""
    session = _GatedSession()
    session.release.set()
    instance = await _started_manager(monkeypatch, isolated_config_manager, session)

    await instance.send_event_notification(_named_event("first"))
    await instance.send_event_notification(_named_event("second"))
    with caplog.at_level(logging.WARNING):
        await instance.stop()

    assert session.completed == ["first", "second"]
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert instance._notification_queue.empty()
    assert session.closed is True
    assert instance._session is None


@pytest.mark.asyncio
async def test_stop_lets_in_flight_notification_finish(monkeypatch, isolated_config_manager):
    """A notification being sent when stop() is called is not cancelled mid-send."""
    session = _GatedSession()
    instance = await _started_manager(monkeypatch, isolated_config_manager, session)

    await instance.send_event_notification(_named_event("in-flight"))
    await _wait_until(lambda: session.started)

    stop_task = asyncio.create_task(instance.stop())
    await asyncio.sleep(0.05)
    assert not stop_task.done()
    assert session.closed is False

    session.release.set()
    await asyncio.wait_for(stop_task, timeout=5)

    assert session.completed == ["in-flight"]
    assert session.closed is True


@pytest.mark.asyncio
async def test_send_event_notification_after_stop_is_dropped_and_logged(
    caplog, monkeypatch, isolated_config_manager
):
    session = _GatedSession()
    session.release.set()
    instance = await _started_manager(monkeypatch, isolated_config_manager, session)
    await instance.stop()

    with caplog.at_level(logging.WARNING):
        await instance.send_event_notification(_named_event("late"))

    assert instance._notification_queue.empty()
    assert any(
        r.levelno == logging.WARNING and "stopped" in r.message and "restart" in r.message
        for r in caplog.records
    )


@pytest.mark.asyncio
async def test_send_event_notification_during_drain_is_dropped_and_logged(
    caplog, monkeypatch, isolated_config_manager
):
    """An event arriving while stop() is still draining is refused, not queued."""
    session = _GatedSession()
    instance = await _started_manager(monkeypatch, isolated_config_manager, session)

    await instance.send_event_notification(_named_event("in-flight"))
    await _wait_until(lambda: session.started)

    stop_task = asyncio.create_task(instance.stop())
    # stop() shuts the queue before its first await
    await _wait_until(lambda: instance._queue_shutdown)
    assert not stop_task.done()

    with caplog.at_level(logging.WARNING):
        await instance.send_event_notification(_named_event("during-drain"))

    assert instance._notification_queue.empty()
    assert any(
        r.levelno == logging.WARNING
        and r.getMessage()
        == "Notification manager is stopped; dropping notification for event: restart"
        for r in caplog.records
    )

    session.release.set()
    await asyncio.wait_for(stop_task, timeout=5)

    await instance.start()
    await instance.send_event_notification(_named_event("after-restart"))
    await asyncio.wait_for(instance.stop(), timeout=5)

    assert session.completed == ["in-flight", "after-restart"]


@pytest.mark.asyncio
async def test_stop_drain_is_bounded_and_logs_dropped_count(
    caplog, monkeypatch, isolated_config_manager
):
    """An unreachable provider cannot hold shutdown open; the loss is logged."""
    session = _GatedSession(hang=True)
    instance = await _started_manager(monkeypatch, isolated_config_manager, session)
    monkeypatch.setattr(instance, "SHUTDOWN_DRAIN_TIMEOUT_SECONDS", 0.1)

    await instance.send_event_notification(_named_event("stuck"))
    await _wait_until(lambda: session.started)
    await instance.send_event_notification(_named_event("queued-1"))
    await instance.send_event_notification(_named_event("queued-2"))

    with caplog.at_level(logging.WARNING):
        await asyncio.wait_for(instance.stop(), timeout=5)

    assert session.completed == []
    assert session.closed is True
    assert instance._session is None
    assert instance._worker_task is not None
    assert instance._worker_task.done()
    assert instance._notification_queue.empty()
    assert any(
        r.levelno == logging.WARNING
        and r.getMessage()
        == "Notification manager stopped with 3 undelivered notification(s) dropped"
        for r in caplog.records
    )


@pytest.mark.asyncio
async def test_stop_counts_and_discards_events_the_worker_has_not_handed_out(
    caplog, monkeypatch, isolated_config_manager
):
    """Events can still be in the main queue when the worker is backing off after an error."""
    instance = await _started_manager(monkeypatch, isolated_config_manager, _GatedSession())
    monkeypatch.setattr(instance, "SHUTDOWN_DRAIN_TIMEOUT_SECONDS", 0.1)
    fast_sleep = asyncio.sleep

    async def sleep_holding_the_back_off(delay):
        await (asyncio.Event().wait() if delay == 1 else fast_sleep(delay))

    monkeypatch.setattr(asyncio, "sleep", sleep_holding_the_back_off)
    dispatch = MagicMock(side_effect=RuntimeError("boom"))
    monkeypatch.setattr(instance, "_dispatch", dispatch)
    for name in ("fails", "waiting-1", "waiting-2"):
        await instance.send_event_notification(_named_event(name))
    await _wait_until(lambda: dispatch.called)

    with caplog.at_level(logging.WARNING):
        await asyncio.wait_for(instance.stop(), timeout=5)

    assert dispatch.call_count == 1
    assert "stopped with 2 undelivered notification(s) dropped" in caplog.text
    assert instance._notification_queue.empty()


@pytest.mark.asyncio
async def test_sends_time_out_after_30_seconds(monkeypatch):
    """The limit on how long a hung service holds up its own next event."""
    session_class = MagicMock(return_value=_FakeAiohttpSession())
    monkeypatch.setattr(
        "app.notifications.notification_manager.aiohttp.ClientSession", session_class
    )
    instance = NotificationManager()
    await instance.start()
    await instance.stop()

    assert session_class.call_args.kwargs["timeout"].total == 30


@pytest.mark.asyncio
async def test_events_dropped_by_timed_out_stop_are_not_sent_after_restart(
    monkeypatch, isolated_config_manager
):
    """Events reported as dropped must really be dropped, not delivered on a later start()."""
    session = _GatedSession(hang=True)
    instance = await _started_manager(monkeypatch, isolated_config_manager, session)
    monkeypatch.setattr(instance, "SHUTDOWN_DRAIN_TIMEOUT_SECONDS", 0.1)

    await instance.send_event_notification(_named_event("stuck"))
    await _wait_until(lambda: session.started)
    await instance.send_event_notification(_named_event("stale"))
    await asyncio.wait_for(instance.stop(), timeout=5)

    session.hang = False
    session.release.set()
    await instance.start()
    await asyncio.wait_for(instance.stop(), timeout=5)

    assert session.completed == []


@pytest.mark.asyncio
async def test_cancelled_stop_still_releases_worker_and_session(
    monkeypatch, isolated_config_manager
):
    """Cancelling stop() while it drains must not leak the worker or the HTTP session."""
    session = _GatedSession(hang=True)
    instance = await _started_manager(monkeypatch, isolated_config_manager, session)

    await instance.send_event_notification(_named_event("stuck"))
    await _wait_until(lambda: session.started)

    stop_task = asyncio.create_task(instance.stop())
    await asyncio.sleep(0.05)
    stop_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stop_task

    assert instance._running is False
    assert instance._worker_task is not None
    assert instance._worker_task.done()
    assert instance._lanes == {}
    assert not [t for t in asyncio.all_tasks() if t.get_name() == "notification-lane"]
    assert session.closed is True
    assert instance._session is None


@pytest.mark.asyncio
async def test_stop_cancelled_while_awaiting_the_worker_propagates_cancellation():
    """stop() must not swallow its own cancellation while the worker unwinds (#286),
    and must still release the HTTP session."""
    instance = NotificationManager()
    instance._running = True
    session = _GatedSession()
    instance._session = session

    async def slow_to_unwind():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await asyncio.sleep(0.3)
            raise

    instance._worker_task = asyncio.create_task(slow_to_unwind())
    await asyncio.sleep(0)

    stop_task = asyncio.create_task(instance.stop())
    await asyncio.sleep(0.05)
    assert not stop_task.done()
    stop_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await stop_task
    assert instance._running is False
    assert session.closed is True
    assert instance._session is None
    await asyncio.wait({instance._worker_task})


@pytest.mark.asyncio
async def test_event_sent_before_first_start_is_delivered_after_start(
    monkeypatch, isolated_config_manager
):
    """The API can queue an event before start(); start() must keep it."""
    session = _GatedSession()
    session.release.set()
    monkeypatch.setattr(
        "app.notifications.notification_manager.aiohttp.ClientSession",
        lambda *args, **kwargs: session,
    )
    _configure_webhook(isolated_config_manager)
    instance = NotificationManager()

    await instance.send_event_notification(_named_event("before-start"))
    await instance.start()
    await _wait_until(lambda: session.completed)
    await asyncio.wait_for(instance.stop(), timeout=5)

    assert session.completed == ["before-start"]


@pytest.mark.asyncio
async def test_restart_uses_a_fresh_queue_and_the_old_worker_is_gone(
    monkeypatch, isolated_config_manager
):
    """A shut-down queue cannot be reopened, so start() after stop() replaces it."""
    session = _GatedSession()
    session.release.set()
    instance = await _started_manager(monkeypatch, isolated_config_manager, session)
    first_queue = instance._notification_queue
    first_worker = instance._worker_task

    await asyncio.wait_for(instance.stop(), timeout=5)
    assert first_worker is not None
    assert first_worker.done()

    await instance.start()
    assert instance._notification_queue is not first_queue

    await instance.send_event_notification(_named_event("after-restart"))
    await _wait_until(lambda: session.completed)
    await asyncio.wait_for(instance.stop(), timeout=5)

    assert session.completed == ["after-restart"]


@pytest.mark.asyncio
async def test_queue_shutdown_flag_tracks_start_stop_and_restart(
    monkeypatch, isolated_config_manager
):
    """The flag is False while the queue is open, True once stop() shut it down,
    and False again after a restart gave the manager a new queue."""
    session = _GatedSession()
    session.release.set()
    instance = await _started_manager(monkeypatch, isolated_config_manager, session)
    assert instance._queue_shutdown is False

    await asyncio.wait_for(instance.stop(), timeout=5)
    assert instance._queue_shutdown is True

    await instance.start()
    assert instance._queue_shutdown is False
    await asyncio.wait_for(instance.stop(), timeout=5)


@pytest.mark.asyncio
async def test_worker_backs_off_one_second_after_a_failure_once_the_item_is_done(
    monkeypatch, manager
):
    """A failed notification is marked done first, then the worker waits 1 s, once.
    The worker keeps going and delivers the next event."""
    sleeps: list[float] = []
    real_sleep = asyncio.sleep
    queue = manager._notification_queue

    async def recording_sleep(delay, *args):
        if delay == 1:
            sleeps.append(delay)
            # join() returns during the back-off only if the failed item was marked done first
            await asyncio.wait_for(queue.join(), timeout=1)
            await queue.put(_named_event("second"))
            queue.shutdown()
        await real_sleep(0)

    monkeypatch.setattr("app.notifications.notification_manager.asyncio.sleep", recording_sleep)

    processed: list[str] = []

    def flaky_dispatch(event):
        processed.append(event.container_name)
        if len(processed) == 1:
            raise RuntimeError("boom")

    monkeypatch.setattr(manager, "_dispatch", flaky_dispatch)

    await queue.put(_named_event("first"))
    await asyncio.wait_for(manager._notification_worker(queue), timeout=5)

    assert processed == ["first", "second"]
    assert sleeps == [1]
    assert queue.empty()


@pytest.mark.asyncio
async def test_start_after_stop_without_a_worker_gets_a_working_queue(
    monkeypatch, isolated_config_manager
):
    """stop() shuts the queue even when no worker was ever created; start() must replace it."""
    session = _GatedSession()
    session.release.set()
    monkeypatch.setattr(
        "app.notifications.notification_manager.aiohttp.ClientSession",
        lambda *args, **kwargs: session,
    )
    _configure_webhook(isolated_config_manager)
    instance = NotificationManager()
    instance._running = True
    assert instance._worker_task is None

    await asyncio.wait_for(instance.stop(), timeout=5)
    await instance.start()
    await instance.send_event_notification(_named_event("after-restart"))
    await _wait_until(lambda: session.completed)
    await asyncio.wait_for(instance.stop(), timeout=5)

    assert session.completed == ["after-restart"]


@pytest.mark.asyncio
async def test_stop_with_nothing_queued_reports_no_dropped_notifications(
    caplog, monkeypatch, isolated_config_manager
):
    """A manager that never sent anything stops quietly, without a false drop warning."""
    session = _GatedSession()
    instance = await _started_manager(monkeypatch, isolated_config_manager, session)

    with caplog.at_level(logging.WARNING):
        await asyncio.wait_for(instance.stop(), timeout=5)

    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.asyncio
async def test_stop_tolerates_running_manager_without_worker_or_session():
    """A partially started manager (no worker/session yet) can still be stopped."""
    instance = NotificationManager()
    instance._running = True

    await asyncio.wait_for(instance.stop(), timeout=5)

    assert instance._running is False
    assert instance._session is None


@pytest.mark.asyncio
async def test_manager_accepts_notifications_again_after_restart(
    monkeypatch, isolated_config_manager
):
    session = _GatedSession()
    session.release.set()
    instance = await _started_manager(monkeypatch, isolated_config_manager, session)
    await instance.stop()

    await instance.start()
    await instance.send_event_notification(_named_event("after-restart"))
    await instance.stop()

    assert session.completed == ["after-restart"]


@pytest.mark.asyncio
async def test_start_when_already_running_is_a_noop(monkeypatch, isolated_config_manager):
    monkeypatch.setattr(
        "app.notifications.notification_manager.aiohttp.ClientSession",
        _FakeAiohttpSession,
    )

    instance = NotificationManager()
    await instance.start()
    session_first = instance._session
    task_first = instance._worker_task

    await instance.start()

    assert instance._session is session_first
    assert instance._worker_task is task_first

    await instance.stop()


@pytest.mark.asyncio
async def test_stop_when_not_running_is_a_noop():
    instance = NotificationManager()

    await instance.stop()

    assert instance._running is False
    assert instance._session is None


# ---------------------------------------------------------------------------
# Gap-fill: missing credentials, HTTP failures and request exceptions for
# providers not already covered above (webhook 4xx/5xx + exception, telegram
# missing-config, and every provider's payload/priority shape already have
# dedicated tests further up this file).
# ---------------------------------------------------------------------------


def _service_missing_webhook_url():
    return NotificationService(name="Webhook", type="webhook", enabled=True)


def _service_missing_discord_url():
    return NotificationService(name="Discord", type="discord", enabled=True)


def _service_missing_slack_url():
    return NotificationService(name="Slack", type="slack", enabled=True)


def _service_missing_ntfy_topic():
    return NotificationService(name="Ntfy", type="ntfy", enabled=True)


def _service_missing_gotify_credentials():
    return NotificationService(name="Gotify", type="gotify", enabled=True)


def _service_missing_pushover_credentials():
    return NotificationService(name="Pushover", type="pushover", enabled=True)


@pytest.mark.parametrize(
    ("service_factory", "expected_warning"),
    [
        (_service_missing_webhook_url, "Webhook URL not configured"),
        (_service_missing_discord_url, "Discord webhook URL not configured"),
        (_service_missing_slack_url, "Slack webhook URL not configured"),
        (_service_missing_ntfy_topic, "Ntfy topic not configured"),
        (
            _service_missing_gotify_credentials,
            "Gotify server URL or app token not configured",
        ),
        (
            _service_missing_pushover_credentials,
            "Pushover user key or API token not configured",
        ),
    ],
)
@pytest.mark.asyncio
async def test_missing_credentials_skip_request_without_calling_session(
    caplog, isolated_config_manager, manager, service_factory, expected_warning
):
    """Each provider must bail out before touching the HTTP session."""
    _configure_service(isolated_config_manager, service_factory())

    with caplog.at_level(logging.WARNING):
        await manager._process_notification(_make_event("restart"))

    assert fake_session(manager).calls == []
    assert any(expected_warning in r.message for r in caplog.records)


def _service_discord():
    return NotificationService(
        name="Discord",
        type="discord",
        enabled=True,
        url="https://example.invalid/discord",
    )


def _service_slack():
    return NotificationService(
        name="Slack", type="slack", enabled=True, url="https://example.invalid/slack"
    )


def _service_telegram():
    return NotificationService(
        name="Telegram",
        type="telegram",
        enabled=True,
        bot_token="abc123",
        chat_id="999",
    )


def _service_ntfy():
    return NotificationService(name="Ntfy", type="ntfy", enabled=True, topic="alerts")


def _service_gotify():
    return NotificationService(
        name="Gotify",
        type="gotify",
        enabled=True,
        server_url="https://gotify.example.invalid",
        app_token="tok123",
    )


def _service_pushover():
    return NotificationService(
        name="Pushover",
        type="pushover",
        enabled=True,
        user_key="userkey",
        api_token="apitoken",
    )


@pytest.mark.parametrize(
    ("service_factory", "expected_log"),
    [
        (_service_discord, "Discord webhook failed with status 500"),
        (_service_slack, "Slack webhook failed with status 500"),
        (_service_telegram, "Telegram API failed with status 500"),
        (_service_ntfy, "Ntfy failed with status 500"),
        (_service_gotify, "Gotify failed with status 500"),
        (_service_pushover, "Pushover failed with status 500"),
    ],
)
@pytest.mark.asyncio
async def test_http_error_status_is_logged_not_raised(
    caplog, isolated_config_manager, manager, service_factory, expected_log
):
    """A 5xx response must be logged, not propagated to the caller."""
    manager._session = _FakeSession(status=500)
    _configure_service(isolated_config_manager, service_factory())

    with caplog.at_level(logging.ERROR):
        await manager._process_notification(_make_event("restart"))

    assert any(expected_log in r.message for r in caplog.records)


@pytest.mark.parametrize(
    ("service_factory", "expected_log"),
    [
        (_service_discord, "Failed to send Discord notification"),
        (_service_slack, "Failed to send Slack notification"),
        (_service_telegram, "Failed to send Telegram notification"),
        (_service_ntfy, "Failed to send Ntfy notification"),
        (_service_gotify, "Failed to send Gotify notification"),
        (_service_pushover, "Failed to send Pushover notification"),
    ],
)
@pytest.mark.asyncio
async def test_request_exception_is_caught_and_logged(
    caplog, isolated_config_manager, manager, service_factory, expected_log
):
    """A raised connection error must be caught and logged per provider."""

    class _RaisingSession:
        def post(self, *args, **kwargs):
            raise ConnectionError("network unreachable")

    manager._session = _RaisingSession()
    _configure_service(isolated_config_manager, service_factory())

    with caplog.at_level(logging.ERROR):
        await manager._process_notification(_make_event("restart"))

    assert any(expected_log in r.message for r in caplog.records)


@pytest.mark.parametrize(
    "service_factory",
    [
        lambda: NotificationService(
            name="svc", type="webhook", enabled=True, url="https://example.invalid/hook"
        ),
        _service_discord,
        _service_slack,
        _service_telegram,
        _service_ntfy,
        _service_gotify,
        _service_pushover,
    ],
)
@pytest.mark.asyncio
async def test_sender_exception_text_is_not_logged_or_returned(caplog, manager, service_factory):
    """A request error can embed the URL or token, so only its type may reach logs or results."""

    class _RaisingSession:
        def post(self, *args, **kwargs):
            raise ConnectionError("cannot reach https://example.invalid/SECRET-TOKEN-123")

    manager._session = _RaisingSession()

    with caplog.at_level(logging.DEBUG):
        result = await manager.send_test(service_factory())

    assert result["success"] is False
    assert "SECRET-TOKEN-123" not in caplog.text
    assert "SECRET-TOKEN-123" not in result["message"]
    assert "ConnectionError" in caplog.text


@pytest.mark.asyncio
async def test_send_webhook_includes_priority_and_custom_headers(
    isolated_config_manager, manager: NotificationManager
):
    """Webhook is the only provider whose payload carries a raw priority value
    and supports arbitrary custom headers; neither is exercised elsewhere."""
    _configure_service(
        isolated_config_manager,
        NotificationService(
            name="Webhook",
            type="webhook",
            enabled=True,
            url="https://example.invalid/webhook",
            headers={"X-Api-Key": "secret123"},
        ),
    )

    await manager._process_notification(_make_event("quarantine"))

    call = fake_session(manager).calls[0]
    assert call["json"]["priority"] == "high"
    assert call["headers"]["X-Api-Key"] == "secret123"
    assert call["headers"]["Content-Type"] == "application/json"


class _StartBarrier:
    """Releases every waiter only once `count` providers have started
    sending. A sequential implementation would await one provider to
    completion before starting the next, so the second provider would never
    reach the barrier and every waiter would hang forever; only genuine
    concurrent execution (e.g. via asyncio.gather) lets all of them arrive
    and proceed."""

    def __init__(self, count: int):
        self._count = count
        self._arrived = 0
        self._event = asyncio.Event()

    async def wait_for_all(self) -> None:
        self._arrived += 1
        if self._arrived >= self._count:
            self._event.set()
        await self._event.wait()


class _BarrierResponse:
    def __init__(self, barrier: _StartBarrier, *, fail: bool, status: int = 200):
        self._barrier = barrier
        self._fail = fail
        self.status = status

    async def text(self) -> str:
        return ""

    async def __aenter__(self):
        await self._barrier.wait_for_all()
        if self._fail:
            raise ConnectionError("network unreachable")
        return self

    async def __aexit__(self, *exc_info):
        return False


class _PerUrlBarrierSession:
    """Fake session where behaviour depends on the target URL, so one
    provider can fail while another succeeds in the same notification run.
    Each response only resolves once every provider has started sending,
    which proves they run concurrently rather than one after another."""

    def __init__(self, failing_url: str, barrier: _StartBarrier):
        self._failing_url = failing_url
        self._barrier = barrier
        self.calls: list[dict[str, Any]] = []

    def post(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        return _BarrierResponse(self._barrier, fail=(url == self._failing_url))


@pytest.mark.asyncio
async def test_one_provider_failure_does_not_block_other_notifications(
    caplog, isolated_config_manager, manager
):
    """A single failing service must not stop sibling services in the same
    notification batch (they run concurrently via asyncio.gather).

    Both fake responses only resolve once both providers have started
    sending (see `_StartBarrier`), so this test would hang and time out
    under a sequential implementation that awaits one provider before
    starting the next -- it only passes when the providers genuinely run
    concurrently.
    """
    failing_url = "https://example.invalid/webhook"
    working_url = "https://example.invalid/discord"
    barrier = _StartBarrier(count=2)
    session = _PerUrlBarrierSession(failing_url=failing_url, barrier=barrier)
    manager._session = session

    config = isolated_config_manager.get_config()
    config.notifications.enabled = True
    config.notifications.services = [
        NotificationService(name="Webhook", type="webhook", enabled=True, url=failing_url),
        NotificationService(name="Discord", type="discord", enabled=True, url=working_url),
    ]
    isolated_config_manager.update_config(config)

    with caplog.at_level(logging.ERROR):
        await asyncio.wait_for(manager._process_notification(_make_event("restart")), timeout=2)

    called_urls = {call["url"] for call in session.calls}
    assert called_urls == {failing_url, working_url}
    assert any("Failed to send webhook notification" in r.message for r in caplog.records)


class _RaisingSession:
    def post(self, *args, **kwargs):
        raise ConnectionError("network unreachable")

    async def close(self) -> None:
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize("label", list(_SERVICES_BY_LABEL))
async def test_test_notification_reports_success_for_each_provider(
    label, isolated_config_manager, manager: NotificationManager
):
    _configure_service(isolated_config_manager, _SERVICES_BY_LABEL[label])

    result = await manager.test_notification("svc")

    assert result == {"success": True, "message": "Test notification sent successfully"}


@pytest.mark.asyncio
@pytest.mark.parametrize("label", list(_SERVICES_BY_LABEL))
async def test_test_notification_reports_failure_on_http_error_status(
    label, isolated_config_manager, manager: NotificationManager
):
    manager._session = _FakeSession(status=500)
    _configure_service(isolated_config_manager, _SERVICES_BY_LABEL[label])

    result = await manager.test_notification("svc")

    assert result["success"] is False
    assert "failed:" in result["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("label", list(_SERVICES_BY_LABEL))
async def test_test_notification_reports_failure_when_request_raises(
    label, isolated_config_manager, manager: NotificationManager
):
    manager._session = _RaisingSession()
    _configure_service(isolated_config_manager, _SERVICES_BY_LABEL[label])

    result = await manager.test_notification("svc")

    assert result["success"] is False
    assert "failed:" in result["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("label", list(_SERVICES_BY_LABEL))
async def test_test_notification_reports_failure_when_no_session_is_active(
    label, isolated_config_manager
):
    unstarted = NotificationManager()
    assert unstarted._session is None
    _configure_service(isolated_config_manager, _SERVICES_BY_LABEL[label])

    result = await unstarted.test_notification("svc")

    assert result["success"] is False
    assert "failed:" in result["message"]


@pytest.mark.asyncio
async def test_test_notification_reports_failure_when_service_is_not_configured(
    isolated_config_manager, manager: NotificationManager
):
    _configure_service(
        isolated_config_manager,
        NotificationService(name="svc", type="webhook", enabled=True, url=""),
    )

    result = await manager.test_notification("svc")

    assert result["success"] is False
    assert "failed:" in result["message"]
    assert fake_session(manager).calls == []


@pytest.mark.asyncio
async def test_send_telegram_ok_false_with_http_200_is_failure_and_does_not_log_description(
    caplog, isolated_config_manager, manager: NotificationManager
):
    class _TelegramRejectedResponse(_FakeResponse):
        @override
        async def json(self, content_type=None) -> Any:
            return {"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}

    class _TelegramRejectedSession(_FakeSession):
        @override
        def post(self, url, **kwargs):
            self.calls.append({"url": url, **kwargs})
            return _TelegramRejectedResponse(200)

    manager._session = _TelegramRejectedSession()
    _configure_service(isolated_config_manager, _SERVICES_BY_LABEL["Telegram"])
    service = _SERVICES_BY_LABEL["Telegram"]

    with caplog.at_level(logging.ERROR):
        delivered = await manager._send_telegram(
            service, "title", "message", _make_event("restart"), NotificationPriority.NORMAL
        )

    assert delivered is False
    assert "chat not found" not in caplog.text
    assert "did not confirm notification" in caplog.text


async def _send_via(manager: NotificationManager, label: str) -> bool:
    """Call the provider's sender directly with a minimal event."""
    sender = getattr(manager, f"_send_{label.lower()}")
    return await sender(
        _SERVICES_BY_LABEL[label],
        "title",
        "message",
        _make_event("restart"),
        NotificationPriority.NORMAL,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "expected_log"),
    [
        (ValueError("not JSON"), "ok=true missing"),
        ({}, "ok=true missing"),
        ({"description": "no acknowledgement"}, "ok=true missing"),
        ({"ok": None}, "ok=true missing"),
        ({"ok": "true"}, "ok=true missing"),
        ({"ok": 1}, "ok=true missing"),
        ({"ok": False, "description": "Bad Request: chat not found"}, "ok=true missing"),
        ([], "ok=true missing"),
        ("ok", "ok=true missing"),
        (None, "ok=true missing"),
    ],
)
async def test_send_telegram_unconfirmed_http_200_is_failure_and_logged(
    body, expected_log, caplog, manager: NotificationManager
):
    manager._session = _FakeSession(body=body)

    with caplog.at_level(logging.ERROR):
        delivered = await _send_via(manager, "Telegram")

    assert delivered is False
    assert any(expected_log in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_send_telegram_ok_true_is_success(manager: NotificationManager):
    manager._session = _FakeSession(body={"ok": True, "result": {"message_id": 1}})

    assert await _send_via(manager, "Telegram") is True


@pytest.mark.asyncio
async def test_send_telegram_redirect_status_is_failure(manager: NotificationManager):
    manager._session = _FakeSession(status=302)

    assert await _send_via(manager, "Telegram") is False
    assert fake_session(manager).calls[0]["allow_redirects"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["Discord", "Slack"])
@pytest.mark.parametrize("status", [200, 204])
async def test_discord_and_slack_2xx_is_success_without_following_redirects(
    label, status, manager: NotificationManager
):
    manager._session = _FakeSession(status=status)

    assert await _send_via(manager, label) is True
    assert fake_session(manager).calls[0]["allow_redirects"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["Discord", "Slack"])
@pytest.mark.parametrize("status", [301, 302, 307, 400, 500])
async def test_discord_and_slack_non_2xx_is_failure(
    label, status, caplog, manager: NotificationManager
):
    manager._session = _FakeSession(status=status)

    with caplog.at_level(logging.ERROR):
        delivered = await _send_via(manager, label)

    assert delivered is False
    assert any(f"failed with status {status}" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["Gotify", "Ntfy"])
async def test_gotify_and_ntfy_follow_redirects_that_stay_a_post(
    label, manager: NotificationManager
):
    # A 307/308 behind a reverse proxy keeps the method, so the final request is still a POST.
    manager._session = _FakeSession(status=200, method="POST")

    assert await _send_via(manager, label) is True
    assert "allow_redirects" not in fake_session(manager).calls[0]


@pytest.mark.asyncio
async def test_ntfy_redirect_that_became_a_get_is_failure(caplog, manager: NotificationManager):
    # aiohttp turns a redirected 301/302/303 POST into a GET; a 200 from it is not delivery.
    manager._session = _FakeSession(status=200, method="GET")

    with caplog.at_level(logging.ERROR):
        delivered = await _send_via(manager, "Ntfy")

    assert delivered is False
    assert any("no longer a POST" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["Gotify", "Ntfy"])
@pytest.mark.parametrize("status", [302, 304, 400, 500])
async def test_gotify_and_ntfy_non_2xx_is_failure(
    label, status, caplog, manager: NotificationManager
):
    manager._session = _FakeSession(status=status)

    with caplog.at_level(logging.ERROR):
        delivered = await _send_via(manager, label)

    assert delivered is False
    assert any(f"failed with status {status}" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_send_pushover_status_zero_with_http_200_is_failure(
    caplog, isolated_config_manager, manager: NotificationManager
):
    class _PushoverRejectedResponse(_FakeResponse):
        @override
        async def json(self, content_type=None) -> Any:
            return {"status": 0, "errors": ["user identifier is invalid"]}

    class _PushoverRejectedSession(_FakeSession):
        @override
        def post(self, url, **kwargs):
            self.calls.append({"url": url, **kwargs})
            return _PushoverRejectedResponse(200)

    manager._session = _PushoverRejectedSession()
    service = _SERVICES_BY_LABEL["Pushover"]
    _configure_service(isolated_config_manager, service)

    with caplog.at_level(logging.ERROR):
        delivered = await manager._send_pushover(
            service, "title", "message", _make_event("restart"), NotificationPriority.NORMAL
        )

    assert delivered is False
    assert "user identifier is invalid" not in caplog.text
    assert "did not accept notification" in caplog.text


@pytest.mark.asyncio
async def test_send_pushover_non_json_body_with_http_200_is_failure(
    isolated_config_manager, manager: NotificationManager
):
    class _PushoverHtmlResponse(_FakeResponse):
        @override
        async def json(self, content_type=None) -> Any:
            raise ValueError("not json")

    class _PushoverHtmlSession(_FakeSession):
        @override
        def post(self, url, **kwargs):
            self.calls.append({"url": url, **kwargs})
            return _PushoverHtmlResponse(200)

    manager._session = _PushoverHtmlSession()
    service = _SERVICES_BY_LABEL["Pushover"]
    _configure_service(isolated_config_manager, service)

    delivered = await manager._send_pushover(
        service, "title", "message", _make_event("restart"), NotificationPriority.NORMAL
    )

    assert delivered is False


@pytest.mark.asyncio
async def test_send_webhook_redirect_is_failure_and_not_followed(
    isolated_config_manager, manager: NotificationManager
):
    manager._session = _FakeSession(status=302)
    service = _SERVICES_BY_LABEL["webhook"]
    _configure_service(isolated_config_manager, service)

    delivered = await manager._send_webhook(
        service, "title", "message", _make_event("restart"), NotificationPriority.NORMAL
    )

    assert delivered is False
    assert fake_session(manager).calls[0]["allow_redirects"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [301, 302, 304])
async def test_send_pushover_redirect_status_is_failure_despite_accepted_body(
    status, caplog, manager: NotificationManager
):
    manager._session = _FakeSession(status=status, body={"status": 1})

    with caplog.at_level(logging.ERROR):
        delivered = await _send_via(manager, "Pushover")

    assert delivered is False
    assert any(f"failed with status {status}" in r.getMessage() for r in caplog.records)
    assert fake_session(manager).calls[0]["allow_redirects"] is False


# --- Safe failure reasons for test notifications (issue #20) -------------------------------

_SECRET_URL = "https://hooks.example.invalid/api/webhooks/SECRET-PATH-TOKEN"
_SECRET_BODY = "BODY-SECRET-SENTINEL"

_SECRET_SERVICES = {
    "webhook": NotificationService(
        name="svc", type="webhook", enabled=True, url=_SECRET_URL, headers={"X-Key": "HDR-SECRET"}
    ),
    "discord": NotificationService(name="svc", type="discord", enabled=True, url=_SECRET_URL),
    "slack": NotificationService(name="svc", type="slack", enabled=True, url=_SECRET_URL),
    "telegram": NotificationService(
        name="svc", type="telegram", enabled=True, bot_token="BOT-SECRET-TOKEN", chat_id="1"
    ),
    "ntfy": NotificationService(
        name="svc", type="ntfy", enabled=True, topic="SECRET-TOPIC", access_token="NTFY-SECRET"
    ),
    "gotify": NotificationService(
        name="svc",
        type="gotify",
        enabled=True,
        server_url="https://gotify.example.invalid",
        app_token="GOTIFY-SECRET",
    ),
    "pushover": NotificationService(
        name="svc", type="pushover", enabled=True, api_token="PUSH-SECRET", user_key="USER-SECRET"
    ),
}
_SECRETS = (
    "SECRET-PATH-TOKEN",
    "HDR-SECRET",
    "BOT-SECRET-TOKEN",
    "SECRET-TOPIC",
    "NTFY-SECRET",
    "GOTIFY-SECRET",
    "PUSH-SECRET",
    "USER-SECRET",
    _SECRET_BODY,
)


def _assert_no_secrets(text: str) -> None:
    for secret in _SECRETS:
        assert secret not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", list(_SECRET_SERVICES))
async def test_send_test_http_failure_reports_provider_and_status_without_secrets(
    kind, caplog, manager: NotificationManager
):
    manager._session = _FakeSession(status=404, body={"message": _SECRET_BODY})
    service = _SECRET_SERVICES[kind]

    with caplog.at_level(logging.DEBUG):
        result = await manager.send_test(service)

    assert result == {
        "success": False,
        "message": f"Test notification to 'svc' failed: {kind.capitalize()} rejected the "
        "request (HTTP 404)",
    }
    _assert_no_secrets(result["message"])
    _assert_no_secrets(caplog.text)
    host = "https://api." if kind in ("telegram", "pushover") else "***"
    assert f"Test notification failed for 'svc' ({kind}): HTTP 404 from {host}" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", list(_SECRET_SERVICES))
async def test_send_test_connection_error_is_masked_in_log_and_ui(
    kind, caplog, manager: NotificationManager
):
    service = _SECRET_SERVICES[kind]
    leaked = " ".join(
        v
        for v in (
            service.url,
            service.server_url,
            service.topic,
            service.bot_token,
            service.api_token,
        )
        if v
    )

    class _ConnectFailSession:
        def post(self, *args, **kwargs):
            raise aiohttp.ClientConnectionError(f"cannot connect to host {leaked}")

        async def close(self) -> None:
            pass

    manager._session = _ConnectFailSession()

    with caplog.at_level(logging.DEBUG):
        result = await manager.send_test(service)

    assert result["message"] == (
        "Test notification to 'svc' failed: could not connect to the server"
    )
    _assert_no_secrets(caplog.text)
    assert "ClientConnectionError: cannot connect to host ***" in caplog.text


@pytest.mark.asyncio
async def test_send_test_timeout_and_unexpected_error_reasons(manager: NotificationManager):
    class _Session:
        def __init__(self, exc):
            self.exc = exc

        def post(self, *args, **kwargs):
            raise self.exc

        async def close(self) -> None:
            pass

    service = _SECRET_SERVICES["webhook"]
    manager._session = _Session(TimeoutError("took too long"))
    assert (await manager.send_test(service))["message"].endswith("the request timed out")
    manager._session = _Session(ValueError(_SECRET_URL))
    result = await manager.send_test(service)
    assert result["message"].endswith("unexpected error (ValueError)")
    _assert_no_secrets(result["message"])


@pytest.mark.asyncio
async def test_send_test_other_failure_categories(manager: NotificationManager):
    unconfigured = NotificationService(name="svc", type="webhook", enabled=True, url="")
    assert (await manager.send_test(unconfigured))["message"].endswith(
        "Webhook settings are incomplete"
    )

    manager._session = _FakeSession(method="GET")
    result = await manager.send_test(_SECRET_SERVICES["ntfy"])
    assert result["message"].endswith("Ntfy redirected the request instead of accepting it")

    manager._session = _FakeSession(body={"ok": False, "description": "x"})
    result = await manager.send_test(_SECRET_SERVICES["telegram"])
    assert result["message"].endswith("Telegram did not confirm delivery")

    result = await NotificationManager().send_test(_SECRET_SERVICES["slack"])
    assert result["message"].endswith("the notification manager is not running")


@pytest.mark.asyncio
async def test_send_test_does_not_reuse_a_previous_failure_reason(
    manager: NotificationManager, monkeypatch
):
    manager._session = _FakeSession(status=500)
    await manager.send_test(_SECRET_SERVICES["discord"])

    monkeypatch.setattr(manager, "_send_webhook", AsyncMock(return_value=False))
    result = await manager.send_test(_SECRET_SERVICES["webhook"])

    assert result["message"].endswith("was not delivered, see logs")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["telegram", "pushover"])
async def test_send_test_unconfirmed_2xx_does_not_expose_response_body(
    kind, caplog, manager: NotificationManager
):
    manager._session = _FakeSession(
        body={"ok": False, "status": 0, "description": _SECRET_BODY, "errors": [_SECRET_BODY]}
    )

    with caplog.at_level(logging.DEBUG):
        result = await manager.send_test(_SECRET_SERVICES[kind])

    assert result["message"].endswith("did not confirm delivery")
    _assert_no_secrets(result["message"])
    _assert_no_secrets(caplog.text)


_SECRET_HOST = "SECRET-HOST-TOKEN.example.invalid"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["webhook", "discord", "slack", "ntfy", "gotify"])
async def test_send_test_does_not_log_a_user_supplied_host(
    kind, caplog, manager: NotificationManager
):
    """A host the user typed in can carry a credential, such as a per-endpoint subdomain."""
    service = _SECRET_SERVICES[kind].model_copy(
        update={"url": f"https://{_SECRET_HOST}/hook", "server_url": f"https://{_SECRET_HOST}"}
    )

    class _BareHostSession:
        def post(self, *args, **kwargs):
            raise aiohttp.ClientConnectionError(f"Cannot connect to host {_SECRET_HOST}:443 ssl")

        async def close(self) -> None:
            pass

    with caplog.at_level(logging.DEBUG):
        manager._session = _FakeSession(status=404)
        status_result = await manager.send_test(service)
        manager._session = _BareHostSession()
        error_result = await manager.send_test(service)

    assert "HTTP 404 from ***" in caplog.text
    assert "Cannot connect to host ***:443 ssl" in caplog.text
    for text in (caplog.text, status_result["message"], error_result["message"]):
        assert "SECRET-HOST-TOKEN" not in text


@pytest.mark.asyncio
async def test_send_test_reports_the_reason_when_the_url_is_malformed(
    caplog, manager: NotificationManager
):
    """urlsplit raises on a URL like this; the failure reason must still reach the user."""
    service = NotificationService(name="svc", type="webhook", enabled=True, url="http://[bad/x")

    class _FailingSession:
        def post(self, *args, **kwargs):
            raise aiohttp.ClientConnectionError("cannot connect")

        async def close(self) -> None:
            pass

    manager._session = _FailingSession()

    with caplog.at_level(logging.DEBUG):
        result = await manager.send_test(service)

    assert result["message"] == "Test notification to 'svc' failed: could not connect to the server"
    assert "ClientConnectionError: cannot connect" in caplog.text
