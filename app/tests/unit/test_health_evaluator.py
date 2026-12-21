"""
Unit tests for ``app.monitor.health.HealthEvaluator`` and the engine's hand-off to it.

The decision logic is covered through the engine in test_health_evaluation.py. These tests
cover what the evaluator owns on its own: the Uptime Kuma dependency it is given, and the
stable identifier the engine passes in.
"""

import annotationlib
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
lazy from docker.models.containers import Container

from app.monitor.health import HealthEvaluator
from app.monitor.monitoring_engine import DockerClient, MonitoringEngine
from app.monitor.uptime_kuma_monitor import UptimeKumaMonitor
from app.tests.unit.conftest import make_container


def web_container() -> tuple[Container, dict[str, Any]]:
    """A ``(container, info)`` pair typed for the evaluator, which takes a real ``Container``"""
    container, info = make_container(name="web")
    return cast("Container", container), info


def kuma_reporting_down() -> MagicMock:
    monitor = MagicMock()
    monitor.should_restart_from_uptime_kuma = AsyncMock(return_value=True)
    return monitor


@pytest.mark.asyncio
class TestUptimeKumaDependency:
    async def test_constructor_argument_is_consulted(self, docker_client):
        monitor = kuma_reporting_down()
        evaluator = HealthEvaluator(docker_client, uptime_kuma_monitor=monitor)
        container, info = web_container()

        result = await evaluator.evaluate(container, info, "web-id")

        assert result == (True, "Uptime-Kuma monitor reports DOWN")
        monitor.should_restart_from_uptime_kuma.assert_awaited_once_with("web-id")

    async def test_defaults_to_no_monitor(self, docker_client):
        evaluator = HealthEvaluator(docker_client)
        container, info = web_container()

        assert evaluator.uptime_kuma_monitor is None
        assert await evaluator.evaluate(container, info, "web-id") == (False, "")

    async def test_monitor_is_not_consulted_without_a_stable_id(self, docker_client):
        monitor = kuma_reporting_down()
        evaluator = HealthEvaluator(docker_client, uptime_kuma_monitor=monitor)
        container, info = web_container()

        assert await evaluator.evaluate(container, info, None) == (False, "")
        monitor.should_restart_from_uptime_kuma.assert_not_called()


@pytest.mark.asyncio
class TestEngineHandOff:
    async def test_engine_has_no_uptime_kuma_monitor_by_default(self, engine):
        assert engine.uptime_kuma_monitor is None

    async def test_monitor_passed_to_the_engine_constructor_reaches_the_evaluator(
        self, docker_client
    ):
        monitor = kuma_reporting_down()
        engine = MonitoringEngine(docker_client, uptime_kuma_monitor=monitor)
        container, info = web_container()

        assert engine.uptime_kuma_monitor is monitor
        assert await engine._evaluate_container_health(container, info) == (
            True,
            "Uptime-Kuma monitor reports DOWN",
        )
        monitor.should_restart_from_uptime_kuma.assert_awaited_once_with("web")

    async def test_monitor_attached_to_the_engine_reaches_the_evaluator(self, engine):
        monitor = kuma_reporting_down()
        container, info = make_container(name="web")

        engine.uptime_kuma_monitor = monitor

        assert engine.uptime_kuma_monitor is monitor
        assert await engine._evaluate_container_health(container, info) == (
            True,
            "Uptime-Kuma monitor reports DOWN",
        )

    async def test_engine_passes_its_stable_identifier(self, engine, monkeypatch):
        monitor = kuma_reporting_down()
        engine.uptime_kuma_monitor = monitor
        monkeypatch.setattr(engine, "get_stable_identifier", lambda info: "stable-from-engine")
        container, info = make_container(name="web")

        await engine._evaluate_container_health(container, info)

        monitor.should_restart_from_uptime_kuma.assert_awaited_once_with("stable-from-engine")


def test_evaluator_annotations_resolve_at_runtime() -> None:
    """Type-only imports are ``lazy`` rather than ``TYPE_CHECKING``-guarded, so they resolve.

    A ``TYPE_CHECKING`` name does not exist at runtime, so evaluating these annotations would
    raise ``NameError``. This pins the lazy-import policy in docs/developer/type-annotations.md.
    """
    hints = annotationlib.get_annotations(
        HealthEvaluator.__init__, format=annotationlib.Format.VALUE
    )

    assert hints["docker_client"] is DockerClient
    assert hints["uptime_kuma_monitor"] == UptimeKumaMonitor | None
