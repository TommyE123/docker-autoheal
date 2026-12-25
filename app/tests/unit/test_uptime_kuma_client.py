"""
Unit tests for ``UptimeKumaClient``.

The client lazily creates one ``aiohttp.ClientSession`` and reuses it across
requests, so the aiohttp layer is faked by monkeypatching
``aiohttp.ClientSession`` in the client module to return a canned fake session
(mirroring the approach in ``test_notification_manager.py``). The DNS-lookup
test uses a real session with a faked resolver call. No real network or
WebSocket access is used.

Real Uptime-Kuma ``/metrics`` output emits ``monitor_id`` (and any custom
tags) before ``monitor_name`` in the label set. ``TestParseMonitorsFromMetrics``
covers that ordering (issue #26) alongside ``METRICS_TEXT``'s simpler,
name-first layout.
"""

import asyncio
from typing import Any

import aiohttp
import pytest

from app.config.config_manager import UptimeKumaMapping, config_manager
from app.monitor.uptime_kuma_monitor import UptimeKumaMonitor
from app.uptime_kuma.uptime_kuma_client import UptimeKumaClient

METRICS_TEXT = (
    'monitor_status{monitor_name="Web",monitor_type="http"} 1\n'
    'monitor_status{monitor_name="API",monitor_type="http"} 0\n'
    'app_version{version="1.23.0"} 1\n'
)


class _FakeResponse:
    def __init__(self, status: int = 200, text: str = ""):
        self.status = status
        self._text = text

    async def text(self) -> str:
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


class _FakeGet:
    """Async context manager returned by ``session.get()``."""

    def __init__(self, response=None, exc: Exception | None = None):
        self._response = response
        self._exc = exc

    async def __aenter__(self):
        if self._exc is not None:
            raise self._exc
        return self._response

    async def __aexit__(self, *exc_info):
        return False


class _FakeSession:
    def __init__(self, response=None, exc: Exception | None = None):
        self._response = response
        self._exc = exc
        self.get_calls: list[dict[str, Any]] = []
        self.closed = False
        self.close_calls = 0

    async def close(self) -> None:
        self.closed = True
        self.close_calls += 1

    def get(self, url, **kwargs):
        self.get_calls.append({"url": url, **kwargs})
        return _FakeGet(self._response, self._exc)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


def _patch_session(monkeypatch, response=None, exc: Exception | None = None) -> _FakeSession:
    session = _FakeSession(response=response, exc=exc)
    monkeypatch.setattr(
        "app.uptime_kuma.uptime_kuma_client.aiohttp.ClientSession",
        lambda *a, **k: session,
    )
    return session


class TestInit:
    """Tests for client configuration and authentication encoding."""

    def test_api_key_auth_uses_empty_username_and_latin1(self):
        """Encode API keys exactly as empty-user Latin-1 Basic credentials."""
        client = UptimeKumaClient("http://kuma.example", " clé: secret ")

        assert client.auth_header == "Basic OiBjbOk6IHNlY3JldCA="

    def test_user_auth_uses_given_username_and_latin1(self):
        """Preserve spaces, colons, and Latin-1 bytes in user credentials."""
        client = UptimeKumaClient("http://kuma.example", " pä:ss ", " Jörg ")

        assert client.auth_header == "Basic IEr2cmcgOiBw5DpzcyA="

    def test_missing_username_is_sent_as_an_empty_username(self):
        """A ``None`` username (an unset config field) must behave like the API-key form."""
        client = UptimeKumaClient("http://kuma.example", "token", None)  # type: ignore[arg-type]

        assert client.auth_header == UptimeKumaClient("http://kuma.example", "token").auth_header

    def test_server_url_trailing_slash_is_stripped(self):
        """Strip a trailing slash so metrics paths contain one separator."""
        client = UptimeKumaClient("http://kuma.example/", "token")

        assert client.server_url == "http://kuma.example"


@pytest.mark.asyncio
class TestConnect:
    """Tests for connection checks against the metrics endpoint."""

    async def test_sends_authorization_header_instead_of_auth_kwarg(self, monkeypatch):
        """Send the precomputed Authorization header when checking connectivity."""
        session = _patch_session(monkeypatch, response=_FakeResponse(200, METRICS_TEXT))
        client = UptimeKumaClient("http://kuma.example", "hunter2", "admin")

        await client.connect()

        call = session.get_calls[0]
        assert call["headers"] == {"Authorization": client.auth_header}
        assert "auth" not in call

    async def test_requests_the_metrics_path_with_a_ten_second_timeout(self, monkeypatch):
        session = _patch_session(monkeypatch, response=_FakeResponse(200, METRICS_TEXT))
        client = UptimeKumaClient("http://kuma.example/", "token")

        await client.connect()

        call = session.get_calls[0]
        assert call["url"] == "http://kuma.example/metrics"
        assert call["timeout"] == aiohttp.ClientTimeout(total=10)

    async def test_returns_true_when_monitor_status_present(self, monkeypatch):
        """Accept a successful response containing monitor status metrics."""
        text = 'monitor_status{monitor_name="Web"} 1\n'
        _patch_session(monkeypatch, response=_FakeResponse(200, text))
        client = UptimeKumaClient("http://kuma.example", "token")

        assert await client.connect() is True

    async def test_returns_true_when_only_app_version_present(self, monkeypatch):
        _patch_session(monkeypatch, response=_FakeResponse(200, 'app_version{version="1.0"} 1\n'))
        client = UptimeKumaClient("http://kuma.example", "token")

        assert await client.connect() is True

    async def test_returns_true_when_metrics_sample_follows_preamble(self, monkeypatch):
        text = (
            "# HELP app_version Monitor Application version\n"
            "# TYPE app_version gauge\n"
            'app_version{version="1.23.0"} 1\n'
        )
        _patch_session(monkeypatch, response=_FakeResponse(200, text))
        client = UptimeKumaClient("http://kuma.example", "token")

        assert await client.connect() is True

    @pytest.mark.parametrize(
        "body",
        [
            "<html><body>monitor_status</body></html>",
            "<html><body>app_version</body></html>",
            '<html>app_version{version="1.23.0"} 1</html>',
            "",
            "some_other_metric 1\n",
        ],
        ids=[
            "html-mentioning-monitor-status",
            "html-mentioning-app-version",
            "html-midline-sample",
            "empty-body",
            "unrelated-metrics",
        ],
    )
    async def test_returns_false_when_response_is_not_uptime_kuma_metrics(self, monkeypatch, body):
        """Reject responses that mention a metric without a genuine metrics sample."""
        _patch_session(monkeypatch, response=_FakeResponse(200, body))
        client = UptimeKumaClient("http://kuma.example", "token")

        assert await client.connect() is False

    async def test_returns_false_on_non_200_status(self, monkeypatch):
        _patch_session(monkeypatch, response=_FakeResponse(401, ""))
        client = UptimeKumaClient("http://kuma.example", "token")

        assert await client.connect() is False

    async def test_returns_false_on_connection_error(self, monkeypatch):
        _patch_session(monkeypatch, exc=ConnectionError("refused"))
        client = UptimeKumaClient("http://kuma.example", "token")

        assert await client.connect() is False


@pytest.mark.asyncio
class TestGetAllMonitors:
    """Tests for fetching and parsing the full monitor list."""

    async def test_sends_authorization_header_instead_of_auth_kwarg(self, monkeypatch):
        """Send the precomputed Authorization header when fetching monitors."""
        session = _patch_session(monkeypatch, response=_FakeResponse(200, METRICS_TEXT))
        client = UptimeKumaClient("http://kuma.example", "token")

        await client.get_all_monitors()

        call = session.get_calls[0]
        assert call["headers"] == {"Authorization": client.auth_header}
        assert "auth" not in call

    async def test_parses_monitors_from_metrics_response(self, monkeypatch):
        """Return monitor names and statuses parsed from the metrics response."""
        _patch_session(monkeypatch, response=_FakeResponse(200, METRICS_TEXT))
        client = UptimeKumaClient("http://kuma.example", "token")

        monitors = await client.get_all_monitors()
        assert monitors is not None

        names_to_status = {m["friendly_name"]: m["status"] for m in monitors}
        assert names_to_status == {"Web": 1, "API": 0}

    async def test_returns_none_on_non_200_status(self, monkeypatch):
        """A failed fetch is None, so it can be told apart from an empty monitor list."""
        _patch_session(monkeypatch, response=_FakeResponse(500, ""))
        client = UptimeKumaClient("http://kuma.example", "token")

        assert await client.get_all_monitors() is None

    async def test_returns_none_on_request_failure(self, monkeypatch):
        _patch_session(monkeypatch, exc=TimeoutError("timed out"))
        client = UptimeKumaClient("http://kuma.example", "token")

        assert await client.get_all_monitors() is None

    async def test_returns_empty_list_when_no_monitor_lines_match(self, monkeypatch):
        """Valid Uptime-Kuma metrics that list no monitors are a successful empty result."""
        text = 'app_version{version="1.23.0"} 1\nsome_other_metric 1\n'
        _patch_session(monkeypatch, response=_FakeResponse(200, text))
        client = UptimeKumaClient("http://kuma.example", "token")

        assert await client.get_all_monitors() == []

    async def test_returns_empty_list_when_metrics_sample_follows_preamble(self, monkeypatch):
        text = (
            "# HELP app_version Monitor Application version\n"
            "# TYPE app_version gauge\n"
            'app_version{version="1.23.0"} 1\n'
        )
        _patch_session(monkeypatch, response=_FakeResponse(200, text))
        client = UptimeKumaClient("http://kuma.example", "token")

        assert await client.get_all_monitors() == []

    @pytest.mark.parametrize(
        "body",
        [
            "<html><body>Please sign in</body></html>",
            "",
            "some_other_metric 1\n",
            "<html><script>window.app_version = '1.23.0'</script></html>",
            "<html>monitor_status unavailable</html>",
            '<html>app_version{version="1.23.0"} 1</html>',
        ],
        ids=[
            "html-login-page",
            "empty-body",
            "unrelated-metrics",
            "html-mentioning-app-version",
            "html-mentioning-monitor-status",
            "html-midline-sample",
        ],
    )
    async def test_returns_none_when_200_response_is_not_uptime_kuma_metrics(
        self, monkeypatch, body
    ):
        """A 200 that is not Uptime-Kuma metrics is a failed fetch, not an empty monitor list."""
        _patch_session(monkeypatch, response=_FakeResponse(200, body))
        client = UptimeKumaClient("http://kuma.example", "token")

        assert await client.get_all_monitors() is None

    async def test_returns_none_when_a_line_is_malformed(self, monkeypatch):
        """The body is parsed strictly as Prometheus text: one malformed line makes
        the whole fetch a failure rather than a partial monitor list."""
        text = 'monitor_status{monitor_id="5",monitor_name="Web"} 1\nthis is not a metric\n'
        _patch_session(monkeypatch, response=_FakeResponse(200, text))
        client = UptimeKumaClient("http://kuma.example", "token")

        assert await client.get_all_monitors() is None
        assert await client.connect() is False

    async def test_returns_real_monitor_ids_from_response(self, monkeypatch):
        text = 'monitor_status{monitor_id="5",monitor_name="Web"} 1\n'
        _patch_session(monkeypatch, response=_FakeResponse(200, text))
        client = UptimeKumaClient("http://kuma.example", "token")

        assert await client.get_all_monitors() == [{"id": 5, "friendly_name": "Web", "status": 1}]

    async def test_parses_monitors_with_monitor_id_label_before_name(self, monkeypatch):
        """Regression test for #26 through the get_all_monitors() path used by
        the Uptime-Kuma monitor refresh loop."""
        text = (
            'monitor_status{monitor_id="5",monitor_name="My Website",'
            'monitor_type="http",monitor_url="https://example.com/",'
            'monitor_hostname="",monitor_port=""} 1\n'
            'monitor_status{monitor_id="6",monitor_name="Database",'
            'monitor_type="tcp",monitor_url="",monitor_hostname="db.local",'
            'monitor_port="5432"} 0\n'
        )
        _patch_session(monkeypatch, response=_FakeResponse(200, text))
        client = UptimeKumaClient("http://kuma.example", "token")

        monitors = await client.get_all_monitors()
        assert monitors is not None

        names_to_status = {m["friendly_name"]: m["status"] for m in monitors}
        assert names_to_status == {"My Website": 1, "Database": 0}


class TestParseMonitorsFromMetrics:
    """Direct tests of the parsing logic, independent of the HTTP layer."""

    def test_uses_the_real_monitor_id_label(self):
        """IDs come from the monitor_id label, so they are the same on every run
        (a hash() of the name changes with PYTHONHASHSEED)."""
        client = UptimeKumaClient("http://kuma.example", "token")
        text = (
            'monitor_status{monitor_id="5",monitor_name="Web"} 1\n'
            'monitor_status{monitor_id="12",monitor_name="API"} 0\n'
        )

        monitors = client._parse_monitors_from_metrics(text)

        assert {m["friendly_name"]: m["id"] for m in monitors} == {"Web": 5, "API": 12}

    @pytest.mark.parametrize("label", ["", 'monitor_id="",', 'monitor_id="abc",'])
    def test_missing_or_non_numeric_monitor_id_is_none(self, label):
        client = UptimeKumaClient("http://kuma.example", "token")
        text = f'monitor_status{{{label}monitor_name="Web"}} 1\n'

        monitors = client._parse_monitors_from_metrics(text)

        assert [(m["friendly_name"], m["id"]) for m in monitors] == [("Web", None)]

    @pytest.mark.parametrize(
        "tags",
        ['__env="prod",', '__env="",', '__env="a,b",', '__env="prod",__team="ops",'],
    )
    def test_tags_with_reserved_label_names_do_not_fail_the_parse(self, tags):
        """Uptime-Kuma emits a "__env" tag as a label the parser treats as reserved."""
        client = UptimeKumaClient("http://kuma.example", "token")
        text = f'monitor_status{{{tags}monitor_id="1",monitor_name="Web"}} 1\n'

        assert client._parse_monitors_from_metrics(text) == [
            {"id": 1, "friendly_name": "Web", "status": 1}
        ]

    def test_monitor_name_resembling_a_reserved_label_is_kept(self):
        client = UptimeKumaClient("http://kuma.example", "token")
        text = 'monitor_status{monitor_id="1",monitor_name="a,__env=\\"b\\",c"} 1\n'

        monitors = client._parse_monitors_from_metrics(text)

        assert [m["friendly_name"] for m in monitors] == ['a,__env="b",c']

    def test_label_order_does_not_matter(self):
        client = UptimeKumaClient("http://kuma.example", "token")
        text = 'monitor_status{monitor_name="Web",monitor_url="",monitor_id="3"} 2\n'

        assert client._parse_monitors_from_metrics(text) == [
            {"id": 3, "friendly_name": "Web", "status": 2}
        ]

    def test_ignores_comments_and_other_metrics(self):
        client = UptimeKumaClient("http://kuma.example", "token")
        text = (
            "# HELP monitor_status Status of monitor\n"
            "# TYPE monitor_status gauge\n"
            'monitor_status{monitor_id="1",monitor_name="Web"} 1\n'
            'monitor_response_time{monitor_id="1",monitor_name="Web"} 120\n'
            'app_version{version="2.0.0"} 1\n'
        )

        monitors = client._parse_monitors_from_metrics(text)

        assert [(m["friendly_name"], m["status"]) for m in monitors] == [("Web", 1)]

    def test_metrics_listed_before_monitor_status_do_not_end_the_parse(self):
        """Uptime-Kuma lists other monitor_* metrics ahead of monitor_status."""
        client = UptimeKumaClient("http://kuma.example", "token")
        text = (
            'monitor_response_time{monitor_id="1",monitor_name="Web"} 120\n'
            'monitor_status{monitor_id="1",monitor_name="Web"} 1\n'
        )

        assert client._parse_monitors_from_metrics(text) == [
            {"id": 1, "friendly_name": "Web", "status": 1}
        ]

    def test_non_finite_status_is_skipped(self):
        client = UptimeKumaClient("http://kuma.example", "token")
        text = (
            'monitor_status{monitor_id="1",monitor_name="Web"} NaN\n'
            'monitor_status{monitor_id="2",monitor_name="API"} 1\n'
        )

        monitors = client._parse_monitors_from_metrics(text)

        assert [m["friendly_name"] for m in monitors] == ["API"]

    def test_non_metrics_body_raises_value_error(self):
        client = UptimeKumaClient("http://kuma.example", "token")

        with pytest.raises(ValueError, match="metric"):
            client._parse_monitors_from_metrics("<html>Please log in</html>")

    def test_duplicate_monitor_names_are_both_preserved(self):
        """Uptime-Kuma allows two monitors to share a friendly name. Both must
        survive parsing so the auto-mapper can see the ambiguity and refuse to
        guess; keying entries by name would silently keep only the last."""
        client = UptimeKumaClient("http://kuma.example", "token")
        text = 'monitor_status{monitor_name="Web"} 1\nmonitor_status{monitor_name="Web"} 0\n'

        monitors = client._parse_monitors_from_metrics(text)

        assert [m["friendly_name"] for m in monitors] == ["Web", "Web"]
        assert [m["status"] for m in monitors] == [1, 0]

    def test_monitor_id_label_before_monitor_name_is_parsed(self):
        """Regression test for #26: real Uptime-Kuma output puts monitor_id
        (and any custom tags) before monitor_name in the label set."""
        client = UptimeKumaClient("http://kuma.example", "token")
        text = (
            'monitor_status{monitor_id="5",monitor_name="My Website",'
            'monitor_type="http",monitor_url="https://example.com/",'
            'monitor_hostname="",monitor_port=""} 1\n'
            'monitor_status{monitor_id="6",monitor_name="Database",'
            'monitor_type="tcp",monitor_url="",monitor_hostname="db.local",'
            'monitor_port="5432"} 0\n'
        )

        monitors = client._parse_monitors_from_metrics(text)

        by_name = {m["friendly_name"]: m["status"] for m in monitors}
        assert by_name == {"My Website": 1, "Database": 0}

    def test_custom_tags_before_monitor_name_are_parsed(self):
        client = UptimeKumaClient("http://kuma.example", "token")
        text = (
            'monitor_status{env="prod",team="infra",monitor_id="1",'
            'monitor_name="Tagged",monitor_type="http",monitor_url="",'
            'monitor_hostname="",monitor_port=""} 1\n'
        )

        monitors = client._parse_monitors_from_metrics(text)

        assert len(monitors) == 1
        assert monitors[0]["friendly_name"] == "Tagged"
        assert monitors[0]["status"] == 1

    @pytest.mark.parametrize(
        ("friendly_name", "escaped_name"),
        [
            ('My "prod" DB', r"My \"prod\" DB"),
            (r"C:\prod", r"C:\\prod"),
            ("line\nbreak", r"line\nbreak"),
        ],
    )
    def test_escaped_monitor_names_are_unescaped(self, friendly_name, escaped_name):
        client = UptimeKumaClient("http://kuma.example", "token")
        text = f'monitor_status{{monitor_name="{escaped_name}"}} 0\n'

        monitors = client._parse_monitors_from_metrics(text)

        assert [(m["friendly_name"], m["status"]) for m in monitors] == [(friendly_name, 0)]

    def test_custom_tag_whose_name_ends_in_monitor_name_is_not_a_phantom_monitor(self):
        """A custom tag like custom_monitor_name must not be matched as monitor_name
        just because it contains that substring."""
        client = UptimeKumaClient("http://kuma.example", "token")
        text = 'monitor_status{custom_monitor_name="ghost"} 1\n'

        monitors = client._parse_monitors_from_metrics(text)

        assert monitors == []


@pytest.mark.asyncio
class TestEscapedMonitorNameStatus:
    async def test_update_status_cache_matches_monitor_name_with_escaped_quotes(self, monkeypatch):
        text = (
            r'monitor_status{monitor_id="5",env="prod",monitor_name="My \"prod\" DB",'
            'monitor_type="http"} 0\n'
        )
        _patch_session(monkeypatch, response=_FakeResponse(200, text))
        config = config_manager.get_config()
        config.uptime_kuma_mappings.append(
            UptimeKumaMapping(
                container_id="database",
                monitor_friendly_name='My "prod" DB',
            )
        )
        config_manager.update_config(config)
        monitor = UptimeKumaMonitor()
        monitor.client = UptimeKumaClient("http://kuma.example", "token")

        await monitor._update_status_cache()

        assert monitor._container_status_cache == {"database": 0}


@pytest.mark.asyncio
class TestSessionLifecycle:
    """Tests that one aiohttp session is shared across requests and closed once."""

    async def test_session_is_reused_across_requests(self, monkeypatch):
        """Open the session once and reuse it for every metrics request."""
        created: list[_FakeSession] = []
        response = _FakeResponse(200, METRICS_TEXT)

        def factory(*_args, **_kwargs):
            created.append(_FakeSession(response=response))
            return created[-1]

        monkeypatch.setattr("app.uptime_kuma.uptime_kuma_client.aiohttp.ClientSession", factory)
        client = UptimeKumaClient("http://kuma.example", "token")

        assert await client.connect() is True
        monitors = await client.get_all_monitors()
        assert monitors is not None
        assert {m["friendly_name"]: m["status"] for m in monitors} == {"Web": 1, "API": 0}
        assert await client.get_monitor_status_by_name("Web") == 1

        assert len(created) == 1
        assert len(created[0].get_calls) == 3

    async def test_close_closes_the_session_and_is_idempotent(self, monkeypatch):
        """Close the shared session once, however many times close() is called."""
        session = _patch_session(monkeypatch, response=_FakeResponse(200, METRICS_TEXT))
        client = UptimeKumaClient("http://kuma.example", "token")
        await client.connect()

        await client.close()
        await client.close()

        assert session.close_calls == 1
        assert client.session is None

    async def test_close_without_a_session_is_a_noop(self):
        """Closing a client that never made a request does nothing."""
        client = UptimeKumaClient("http://kuma.example", "token")

        await client.close()

        assert client.session is None

    async def test_request_after_close_opens_a_new_session(self, monkeypatch):
        """Reconnect with a fresh session rather than reuse a closed one."""
        created: list[_FakeSession] = []

        def factory(*_args, **_kwargs):
            created.append(_FakeSession(response=_FakeResponse(200, METRICS_TEXT)))
            return created[-1]

        monkeypatch.setattr("app.uptime_kuma.uptime_kuma_client.aiohttp.ClientSession", factory)
        client = UptimeKumaClient("http://kuma.example", "token")
        await client.connect()
        await client.close()

        assert await client.connect() is True
        assert len(created) == 2

    async def test_async_context_manager_closes_the_session(self, monkeypatch):
        """Close the session when an ``async with`` block ends, even on error."""
        session = _patch_session(monkeypatch, response=_FakeResponse(200, METRICS_TEXT))

        async def use_client() -> None:
            async with UptimeKumaClient("http://kuma.example", "token") as client:
                await client.connect()
                raise RuntimeError("boom")

        with pytest.raises(RuntimeError, match="boom"):
            await use_client()

        assert session.close_calls == 1

    async def test_close_during_dns_lookup_does_not_cancel_the_caller(self, monkeypatch):
        """A close() mid-lookup is a failed fetch, not a CancelledError that ends the caller.

        Uses a real session: the engine's monitor loop treats CancelledError as shutdown.
        """
        lookup_started = asyncio.Event()
        finish_lookup = asyncio.Event()

        async def slow_getaddrinfo(*_args, **_kwargs):
            lookup_started.set()
            await finish_lookup.wait()
            raise OSError("lookup failed")

        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", slow_getaddrinfo)
        client = UptimeKumaClient("http://kuma.example", "token")
        fetch = asyncio.create_task(client.get_all_monitors())
        await asyncio.wait_for(lookup_started.wait(), timeout=5)

        await client.close()
        finish_lookup.set()

        assert await fetch is None


@pytest.mark.asyncio
class TestGetMonitorStatus:
    async def test_returns_status_for_matching_id(self, monkeypatch):
        text = (
            'monitor_status{monitor_id="5",monitor_name="Web"} 1\n'
            'monitor_status{monitor_id="6",monitor_name="API"} 0\n'
        )
        _patch_session(monkeypatch, response=_FakeResponse(200, text))
        client = UptimeKumaClient("http://kuma.example", "token")

        assert await client.get_monitor_status(5) == 1
        assert await client.get_monitor_status(6) == 0

    async def test_returns_none_for_unknown_id(self, monkeypatch):
        _patch_session(monkeypatch, response=_FakeResponse(200, METRICS_TEXT))
        client = UptimeKumaClient("http://kuma.example", "token")

        assert await client.get_monitor_status(999999999) is None


@pytest.mark.asyncio
class TestGetMonitorStatusByName:
    """Tests for fetching a monitor status by its friendly name."""

    async def test_sends_authorization_header_instead_of_auth_kwarg(self, monkeypatch):
        """Send the precomputed Authorization header when fetching one status."""
        session = _patch_session(monkeypatch, response=_FakeResponse(200, METRICS_TEXT))
        client = UptimeKumaClient("http://kuma.example", "token")

        await client.get_monitor_status_by_name("API")

        call = session.get_calls[0]
        assert call["headers"] == {"Authorization": client.auth_header}
        assert "auth" not in call

    async def test_returns_status_for_known_monitor(self, monkeypatch):
        """Return the status value for a named monitor in the response."""
        _patch_session(monkeypatch, response=_FakeResponse(200, METRICS_TEXT))
        client = UptimeKumaClient("http://kuma.example", "token")

        assert await client.get_monitor_status_by_name("API") == 0

    @pytest.mark.parametrize(
        ("monitor_name", "escaped_name"),
        [
            ('My "prod" DB', r"My \"prod\" DB"),
            (r"C:\prod", r"C:\\prod"),
            ("line\nbreak", r"line\nbreak"),
        ],
    )
    async def test_returns_status_for_monitor_with_escaped_name(
        self, monkeypatch, monitor_name, escaped_name
    ):
        text = f'monitor_status{{monitor_name="{escaped_name}"}} 2\n'
        _patch_session(monkeypatch, response=_FakeResponse(200, text))
        client = UptimeKumaClient("http://kuma.example", "token")

        assert await client.get_monitor_status_by_name(monitor_name) == 2

    async def test_returns_none_for_unknown_monitor(self, monkeypatch):
        _patch_session(monkeypatch, response=_FakeResponse(200, METRICS_TEXT))
        client = UptimeKumaClient("http://kuma.example", "token")

        assert await client.get_monitor_status_by_name("Nonexistent") is None

    async def test_returns_none_on_non_200_status(self, monkeypatch):
        _patch_session(monkeypatch, response=_FakeResponse(503, ""))
        client = UptimeKumaClient("http://kuma.example", "token")

        assert await client.get_monitor_status_by_name("Web") is None

    async def test_returns_none_on_request_failure(self, monkeypatch):
        _patch_session(monkeypatch, exc=OSError("network unreachable"))
        client = UptimeKumaClient("http://kuma.example", "token")

        assert await client.get_monitor_status_by_name("Web") is None

    async def test_monitor_name_with_regex_special_characters_is_escaped(self, monkeypatch):
        text = 'monitor_status{monitor_name="DB (prod)"} 1\n'
        _patch_session(monkeypatch, response=_FakeResponse(200, text))
        client = UptimeKumaClient("http://kuma.example", "token")

        assert await client.get_monitor_status_by_name("DB (prod)") == 1

    async def test_returns_status_when_monitor_id_precedes_name(self, monkeypatch):
        """Regression test for #26."""
        text = 'monitor_status{monitor_id="5",monitor_name="My Website",monitor_type="http"} 1\n'
        _patch_session(monkeypatch, response=_FakeResponse(200, text))
        client = UptimeKumaClient("http://kuma.example", "token")

        assert await client.get_monitor_status_by_name("My Website") == 1

    async def test_custom_tag_whose_name_ends_in_monitor_name_is_not_matched(self, monkeypatch):
        """A custom tag like custom_monitor_name must not be matched as monitor_name
        just because it contains that substring."""
        text = 'monitor_status{custom_monitor_name="ghost"} 1\n'
        _patch_session(monkeypatch, response=_FakeResponse(200, text))
        client = UptimeKumaClient("http://kuma.example", "token")

        assert await client.get_monitor_status_by_name("ghost") is None
