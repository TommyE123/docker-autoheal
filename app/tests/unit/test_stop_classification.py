"""
Unit tests for how an exited container is classified: manual stop or restart candidate.

``HealthEvaluator._stopped_container_result`` turns exit codes and a user-stop mark into a
restart decision, and ``MonitoringEngine._settle_stop_state`` decides whether the exit
followed a user's stop. A wrong answer either restarts a container the user stopped or
leaves a crashed one down, so the decision table is pinned here.
"""

from typing import Any

import pytest

from app.config.config_models import AutoHealConfig
from app.monitor.health import HealthEvaluator
from app.monitor.monitoring_engine import MonitoringEngine
from app.tests.unit.conftest import FakeDockerClient

CONTAINER_ID = "a" * 64


def _config(mode: str = "on-failure", *, respect_manual_stop: bool = True) -> AutoHealConfig:
    config = AutoHealConfig()
    config.restart.mode = mode  # type: ignore[assignment]
    config.restart.respect_manual_stop = respect_manual_stop
    return config


def _restart_decision(result: tuple[bool, str] | None) -> bool | None:
    """The restart decision only; the reason text is prose that the tests do not pin."""
    return None if result is None else result[0]


class TestStoppedContainerResult:
    @pytest.mark.parametrize("mode", ["on-failure", "health", "both"])
    def test_clean_exit_is_a_manual_stop_in_every_mode(self, mode):
        result = HealthEvaluator._stopped_container_result(
            _config(mode), {"name": "web"}, {"ExitCode": 0}
        )

        assert _restart_decision(result) is False

    def test_missing_exit_code_counts_as_a_clean_exit(self):
        result = HealthEvaluator._stopped_container_result(_config(), {"name": "web"}, {})

        assert _restart_decision(result) is False

    @pytest.mark.parametrize("mode", ["on-failure", "health", "both"])
    def test_stop_through_docker_is_a_manual_stop_in_every_mode(self, mode):
        result = HealthEvaluator._stopped_container_result(
            _config(mode), {"name": "web"}, {"ExitCode": 143}, stop_requested=True
        )

        assert _restart_decision(result) is False

    @pytest.mark.parametrize("mode", ["on-failure", "both"])
    def test_non_zero_exit_restarts_in_exit_code_modes(self, mode):
        result = HealthEvaluator._stopped_container_result(
            _config(mode), {"name": "web"}, {"ExitCode": 137}
        )

        assert _restart_decision(result) is True

    def test_non_zero_exit_decides_nothing_in_health_mode(self):
        result = HealthEvaluator._stopped_container_result(
            _config("health"), {"name": "web"}, {"ExitCode": 137}
        )

        assert result is None

    def test_clean_exit_restarts_when_manual_stops_are_not_respected(self):
        result = HealthEvaluator._stopped_container_result(
            _config(respect_manual_stop=False), {"name": "web"}, {"ExitCode": 0}
        )

        assert _restart_decision(result) is True

    def test_stop_request_is_ignored_when_manual_stops_are_not_respected(self):
        result = HealthEvaluator._stopped_container_result(
            _config(respect_manual_stop=False),
            {"name": "web"},
            {"ExitCode": 143},
            stop_requested=True,
        )

        assert _restart_decision(result) is True


def _engine() -> tuple[MonitoringEngine, FakeDockerClient]:
    docker_client = FakeDockerClient()
    return MonitoringEngine(docker_client), docker_client


def _info(status: str | None, *, started_at: str | None = "run-1") -> dict[str, Any]:
    state = {} if status is None else {"Status": status}
    return {"full_id": CONTAINER_ID, "state": state, "started_at": started_at}


class TestSettleStopState:
    @pytest.mark.parametrize("status", ["exited", "stopped", "dead", "Exited", "DEAD"])
    def test_marked_exited_container_is_a_user_stop(self, status):
        engine, _ = _engine()
        engine._stop_marks.add(CONTAINER_ID)

        assert engine._settle_stop_state(_info(status)) is True

    @pytest.mark.parametrize("status", ["created", "paused", "restarting", "removing", None])
    def test_marked_container_in_another_state_is_not_a_user_stop(self, status):
        engine, _ = _engine()
        engine._stop_marks.add(CONTAINER_ID)

        assert engine._settle_stop_state(_info(status)) is False

    def test_unmarked_exited_container_is_not_a_user_stop(self):
        engine, _ = _engine()

        assert engine._settle_stop_state(_info("exited")) is False

    def test_mark_without_a_start_time_is_not_honoured(self):
        engine, _ = _engine()
        engine._stop_marks.add(CONTAINER_ID)

        assert engine._settle_stop_state(_info("exited", started_at=None)) is False

    def test_container_without_an_id_is_ignored(self):
        engine, _ = _engine()
        engine._stop_marks.add(CONTAINER_ID)
        info = _info("exited")
        info["full_id"] = None

        assert engine._settle_stop_state(info) is False
        assert engine._stop_marks == {CONTAINER_ID}

    def test_running_container_clears_a_mark_made_before_inspection(self):
        engine, _ = _engine()
        engine._stop_marks.add(CONTAINER_ID)

        assert engine._settle_stop_state(_info("running")) is False
        assert engine._stop_marks == set()

    def test_running_container_keeps_a_mark_made_during_inspection(self):
        engine, _ = _engine()
        engine._stop_marks.add(CONTAINER_ID)

        assert engine._settle_stop_state(_info("running"), marked_before_inspect=False) is False
        assert engine._stop_marks == {CONTAINER_ID}

    def test_status_is_compared_case_insensitively(self):
        engine, _ = _engine()
        engine._stop_marks.add(CONTAINER_ID)

        assert engine._settle_stop_state(_info("RUNNING")) is False
        assert engine._stop_marks == set()
