"""
Unit tests for the health & status endpoints in ``app/api/routes/health.py``.

Endpoint functions are called directly (matching ``test_events_api.py``)
rather than through an HTTP client: none of them depend on FastAPI's request
parsing in a way that would be missed by calling the coroutine directly, and
this avoids adding a test-only HTTP client dependency the repository does not
already have. ``config_manager`` is isolated per test (see ``conftest.py``),
and the fake Docker client/monitoring engine mean no real Docker daemon is
ever touched.
"""

from datetime import datetime, timedelta

import pytest

from app.api import state
from app.api.routes.health import get_system_status, health_check
from app.config.config_manager import config_manager
from app.config.credentials import PLACEHOLDER
from app.tests.unit.conftest import make_container


@pytest.fixture
def wired_api(monkeypatch, docker_client, engine):
    """Point the API module's shared state at the fake Docker client/engine."""
    monkeypatch.setattr("app.api.state.docker_client", docker_client)
    monkeypatch.setattr("app.api.state.monitoring_engine", engine)
    return docker_client, engine


@pytest.fixture
def uninitialized_api(monkeypatch):
    """Simulate the API being called before ``init_api`` has run."""
    monkeypatch.setattr("app.api.state.docker_client", None)
    monkeypatch.setattr("app.api.state.monitoring_engine", None)


@pytest.mark.asyncio
class TestHealthCheck:
    async def test_reports_disconnected_and_inactive_when_uninitialized(self, uninitialized_api):
        result = await health_check()

        assert result["docker_connected"] is False
        assert result["monitoring_active"] is False
        assert result["status"] == "healthy"

    async def test_reports_connected_and_active(self, wired_api):
        _docker_client, engine = wired_api
        engine._running = True

        result = await health_check()

        assert result["docker_connected"] is True
        assert result["monitoring_active"] is True

    async def test_timestamp_is_utc(self, uninitialized_api):
        result = await health_check()

        assert datetime.fromisoformat(result["timestamp"]).utcoffset() == timedelta(0)

    async def test_init_api_updates_shared_state(self, monkeypatch, docker_client, engine):
        monkeypatch.setattr(state, "docker_client", None)
        monkeypatch.setattr(state, "monitoring_engine", None)

        state.init_api(docker_client, engine)

        assert state.docker_client is docker_client
        assert state.monitoring_engine is engine


@pytest.mark.asyncio
class TestSystemStatus:
    async def test_counts_monitored_and_quarantined_containers(self, wired_api):
        docker_client, _engine = wired_api
        monitored, monitored_info = make_container(name="web", status="running")
        docker_client.add_container(monitored, monitored_info)
        unmonitored, unmonitored_info = make_container(
            name="scratch", container_id="c" * 64, labels={}
        )
        docker_client.add_container(unmonitored, unmonitored_info)
        config_manager.quarantine_container("scratch")

        status = await get_system_status()

        assert status.total_containers == 2
        assert status.monitored_containers == 1
        assert status.quarantined_containers == 1
        assert status.docker_connected is True

    async def test_reports_maintenance_disconnection_and_a_running_engine(self, wired_api):
        docker_client, engine = wired_api
        docker_client.connected = False
        engine._running = True
        docker_client.add_container(*make_container(name="web"))
        docker_client.add_container(
            *make_container(name="db", container_id="b" * 64, status="exited")
        )
        docker_client.add_container(
            *make_container(name="scratch", container_id="c" * 64, labels={})
        )
        config_manager.quarantine_container("scratch")
        config_manager.enable_maintenance_mode()

        status = await get_system_status()

        assert status.maintenance_mode is True
        start_time = config_manager.get_maintenance_start_time()
        assert status.maintenance_start_time == start_time.isoformat()
        assert status.monitoring_active is True
        assert status.docker_connected is False
        assert status.total_containers == 3
        assert status.monitored_containers == 2
        assert status.quarantined_containers == 1

    async def test_docker_failure_propagates(self, wired_api):
        docker_client, _engine = wired_api
        docker_client.list_containers_error = RuntimeError("daemon unreachable")

        with pytest.raises(RuntimeError, match="daemon unreachable"):
            await get_system_status()

    async def test_uninspectable_container_is_not_counted_as_monitored(self, wired_api):
        docker_client, _engine = wired_api
        container, _info = make_container(name="vanished")
        docker_client._containers.append(container)

        status = await get_system_status()

        assert status.total_containers == 1
        assert status.monitored_containers == 0

    async def test_masks_credentials_in_the_returned_config(self, wired_api):
        config = config_manager.get_config()
        config.alerts.webhook = "https://alerts.invalid/secret"
        config.uptime_kuma.api_token = "secret-kuma-token"
        config_manager.update_config(config)

        status = await get_system_status()

        assert status.config.alerts.webhook == PLACEHOLDER
        assert status.config.uptime_kuma.api_token == PLACEHOLDER
        assert config_manager.get_config().uptime_kuma.api_token == "secret-kuma-token"
