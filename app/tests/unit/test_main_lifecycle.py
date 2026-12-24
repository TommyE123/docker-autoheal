"""
Unit tests for AutoHealService application lifecycle: startup failure
handling, shutdown ordering, signal handling and the process entry point.

Reuses the mocking approach from test_prometheus_start.py (patching
app.main.DockerClientWrapper / MonitoringEngine / UptimeKumaMonitor /
init_api / notification_manager / start_http_server) rather than
duplicating startup-success coverage already provided there.
"""

import asyncio
import io
import json
import logging
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.main as main_module
from app.config.config_manager import AutoHealEvent, NotificationService
from app.main import (
    EXECUTOR_SHUTDOWN_TIMEOUT_SECONDS,
    EXIT_DIAGNOSTICS_TIMEOUT_SECONDS,
    EXIT_THREAD_GRACE_SECONDS,
    STARTUP_STOP_GRACE_SECONDS,
    UVICORN_GRACEFUL_SHUTDOWN_SECONDS,
    AutoHealService,
    BoundedExecutorShutdownLoop,
    CancelledErrorFilter,
    _exit_bounded,
    get_public_port,
    get_ui_url,
    signal_handler,
)
from app.monitor.auto_discovery import EVENT_THREAD_JOIN_TIMEOUT_SECONDS
from app.notifications.notification_manager import NotificationManager
from app.tests.unit.conftest import wait_until


def current_task_name() -> str:
    """Return the name of the task running the calling coroutine (#283)."""
    task = asyncio.current_task()
    assert task is not None
    return task.get_name()


class TestCancelledErrorFilter:
    """Uvicorn logs a noisy CancelledError traceback during shutdown; it should be dropped."""

    def test_suppresses_cancelled_error_from_uvicorn_error(self):
        record = MagicMock(name="uvicorn.error")
        record.name = "uvicorn.error"
        record.getMessage.return_value = "CancelledError raised during shutdown"

        assert CancelledErrorFilter().filter(record) is False

    def test_allows_other_uvicorn_error_messages(self):
        record = MagicMock()
        record.name = "uvicorn.error"
        record.getMessage.return_value = "some other error"

        assert CancelledErrorFilter().filter(record) is True

    def test_allows_cancelled_error_from_other_loggers(self):
        record = MagicMock()
        record.name = "app.main"
        record.getMessage.return_value = "CancelledError"

        assert CancelledErrorFilter().filter(record) is True


class TestAutoHealServiceStop:
    """AutoHealService.stop() shutdown ordering and per-component error handling."""

    def test_new_service_is_not_running(self):
        service = AutoHealService()

        assert service.running is False
        assert service.docker_client is None
        assert service.monitoring_engine is None
        assert service.uptime_kuma_monitor is None

    @staticmethod
    def _messages(caplog, level):
        return [
            r.getMessage() for r in caplog.records if r.name == "app.main" and r.levelname == level
        ]

    @pytest.mark.asyncio
    async def test_stop_with_no_components_initialized(self, caplog):
        service = AutoHealService()
        service.running = True

        with caplog.at_level("INFO", logger="app.main"):
            await service.stop()

        assert service.running is False
        assert self._messages(caplog, "INFO") == [
            "Stopping Docker Autoheal...",
            "Docker Autoheal stopped",
        ]

    @pytest.mark.asyncio
    async def test_stop_order_kuma_then_engine_then_notifications_then_docker(self):
        service = AutoHealService()
        order = []

        service.uptime_kuma_monitor = MagicMock()
        service.uptime_kuma_monitor.stop = AsyncMock(side_effect=lambda: order.append("kuma"))
        service.monitoring_engine = MagicMock()
        service.monitoring_engine.stop = AsyncMock(side_effect=lambda: order.append("engine"))
        service.notification_manager = MagicMock()
        service.notification_manager.stop = AsyncMock(
            side_effect=lambda: order.append("notifications")
        )
        service.docker_client = MagicMock()
        service.docker_client.close = MagicMock(side_effect=lambda: order.append("docker"))

        await service.stop()

        assert order == ["kuma", "engine", "notifications", "docker"]

    @pytest.mark.asyncio
    async def test_stop_stops_notification_manager(self):
        service = AutoHealService()
        service.notification_manager = MagicMock()
        service.notification_manager.stop = AsyncMock()

        await service.stop()

        service.notification_manager.stop.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_stop_continues_after_notification_manager_stop_raises(self, caplog):
        service = AutoHealService()
        service.notification_manager = MagicMock()
        service.notification_manager.stop = AsyncMock(side_effect=RuntimeError("notif boom"))
        service.docker_client = MagicMock()

        with caplog.at_level("WARNING", logger="app.main"):
            await service.stop()

        service.docker_client.close.assert_called_once()
        assert service.running is False
        [record] = [r for r in caplog.records if r.levelname == "WARNING"]
        assert record.getMessage() == "Error stopping notification manager: notif boom"
        assert record.exc_info is not None
        assert isinstance(record.exc_info[1], RuntimeError)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cancelled_step", ["kuma", "engine", "notifications"])
    async def test_stop_closes_docker_when_cancelled_mid_shutdown(self, cancelled_step):
        # CancelledError is not an Exception, so the per-step handlers do not catch
        # it; the Docker client must still be closed before it propagates.
        service = AutoHealService()
        service.uptime_kuma_monitor = MagicMock()
        service.uptime_kuma_monitor.stop = AsyncMock()
        service.monitoring_engine = MagicMock()
        service.monitoring_engine.stop = AsyncMock()
        service.notification_manager = MagicMock()
        service.notification_manager.stop = AsyncMock()
        service.docker_client = MagicMock()
        step = {
            "kuma": service.uptime_kuma_monitor,
            "engine": service.monitoring_engine,
            "notifications": service.notification_manager,
        }[cancelled_step]
        step.stop.side_effect = asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await service.stop()

        service.docker_client.close.assert_called_once()
        assert service.running is False

    @pytest.mark.asyncio
    async def test_stop_still_stops_other_components_when_kuma_stop_is_cancelled(self):
        service = AutoHealService()
        service.uptime_kuma_monitor = MagicMock()
        service.uptime_kuma_monitor.stop = AsyncMock(side_effect=asyncio.CancelledError)
        service.monitoring_engine = MagicMock()
        service.monitoring_engine.stop = AsyncMock()
        service.notification_manager = MagicMock()
        service.notification_manager.stop = AsyncMock()
        service.docker_client = MagicMock()

        with pytest.raises(asyncio.CancelledError):
            await service.stop()

        service.monitoring_engine.stop.assert_awaited_once()
        service.notification_manager.stop.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_stop_continues_after_kuma_stop_raises(self, caplog):
        service = AutoHealService()
        service.uptime_kuma_monitor = MagicMock()
        service.uptime_kuma_monitor.stop = AsyncMock(side_effect=RuntimeError("kuma boom"))
        service.monitoring_engine = MagicMock()
        service.monitoring_engine.stop = AsyncMock()
        service.notification_manager = MagicMock()
        service.notification_manager.stop = AsyncMock()
        service.docker_client = MagicMock()

        with caplog.at_level("WARNING", logger="app.main"):
            await service.stop()

        service.monitoring_engine.stop.assert_awaited_once()
        service.notification_manager.stop.assert_awaited_once()
        service.docker_client.close.assert_called_once()
        assert self._messages(caplog, "WARNING") == [
            "Error stopping Uptime-Kuma monitor: kuma boom"
        ]
        [record] = [r for r in caplog.records if r.levelname == "WARNING"]
        assert record.exc_info is not None
        assert isinstance(record.exc_info[1], RuntimeError)

    @pytest.mark.asyncio
    async def test_stop_continues_after_engine_stop_raises(self, caplog):
        service = AutoHealService()
        service.monitoring_engine = MagicMock()
        service.monitoring_engine.stop = AsyncMock(side_effect=RuntimeError("engine boom"))
        service.notification_manager = MagicMock()
        service.notification_manager.stop = AsyncMock()
        service.docker_client = MagicMock()

        with caplog.at_level("WARNING", logger="app.main"):
            await service.stop()

        service.notification_manager.stop.assert_awaited_once()
        service.docker_client.close.assert_called_once()
        assert self._messages(caplog, "WARNING") == [
            "Error stopping monitoring engine: engine boom"
        ]
        [record] = [r for r in caplog.records if r.levelname == "WARNING"]
        assert record.exc_info is not None
        assert isinstance(record.exc_info[1], RuntimeError)

    @pytest.mark.asyncio
    async def test_stop_swallows_docker_close_error(self, caplog):
        service = AutoHealService()
        service.docker_client = MagicMock()
        service.docker_client.close.side_effect = RuntimeError("close boom")

        with caplog.at_level("WARNING", logger="app.main"):
            await service.stop()  # must not raise

        assert service.running is False
        assert self._messages(caplog, "WARNING") == ["Error closing Docker client: close boom"]
        [record] = [r for r in caplog.records if r.levelname == "WARNING"]
        assert record.exc_info is not None
        assert isinstance(record.exc_info[1], RuntimeError)


class TestConcurrentShutdown:
    """The engine and notification manager stop together, so their bounded waits overlap (#296)."""

    @staticmethod
    def _gated_service():
        """
        A service whose engine and notification stops block until their gate is set.

        Returns the service, its Docker client mock, the gates, an event per stop set once it
        has started, and the names of the stops that were cancelled.
        """
        service = AutoHealService()
        gates = {name: asyncio.Event() for name in ("engine", "notifications")}
        started = {name: asyncio.Event() for name in gates}
        cancelled: set[str] = set()

        def gated(name):
            async def stop():
                started[name].set()
                try:
                    await gates[name].wait()
                except asyncio.CancelledError:
                    cancelled.add(name)
                    raise

            return AsyncMock(side_effect=stop)

        service.monitoring_engine = MagicMock()
        service.monitoring_engine.stop = gated("engine")
        service.notification_manager = MagicMock()
        service.notification_manager.stop = gated("notifications")
        docker = MagicMock()
        service.docker_client = docker
        return service, docker, gates, started, cancelled

    @pytest.mark.asyncio
    async def test_engine_and_notification_stops_overlap(self):
        service, docker, gates, started, _cancelled = self._gated_service()

        stop_task = asyncio.create_task(service.stop())
        # Both stops begin while the other is still blocked: they overlap instead of adding up
        await asyncio.wait_for(started["engine"].wait(), timeout=5)
        await asyncio.wait_for(started["notifications"].wait(), timeout=5)
        assert not stop_task.done()
        docker.close.assert_not_called()

        gates["notifications"].set()
        await asyncio.sleep(0)
        assert not stop_task.done()  # still waiting for the engine

        gates["engine"].set()
        await asyncio.wait_for(stop_task, timeout=5)
        docker.close.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failing", ["engine", "notifications"])
    async def test_a_failing_stop_does_not_cut_the_other_short(self, failing, caplog):
        service, docker, gates, started, _cancelled = self._gated_service()
        other = "notifications" if failing == "engine" else "engine"
        component = {
            "engine": service.monitoring_engine,
            "notifications": service.notification_manager,
        }
        component[failing].stop.side_effect = RuntimeError(f"{failing} boom")

        with caplog.at_level("WARNING", logger="app.main"):
            stop_task = asyncio.create_task(service.stop())
            await asyncio.wait_for(started[other].wait(), timeout=5)
            await asyncio.sleep(0)
            # The failure is not reported, nor the client closed, until the other stop ends
            assert not stop_task.done()
            docker.close.assert_not_called()

            gates[other].set()
            await asyncio.wait_for(stop_task, timeout=5)

        component[other].stop.assert_awaited_once()
        docker.close.assert_called_once()
        label = {"engine": "monitoring engine", "notifications": "notification manager"}[failing]
        [record] = [r for r in caplog.records if r.levelname == "WARNING"]
        assert record.getMessage() == f"Error stopping {label}: {failing} boom"
        assert record.exc_info is not None
        assert isinstance(record.exc_info[1], RuntimeError)

    @pytest.mark.asyncio
    async def test_both_stops_failing_are_both_logged(self, caplog):
        service = AutoHealService()
        service.monitoring_engine = MagicMock()
        service.monitoring_engine.stop = AsyncMock(side_effect=RuntimeError("engine boom"))
        service.notification_manager = MagicMock()
        service.notification_manager.stop = AsyncMock(side_effect=ValueError("notif boom"))
        service.docker_client = MagicMock()

        with caplog.at_level("WARNING", logger="app.main"):
            await service.stop()

        service.docker_client.close.assert_called_once()
        assert [r.getMessage() for r in caplog.records if r.levelname == "WARNING"] == [
            "Error stopping monitoring engine: engine boom",
            "Error stopping notification manager: notif boom",
        ]

    @pytest.mark.asyncio
    async def test_cancelled_step_propagates_after_the_other_failure_is_logged(self, caplog):
        service = AutoHealService()
        service.monitoring_engine = MagicMock()
        service.monitoring_engine.stop = AsyncMock(side_effect=asyncio.CancelledError)
        service.notification_manager = MagicMock()
        service.notification_manager.stop = AsyncMock(side_effect=RuntimeError("notif boom"))
        service.docker_client = MagicMock()

        with caplog.at_level("WARNING", logger="app.main"), pytest.raises(asyncio.CancelledError):
            await service.stop()

        service.docker_client.close.assert_called_once()
        assert service._stopped is True
        assert [r.getMessage() for r in caplog.records if r.levelname == "WARNING"] == [
            "Error stopping notification manager: notif boom"
        ]

    @pytest.mark.asyncio
    async def test_both_steps_cancelled_still_propagates_and_closes_docker(self):
        service = AutoHealService()
        service.monitoring_engine = MagicMock()
        service.monitoring_engine.stop = AsyncMock(side_effect=asyncio.CancelledError)
        service.notification_manager = MagicMock()
        service.notification_manager.stop = AsyncMock(side_effect=asyncio.CancelledError)
        service.docker_client = MagicMock()

        with pytest.raises(asyncio.CancelledError):
            await service.stop()

        service.docker_client.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_cancelling_shutdown_cancels_both_stops_and_closes_docker(self):
        service, docker, _gates, started, cancelled = self._gated_service()

        stop_task = asyncio.create_task(service.stop())
        await asyncio.wait_for(started["engine"].wait(), timeout=5)
        await asyncio.wait_for(started["notifications"].wait(), timeout=5)

        stop_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await stop_task

        assert cancelled == {"engine", "notifications"}
        docker.close.assert_called_once()
        assert service._stopped is True

    @pytest.mark.asyncio
    async def test_cancellation_right_after_stop_begins_cannot_skip_either_stop(self):
        service, docker, _gates, started, cancelled = self._gated_service()

        stop_task = asyncio.create_task(service.stop())
        # One loop step: stop() has reached its wait on the two stops and nothing else has run
        await asyncio.sleep(0)
        stop_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await stop_task

        # Both stops were entered and then cancelled; a stop that was cancelled before it began
        # would leave its component running while `_stopped` made a later stop() a no-op
        assert started["engine"].is_set()
        assert started["notifications"].is_set()
        assert cancelled == {"engine", "notifications"}
        docker.close.assert_called_once()


class TestShutdownNotificationSafety:
    """Stopping the engine and the notification manager together loses no notification (#296)."""

    @pytest.mark.asyncio
    async def test_cancelled_producer_never_sends_while_queued_notification_is_drained(
        self, engine, monkeypatch, update_config, caplog
    ):
        update_config(lambda config: setattr(config.notifications, "enabled", True))
        update_config(lambda config: setattr(config.notifications, "event_filters", []))
        service_config = NotificationService(
            name="hook", type="webhook", url="https://hook.invalid"
        )
        update_config(lambda config: setattr(config.notifications, "services", [service_config]))
        monkeypatch.setattr(
            "app.notifications.notification_manager.aiohttp.ClientSession",
            MagicMock(return_value=MagicMock(close=AsyncMock())),
        )

        # A real manager whose only fake part is the sender, held until `send_gate` opens
        manager = NotificationManager()
        send_gate = asyncio.Event()
        delivered: list[str] = []

        async def fake_send(event, service_name):
            await send_gate.wait()
            delivered.append(event.container_name)

        monkeypatch.setattr(manager, "_process_notification", fake_send)
        await manager.start()

        def event(name):
            return AutoHealEvent(
                timestamp=datetime.now(UTC),
                container_name=name,
                container_id=name,
                event_type="restart",
                restart_count=1,
                status="success",
                message=name,
            )

        unwind_gate = asyncio.Event()
        producer_gate = asyncio.Event()

        async def monitor_loop():
            # Unwinds slowly once cancelled, so `stop()` is still awaiting it when the
            # notification manager starts draining
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await unwind_gate.wait()
                raise

        async def event_listener():
            # Would send a notification as soon as its gate opens, unless cancelled first
            await producer_gate.wait()
            await manager.send_event_notification(event("late"))

        engine._running = True
        engine._task = asyncio.create_task(monitor_loop())
        engine._event_task = asyncio.create_task(event_listener())
        await asyncio.sleep(0)

        await manager.send_event_notification(event("early"))

        service = AutoHealService()
        service.monitoring_engine = engine
        service.notification_manager = manager

        with caplog.at_level("WARNING"):
            stop_task = asyncio.create_task(service.stop())
            # stop() shuts the queue before its first await
            await wait_until(lambda: manager._queue_shutdown)
            # The producer would now run if it had not been cancelled
            producer_gate.set()
            for _ in range(5):
                await asyncio.sleep(0)
            unwind_gate.set()
            send_gate.set()
            await asyncio.wait_for(stop_task, timeout=5)

        assert engine._event_task.cancelled()
        assert delivered == ["early"]  # queued before the stop, delivered by the drain
        assert not [r for r in caplog.records if "dropping notification" in r.getMessage()]
        assert not [r for r in caplog.records if "undelivered" in r.getMessage()]


class TestAutoHealServiceStartFailure:
    """Failure handling for AutoHealService.start(): partial-init cleanup + re-raise."""

    def _make_config(self, uptime_kuma_enabled=False):
        config = MagicMock()
        config.observability.prometheus_enabled = False
        config.observability.metrics_port = 9090
        config.observability.log_level = "INFO"
        config.monitor.interval_seconds = 30
        config.notifications.enabled = False
        config.notifications.services = []
        config.uptime_kuma.enabled = uptime_kuma_enabled
        config.ui.listen_address = "0.0.0.0"
        config.ui.listen_port = 3131
        return config

    @pytest.mark.asyncio
    async def test_docker_client_init_failure_stops_notifications_and_reraises(self):
        with (
            patch("app.main.config_manager") as mock_cm,
            patch(
                "app.main.DockerClientWrapper",
                side_effect=RuntimeError("docker unavailable"),
            ),
            patch("app.main.notification_manager") as mock_notif,
        ):
            mock_cm.get_config.return_value = self._make_config()
            mock_notif.stop = AsyncMock()

            service = AutoHealService()

            with pytest.raises(RuntimeError, match="docker unavailable"):
                await service.start()

            mock_notif.stop.assert_awaited_once()
            assert service.docker_client is None
            assert service.monitoring_engine is None
            assert service.running is False

    @pytest.mark.asyncio
    async def test_monitoring_engine_init_failure_reraises_and_keeps_docker_client(
        self,
    ):
        with (
            patch("app.main.config_manager") as mock_cm,
            patch("app.main.DockerClientWrapper"),
            patch("app.main.MonitoringEngine", side_effect=RuntimeError("engine broke")),
            patch("app.main.notification_manager") as mock_notif,
        ):
            mock_cm.get_config.return_value = self._make_config()
            mock_notif.stop = AsyncMock()

            service = AutoHealService()

            with pytest.raises(RuntimeError, match="engine broke"):
                await service.start()

            mock_notif.stop.assert_awaited_once()
            # Docker client was already assigned before the failing step (partial init).
            assert service.docker_client is not None
            assert service.monitoring_engine is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "failing_step",
        [
            "monitoring_engine_init",
            "uptime_kuma_init",
            "init_api",
            "prometheus_server",
            "notification_manager_start",
            "monitoring_engine_start",
        ],
    )
    async def test_failure_after_docker_client_created_closes_it(self, failing_step):
        # Every step after DockerClientWrapper() can fail. run() only reaches stop()
        # after a successful start(), so start() itself must release the client.
        config = self._make_config()
        config.observability.prometheus_enabled = True
        error = RuntimeError(f"{failing_step} broke")

        with (
            patch("app.main.config_manager") as mock_cm,
            patch("app.main.DockerClientWrapper") as mock_docker_cls,
            patch("app.main.MonitoringEngine") as mock_engine_cls,
            patch("app.main.UptimeKumaMonitor") as mock_kuma_cls,
            patch("app.main.init_api") as mock_init_api,
            patch("app.main.start_http_server") as mock_http,
            patch("app.main.notification_manager") as mock_notif,
        ):
            mock_cm.get_config.return_value = config
            mock_engine_cls.return_value.start = AsyncMock()
            mock_engine_cls.return_value.stop = AsyncMock()
            mock_kuma_cls.return_value.stop = AsyncMock()
            mock_notif.start = AsyncMock()
            mock_notif.stop = AsyncMock()
            {
                "monitoring_engine_init": mock_engine_cls,
                "uptime_kuma_init": mock_kuma_cls,
                "init_api": mock_init_api,
                "prometheus_server": mock_http,
                "notification_manager_start": mock_notif.start,
                "monitoring_engine_start": mock_engine_cls.return_value.start,
            }[failing_step].side_effect = error

            service = AutoHealService()

            with pytest.raises(RuntimeError) as exc_info:
                await service.start()

            assert exc_info.value is error
            mock_docker_cls.return_value.close.assert_called_once()
            mock_notif.stop.assert_awaited_once()
            assert service.running is False

    @pytest.mark.asyncio
    async def test_failure_after_metrics_server_started_stops_it(self):
        config = self._make_config()
        config.observability.prometheus_enabled = True
        server = MagicMock()

        with (
            patch("app.main.config_manager") as mock_cm,
            patch("app.main.DockerClientWrapper"),
            patch("app.main.MonitoringEngine") as mock_engine_cls,
            patch("app.main.UptimeKumaMonitor"),
            patch("app.main.init_api"),
            patch("app.main.start_http_server", return_value=(server, MagicMock())),
            patch("app.main.notification_manager") as mock_notif,
        ):
            mock_cm.get_config.return_value = config
            mock_engine_cls.return_value.stop = AsyncMock()
            mock_notif.start = AsyncMock(side_effect=RuntimeError("notify broke"))
            mock_notif.stop = AsyncMock()

            service = AutoHealService()

            with pytest.raises(RuntimeError, match="notify broke"):
                await service.start()

            server.shutdown.assert_called_once()
            server.server_close.assert_called_once()
            assert service.metrics_server is None

    @pytest.mark.asyncio
    async def test_cancellation_during_startup_cleans_up_and_propagates(self):
        config = self._make_config()
        config.observability.prometheus_enabled = True
        server = MagicMock()

        with (
            patch("app.main.config_manager") as mock_cm,
            patch("app.main.DockerClientWrapper") as mock_docker_cls,
            patch("app.main.MonitoringEngine") as mock_engine_cls,
            patch("app.main.UptimeKumaMonitor"),
            patch("app.main.init_api"),
            patch("app.main.start_http_server", return_value=(server, MagicMock())),
            patch("app.main.notification_manager") as mock_notif,
        ):
            mock_cm.get_config.return_value = config
            mock_engine_cls.return_value.stop = AsyncMock()
            mock_notif.start = AsyncMock(side_effect=asyncio.CancelledError())
            mock_notif.stop = AsyncMock()

            service = AutoHealService()

            with pytest.raises(asyncio.CancelledError):
                await service.start()

            mock_docker_cls.return_value.close.assert_called_once()
            server.shutdown.assert_called_once()
            server.server_close.assert_called_once()
            mock_notif.stop.assert_awaited_once()
            assert service.running is False

    @pytest.mark.asyncio
    async def test_metrics_shutdown_error_still_closes_the_socket(self):
        service = AutoHealService()
        server = MagicMock()
        server.shutdown.side_effect = RuntimeError("shutdown boom")
        service.metrics_server = server

        with patch("app.main.notification_manager") as mock_notif:
            mock_notif.stop = AsyncMock()
            await service.stop()

        server.server_close.assert_called_once()
        assert service.metrics_server is None

    @pytest.mark.asyncio
    async def test_failure_after_components_started_stops_them(self):
        # A failure after the engine and Uptime-Kuma have started (here while building
        # the startup log) must stop both and close the Docker client, not leave them running.
        with (
            patch("app.main.config_manager") as mock_cm,
            patch("app.main.DockerClientWrapper") as mock_docker_cls,
            patch("app.main.MonitoringEngine") as mock_engine_cls,
            patch("app.main.UptimeKumaMonitor") as mock_kuma_cls,
            patch("app.main.init_api"),
            patch("app.main.start_http_server"),
            patch("app.main.get_ui_url", side_effect=RuntimeError("late failure")),
            patch("app.main.notification_manager") as mock_notif,
        ):
            mock_cm.get_config.return_value = self._make_config(uptime_kuma_enabled=True)
            engine = mock_engine_cls.return_value
            engine.start = AsyncMock()
            engine.stop = AsyncMock()
            kuma = mock_kuma_cls.return_value
            kuma.start = AsyncMock()
            kuma.stop = AsyncMock()
            mock_notif.start = AsyncMock()
            mock_notif.stop = AsyncMock()

            service = AutoHealService()

            with pytest.raises(RuntimeError, match="late failure"):
                await service.start()

            engine.start.assert_awaited_once()
            kuma.start.assert_awaited_once()
            kuma.stop.assert_awaited_once()
            engine.stop.assert_awaited_once()
            mock_docker_cls.return_value.close.assert_called_once()
            mock_notif.stop.assert_awaited_once()
            assert service.running is False

    @pytest.mark.asyncio
    async def test_cleanup_error_does_not_mask_the_startup_error(self):
        with (
            patch("app.main.config_manager") as mock_cm,
            patch("app.main.DockerClientWrapper") as mock_docker_cls,
            patch("app.main.MonitoringEngine", side_effect=RuntimeError("engine broke")),
            patch("app.main.notification_manager") as mock_notif,
        ):
            mock_cm.get_config.return_value = self._make_config()
            mock_docker_cls.return_value.close.side_effect = RuntimeError("close boom")
            mock_notif.stop = AsyncMock()

            service = AutoHealService()

            with pytest.raises(RuntimeError, match="engine broke"):
                await service.start()

            mock_docker_cls.return_value.close.assert_called_once()
            mock_notif.stop.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_notification_stop_error_does_not_mask_the_startup_error(self, caplog):
        startup_error = RuntimeError("engine broke")
        with (
            patch("app.main.config_manager") as mock_cm,
            patch("app.main.DockerClientWrapper") as mock_docker_cls,
            patch("app.main.MonitoringEngine", side_effect=startup_error),
            patch("app.main.notification_manager") as mock_notif,
        ):
            mock_cm.get_config.return_value = self._make_config()
            mock_notif.stop = AsyncMock(side_effect=RuntimeError("notify boom"))

            service = AutoHealService()

            with pytest.raises(RuntimeError) as excinfo:
                await service.start()

            assert excinfo.value is startup_error
            mock_docker_cls.return_value.close.assert_called_once()
            mock_notif.stop.assert_awaited_once()
            assert "Error stopping notification manager: notify boom" in [
                r.getMessage() for r in caplog.records
            ]

    @pytest.mark.asyncio
    async def test_failure_without_notification_manager_still_cleans_up(self):
        with (
            patch("app.main.config_manager") as mock_cm,
            patch("app.main.DockerClientWrapper") as mock_docker_cls,
            patch("app.main.MonitoringEngine", side_effect=RuntimeError("engine broke")),
        ):
            mock_cm.get_config.return_value = self._make_config()

            service = AutoHealService()
            # The service never holds None here; the double must satisfy stop().
            service.notification_manager = MagicMock(spec_set=NotificationManager, stop=AsyncMock())

            with pytest.raises(RuntimeError, match="engine broke"):
                await service.start()

            mock_docker_cls.return_value.close.assert_called_once()
            service.notification_manager.stop.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_config_load_failure_reraises_before_any_component_created(self):
        with (
            patch("app.main.config_manager") as mock_cm,
            patch("app.main.DockerClientWrapper") as mock_docker_cls,
            patch("app.main.notification_manager") as mock_notif,
        ):
            mock_cm.get_config.side_effect = RuntimeError("config broke")
            mock_notif.stop = AsyncMock()

            service = AutoHealService()

            with pytest.raises(RuntimeError, match="config broke"):
                await service.start()

            mock_notif.stop.assert_awaited_once()
            mock_docker_cls.assert_not_called()
            assert service.docker_client is None

    @pytest.mark.asyncio
    async def test_start_applies_the_configured_log_format(self):
        root = logging.getLogger()
        saved_handlers, saved_level = root.handlers[:], root.level
        stream = io.StringIO()
        root.handlers = [logging.StreamHandler(stream)]
        try:
            with (
                patch("app.main.config_manager") as mock_cm,
                patch("app.main.notification_manager") as mock_notif,
                patch("app.main.DockerClientWrapper", side_effect=RuntimeError("no docker")),
            ):
                mock_cm.get_config.return_value.observability.log_format = "json"
                mock_cm.get_config.return_value.observability.log_level = "INFO"
                mock_notif.stop = AsyncMock()

                with pytest.raises(RuntimeError, match="no docker"):
                    await AutoHealService().start()
        finally:
            root.handlers = saved_handlers
            root.setLevel(saved_level)

        # "Configuration loaded" is logged after the format is applied, so it must be JSON.
        (line,) = [x for x in stream.getvalue().splitlines() if "Configuration loaded" in x]
        assert json.loads(line)["logger"] == "app.main"

    @pytest.mark.asyncio
    async def test_startup_log_reports_the_api_version(self, caplog):
        # The version comes from the FastAPI app (kept current by Release Please),
        # not a literal in main.py that can go stale.
        with (
            patch("app.main.config_manager") as mock_cm,
            patch("app.main.notification_manager") as mock_notif,
            caplog.at_level("INFO", logger="app.main"),
        ):
            mock_cm.get_config.side_effect = RuntimeError("config broke")
            mock_notif.stop = AsyncMock()

            with pytest.raises(RuntimeError):
                await AutoHealService().start()

        assert f"Starting Docker Autoheal v{main_module.app.version}" in caplog.text

    @pytest.mark.asyncio
    async def test_uptime_kuma_start_failure_does_not_abort_startup(self):
        with (
            patch("app.main.config_manager") as mock_cm,
            patch("app.main.DockerClientWrapper"),
            patch("app.main.MonitoringEngine") as mock_engine_cls,
            patch("app.main.UptimeKumaMonitor") as mock_kuma_cls,
            patch("app.main.init_api"),
            patch("app.main.notification_manager") as mock_notif,
            patch("app.main.start_http_server"),
        ):
            mock_cm.get_config.return_value = self._make_config(uptime_kuma_enabled=True)
            mock_engine_cls.return_value.start = AsyncMock()
            mock_kuma_cls.return_value.start = AsyncMock(side_effect=RuntimeError("kuma down"))
            mock_notif.start = AsyncMock()

            service = AutoHealService()
            await service.start()  # must not raise

            assert service.running is True
            mock_notif.stop.assert_not_called()

    @pytest.mark.asyncio
    async def test_stop_during_uptime_kuma_startup_cancels_and_cleans_up(self, monkeypatch):
        # Regression test for #342: the real start() blocks on Uptime Kuma, a stop arrives,
        # startup is cancelled after the grace period and everything it created is torn down.
        monkeypatch.setattr(main_module, "STARTUP_STOP_GRACE_SECONDS", 0.05)
        kuma_started = asyncio.Event()

        async def hung_kuma_start():
            kuma_started.set()
            await asyncio.Event().wait()  # an unreachable server: never returns

        with (
            patch("app.main.config_manager") as mock_cm,
            patch("app.main.DockerClientWrapper") as mock_docker_cls,
            patch("app.main.MonitoringEngine") as mock_engine_cls,
            patch("app.main.UptimeKumaMonitor") as mock_kuma_cls,
            patch("app.main.init_api"),
            patch("app.main.notification_manager") as mock_notif,
            patch("app.main.start_http_server"),
        ):
            mock_cm.get_config.return_value = self._make_config(uptime_kuma_enabled=True)
            engine = mock_engine_cls.return_value
            engine.start = AsyncMock()
            engine.stop = AsyncMock()
            kuma = mock_kuma_cls.return_value
            kuma.start = AsyncMock(side_effect=hung_kuma_start)
            kuma.stop = AsyncMock()
            mock_notif.start = AsyncMock()
            mock_notif.stop = AsyncMock()

            service = AutoHealService()
            run_task = asyncio.create_task(service.run())
            await asyncio.wait_for(kuma_started.wait(), timeout=2)
            stop_task = asyncio.create_task(service.stop())
            await asyncio.wait_for(asyncio.gather(run_task, stop_task), timeout=2)

            engine.stop.assert_awaited_once()
            kuma.stop.assert_awaited_once()
            mock_notif.stop.assert_awaited_once()
            mock_docker_cls.return_value.close.assert_called_once()
            assert service._startup_cancelled is True
            assert service._stopped is True
            assert service.running is False


class TestShutdownBudget:
    def test_stop_during_startup_fits_docker_default_stop_timeout(self):
        # uvicorn closes listeners and sleeps 0.1s, waits up to its graceful timeout, then the
        # service waits the startup grace and cleans up (thread join and notification drain
        # overlap). An estimate, not a guarantee, but it must stay under Docker's 10s default.
        cleanup = max(
            EVENT_THREAD_JOIN_TIMEOUT_SECONDS, NotificationManager.SHUTDOWN_DRAIN_TIMEOUT_SECONDS
        )
        worst_case = (
            0.1
            + UVICORN_GRACEFUL_SHUTDOWN_SECONDS
            + STARTUP_STOP_GRACE_SECONDS
            + cleanup
            + EXECUTOR_SHUTDOWN_TIMEOUT_SECONDS
            + EXIT_THREAD_GRACE_SECONDS
            + EXIT_DIAGNOSTICS_TIMEOUT_SECONDS
        )
        assert worst_case < 10


class TestBoundedExecutorShutdownLoop:
    @pytest.mark.parametrize(
        ("requested", "expected"),
        [
            (None, EXECUTOR_SHUTDOWN_TIMEOUT_SECONDS),
            (300, EXECUTOR_SHUTDOWN_TIMEOUT_SECONDS),
            (0.1, 0.1),
        ],
    )
    def test_caps_the_executor_shutdown_timeout(self, requested, expected):
        loop = BoundedExecutorShutdownLoop()
        try:
            with patch.object(
                asyncio.SelectorEventLoop, "shutdown_default_executor", new_callable=AsyncMock
            ) as base:
                loop.run_until_complete(loop.shutdown_default_executor(requested))
        finally:
            loop.close()

        base.assert_awaited_once_with(expected)


class _ExitedError(Exception):
    """Raised by the patched exit functions so `_exit_bounded` stops where the real one would."""


def _fake_thread(name, *, daemon=False, alive=True):
    thread = MagicMock()
    thread.name = name
    thread.daemon = daemon
    thread.is_alive.return_value = alive
    return thread


class TestExitBounded:
    @staticmethod
    def _run(threads, caplog):
        calls = MagicMock()
        calls.os_exit.side_effect = _ExitedError
        calls.sys_exit.side_effect = _ExitedError
        with (
            patch.object(main_module.threading, "enumerate", return_value=threads),
            patch.object(main_module.threading, "main_thread", return_value=threads[0]),
            patch.object(main_module.threading, "Timer", calls.Timer),
            patch.object(main_module.os, "_exit", calls.os_exit),
            patch.object(main_module.sys, "exit", calls.sys_exit),
            patch.object(main_module.logging, "shutdown", calls.logging_shutdown),
            patch.object(main_module.sys, "stdout", calls.stdout),
            patch.object(main_module.sys, "stderr", calls.stderr),
            caplog.at_level("WARNING", logger=main_module.logger.name),
            pytest.raises(_ExitedError),
        ):
            _exit_bounded(3)
        return calls

    def test_live_non_daemon_threads_force_exit_after_flushing(self, caplog):
        main = _fake_thread("MainThread")
        worker_1 = _fake_thread("asyncio_1")
        worker_0 = _fake_thread("asyncio_0")
        threads = [main, worker_1, worker_0, _fake_thread("docker-events", daemon=True)]

        calls = self._run(threads, caplog)

        calls.os_exit.assert_called_once_with(3)
        calls.sys_exit.assert_not_called()
        names = [c[0] for c in calls.mock_calls]
        assert names.index("logging_shutdown") < names.index("os_exit")
        assert names.index("stdout.flush") < names.index("os_exit")
        assert names.index("stderr.flush") < names.index("os_exit")
        # The names are sorted and the message says why the process is being killed.
        assert [record.getMessage() for record in caplog.records] == [
            "Forcing exit with code 3; threads still running at exit: asyncio_0, asyncio_1"
        ]

    def test_threads_share_one_bounded_grace_to_stop(self, caplog):
        main = _fake_thread("MainThread")
        workers = [_fake_thread("asyncio_0"), _fake_thread("asyncio_1")]
        # Deadline = 100.0 + grace. The first join happens 0.04s in, the second after it ran out.
        clock = MagicMock()
        clock.monotonic.side_effect = [100.0, 100.04, 100.0 + EXIT_THREAD_GRACE_SECONDS + 0.1]

        with patch.object(main_module, "time", clock):
            self._run([main, *workers], caplog)

        # Each join waits for the time left of one shared deadline, never unbounded and never
        # negative once the deadline has passed.
        for worker in workers:
            worker.join.assert_called_once()
        first, second = (worker.join.call_args.args[0] for worker in workers)
        assert first == pytest.approx(EXIT_THREAD_GRACE_SECONDS - 0.04)
        assert second == 0.0

    def test_diagnostics_are_guarded_by_a_watchdog_timer(self, caplog):
        main = _fake_thread("MainThread")

        calls = self._run([main, _fake_thread("asyncio_0")], caplog)

        calls.Timer.assert_called_once_with(EXIT_DIAGNOSTICS_TIMEOUT_SECONDS, calls.os_exit, (3,))
        watchdog = calls.Timer.return_value
        assert watchdog.daemon is True
        watchdog.start.assert_called_once_with()
        names = [c[0] for c in calls.mock_calls]
        assert names.index("Timer().start") < names.index("logging_shutdown")
        assert names.index("Timer().cancel") < names.index("os_exit")

    @pytest.mark.parametrize("error", [RuntimeError("handler failed"), KeyboardInterrupt()])
    def test_diagnostics_that_raise_still_force_the_exit(self, error):
        main = _fake_thread("MainThread")
        calls = MagicMock()
        calls.logging_shutdown.side_effect = error
        calls.os_exit.side_effect = _ExitedError
        with (
            patch.object(
                main_module.threading, "enumerate", return_value=[main, _fake_thread("w")]
            ),
            patch.object(main_module.threading, "main_thread", return_value=main),
            patch.object(main_module.threading, "Timer", calls.Timer),
            patch.object(main_module.os, "_exit", calls.os_exit),
            patch.object(main_module.logging, "shutdown", calls.logging_shutdown),
            pytest.raises(_ExitedError),
        ):
            _exit_bounded(3)

        calls.os_exit.assert_called_once_with(3)
        calls.Timer.return_value.cancel.assert_called_once_with()

    def test_blocked_diagnostics_cannot_prevent_the_forced_exit(self):
        main = _fake_thread("MainThread")
        release = threading.Event()
        exited = threading.Event()
        exit_codes = []

        def fake_exit(code):
            exit_codes.append(code)
            exited.set()

        with (
            patch.object(
                main_module.threading, "enumerate", return_value=[main, _fake_thread("w")]
            ),
            patch.object(main_module.threading, "main_thread", return_value=main),
            patch.object(main_module, "EXIT_DIAGNOSTICS_TIMEOUT_SECONDS", 0.05),
            patch.object(main_module.os, "_exit", fake_exit),
            patch.object(main_module.sys, "exit", MagicMock()),
            patch.object(main_module.logging, "shutdown", MagicMock()),
            patch.object(main_module.sys, "stdout", MagicMock()),
            patch.object(main_module.sys, "stderr", MagicMock()),
            # The warning blocks, as when a stuck thread holds a log handler's lock.
            patch.object(main_module.logger, "warning", side_effect=lambda *a: release.wait(10)),
        ):
            runner = threading.Thread(target=_exit_bounded, args=(3,), daemon=True)
            runner.start()
            try:
                assert exited.wait(5), "the watchdog did not force the exit"
            finally:
                release.set()
                runner.join(5)
                # It must be done while `os._exit` is still patched.
                assert not runner.is_alive()

        assert exit_codes[0] == 3

    def test_only_main_and_daemon_threads_exit_normally(self, caplog):
        main = _fake_thread("MainThread")
        threads = [
            main,
            _fake_thread("docker-events", daemon=True),
            _fake_thread("done", alive=False),
        ]

        calls = self._run(threads, caplog)

        calls.sys_exit.assert_called_once_with(3)
        calls.os_exit.assert_not_called()
        calls.logging_shutdown.assert_not_called()
        assert "Forcing exit" not in caplog.text

    def test_thread_ending_within_the_grace_does_not_force_exit(self, caplog):
        main = _fake_thread("MainThread")
        stopping = _fake_thread("AnyIO worker thread")
        stopping.is_alive.side_effect = [True, False]  # alive when listed, ended after the join

        calls = self._run([main, stopping], caplog)

        stopping.join.assert_called_once()
        calls.sys_exit.assert_called_once_with(3)
        calls.os_exit.assert_not_called()
        assert "Forcing exit" not in caplog.text

    def test_broken_stream_does_not_prevent_forced_exit(self, caplog):
        main = _fake_thread("MainThread")
        threads = [main, _fake_thread("asyncio_0")]
        broken = MagicMock()
        broken.flush.side_effect = ValueError("I/O operation on closed file")
        healthy = MagicMock()
        calls = MagicMock()
        calls.os_exit.side_effect = _ExitedError
        with (
            patch.object(main_module.threading, "enumerate", return_value=threads),
            patch.object(main_module.threading, "main_thread", return_value=main),
            patch.object(main_module.threading, "Timer", calls.Timer),
            patch.object(main_module.os, "_exit", calls.os_exit),
            patch.object(main_module.logging, "shutdown"),
            patch.object(main_module.sys, "stdout", broken),
            patch.object(main_module.sys, "stderr", healthy),
            pytest.raises(_ExitedError),
        ):
            _exit_bounded(1)

        # The failing stdout flush neither stops the stderr flush nor the exit.
        healthy.flush.assert_called_once_with()
        calls.os_exit.assert_called_once_with(1)

        calls.os_exit.assert_called_once_with(1)


# Runs the production runner (`app.main` loop class and `_exit_bounded`) in a fresh interpreter,
# with a to_thread worker that is cancelled while still running. Importing `app.main` creates
# /data/logs and the module-level ConfigManager, so /data is made unwritable (their fallback
# is ./data) and the working directory is a temporary one.
_RUNNER_SCRIPT = textwrap.dedent(
    """
    import asyncio, pathlib, sys, threading, time

    _mkdir = pathlib.Path.mkdir

    def _mkdir_without_data(self, *args, **kwargs):
        if str(self).startswith("/data"):
            raise PermissionError(str(self))
        return _mkdir(self, *args, **kwargs)

    pathlib.Path.mkdir = _mkdir_without_data

    import app.main as main_module

    mode = sys.argv[1]
    worker_seconds = None if mode in ("block", "anyio") else float(mode)

    async def run():
        if mode == "anyio":
            # Starlette's idle AnyIO worker threads are non-daemon and end just after the loop.
            import anyio.to_thread

            await anyio.to_thread.run_sync(lambda: None)
            return 3
        started = threading.Event()

        def worker():
            started.set()
            threading.Event().wait(worker_seconds)
            print("WORKER_DONE", flush=True)

        task = asyncio.create_task(asyncio.to_thread(worker))
        # Cancel only once the worker is running: cancelling a work item that is still queued
        # skips it, and the test would not exercise a running worker.
        for _ in range(1000):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        else:
            raise SystemExit("worker never started")
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return 3

    print("START", time.monotonic(), flush=True)
    main_module._exit_bounded(
        asyncio.run(run(), loop_factory=main_module.BoundedExecutorShutdownLoop)
    )
    """
)

_REPO_ROOT = Path(__file__).resolve().parents[3]


class TestProcessExitWithBlockedWorker:
    @staticmethod
    def _run_child(worker: str, tmp_path):
        # PYTHONPATH makes `import app.main` work from the temporary working directory.
        env = {**os.environ, "PYTHONPATH": str(_REPO_ROOT)}
        result = subprocess.run(  # noqa: S603 - fixed argv, sys.executable
            [sys.executable, "-c", _RUNNER_SCRIPT, worker],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,  # a regression blocks forever; the run is killed and the test fails
            check=False,
        )
        ended = time.monotonic()
        started = next(
            float(line.split()[1])
            for line in result.stdout.splitlines()
            if line.startswith("START ")
        )
        return result, ended - started

    def test_blocked_worker_cannot_hold_process_exit(self, tmp_path):
        result, elapsed = self._run_child("block", tmp_path)

        assert result.returncode == 3, result.stderr
        # The bound plus generous slack for a slow runner; the worker never finishes by itself.
        assert elapsed < EXECUTOR_SHUTDOWN_TIMEOUT_SECONDS + 4
        assert "Forcing exit with code 3" in result.stdout
        assert "asyncio_0" in result.stdout  # the blocked worker is named in the diagnostics

    def test_idle_anyio_worker_does_not_force_exit(self, tmp_path):
        result, _ = self._run_child("anyio", tmp_path)

        assert result.returncode == 3, result.stderr
        assert "Forcing exit" not in result.stdout

    def test_worker_finishing_within_the_bound_exits_normally(self, tmp_path):
        result, _ = self._run_child("0.2", tmp_path)

        assert result.returncode == 3, result.stderr
        assert "Forcing exit" not in result.stdout
        assert "WORKER_DONE" in result.stdout  # the worker ran and finished inside the bound


class TestUiUrl:
    """Startup URL reporting: a real URL only when a public host is supplied; bind unaffected."""

    @staticmethod
    def _config(address="0.0.0.0", port=3131):
        config = MagicMock()
        config.ui.listen_address = address
        config.ui.listen_port = port
        config.observability.log_level = "INFO"
        config.observability.prometheus_enabled = False
        config.monitor.interval_seconds = 30
        config.notifications.enabled = False
        config.uptime_kuma.enabled = False
        return config

    @staticmethod
    async def _start_and_capture_log(config, caplog):
        with (
            patch("app.main.config_manager") as mock_cm,
            patch("app.main.DockerClientWrapper"),
            patch("app.main.MonitoringEngine") as mock_engine_cls,
            patch("app.main.UptimeKumaMonitor"),
            patch("app.main.init_api"),
            patch("app.main.notification_manager") as mock_notif,
            caplog.at_level("INFO", logger="app.main"),
        ):
            mock_cm.get_config.return_value = config
            mock_engine_cls.return_value.start = AsyncMock()
            mock_notif.start = AsyncMock()

            await AutoHealService().start()

        return caplog.text

    def test_no_url_without_a_public_host(self, monkeypatch):
        monkeypatch.delenv("AUTOHEAL_PUBLIC_HOST", raising=False)
        monkeypatch.delenv("AUTOHEAL_PUBLIC_PORT", raising=False)

        assert get_ui_url(self._config()) is None

    def test_a_port_alone_does_not_make_a_url(self, monkeypatch):
        monkeypatch.delenv("AUTOHEAL_PUBLIC_HOST", raising=False)
        monkeypatch.setenv("AUTOHEAL_PUBLIC_PORT", "3132")

        assert get_ui_url(self._config()) is None

    def test_public_host_and_port_make_the_user_facing_url(self, monkeypatch):
        monkeypatch.setenv("AUTOHEAL_PUBLIC_HOST", "192.0.2.10")
        monkeypatch.setenv("AUTOHEAL_PUBLIC_PORT", "3132")

        assert get_ui_url(self._config()) == "http://192.0.2.10:3132"

    def test_blank_public_values_fall_back(self, monkeypatch):
        # Blank host (what an unset Compose variable becomes) means no URL.
        monkeypatch.setenv("AUTOHEAL_PUBLIC_HOST", "  ")
        monkeypatch.setenv("AUTOHEAL_PUBLIC_PORT", "3132")
        assert get_ui_url(self._config()) is None

        # Blank port falls back to the listen port.
        monkeypatch.setenv("AUTOHEAL_PUBLIC_HOST", "192.0.2.10")
        monkeypatch.setenv("AUTOHEAL_PUBLIC_PORT", "")
        assert get_ui_url(self._config()) == "http://192.0.2.10:3131"

    @pytest.mark.asyncio
    async def test_startup_log_reports_the_public_url_when_supplied(self, monkeypatch, caplog):
        monkeypatch.setenv("AUTOHEAL_PUBLIC_HOST", "192.0.2.10")
        monkeypatch.setenv("AUTOHEAL_PUBLIC_PORT", "3132")

        log = await self._start_and_capture_log(self._config(), caplog)

        assert "Web UI available at http://192.0.2.10:3132" in log
        assert "API documentation available at http://192.0.2.10:3132/api/swagger" in log
        assert "0.0.0.0" not in log

    def test_public_port_is_the_trimmed_value_or_none(self, monkeypatch):
        monkeypatch.delenv("AUTOHEAL_PUBLIC_PORT", raising=False)
        assert get_public_port() is None

        monkeypatch.setenv("AUTOHEAL_PUBLIC_PORT", "  ")
        assert get_public_port() is None

        monkeypatch.setenv("AUTOHEAL_PUBLIC_PORT", "3132")
        assert get_public_port() == "3132"

    @pytest.mark.asyncio
    async def test_startup_log_reports_the_published_port_when_no_host_is_supplied(
        self, monkeypatch, caplog
    ):
        # The dev Compose override: published port known, host address deliberately not.
        monkeypatch.setenv("AUTOHEAL_PUBLIC_HOST", "")
        monkeypatch.setenv("AUTOHEAL_PUBLIC_PORT", "3132")

        log = await self._start_and_capture_log(self._config(), caplog)

        assert "Web UI published on host port 3132 (container port 3131)" in log
        assert (
            "API documentation published on host port 3132 at /api/swagger (container port 3131)"
            in log
        )
        assert "0.0.0.0" not in log
        assert "http://" not in log
        assert "listening on" not in log

    @pytest.mark.asyncio
    async def test_startup_log_does_not_present_the_bind_address_as_a_url(
        self, monkeypatch, caplog
    ):
        monkeypatch.delenv("AUTOHEAL_PUBLIC_HOST", raising=False)
        monkeypatch.delenv("AUTOHEAL_PUBLIC_PORT", raising=False)

        log = await self._start_and_capture_log(self._config(), caplog)

        assert "Web UI listening on 0.0.0.0:3131" in log
        assert "API documentation listening on 0.0.0.0:3131/api/swagger" in log
        assert "http://0.0.0.0" not in log
        assert "available at" not in log

    @pytest.mark.asyncio
    async def test_server_still_binds_to_all_interfaces_with_a_public_host_set(self, monkeypatch):
        monkeypatch.setenv("AUTOHEAL_PUBLIC_HOST", "192.0.2.10")
        monkeypatch.setenv("AUTOHEAL_PUBLIC_PORT", "3132")

        with (
            patch("app.main.config_manager") as mock_cm,
            patch("app.main.uvicorn") as mock_uvicorn,
        ):
            mock_cm.get_config.return_value = self._config()
            mock_uvicorn.Server.return_value.serve = AsyncMock()

            await main_module.run_api_server()

        kwargs = mock_uvicorn.Config.call_args.kwargs
        assert kwargs["host"] == "0.0.0.0"
        assert kwargs["port"] == 3131


class TestSignalHandler:
    def setup_method(self):
        main_module._shutdown_tasks.clear()

    def teardown_method(self):
        main_module.service = None

    @pytest.mark.asyncio
    async def test_signal_handler_schedules_service_stop(self):
        mock_service = MagicMock()
        mock_service.stop = AsyncMock()
        main_module.service = mock_service

        signal_handler(signal.SIGTERM, None)
        await asyncio.sleep(0)  # let the scheduled task run
        await asyncio.sleep(0)  # and its done callback

        mock_service.stop.assert_awaited_once()
        assert not main_module._shutdown_tasks  # finished tasks are released

    @pytest.mark.asyncio
    async def test_signal_handler_keeps_reference_to_pending_stop(self):
        release = asyncio.Event()
        mock_service = MagicMock()
        mock_service.stop = AsyncMock(side_effect=release.wait)
        main_module.service = mock_service

        signal_handler(signal.SIGTERM, None)
        assert len(main_module._shutdown_tasks) == 1
        (shutdown_task,) = main_module._shutdown_tasks
        assert shutdown_task.get_name() == "autoheal-shutdown"  # #283

        release.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not main_module._shutdown_tasks

    def test_signal_handler_noop_when_service_not_set(self):
        main_module.service = None

        signal_handler(signal.SIGINT, None)  # must not raise


class TestRunApiServer:
    @pytest.mark.asyncio
    async def test_run_api_server_configures_and_serves(self):
        config = MagicMock()
        config.observability.log_level = "WARNING"
        config.ui.listen_address = "127.0.0.1"
        config.ui.listen_port = 3131

        with (
            patch("app.main.config_manager") as mock_cm,
            patch("app.main.uvicorn") as mock_uvicorn,
        ):
            mock_cm.get_config.return_value = config
            mock_server_instance = MagicMock()
            mock_server_instance.serve = AsyncMock()
            mock_uvicorn.Server.return_value = mock_server_instance

            await main_module.run_api_server()

            mock_uvicorn.Config.assert_called_once_with(
                main_module.app,
                host="127.0.0.1",
                port=3131,
                log_level="warning",
                access_log=False,
                log_config=None,
                timeout_graceful_shutdown=3,
            )
            mock_uvicorn.Server.assert_called_once_with(mock_uvicorn.Config.return_value)
            mock_server_instance.serve.assert_awaited_once()


async def real_delay(seconds: float) -> None:
    """Wait on the event loop clock; ``asyncio.sleep`` is replaced by a yield in these tests"""
    loop = asyncio.get_running_loop()
    done = loop.create_future()
    loop.call_later(seconds, done.set_result, None)
    await done


class TestAutoHealServiceRun:
    @pytest.mark.asyncio
    async def test_run_starts_loops_then_stops(self):
        service = AutoHealService()
        service.start = AsyncMock(side_effect=lambda: setattr(service, "running", True))
        service.stop = AsyncMock()

        run_task = asyncio.create_task(service.run())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        service._stop_event.set()  # a stop requested while running ends the wait
        await asyncio.wait_for(run_task, timeout=1)

        service.start.assert_awaited_once()
        service.stop.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_run_blocks_until_stop_event_is_set(self):
        service = AutoHealService()
        service.start = AsyncMock()
        service.stop = AsyncMock()

        run_task = asyncio.create_task(service.run())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not run_task.done()

        service._stop_event.set()
        await asyncio.wait_for(run_task, timeout=1)

        service.stop.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_stop_requested_before_run_skips_startup(self):
        service = AutoHealService()
        service.start = AsyncMock()
        service.docker_client = MagicMock()

        await service.stop()
        await asyncio.wait_for(service.run(), timeout=1)

        service.start.assert_not_awaited()
        service.docker_client.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_stop_during_startup_waits_then_stops_what_startup_created(self):
        service = AutoHealService()
        service.notification_manager = MagicMock()
        service.notification_manager.stop = AsyncMock()
        engine = MagicMock()
        engine.stop = AsyncMock()
        release_start = asyncio.Event()

        async def slow_start():
            await release_start.wait()
            service.monitoring_engine = engine  # created after the stop was requested
            service.running = True

        service.start = slow_start

        run_task = asyncio.create_task(service.run())
        await asyncio.sleep(0)
        stop_task = asyncio.create_task(service.stop())  # e.g. SIGTERM mid-startup
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not stop_task.done()  # shutdown waits for startup to finish
        engine.stop.assert_not_awaited()

        release_start.set()
        await asyncio.wait_for(asyncio.gather(run_task, stop_task), timeout=1)

        engine.stop.assert_awaited_once()
        assert service.running is False

    @pytest.mark.asyncio
    async def test_stop_cancels_startup_that_outlasts_the_grace_period(self, monkeypatch):
        monkeypatch.setattr(main_module, "STARTUP_STOP_GRACE_SECONDS", 0.05)
        service = AutoHealService()
        service.notification_manager = MagicMock()
        service.notification_manager.stop = AsyncMock()
        engine = MagicMock()
        engine.stop = AsyncMock()

        async def hung_start():
            service.monitoring_engine = engine
            try:
                await asyncio.Event().wait()  # never completes
            except Exception, asyncio.CancelledError:
                await service._abort_startup()  # what the real start() does on failure
                raise

        service.start = hung_start

        run_task = asyncio.create_task(service.run())
        await asyncio.sleep(0)
        stop_task = asyncio.create_task(service.stop())
        await asyncio.wait_for(asyncio.gather(run_task, stop_task), timeout=2)

        engine.stop.assert_awaited_once()  # whatever startup created was still torn down
        assert service._stopped is True

    @pytest.mark.asyncio
    async def test_second_stop_does_not_interrupt_startup_cleanup(self, monkeypatch):
        monkeypatch.setattr(main_module, "STARTUP_STOP_GRACE_SECONDS", 0.05)
        service = AutoHealService()
        service.notification_manager = MagicMock()
        service.notification_manager.stop = AsyncMock()
        cleanup_started = asyncio.Event()
        release_cleanup = asyncio.Event()
        finished = []

        async def slow_engine_stop():
            cleanup_started.set()
            await release_cleanup.wait()
            finished.append("engine stopped")

        engine = MagicMock()
        engine.stop = AsyncMock(side_effect=slow_engine_stop)

        async def hung_start():
            service.monitoring_engine = engine
            try:
                await asyncio.Event().wait()
            except Exception, asyncio.CancelledError:
                await service._abort_startup()
                raise

        service.start = hung_start

        run_task = asyncio.create_task(service.run())
        await asyncio.sleep(0)
        first = asyncio.create_task(service.stop())
        await real_delay(0.02)  # the autouse fixture turns asyncio.sleep into a plain yield
        second = asyncio.create_task(service.stop())  # e.g. a second signal
        await asyncio.wait_for(cleanup_started.wait(), timeout=2)
        await real_delay(0.1)  # past the second stop's grace period, cleanup still running
        assert finished == []

        release_cleanup.set()
        await asyncio.wait_for(asyncio.gather(run_task, first, second), timeout=2)

        assert finished == ["engine stopped"]

    @pytest.mark.asyncio
    async def test_run_cancelled_while_startup_is_cancelled_by_stop_still_propagates(
        self, monkeypatch
    ):
        monkeypatch.setattr(main_module, "STARTUP_STOP_GRACE_SECONDS", 0.05)
        service = AutoHealService()
        service.notification_manager = MagicMock()
        service.notification_manager.stop = AsyncMock()
        cleanup_started = asyncio.Event()
        release_cleanup = asyncio.Event()

        async def hung_start():
            try:
                await asyncio.Event().wait()
            except Exception, asyncio.CancelledError:
                cleanup_started.set()
                await release_cleanup.wait()
                raise

        service.start = hung_start

        run_task = asyncio.create_task(service.run())
        await asyncio.sleep(0)
        stop_task = asyncio.create_task(service.stop())
        await asyncio.wait_for(cleanup_started.wait(), timeout=2)
        run_task.cancel()  # an outside cancel on top of the stop's startup cancel
        release_cleanup.set()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(run_task, timeout=2)
        await asyncio.wait_for(stop_task, timeout=2)

    @pytest.mark.asyncio
    async def test_startup_finishing_within_grace_period_is_not_cancelled(self):
        service = AutoHealService()
        service.notification_manager = MagicMock()
        service.notification_manager.stop = AsyncMock()
        outcome = []

        async def quick_start():
            # The startup coroutine runs as its own task, so it can read its name (#283)
            outcome.append(current_task_name())
            await asyncio.sleep(0.01)
            outcome.append("finished")

        service.start = quick_start

        run_task = asyncio.create_task(service.run())
        await asyncio.sleep(0)
        stop_task = asyncio.create_task(service.stop())
        await asyncio.wait_for(asyncio.gather(run_task, stop_task), timeout=2)

        assert outcome == ["autoheal-startup", "finished"]
        assert service._startup_cancelled is False

    @pytest.mark.asyncio
    async def test_cancelling_run_during_startup_still_propagates(self):
        service = AutoHealService()
        service.notification_manager = MagicMock()
        service.notification_manager.stop = AsyncMock()

        started = asyncio.Event()

        async def hung_start():
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await service._abort_startup()
                raise

        service.start = hung_start

        run_task = asyncio.create_task(service.run())
        await asyncio.wait_for(started.wait(), timeout=1)
        run_task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(run_task, timeout=2)
        assert service._stopped is True

    @pytest.mark.asyncio
    async def test_failed_startup_after_shutdown_does_not_shut_down_twice(self):
        service = AutoHealService()
        service._shutdown = AsyncMock()
        service._stopped = True

        await service._abort_startup()

        service._shutdown.assert_not_awaited()
        assert service._stop_event.is_set()

    @pytest.mark.asyncio
    async def test_stop_sets_stop_event(self):
        service = AutoHealService()

        await service.stop()

        assert service._stop_event.is_set()

    @pytest.mark.asyncio
    async def test_run_stops_on_cancelled_error_while_waiting(self):
        service = AutoHealService()
        started = asyncio.Event()
        service.start = AsyncMock(side_effect=started.set)
        service.stop = AsyncMock()

        run_task = asyncio.create_task(service.run())
        await asyncio.wait_for(started.wait(), timeout=1)
        await asyncio.sleep(0)  # startup returns and run() reaches the stop-event wait
        await asyncio.sleep(0)
        run_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run_task

        service.stop.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_concurrent_stops_share_one_shutdown(self):
        service = AutoHealService()
        engine_release = asyncio.Event()
        order = []

        async def slow_engine_stop():
            order.append("engine stop started")
            await engine_release.wait()
            order.append("engine stop finished")

        service.monitoring_engine = MagicMock()
        service.monitoring_engine.stop = AsyncMock(side_effect=slow_engine_stop)
        service.docker_client = MagicMock()
        service.docker_client.close = MagicMock(side_effect=lambda: order.append("docker closed"))
        service.notification_manager = MagicMock()
        service.notification_manager.stop = AsyncMock()

        first = asyncio.create_task(service.stop())
        await asyncio.sleep(0)
        second = asyncio.create_task(service.stop())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not second.done()  # waits for the first shutdown instead of repeating it

        engine_release.set()
        await asyncio.wait_for(asyncio.gather(first, second), timeout=1)

        assert order == ["engine stop started", "engine stop finished", "docker closed"]
        service.monitoring_engine.stop.assert_awaited_once()
        service.docker_client.close.assert_called_once()


class TestMain:
    def teardown_method(self):
        main_module.service = None

    @pytest.mark.asyncio
    async def test_main_registers_signal_handlers_and_wires_components(self):
        fake_service = MagicMock()
        fake_service.running = False
        task_names = {}

        async def record_run():
            task_names["service"] = current_task_name()

        async def record_api():
            task_names["api"] = current_task_name()

        fake_service.run = AsyncMock(side_effect=record_run)

        with (
            patch("app.main.signal.signal") as mock_signal,
            patch("app.main.AutoHealService", return_value=fake_service),
            patch("app.main.run_api_server", new=AsyncMock(side_effect=record_api)),
        ):
            await main_module.main()

            mock_signal.assert_any_call(signal.SIGINT, signal_handler)
            mock_signal.assert_any_call(signal.SIGTERM, signal_handler)
            assert main_module.service is fake_service
            fake_service.run.assert_awaited_once()
            fake_service.stop.assert_not_called()
            # Both TaskGroup tasks are named so introspection can tell them apart (#283)
            assert task_names == {"service": "autoheal-service", "api": "api-server"}

    @pytest.mark.asyncio
    async def test_main_stops_service_in_finally_if_still_running(self):
        fake_service = MagicMock()
        fake_service.run = AsyncMock()
        fake_service.stop = AsyncMock()
        fake_service.running = True

        with (
            patch("app.main.signal.signal"),
            patch("app.main.AutoHealService", return_value=fake_service),
            patch("app.main.run_api_server", new=AsyncMock()),
        ):
            await main_module.main()

            fake_service.stop.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_main_returns_zero_on_clean_shutdown(self):
        fake_service = MagicMock()
        fake_service.run = AsyncMock()
        fake_service.running = False

        with (
            patch("app.main.signal.signal"),
            patch("app.main.AutoHealService", return_value=fake_service),
            patch("app.main.run_api_server", new=AsyncMock()),
        ):
            assert await main_module.main() == 0

    @pytest.mark.asyncio
    async def test_main_swallows_cancellation_and_returns_zero(self):
        fake_service = MagicMock()
        fake_service.run = AsyncMock()
        fake_service.running = False

        with (
            patch("app.main.signal.signal"),
            patch("app.main.AutoHealService", return_value=fake_service),
            patch("app.main.run_api_server", new=AsyncMock()),
            patch("app.main.asyncio.TaskGroup", side_effect=asyncio.CancelledError),
        ):
            assert await main_module.main() == 0

    @pytest.mark.asyncio
    async def test_main_logs_keyboard_interrupt_and_stops_the_service(self, caplog):
        fake_service = MagicMock()
        fake_service.run = AsyncMock()
        fake_service.stop = AsyncMock()
        fake_service.running = True

        with (
            patch("app.main.signal.signal"),
            patch("app.main.AutoHealService", return_value=fake_service),
            patch("app.main.run_api_server", new=AsyncMock()),
            patch("app.main.asyncio.TaskGroup", side_effect=KeyboardInterrupt),
            caplog.at_level("INFO", logger="app.main"),
        ):
            await main_module.main()  # must not raise

        assert "Received keyboard interrupt" in caplog.text
        fake_service.stop.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_main_fails_and_cancels_api_when_service_run_raises(self):
        """Regression: a crashed service must not leave the API server running"""
        fake_service = MagicMock()
        fake_service.run = AsyncMock(side_effect=RuntimeError("docker unavailable"))
        fake_service.stop = AsyncMock()
        fake_service.running = False
        api_cancelled = asyncio.Event()

        async def fake_api_server() -> None:
            try:
                await asyncio.Event().wait()  # serves forever unless cancelled
            except asyncio.CancelledError:
                api_cancelled.set()
                raise

        with (
            patch("app.main.signal.signal"),
            patch("app.main.AutoHealService", return_value=fake_service),
            patch("app.main.run_api_server", new=fake_api_server),
        ):
            exit_code = await asyncio.wait_for(main_module.main(), timeout=2)

        assert exit_code == 1
        assert api_cancelled.is_set()

    @pytest.mark.asyncio
    async def test_main_fails_and_stops_service_when_api_server_raises(self):
        fake_service = MagicMock()
        service_cancelled = asyncio.Event()

        async def fake_run() -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                service_cancelled.set()
                raise

        fake_service.run = fake_run
        fake_service.stop = AsyncMock()
        fake_service.running = True

        with (
            patch("app.main.signal.signal"),
            patch("app.main.AutoHealService", return_value=fake_service),
            patch("app.main.run_api_server", new=AsyncMock(side_effect=OSError("port in use"))),
        ):
            exit_code = await asyncio.wait_for(main_module.main(), timeout=2)

        assert exit_code == 1
        assert service_cancelled.is_set()
        fake_service.stop.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_run_api_server_converts_uvicorn_system_exit_to_an_error(self):
        """uvicorn exits via sys.exit() on bind failure; that must not bypass the TaskGroup"""
        fake_server = MagicMock()
        fake_server.serve = AsyncMock(side_effect=SystemExit(3))

        with (
            patch("app.main.uvicorn.Server", return_value=fake_server),
            pytest.raises(RuntimeError, match="code 3"),
        ):
            await main_module.run_api_server()
