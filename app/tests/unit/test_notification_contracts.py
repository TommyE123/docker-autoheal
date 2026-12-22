"""
Contract tests for NotificationManager senders and secret masking.

These pin what each provider receives (URL, headers, body, redirect handling), which half
configured services must not send, and which values ``_mask_secrets`` hides. They exist
because mutation testing showed the existing tests did not notice changes to any of these.
"""

import base64
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.config.config_manager import AutoHealEvent, NotificationService
from app.notifications.notification_manager import (
    NotificationManager,
    NotificationPriority,
    _mask_secrets,
    _origin,
)
from app.tests.unit.test_notification_manager import _FakeSession, fake_session

_TIMESTAMP = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
_ISO = "2026-01-02T03:04:05+00:00"
_MESSAGE = "**Container:** web\n**Event:** restart"


def _event() -> AutoHealEvent:
    return AutoHealEvent(
        timestamp=_TIMESTAMP,
        container_id="abc123",
        container_name="web",
        event_type="restart",
        restart_count=2,
        status="success",
        message="restarted",
    )


@pytest.fixture
def manager() -> NotificationManager:
    instance = NotificationManager()
    instance._session = _FakeSession()
    return instance


async def _send(manager: NotificationManager, sender: str, service: Any, **kwargs: Any) -> bool:
    return await getattr(manager, sender)(
        service,
        kwargs.get("title", "Title"),
        kwargs.get("message", _MESSAGE),
        _event(),
        kwargs.get("priority", NotificationPriority.NORMAL),
    )


# ---------------------------------------------------------------------------
# Exact request contracts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_webhook_sends_the_documented_body_headers_and_no_redirects(manager):
    service = NotificationService(
        name="hook", type="webhook", url="https://hook.invalid/x", headers={"X-Token": "t"}
    )

    assert await _send(manager, "_send_webhook", service, priority=NotificationPriority.HIGH)

    assert fake_session(manager).calls == [
        {
            "url": "https://hook.invalid/x",
            "json": {
                "title": "Title",
                "message": _MESSAGE,
                "priority": NotificationPriority.HIGH.value,
                "event": {
                    "type": "restart",
                    "container_id": "abc123",
                    "container_name": "web",
                    "status": "success",
                    "restart_count": 2,
                    "timestamp": _ISO,
                },
            },
            "headers": {"Content-Type": "application/json", "X-Token": "t"},
            "allow_redirects": False,
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("priority", list(NotificationPriority))
async def test_discord_sends_the_embed_payload(manager, priority):
    service = NotificationService(name="d", type="discord", url="https://discord.invalid/h")

    assert await _send(manager, "_send_discord", service, priority=priority)

    call = fake_session(manager).calls[0]
    assert isinstance(call["json"]["embeds"][0].pop("color"), int)  # the value is not pinned
    assert fake_session(manager).calls == [
        {
            "url": "https://discord.invalid/h",
            "json": {
                "embeds": [
                    {
                        "title": "Title",
                        "description": "Container: web\nEvent: restart",
                        "timestamp": _ISO,
                        "footer": {"text": "Docker Autoheal"},
                    }
                ],
                "username": "Docker Autoheal",
            },
            "allow_redirects": False,
        }
    ]


@pytest.mark.asyncio
async def test_discord_uses_the_configured_username(manager):
    service = NotificationService(
        name="d", type="discord", url="https://discord.invalid/h", username="Heal Bot"
    )

    await _send(manager, "_send_discord", service)

    assert fake_session(manager).calls[0]["json"]["username"] == "Heal Bot"


@pytest.mark.asyncio
async def test_slack_sends_header_and_section_blocks_without_redirects(manager):
    service = NotificationService(name="s", type="slack", url="https://slack.invalid/h")

    assert await _send(manager, "_send_slack", service)

    assert fake_session(manager).calls == [
        {
            "url": "https://slack.invalid/h",
            "json": {
                "text": "Title",
                "blocks": [
                    {"type": "header", "text": {"type": "plain_text", "text": "Title"}},
                    {
                        "type": "section",
                        "text": {
                            "type": "mrkdwn",
                            "text": "*Container:* web\n*Event:* restart",
                            "verbatim": True,
                        },
                    },
                ],
            },
            "allow_redirects": False,
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("priority", "expected"),
    [
        (NotificationPriority.LOW, "1"),
        (NotificationPriority.NORMAL, "3"),
        (NotificationPriority.HIGH, "4"),
        (NotificationPriority.CRITICAL, "5"),
    ],
)
async def test_ntfy_defaults_to_ntfy_sh_and_maps_priority(manager, priority, expected):
    service = NotificationService(name="n", type="ntfy", topic="alerts")

    assert await _send(manager, "_send_ntfy", service, priority=priority)

    assert fake_session(manager).calls == [
        {
            "url": "https://ntfy.sh/alerts",
            "data": "Container: web\nEvent: restart",
            "headers": {"Title": "Title", "Priority": expected, "Tags": "whale,docker"},
        }
    ]


@pytest.mark.asyncio
async def test_ntfy_uses_the_configured_server(manager):
    service = NotificationService(
        name="n", type="ntfy", topic="alerts", server_url="https://ntfy.example.invalid"
    )

    await _send(manager, "_send_ntfy", service)

    assert fake_session(manager).calls[0]["url"] == "https://ntfy.example.invalid/alerts"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "topic",
    [
        "v1/account/token",
        "..",
        ".",
        "../admin",
        "a?b=c#d",
        "a%2Fb",
        "a b",
        "a\nb",
        "x" * 65,
    ],
)
async def test_ntfy_rejects_a_topic_that_could_reach_another_endpoint(manager, topic):
    service = NotificationService(
        name="n",
        type="ntfy",
        topic=topic,
        server_url="https://ntfy.example.invalid",
        access_token="tk_secret",
    )

    assert not await _send(manager, "_send_ntfy", service)

    assert fake_session(manager).calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("topic", ["alerts", "a-b_C9", "x" * 64])
async def test_ntfy_sends_to_a_valid_topic_unchanged(manager, topic):
    service = NotificationService(
        name="n", type="ntfy", topic=topic, server_url="https://ntfy.example.invalid"
    )

    assert await _send(manager, "_send_ntfy", service)

    assert fake_session(manager).calls[0]["url"] == f"https://ntfy.example.invalid/{topic}"


@pytest.mark.asyncio
async def test_ntfy_test_reports_an_invalid_topic(manager):
    service = NotificationService(name="n", type="ntfy", topic="a/b")

    result = await manager.send_test(service)

    assert result["success"] is False
    assert "topic may only use" in result["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("username", "password"), [("user", None), (None, "pw"), ("", "pw")])
async def test_ntfy_basic_auth_needs_both_username_and_password(manager, username, password):
    service = NotificationService(
        name="n", type="ntfy", topic="alerts", username=username, password=password
    )

    assert await _send(manager, "_send_ntfy", service)

    assert "Authorization" not in fake_session(manager).calls[0]["headers"]


@pytest.mark.asyncio
async def test_ntfy_basic_auth_header_is_base64_of_username_and_password(manager):
    service = NotificationService(
        name="n", type="ntfy", topic="alerts", username="user", password="p:w"
    )

    await _send(manager, "_send_ntfy", service)

    expected = base64.b64encode(b"user:p:w").decode()
    assert fake_session(manager).calls[0]["headers"]["Authorization"] == f"Basic {expected}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("priority", "expected"),
    [
        (NotificationPriority.LOW, 2),
        (NotificationPriority.NORMAL, 5),
        (NotificationPriority.HIGH, 8),
        (NotificationPriority.CRITICAL, 10),
    ],
)
async def test_gotify_sends_the_documented_request(manager, priority, expected):
    service = NotificationService(
        name="g", type="gotify", server_url="https://gotify.invalid", app_token="apptok"
    )

    assert await _send(manager, "_send_gotify", service, priority=priority)

    assert fake_session(manager).calls == [
        {
            "url": "https://gotify.invalid/message",
            "json": {
                "title": "Title",
                "message": "Container: web\nEvent: restart",
                "priority": expected,
            },
            "headers": {"X-Gotify-Key": "apptok"},
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("priority", "expected"),
    [
        (NotificationPriority.LOW, -1),
        (NotificationPriority.NORMAL, 0),
        (NotificationPriority.HIGH, 1),
        (NotificationPriority.CRITICAL, 1),
    ],
)
async def test_pushover_sends_the_documented_form(manager, priority, expected):
    manager._session = _FakeSession(body={"status": 1})
    service = NotificationService(name="p", type="pushover", user_key="uk", api_token="at")

    assert await _send(manager, "_send_pushover", service, priority=priority)

    assert fake_session(manager).calls == [
        {
            "url": "https://api.pushover.net/1/messages.json",
            "data": {
                "token": "at",
                "user": "uk",
                "title": "Title",
                "message": "Container: web\nEvent: restart",
                "priority": expected,
            },
            "allow_redirects": False,
        }
    ]


@pytest.mark.asyncio
async def test_telegram_keeps_quotes_unescaped_and_bolds_labels(manager):
    service = NotificationService(name="t", type="telegram", bot_token="tok", chat_id="42")

    assert await _send(
        manager,
        "_send_telegram",
        service,
        title='Say "hi" & <go>',
        message='**Message:** "quoted" <x> & y',
    )

    assert fake_session(manager).calls == [
        {
            "url": "https://api.telegram.org/bottok/sendMessage",
            "json": {
                "chat_id": "42",
                "text": '<b>Say "hi" &amp; &lt;go&gt;</b>\n\n<b>Message:</b> "quoted" &lt;x&gt; &amp; y',
                "parse_mode": "HTML",
            },
            "allow_redirects": False,
        }
    ]


# ---------------------------------------------------------------------------
# Half-configured services must not send, and say why
# ---------------------------------------------------------------------------

_HALF_CONFIGURED = [
    ("_send_telegram", {"type": "telegram", "bot_token": "tok"}),
    ("_send_telegram", {"type": "telegram", "chat_id": "42"}),
    ("_send_gotify", {"type": "gotify", "server_url": "https://g.invalid"}),
    ("_send_gotify", {"type": "gotify", "app_token": "tok"}),
    ("_send_pushover", {"type": "pushover", "user_key": "uk"}),
    ("_send_pushover", {"type": "pushover", "api_token": "at"}),
    ("_send_webhook", {"type": "webhook"}),
    ("_send_discord", {"type": "discord"}),
    ("_send_slack", {"type": "slack"}),
    ("_send_ntfy", {"type": "ntfy"}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("sender", "fields"), _HALF_CONFIGURED)
async def test_half_configured_service_does_not_send_and_reports_incomplete_settings(
    manager, sender, fields
):
    service = NotificationService(name="svc", **fields)

    result = await manager.send_test(service)

    assert fake_session(manager).calls == []
    assert result["success"] is False
    assert "incomplete" in result["message"]


# ---------------------------------------------------------------------------
# send_test: what a user sees and what is sent
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_test_posts_the_event_and_reports_success(manager):
    service = NotificationService(name="svc", type="webhook", url="https://hook.invalid/x")

    result = await manager.send_test(service)

    assert result["success"] is True
    assert len(fake_session(manager).calls) == 1
    assert fake_session(manager).calls[0]["url"] == "https://hook.invalid/x"


# ---------------------------------------------------------------------------
# _mask_secrets / _origin
# ---------------------------------------------------------------------------

_SECRET_FIELD_NAMES = [
    "url",
    "server_url",
    "topic",
    "bot_token",
    "access_token",
    "password",
    "app_token",
    "api_token",
    "user_key",
]


@pytest.mark.parametrize("field", _SECRET_FIELD_NAMES)
def test_mask_secrets_hides_each_secret_field(field):
    service = SimpleNamespace(**{field: "S3CR3T-value"})

    assert _mask_secrets("failed with S3CR3T-value here", service) == "failed with *** here"


def test_mask_secrets_hides_custom_header_values():
    service = SimpleNamespace(headers={"Authorization": "Bearer abc", "X-Key": "k-123"})

    assert _mask_secrets("sent Bearer abc and k-123", service) == "sent *** and ***"


def test_mask_secrets_hides_the_bare_host_of_url_and_server_url_case_insensitively():
    service = SimpleNamespace(
        url="https://Tenant-A.example.invalid/hook/tok", server_url="https://gotify.invalid:8443"
    )

    masked = _mask_secrets("cannot connect to TENANT-a.example.invalid and gotify.invalid", service)

    assert masked == "cannot connect to *** and ***"


def test_mask_secrets_replaces_longer_secrets_before_their_prefixes():
    service = SimpleNamespace(password="abc", app_token="abcdef")

    assert _mask_secrets("value abcdef end", service) == "value *** end"


def test_mask_secrets_leaves_text_alone_when_nothing_is_secret():
    service = SimpleNamespace(url="", password=None, headers={"X-Empty": ""})

    assert _mask_secrets("plain error text", service) == "plain error text"


def test_mask_secrets_still_masks_other_secrets_when_a_url_is_malformed():
    service = SimpleNamespace(url="http://[::1", topic="topic-abc")

    assert _mask_secrets("bad topic-abc", service) == "bad ***"


def test_mask_secrets_ignores_non_string_secrets():
    service = SimpleNamespace(password=12345, headers={"X": 99})

    assert _mask_secrets("code 12345 and 99", service) == "code 12345 and 99"


def test_mask_secrets_masks_any_url_left_in_the_text():
    service = SimpleNamespace()

    assert _mask_secrets("GET https://other.invalid/p?token=1 failed", service) == "GET *** failed"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://example.invalid/path?token=x", "https://example.invalid"),
        ("http://host:8080/x", "http://host"),
        ("//host/path", ""),
        ("https:///path", ""),
        ("not a url", ""),
        ("", ""),
        (None, ""),
    ],
)
def test_origin_keeps_only_scheme_and_host(url, expected):
    assert _origin(url) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "service",
    [
        NotificationService(
            name="svc", type="gotify", server_url="https://g.invalid", app_token="t"
        ),
        NotificationService(name="svc", type="ntfy", topic="alerts"),
    ],
)
async def test_send_test_reports_a_redirect_that_turned_the_post_into_a_get(service):
    manager = NotificationManager()
    manager._session = _FakeSession(method="GET")

    result = await manager.send_test(service)

    assert result["success"] is False
    assert "redirect" in result["message"]


@pytest.mark.asyncio
async def test_send_test_gives_every_provider_the_test_title_and_normal_priority():
    sent = {}
    for service, body in (
        (NotificationService(name="n", type="ntfy", topic="t"), None),
        (NotificationService(name="d", type="discord", url="https://d.invalid/h"), None),
        (NotificationService(name="s", type="slack", url="https://s.invalid/h"), None),
        (
            NotificationService(
                name="g", type="gotify", server_url="https://g.invalid", app_token="a"
            ),
            None,
        ),
        (
            NotificationService(name="p", type="pushover", user_key="u", api_token="a"),
            {"status": 1},
        ),
        (
            NotificationService(name="t", type="telegram", bot_token="b", chat_id="1"),
            {"ok": True},
        ),
    ):
        manager = NotificationManager()
        manager._session = _FakeSession(body=body if body is not None else {})
        assert (await manager.send_test(service))["success"] is True
        sent[service.type] = fake_session(manager).calls[0]

    # Every provider carries the same title; its wording is not pinned.
    title = sent["ntfy"]["headers"]["Title"]
    assert title
    assert sent["discord"]["json"]["embeds"][0]["title"] == title
    assert sent["slack"]["json"]["text"] == title
    assert sent["gotify"]["json"]["title"] == title
    assert sent["pushover"]["data"]["title"] == title
    assert title in sent["telegram"]["json"]["text"]
    assert sent["ntfy"]["headers"]["Priority"] == "3"
    assert sent["gotify"]["json"]["priority"] == 5
    assert sent["pushover"]["data"]["priority"] == 0
