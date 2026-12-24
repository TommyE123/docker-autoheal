"""
Unit tests for ``UptimeKumaMonitor``.

``UptimeKumaMonitor`` only talks to the config manager and an injected
``UptimeKumaClient``-shaped object, so it is tested with the shared
``FakeUptimeKumaClient`` fixture (see ``conftest.py``) rather than faking
aiohttp directly. The polling loop is exercised by faking ``asyncio.sleep``
and stopping the loop after a controlled number of iterations, so no test
depends on real timing.
"""

import asyncio
import logging
from typing import cast
from unittest.mock import AsyncMock, MagicMock, create_autospec

import pytest

from app.config.config_manager import UptimeKumaMapping, config_manager
from app.monitor import uptime_kuma_monitor as uptime_kuma_monitor_module
from app.monitor.uptime_kuma_monitor import UptimeKumaMonitor
from app.tests.unit.conftest import FakeUptimeKumaClient
from app.uptime_kuma.uptime_kuma_client import UptimeKumaClient


def _enable_uptime_kuma(auto_restart_on_down: bool = True):
    config = config_manager.get_config()
    config.uptime_kuma.enabled = True
    config.uptime_kuma.server_url = "http://kuma.example"
    config.uptime_kuma.api_token = "token"
    config.uptime_kuma.auto_restart_on_down = auto_restart_on_down
    config_manager.update_config(config)


def _add_mapping(container_id: str, monitor_friendly_name: str):
    config = config_manager.get_config()
    config.uptime_kuma_mappings.append(
        UptimeKumaMapping(container_id=container_id, monitor_friendly_name=monitor_friendly_name)
    )
    config_manager.update_config(config)


def _patch_client(monkeypatch, client: object) -> MagicMock:
    """Make the monitor build ``client``; a wrong constructor call raises and calls are recorded."""
    client_class = create_autospec(UptimeKumaClient, return_value=client)
    monkeypatch.setattr(uptime_kuma_monitor_module, "UptimeKumaClient", client_class)
    return client_class


def _install_client(monitor: UptimeKumaMonitor, fake_client: FakeUptimeKumaClient) -> None:
    """Attach a fake client, satisfying the ``Optional[UptimeKumaClient]`` type."""
    monitor.client = cast("UptimeKumaClient", fake_client)


class TestInit:
    def test_starts_with_no_client_and_empty_caches(self):
        monitor = UptimeKumaMonitor()

        assert monitor.client is None
        assert monitor._running is False
        assert monitor._task is None
        assert monitor._monitor_cache == {}
        assert monitor._container_status_cache == {}
        assert monitor._ambiguous_mappings == set()


@pytest.mark.asyncio
class TestStart:
    async def test_disabled_integration_leaves_client_unset(self):
        monitor = UptimeKumaMonitor()

        await monitor.start()

        assert monitor.client is None
        assert monitor._running is False

    @pytest.mark.parametrize(
        ("server_url", "api_token"),
        [("", ""), ("http://kuma.example", ""), ("", "token")],
        ids=["neither", "url-only", "token-only"],
    )
    async def test_enabled_but_unconfigured_leaves_client_unset(
        self, monkeypatch, server_url, api_token
    ):
        config = config_manager.get_config()
        config.uptime_kuma.enabled = True
        config.uptime_kuma.server_url = server_url
        config.uptime_kuma.api_token = api_token
        config_manager.update_config(config)
        client_class = _patch_client(monkeypatch, FakeUptimeKumaClient())
        monitor = UptimeKumaMonitor()

        await monitor.start()

        client_class.assert_not_called()
        assert monitor.client is None
        assert monitor._running is False

    async def test_successful_connect_builds_cache_and_starts_loop(self, monkeypatch):
        _enable_uptime_kuma()
        config = config_manager.get_config()
        config.uptime_kuma.username = "user"
        config_manager.update_config(config)
        fake_client = FakeUptimeKumaClient(
            connect_result=True, monitors=[{"friendly_name": "web", "status": 1}]
        )
        client_class = _patch_client(monkeypatch, fake_client)
        monitor = UptimeKumaMonitor()

        await monitor.start()

        client_class.assert_called_once_with("http://kuma.example", "token", "user")
        assert monitor.client is fake_client
        assert monitor._monitor_cache == {"web": {"friendly_name": "web", "status": 1}}
        assert monitor._running is True
        assert monitor._task is not None
        assert monitor._task.get_name() == "uptime-kuma-loop"

        await monitor.stop()

    async def test_failed_connect_does_not_start_loop(self, monkeypatch):
        _enable_uptime_kuma()
        fake_client = FakeUptimeKumaClient(connect_result=False)
        _patch_client(monkeypatch, fake_client)
        monitor = UptimeKumaMonitor()

        await monitor.start()

        # The client is kept so the integration recovers once Uptime-Kuma is reachable
        assert monitor.client is fake_client
        assert fake_client.close_calls == 1
        assert monitor._running is False
        assert monitor._task is None

    async def test_restart_still_works_after_failed_startup_connection(self, monkeypatch):
        """A failed initial connect must not stop later DOWN monitors requesting a restart."""
        _enable_uptime_kuma()
        _add_mapping("web", "Web")
        fake_client = FakeUptimeKumaClient(
            connect_result=False, monitors=[{"friendly_name": "Web", "status": 0}]
        )
        _patch_client(monkeypatch, fake_client)
        monitor = UptimeKumaMonitor()
        await monitor.start()

        assert await monitor.should_restart_from_uptime_kuma("web") is True

    async def test_failed_start_does_not_close_a_newer_startups_client(self, monkeypatch):
        """An overlapping stop()/start() must not have its client closed by an older failure."""
        _enable_uptime_kuma()
        client_a = FakeUptimeKumaClient(connect_result=False)
        client_b = FakeUptimeKumaClient(connect_result=True)
        monitor = UptimeKumaMonitor()

        async def _connect_a():
            # While A is connecting, another request stops and starts the monitor
            await monitor.stop()
            monitor.client = cast("UptimeKumaClient", client_b)
            return False

        client_a.connect = _connect_a
        _patch_client(monkeypatch, client_a)

        await monitor.start()

        assert client_a.close_calls == 2  # closed by stop() and by its own failed start
        assert client_b.close_calls == 0
        assert monitor.client is client_b

    async def test_start_releases_the_previous_clients_session(self, monkeypatch):
        """A second start() must close the client it replaces instead of orphaning its session."""
        _enable_uptime_kuma()
        first = FakeUptimeKumaClient(connect_result=True)
        second = FakeUptimeKumaClient(connect_result=True)
        _patch_client(monkeypatch, first).side_effect = [first, second]
        monitor = UptimeKumaMonitor()

        await monitor.start()
        await monitor.start()

        assert first.close_calls == 1
        assert second.close_calls == 0
        assert monitor.client is second
        await monitor.stop()

    async def test_start_superseded_while_releasing_previous_does_not_connect(self, monkeypatch):
        """If another start() replaces this client during the previous close, don't connect."""
        _enable_uptime_kuma()
        previous = FakeUptimeKumaClient(connect_result=True)
        first = FakeUptimeKumaClient(connect_result=True)
        newer = FakeUptimeKumaClient(connect_result=True)
        monitor = UptimeKumaMonitor()
        monitor.client = cast("UptimeKumaClient", previous)
        connects: list[str] = []

        async def _connect_first():
            connects.append("first")
            return True

        first.connect = _connect_first

        async def _suspended_close():
            # A second enable replaces the client while the first start is still closing
            monitor.client = cast("UptimeKumaClient", newer)

        previous.close = _suspended_close
        _patch_client(monkeypatch, first)

        await monitor.start()

        assert connects == []
        assert monitor.client is newer
        assert monitor._task is None

    async def test_failed_connect_tolerates_error_closing_the_session(self, monkeypatch):
        _enable_uptime_kuma()
        fake_client = FakeUptimeKumaClient(connect_result=False)

        async def _failing_close():
            raise RuntimeError("close failed")

        fake_client.close = _failing_close
        _patch_client(monkeypatch, fake_client)
        monitor = UptimeKumaMonitor()

        await monitor.start()  # must not raise

        assert monitor.client is fake_client
        assert monitor._task is None

    async def test_error_during_connect_releases_session_and_keeps_client(self, monkeypatch):
        _enable_uptime_kuma()
        fake_client = FakeUptimeKumaClient(connect_result=True)

        async def _raise():
            raise RuntimeError("boom")

        fake_client.connect = _raise
        _patch_client(monkeypatch, fake_client)
        monitor = UptimeKumaMonitor()

        await monitor.start()  # must not raise

        assert monitor.client is fake_client
        assert fake_client.close_calls == 1
        assert monitor._task is None

    async def test_error_after_connect_releases_session_and_keeps_client(self, monkeypatch):
        _enable_uptime_kuma()
        fake_client = FakeUptimeKumaClient(
            connect_result=True, get_all_monitors_error=RuntimeError("boom")
        )
        _patch_client(monkeypatch, fake_client)
        monitor = UptimeKumaMonitor()
        monitor._refresh_monitor_cache = fake_client.get_all_monitors  # type: ignore[method-assign]

        await monitor.start()  # must not raise

        assert monitor.client is fake_client
        assert fake_client.close_calls == 1
        assert monitor._task is None

    async def test_unexpected_error_is_caught_and_logged(self, monkeypatch):
        _enable_uptime_kuma()

        def _raise(*a, **k):
            raise RuntimeError("boom")

        monkeypatch.setattr(uptime_kuma_monitor_module, "UptimeKumaClient", _raise)
        monitor = UptimeKumaMonitor()

        await monitor.start()  # must not raise

        assert monitor._running is False


@pytest.mark.asyncio
class TestStop:
    async def test_stop_without_task_is_a_noop(self):
        monitor = UptimeKumaMonitor()

        await monitor.stop()  # must not raise

        assert monitor._running is False

    async def test_stop_cancels_running_task(self, monkeypatch):
        _enable_uptime_kuma()
        fake_client = FakeUptimeKumaClient(connect_result=True, monitors=[])
        _patch_client(monkeypatch, fake_client)
        monitor = UptimeKumaMonitor()
        await monitor.start()
        task = monitor._task
        assert task is not None

        await monitor.stop()

        assert monitor._running is False
        assert task.cancelled() or task.done()
        assert fake_client.close_calls == 1
        assert monitor.client is fake_client

    async def test_restart_still_works_after_stop_without_start(self, monkeypatch):
        """After stop(), with no start() (re-enabled via config alone), restarts must still work."""
        _enable_uptime_kuma()
        _add_mapping("web", "Web")
        fake_client = FakeUptimeKumaClient(
            connect_result=True, monitors=[{"friendly_name": "Web", "status": 0}]
        )
        _patch_client(monkeypatch, fake_client)
        monitor = UptimeKumaMonitor()
        await monitor.start()
        await monitor.stop()

        assert await monitor.should_restart_from_uptime_kuma("web") is True

    async def test_stop_swallows_error_closing_the_client(self):
        monitor = UptimeKumaMonitor()
        fake_client = FakeUptimeKumaClient()

        async def _failing_close():
            raise RuntimeError("close failed")

        fake_client.close = _failing_close
        monitor.client = cast("UptimeKumaClient", fake_client)

        await monitor.stop()  # must not raise

        assert monitor.client is fake_client

    async def test_stop_logs_and_swallows_unexpected_task_error(self):
        monitor = UptimeKumaMonitor()
        monitor._running = True

        async def _failing():
            raise RuntimeError("unexpected failure")

        monitor._task = asyncio.create_task(_failing())
        await asyncio.sleep(0)  # let the task fail before stop() awaits it

        await monitor.stop()  # must not raise

        assert monitor._running is False

    async def test_stop_inspects_the_task_it_awaited_not_a_replacement(self):
        """An overlapping start() replacing ``_task`` mid-stop must not break stop()."""
        monitor = UptimeKumaMonitor()
        monitor._running = True

        never = asyncio.Event()  # sleep() is patched in unit tests, so wait on an event

        async def _wait_forever() -> None:
            await never.wait()

        async def _old_loop():
            try:
                await never.wait()
            finally:
                # The overlapping start() installs a still-pending replacement
                monitor._task = asyncio.create_task(_wait_forever())

        monitor._task = asyncio.create_task(_old_loop())
        await asyncio.sleep(0)

        await monitor.stop()  # must not raise InvalidStateError

        replacement = monitor._task
        assert replacement is not None
        assert not replacement.done()
        replacement.cancel()
        await asyncio.gather(replacement, return_exceptions=True)


@pytest.mark.asyncio
class TestRefreshMonitorCache:
    async def test_noop_when_client_not_initialized(self):
        monitor = UptimeKumaMonitor()

        await monitor._refresh_monitor_cache()

        assert monitor._monitor_cache == {}

    async def test_caches_monitors_by_friendly_name(self):
        monitor = UptimeKumaMonitor()
        _install_client(
            monitor,
            FakeUptimeKumaClient(
                monitors=[
                    {"friendly_name": "web", "status": 1},
                    {"friendly_name": "db", "status": 0},
                ]
            ),
        )

        await monitor._refresh_monitor_cache()

        assert set(monitor._monitor_cache) == {"web", "db"}

    async def test_failed_fetch_leaves_empty_cache(self):
        monitor = UptimeKumaMonitor()
        _install_client(monitor, FakeUptimeKumaClient(get_all_monitors_fails=True))

        await monitor._refresh_monitor_cache()

        assert monitor._monitor_cache == {}


@pytest.mark.asyncio
class TestUpdateStatusCache:
    async def test_no_mappings_configured_clears_cached_statuses_without_fetching(self):
        monitor = UptimeKumaMonitor()
        monitor._container_status_cache["web"] = 0
        fake_client = FakeUptimeKumaClient()
        _install_client(monitor, fake_client)

        await monitor._update_status_cache()

        assert monitor._container_status_cache == {}
        assert fake_client.get_all_monitors_calls == 0

    async def test_caches_status_for_each_mapping(self):
        _add_mapping("web", "Web Monitor")
        _add_mapping("db", "DB Monitor")
        monitor = UptimeKumaMonitor()
        fake_client = FakeUptimeKumaClient(
            monitors=[
                {"friendly_name": "Web Monitor", "status": 1},
                {"friendly_name": "DB Monitor", "status": 0},
            ]
        )
        _install_client(monitor, fake_client)

        await monitor._update_status_cache()

        assert monitor._container_status_cache == {"web": 1, "db": 0}
        assert fake_client.get_all_monitors_calls == 1

    async def test_fetches_metrics_once_regardless_of_mapping_count(self):
        """Regression test for #94: N mapped containers must not cause N /metrics fetches."""
        _add_mapping("web", "Web Monitor")
        _add_mapping("db", "DB Monitor")
        _add_mapping("cache", "Cache Monitor")
        monitor = UptimeKumaMonitor()
        fake_client = FakeUptimeKumaClient(
            monitors=[
                {"friendly_name": "Web Monitor", "status": 1},
                {"friendly_name": "DB Monitor", "status": 0},
                {"friendly_name": "Cache Monitor", "status": 1},
            ]
        )
        _install_client(monitor, fake_client)

        await monitor._update_status_cache()

        assert monitor._container_status_cache == {"web": 1, "db": 0, "cache": 1}
        assert fake_client.get_all_monitors_calls == 1

    async def test_missing_monitor_status_is_skipped(self):
        _add_mapping("web", "Unknown Monitor")
        monitor = UptimeKumaMonitor()
        _install_client(
            monitor,
            FakeUptimeKumaClient(monitors=[{"friendly_name": "Other Monitor", "status": 1}]),
        )

        await monitor._update_status_cache()

        assert monitor._container_status_cache == {}

    async def test_vanished_monitor_among_other_monitors_clears_stale_status(self):
        _add_mapping("web", "Web Monitor")
        monitor = UptimeKumaMonitor()
        monitor._container_status_cache["web"] = 0
        _install_client(
            monitor,
            FakeUptimeKumaClient(monitors=[{"friendly_name": "Other Monitor", "status": 1}]),
        )

        await monitor._update_status_cache()

        assert monitor._container_status_cache == {}

    async def test_last_mapped_monitor_disappearing_clears_cached_down_status(self):
        # A successful fetch that returns [] is a valid refresh, not a failure.
        _enable_uptime_kuma(auto_restart_on_down=True)
        _add_mapping("web", "Web Monitor")
        monitor = UptimeKumaMonitor()
        monitor._container_status_cache["web"] = 0
        _install_client(monitor, FakeUptimeKumaClient(monitors=[]))

        await monitor._update_status_cache()

        assert monitor._container_status_cache == {}
        assert await monitor.should_restart_from_uptime_kuma("web") is False

    async def test_failed_fetch_preserves_cached_down_status(self):
        # The real client returns None (not []) when the request fails.
        _add_mapping("web", "Web Monitor")
        monitor = UptimeKumaMonitor()
        fake_client = FakeUptimeKumaClient(monitors=[{"friendly_name": "Web Monitor", "status": 0}])
        _install_client(monitor, fake_client)

        await monitor._update_status_cache()
        fake_client.get_all_monitors_fails = True

        await monitor._update_status_cache()

        assert monitor._container_status_cache == {"web": 0}

    async def test_failed_fetch_drops_remapped_status_and_preserves_other_container(self):
        _add_mapping("web", "Old Monitor")
        _add_mapping("db", "DB Monitor")
        monitor = UptimeKumaMonitor()
        fake_client = FakeUptimeKumaClient(
            monitors=[
                {"friendly_name": "Old Monitor", "status": 0},
                {"friendly_name": "DB Monitor", "status": 1},
            ]
        )
        _install_client(monitor, fake_client)

        await monitor._update_status_cache()
        config = config_manager.get_config()
        config.uptime_kuma_mappings = [
            UptimeKumaMapping(container_id="web", monitor_friendly_name="New Monitor"),
            UptimeKumaMapping(container_id="db", monitor_friendly_name="DB Monitor"),
        ]
        config_manager.update_config(config)
        fake_client.get_all_monitors_fails = True

        await monitor._update_status_cache()

        assert monitor.get_container_status("web") is None
        assert monitor.get_container_status("db") == 1

    async def test_failed_fetch_drops_status_when_its_source_mapping_is_removed(self):
        _add_mapping("web", "Monitor A")
        _add_mapping("web", "Monitor B")
        monitor = UptimeKumaMonitor()
        fake_client = FakeUptimeKumaClient(
            monitors=[
                {"friendly_name": "Monitor A", "status": 1},
                {"friendly_name": "Monitor B", "status": 0},
            ]
        )
        _install_client(monitor, fake_client)

        await monitor._update_status_cache()
        assert monitor.get_container_status("web") == 0

        config = config_manager.get_config()
        config.uptime_kuma_mappings = [
            UptimeKumaMapping(container_id="web", monitor_friendly_name="Monitor A")
        ]
        config_manager.update_config(config)
        fake_client.get_all_monitors_fails = True

        await monitor._update_status_cache()

        assert monitor.get_container_status("web") is None

    async def test_missing_client_is_treated_as_failed_fetch_and_keeps_configured_status(
        self, caplog
    ):
        _add_mapping("web", "Web Monitor")
        monitor = UptimeKumaMonitor()
        monitor.client = None
        monitor._container_status_cache["web"] = 1
        monitor._container_status_mapping_cache["web"] = "Web Monitor"
        monitor._container_status_cache["old"] = 0
        monitor._container_status_mapping_cache["old"] = "Old Monitor"

        await monitor._update_status_cache()

        assert monitor._container_status_cache == {"web": 1}
        assert "Uptime-Kuma client not initialized" in caplog.text

    async def test_status_for_unmapped_container_is_dropped(self):
        _add_mapping("web", "Web Monitor")
        monitor = UptimeKumaMonitor()
        monitor._container_status_cache["old"] = 0
        _install_client(
            monitor,
            FakeUptimeKumaClient(monitors=[{"friendly_name": "Web Monitor", "status": 1}]),
        )

        await monitor._update_status_cache()

        assert monitor._container_status_cache == {"web": 1}

    @pytest.mark.parametrize(
        "monitor_names",
        [("Web Monitor", "Deleted Monitor"), ("Deleted Monitor", "Web Monitor")],
        ids=["present-mapping-first", "present-mapping-last"],
    )
    async def test_duplicate_mappings_keep_status_from_present_monitor(self, monitor_names):
        for monitor_name in monitor_names:
            _add_mapping("web", monitor_name)
        monitor = UptimeKumaMonitor()
        _install_client(
            monitor,
            FakeUptimeKumaClient(monitors=[{"friendly_name": "Web Monitor", "status": 0}]),
        )

        await monitor._update_status_cache()

        assert monitor._container_status_cache == {"web": 0}

    @pytest.mark.parametrize(
        "statuses",
        [(1, 0), (0, 1)],
        ids=["up-then-down", "down-then-up"],
    )
    async def test_duplicate_friendly_name_is_ambiguous_and_not_cached(self, statuses, caplog):
        """Two monitors sharing the mapped name must not resolve to either one."""
        _add_mapping("db", "Database")
        monitor = UptimeKumaMonitor()
        _install_client(
            monitor,
            FakeUptimeKumaClient(
                monitors=[
                    {"friendly_name": "Database", "status": statuses[0]},
                    {"friendly_name": "Database", "status": statuses[1]},
                ]
            ),
        )

        with caplog.at_level(logging.WARNING):
            await monitor._update_status_cache()

        assert monitor._container_status_cache == {}
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert warnings[0].getMessage() == (
            "Uptime-Kuma monitor name 'Database' mapped to db matches 2 monitors - "
            "ignoring its status because the name is ambiguous, so it will not "
            "trigger an automatic restart"
        )

    async def test_ambiguous_name_warns_once_until_it_is_unique_again(self, caplog):
        _add_mapping("db", "Database")
        monitor = UptimeKumaMonitor()
        duplicates = [
            {"friendly_name": "Database", "status": 0},
            {"friendly_name": "Database", "status": 1},
        ]
        fake_client = FakeUptimeKumaClient(monitors=duplicates)
        _install_client(monitor, fake_client)

        def ambiguity_warnings() -> int:
            return sum(
                r.levelno == logging.WARNING and "ambiguous" in r.getMessage()
                for r in caplog.records
            )

        with caplog.at_level(logging.WARNING):
            await monitor._update_status_cache()
            await monitor._update_status_cache()
            assert ambiguity_warnings() == 1

            fake_client.monitors = [{"friendly_name": "Database", "status": 0}]
            await monitor._update_status_cache()
            assert monitor._container_status_cache == {"db": 0}

            fake_client.monitors = duplicates
            await monitor._update_status_cache()
            assert ambiguity_warnings() == 2
            assert monitor._container_status_cache == {}

    async def test_duplicate_mapping_entries_warn_once_and_get_no_status(self, caplog):
        """Identical mapping entries for one container must not warn once per entry."""
        _add_mapping("db", "Database")
        _add_mapping("db", "Database")
        monitor = UptimeKumaMonitor()
        _install_client(
            monitor,
            FakeUptimeKumaClient(
                monitors=[
                    {"friendly_name": "Database", "status": 1},
                    {"friendly_name": "Database", "status": 0},
                ]
            ),
        )

        with caplog.at_level(logging.WARNING):
            await monitor._update_status_cache()

        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert monitor._container_status_cache == {}

    async def test_each_newly_ambiguous_mapping_is_warned_about(self, caplog):
        _add_mapping("db", "Database")
        _add_mapping("web", "Web Monitor")
        monitor = UptimeKumaMonitor()
        fake_client = FakeUptimeKumaClient(
            monitors=[
                {"friendly_name": "Database", "status": 1},
                {"friendly_name": "Database", "status": 1},
                {"friendly_name": "Web Monitor", "status": 1},
            ]
        )
        _install_client(monitor, fake_client)

        with caplog.at_level(logging.WARNING):
            await monitor._update_status_cache()
            fake_client.monitors = [
                *fake_client.monitors,
                {"friendly_name": "Web Monitor", "status": 0},
            ]
            await monitor._update_status_cache()

        warned = sorted(
            r.getMessage().split(" mapped to ")[1].split(" ")[0]
            for r in caplog.records
            if r.levelno == logging.WARNING
        )
        assert warned == ["db", "web"]
        assert monitor._container_status_cache == {}

    async def test_duplicate_friendly_name_clears_previously_cached_status(self):
        """A status cached before the name became ambiguous must not survive."""
        _add_mapping("db", "Database")
        monitor = UptimeKumaMonitor()
        monitor._container_status_cache["db"] = 0
        _install_client(
            monitor,
            FakeUptimeKumaClient(
                monitors=[
                    {"friendly_name": "Database", "status": 1},
                    {"friendly_name": "Database", "status": 1},
                ]
            ),
        )

        await monitor._update_status_cache()

        assert monitor._container_status_cache == {}

    async def test_duplicate_name_does_not_affect_other_mappings(self):
        _add_mapping("db", "Database")
        _add_mapping("web", "Web Monitor")
        monitor = UptimeKumaMonitor()
        _install_client(
            monitor,
            FakeUptimeKumaClient(
                monitors=[
                    {"friendly_name": "Database", "status": 0},
                    {"friendly_name": "Web Monitor", "status": 0},
                    {"friendly_name": "Database", "status": 1},
                ]
            ),
        )

        await monitor._update_status_cache()

        assert monitor._container_status_cache == {"web": 0}

    @pytest.mark.parametrize(
        "mapped_names",
        [("Database", "Web Monitor"), ("Web Monitor", "Database")],
        ids=["ambiguous-first", "ambiguous-last"],
    )
    async def test_container_with_any_ambiguous_mapping_gets_no_status(self, mapped_names):
        """A container's other, unique mapping must not restore a status that its
        ambiguous mapping dropped, whatever order the mappings are stored in."""
        for name in mapped_names:
            _add_mapping("db", name)
        _add_mapping("web", "Web Monitor")
        monitor = UptimeKumaMonitor()
        monitor._container_status_cache["db"] = 0
        _install_client(
            monitor,
            FakeUptimeKumaClient(
                monitors=[
                    {"friendly_name": "Database", "status": 1},
                    {"friendly_name": "Web Monitor", "status": 0},
                    {"friendly_name": "Database", "status": 0},
                ]
            ),
        )

        await monitor._update_status_cache()

        assert monitor._container_status_cache == {"web": 0}

    async def test_error_fetching_metrics_is_logged_and_leaves_cache_unchanged(self, caplog):
        _add_mapping("web", "Web Monitor")
        monitor = UptimeKumaMonitor()
        fake_client = FakeUptimeKumaClient(monitors=[{"friendly_name": "Web Monitor", "status": 1}])
        _install_client(monitor, fake_client)

        await monitor._update_status_cache()
        fake_client.get_all_monitors_error = RuntimeError("upstream error")

        with caplog.at_level(logging.ERROR):
            await monitor._update_status_cache()

        assert monitor._container_status_cache == {"web": 1}
        assert fake_client.get_all_monitors_calls == 2
        assert any(
            record.levelno == logging.ERROR
            and "upstream error" in record.getMessage()
            and not record.exc_info
            for record in caplog.records
        )


class TestGetContainerStatus:
    def test_returns_none_for_unknown_container(self):
        monitor = UptimeKumaMonitor()

        assert monitor.get_container_status("web") is None

    def test_returns_cached_status(self):
        monitor = UptimeKumaMonitor()
        monitor._container_status_cache["web"] = 1

        assert monitor.get_container_status("web") == 1


class TestIsContainerMapped:
    def test_false_when_no_mappings(self):
        monitor = UptimeKumaMonitor()

        assert monitor.is_container_mapped("web") is False

    def test_true_when_container_is_mapped(self):
        _add_mapping("web", "Web Monitor")
        monitor = UptimeKumaMonitor()

        assert monitor.is_container_mapped("web") is True

    def test_false_for_unmapped_container(self):
        _add_mapping("web", "Web Monitor")
        monitor = UptimeKumaMonitor()

        assert monitor.is_container_mapped("other") is False


@pytest.mark.asyncio
class TestShouldRestartFromUptimeKuma:
    async def test_false_when_auto_restart_disabled(self):
        _enable_uptime_kuma(auto_restart_on_down=False)
        _add_mapping("web", "Web Monitor")
        monitor = UptimeKumaMonitor()
        fake_client = FakeUptimeKumaClient(monitors=[{"friendly_name": "Web Monitor", "status": 0}])
        _install_client(monitor, fake_client)

        result = await monitor.should_restart_from_uptime_kuma("web")

        assert result is False
        assert fake_client.get_all_monitors_calls == 0  # cache refresh skipped entirely

    async def test_false_when_integration_disabled_despite_cached_down(self):
        _enable_uptime_kuma(auto_restart_on_down=True)
        _add_mapping("web", "Web Monitor")
        monitor = UptimeKumaMonitor()
        fake_client = FakeUptimeKumaClient(monitors=[{"friendly_name": "Web Monitor", "status": 0}])
        _install_client(monitor, fake_client)
        assert await monitor.should_restart_from_uptime_kuma("web") is True
        calls_before = fake_client.get_all_monitors_calls

        config = config_manager.get_config()
        config.uptime_kuma.enabled = False
        config_manager.update_config(config)

        assert await monitor.should_restart_from_uptime_kuma("web") is False
        assert fake_client.get_all_monitors_calls == calls_before  # no refresh when disabled

    async def test_false_when_disabled_during_cache_refresh(self, monkeypatch):
        _enable_uptime_kuma(auto_restart_on_down=True)
        _add_mapping("web", "Web Monitor")
        monitor = UptimeKumaMonitor()
        original_update = monitor._update_status_cache

        async def refresh_then_disable_mid_flight():
            await original_update()  # leaves a DOWN status cached
            config = config_manager.get_config()
            config.uptime_kuma.enabled = False
            config_manager.update_config(config)

        _install_client(
            monitor,
            FakeUptimeKumaClient(monitors=[{"friendly_name": "Web Monitor", "status": 0}]),
        )
        monkeypatch.setattr(monitor, "_update_status_cache", refresh_then_disable_mid_flight)

        assert await monitor.should_restart_from_uptime_kuma("web") is False
        assert monitor.get_container_status("web") == 0  # DOWN was cached, yet no restart

    async def test_stop_clears_cached_statuses(self):
        monitor = UptimeKumaMonitor()
        monitor._container_status_cache["web"] = 0
        monitor._container_status_mapping_cache["web"] = "Web Monitor"

        await monitor.stop()

        assert monitor.get_container_status("web") is None
        assert monitor._container_status_mapping_cache == {}

    async def test_false_when_container_not_mapped(self):
        _enable_uptime_kuma(auto_restart_on_down=True)
        monitor = UptimeKumaMonitor()
        _install_client(
            monitor,
            FakeUptimeKumaClient(monitors=[{"friendly_name": "Web Monitor", "status": 0}]),
        )

        assert await monitor.should_restart_from_uptime_kuma("web") is False

    @pytest.mark.parametrize(
        ("status", "restart"),
        [
            pytest.param(0, True, id="down"),
            pytest.param(1, False, id="up"),
            pytest.param(2, False, id="pending"),
            pytest.param(3, False, id="maintenance"),
        ],
    )
    async def test_only_a_down_monitor_requests_a_restart(self, status, restart):
        _enable_uptime_kuma(auto_restart_on_down=True)
        _add_mapping("web", "Web Monitor")
        monitor = UptimeKumaMonitor()
        _install_client(
            monitor,
            FakeUptimeKumaClient(monitors=[{"friendly_name": "Web Monitor", "status": status}]),
        )

        assert await monitor.should_restart_from_uptime_kuma("web") is restart

    async def test_remapped_container_does_not_restart_from_stale_down_status_during_outage(
        self,
    ):
        _enable_uptime_kuma(auto_restart_on_down=True)
        _add_mapping("web", "Old Monitor")
        monitor = UptimeKumaMonitor()
        fake_client = FakeUptimeKumaClient(monitors=[{"friendly_name": "Old Monitor", "status": 0}])
        _install_client(monitor, fake_client)

        assert await monitor.should_restart_from_uptime_kuma("web") is True

        config = config_manager.get_config()
        config.uptime_kuma_mappings = [
            UptimeKumaMapping(container_id="web", monitor_friendly_name="New Monitor")
        ]
        config_manager.update_config(config)
        fake_client.get_all_monitors_fails = True

        assert await monitor.should_restart_from_uptime_kuma("web") is False
        assert monitor.get_container_status("web") is None

    async def test_false_when_monitor_vanished_after_being_down(self):
        _enable_uptime_kuma(auto_restart_on_down=True)
        _add_mapping("web", "Web Monitor")
        monitor = UptimeKumaMonitor()
        fake_client = FakeUptimeKumaClient(monitors=[{"friendly_name": "Web Monitor", "status": 0}])
        _install_client(monitor, fake_client)
        assert await monitor.should_restart_from_uptime_kuma("web") is True

        fake_client.monitors = [{"friendly_name": "Other Monitor", "status": 1}]

        assert await monitor.should_restart_from_uptime_kuma("web") is False

    @pytest.mark.parametrize(
        "statuses",
        [(1, 0), (0, 1), (0, 0)],
        ids=["up-then-down", "down-then-up", "both-down"],
    )
    async def test_false_when_mapped_name_matches_several_monitors(self, statuses):
        """An ambiguous monitor identity must never produce a restart decision."""
        _enable_uptime_kuma(auto_restart_on_down=True)
        _add_mapping("db", "Database")
        monitor = UptimeKumaMonitor()
        _install_client(
            monitor,
            FakeUptimeKumaClient(
                monitors=[
                    {"friendly_name": "Database", "status": statuses[0]},
                    {"friendly_name": "Database", "status": statuses[1]},
                ]
            ),
        )

        assert await monitor.should_restart_from_uptime_kuma("db") is False
        assert monitor.get_container_status("db") is None

    async def test_false_for_duplicate_names_parsed_from_real_metrics(self):
        """End to end from the /metrics parser: Uptime-Kuma reports two monitors
        named "Database" (distinct monitor_id labels), one UP and one DOWN."""
        metrics = (
            'monitor_status{monitor_id="7",monitor_name="Database",'
            'monitor_url="",monitor_hostname="db-a",monitor_port="5432"} 1\n'
            'monitor_status{monitor_id="9",monitor_name="Database",'
            'monitor_url="",monitor_hostname="db-b",monitor_port="5432"} 0\n'
        )
        client = UptimeKumaClient("http://kuma.example", "token")
        parsed = client._parse_monitors_from_metrics(metrics)
        _enable_uptime_kuma(auto_restart_on_down=True)
        _add_mapping("db", "Database")
        monitor = UptimeKumaMonitor()
        _install_client(monitor, FakeUptimeKumaClient(monitors=parsed))

        assert len(parsed) == 2
        assert await monitor.should_restart_from_uptime_kuma("db") is False

    async def test_false_when_another_mapping_of_the_container_is_ambiguous(self):
        _enable_uptime_kuma(auto_restart_on_down=True)
        _add_mapping("db", "Database")
        _add_mapping("db", "Web Monitor")
        monitor = UptimeKumaMonitor()
        _install_client(
            monitor,
            FakeUptimeKumaClient(
                monitors=[
                    {"friendly_name": "Database", "status": 1},
                    {"friendly_name": "Database", "status": 1},
                    {"friendly_name": "Web Monitor", "status": 0},
                ]
            ),
        )

        assert await monitor.should_restart_from_uptime_kuma("db") is False

    async def test_false_when_mapped_name_becomes_ambiguous_after_down(self):
        _enable_uptime_kuma(auto_restart_on_down=True)
        _add_mapping("db", "Database")
        monitor = UptimeKumaMonitor()
        fake_client = FakeUptimeKumaClient(monitors=[{"friendly_name": "Database", "status": 0}])
        _install_client(monitor, fake_client)
        assert await monitor.should_restart_from_uptime_kuma("db") is True

        fake_client.monitors = [
            {"friendly_name": "Database", "status": 1},
            {"friendly_name": "Database", "status": 0},
        ]

        assert await monitor.should_restart_from_uptime_kuma("db") is False

    async def test_false_when_status_unavailable(self):
        _enable_uptime_kuma(auto_restart_on_down=True)
        _add_mapping("web", "Web Monitor")
        monitor = UptimeKumaMonitor()
        _install_client(monitor, FakeUptimeKumaClient(monitors=[]))

        assert await monitor.should_restart_from_uptime_kuma("web") is False


@pytest.mark.asyncio
class TestMonitoringLoop:
    async def test_refreshes_ahead_of_each_check_and_resyncs_after_an_error(self, monkeypatch):
        """Each refresh is 20% of the interval ahead of its check; an error restarts the schedule."""
        config = config_manager.get_config()
        config.monitor.interval_seconds = 50
        config_manager.update_config(config)
        monitor = UptimeKumaMonitor()
        monitor._running = True
        now = 1000.0
        delays: list[float] = []
        # (seconds each refresh takes, error it raises); the last one stops the loop
        refreshes = iter([(5, None), (100, RuntimeError("transient failure")), (0, None)])

        async def fake_sleep(delay):
            nonlocal now
            delays.append(delay)
            now += delay

        async def fake_update():
            nonlocal now
            duration, error = next(refreshes)
            now += duration
            if error:
                raise error
            monitor._running = len(delays) < 3

        monkeypatch.setattr(asyncio.get_running_loop(), "time", lambda: now)
        monkeypatch.setattr(asyncio, "sleep", fake_sleep)
        monkeypatch.setattr(monitor, "_update_status_cache", fake_update)

        await monitor._monitoring_loop()

        # Without the resync the third sleep would be 0, as the second check is long overdue
        assert delays == [40, 45, 40]

    async def test_calls_update_status_cache_each_iteration_until_stopped(self, monkeypatch):
        monitor = UptimeKumaMonitor()
        monitor._running = True
        calls = []

        async def fake_sleep(_delay):
            return None

        async def fake_update():
            calls.append(1)
            if len(calls) >= 2:
                monitor._running = False

        monkeypatch.setattr(asyncio, "sleep", fake_sleep)
        monkeypatch.setattr(monitor, "_update_status_cache", fake_update)

        await monitor._monitoring_loop()

        assert len(calls) == 2

    async def test_loop_error_is_logged_with_a_traceback(self, monkeypatch, caplog):
        monitor = UptimeKumaMonitor()
        monitor._running = True

        async def fake_sleep(_delay):
            return None

        async def failing_update():
            monitor._running = False
            raise RuntimeError("refresh exploded")

        monkeypatch.setattr(asyncio, "sleep", fake_sleep)
        monkeypatch.setattr(monitor, "_update_status_cache", failing_update)

        await monitor._monitoring_loop()

        [record] = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert record.getMessage() == "Error in Uptime-Kuma monitoring loop"
        assert record.exc_info is not None
        assert record.exc_info[0] is RuntimeError

    async def test_cancelled_error_during_sleep_stops_loop_cleanly(self, monkeypatch):
        monitor = UptimeKumaMonitor()
        monitor._running = True

        async def fake_sleep(_delay):
            raise asyncio.CancelledError

        monkeypatch.setattr(asyncio, "sleep", fake_sleep)

        await monitor._monitoring_loop()  # must not raise

    async def test_cancelled_loop_task_ends_as_cancelled(self):
        monitor = UptimeKumaMonitor()
        monitor._running = True
        task = asyncio.create_task(monitor._monitoring_loop())
        await asyncio.sleep(0)

        task.cancel()
        await asyncio.wait({task}, timeout=5)

        assert task.cancelled()

    async def test_stop_propagates_the_callers_timeout_and_still_cleans_up(self):
        monitor = UptimeKumaMonitor()
        monitor.client = AsyncMock()
        monitor._container_status_cache["web"] = False
        release = asyncio.Event()

        async def slow_to_unwind():
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await release.wait()
                raise

        task = asyncio.create_task(slow_to_unwind())
        monitor._task = task
        await asyncio.sleep(0)

        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05):
                await monitor.stop()

        assert not task.done()
        assert monitor._container_status_cache == {}
        monitor.client.close.assert_awaited_once()
        release.set()
        await asyncio.wait({task}, timeout=5)
        assert task.cancelled()

    async def test_error_in_update_status_cache_is_logged_and_loop_continues(self, monkeypatch):
        monitor = UptimeKumaMonitor()
        monitor._running = True
        attempts = []

        async def fake_sleep(_delay):
            return None

        async def flaky_update():
            attempts.append(1)
            if len(attempts) == 1:
                raise RuntimeError("transient failure")
            monitor._running = False

        monkeypatch.setattr(asyncio, "sleep", fake_sleep)
        monkeypatch.setattr(monitor, "_update_status_cache", flaky_update)

        await monitor._monitoring_loop()

        assert len(attempts) == 2
