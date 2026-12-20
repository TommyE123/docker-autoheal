"""The restart path re-reads the container status just before it restarts the container."""

from __future__ import annotations

import pytest

from app.api.routes.containers import restart_container_manual
from app.config.config_manager import config_manager
from app.tests.unit.conftest import make_container

ID = "a" * 64


@pytest.fixture
def no_backoff(update_config):
    """Restart at once, so the recheck is the only thing that can stop the restart."""
    update_config(lambda config: setattr(config.restart.backoff, "enabled", False))


def pause_during_check(docker_client, container, status: str) -> None:
    """Make the container ``status`` now, after it was evaluated as running."""
    docker_client._info[container.id]["state"]["Status"] = status


def assert_restart_recorded(engine) -> None:
    """The restart ran to completion: it was counted and a success event was logged."""
    assert "web" in engine._recovery.last_restart_times  # the cooldown has started
    assert config_manager.get_total_restart_count("web") == 1
    events = config_manager.get_events()
    assert [(e.event_type, e.status) for e in events] == [("restart", "success")]


@pytest.mark.asyncio
class TestRestartRecheck:
    @pytest.mark.parametrize("status", ["paused", "created"])
    async def test_container_that_stopped_running_is_not_restarted(
        self, engine, docker_client, no_backoff, status, caplog
    ):
        caplog.set_level("INFO", logger="app.monitor.monitoring_engine")
        container, info = make_container(status="running")
        docker_client.add_container(container, info)
        stale_info = {**info, "state": dict(info["state"])}
        pause_during_check(docker_client, container, status)

        await engine._handle_container_restart(container, stale_info, "unhealthy")

        assert docker_client.restart_calls == []
        assert "web" not in engine._recovery.last_restart_times
        assert config_manager.get_events() == []
        assert f"Not restarting container web (recovery_id: web): it is now {status}" in (
            caplog.text
        )

    async def test_skipped_restart_gives_the_pending_wait_back(self, engine, docker_client):
        container, info = make_container(status="running")
        docker_client.add_container(container, info)
        engine._recovery.backoff_delays["web"] = 20
        engine._recovery.next_allowed_restart["web"] = engine._recovery._clock()
        engine._recovery.restart_wait_seen["web"] = engine._recovery._check_cycle
        engine._recovery.restart_wait_owner["web"] = ID
        pause_during_check(docker_client, container, "paused")

        await engine._handle_container_restart(container, info, "unhealthy")

        assert docker_client.restart_calls == []
        assert engine._recovery.backoff_delays["web"] == 20
        assert "web" in engine._recovery.next_allowed_restart
        assert engine._recovery.restart_wait_owner["web"] == ID

    async def test_container_that_cannot_be_inspected_is_still_restarted(
        self, engine, docker_client, no_backoff
    ):
        container, info = make_container(status="running")
        docker_client.add_container(container, info)
        docker_client._info.pop(container.id)  # inspection now returns {}

        await engine._handle_container_restart(container, info, "unhealthy")

        assert docker_client.restart_calls == ["web"]
        assert_restart_recorded(engine)

    async def test_container_still_running_is_restarted(self, engine, docker_client, no_backoff):
        container, info = make_container(status="running")
        docker_client.add_container(container, info)

        await engine._handle_container_restart(container, info, "unhealthy")

        assert docker_client.restart_calls == ["web"]
        assert_restart_recorded(engine)

    async def test_manual_restart_of_a_paused_container_still_works(self, docker_client):
        container, info = make_container(status="paused")
        docker_client.add_container(container, info)

        result = await restart_container_manual(docker_client, ID)

        assert docker_client.restart_calls == ["web"]
        assert result["status"] == "success"
