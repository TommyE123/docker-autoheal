"""
Tests for auto-unquarantine feature
When a quarantined container becomes healthy again, it should be automatically
removed from quarantine with an event logged.
"""

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest

from app.monitor.recovery import QUARANTINE_STABLE_CHECKS
from app.tests.unit.conftest import until_stable


class TestAutoUnquarantine:
    """Tests for auto-unquarantine feature"""

    def test_quarantine_check_logic(self):
        """Test that quarantine check logic correctly identifies quarantined containers"""
        import shutil
        import tempfile

        from app.config.config_manager import ConfigManager

        # Create temp directory for test data
        temp_dir = Path(tempfile.mkdtemp())

        try:
            # Patch the data directory
            with (
                patch.object(ConfigManager, "DATA_DIR", temp_dir),
                patch.object(ConfigManager, "_ensure_data_directory"),
            ):
                manager = ConfigManager.__new__(ConfigManager)
                manager.DATA_DIR = temp_dir
                manager._lock = __import__("threading").RLock()
                manager._quarantined_containers = set()

                # Test quarantine operations
                manager._quarantined_containers.add("test-container-1")
                assert manager.is_quarantined("test-container-1")
                assert not manager.is_quarantined("test-container-2")

                # Test unquarantine
                manager._quarantined_containers.discard("test-container-1")
                assert not manager.is_quarantined("test-container-1")
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_auto_unquarantine_event_type_in_defaults(self):
        """Test that auto_unquarantine is in the default notification event filters"""
        from app.config.config_manager import NotificationsConfig

        # Create default config
        config = NotificationsConfig()

        # Check that auto_unquarantine is in the default filters
        assert "auto_unquarantine" in config.event_filters, (
            "auto_unquarantine should be in default notification event filters"
        )

    def test_auto_heal_event_model(self):
        """Test that AutoHealEvent can accept auto_unquarantine event type"""
        from app.config.config_manager import AutoHealEvent

        # Create auto_unquarantine event
        event = AutoHealEvent(
            timestamp=datetime.now(UTC),
            container_id="test123",
            container_name="test-container (test_stable_id)",
            event_type="auto_unquarantine",
            restart_count=0,
            status="success",
            message="Container automatically removed from quarantine - auto-healed and now healthy",
        )

        assert event.event_type == "auto_unquarantine"
        assert event.status == "success"
        assert "auto-healed" in event.message

    @pytest.mark.asyncio
    async def test_auto_unquarantine_flow(self):
        """Test the full auto-unquarantine flow"""
        from app.docker_client.docker_client_wrapper import DockerClientWrapper
        from app.monitor.monitoring_engine import MonitoringEngine

        # Create mock docker client
        mock_docker = Mock(spec=DockerClientWrapper)
        engine = MonitoringEngine(mock_docker)

        with (
            patch("app.monitor.monitoring_engine.config_manager") as mock_config,
            patch("app.monitor.monitoring_engine.notification_manager") as mock_notif,
        ):
            # Setup mocks
            mock_config.unquarantine_container = Mock()
            mock_config.clear_restart_history = Mock()
            mock_config.add_event = Mock()
            mock_config.get_config.return_value = Mock(
                restart=Mock(backoff=Mock(initial_seconds=10))
            )
            mock_notif.send_event_notification = AsyncMock()

            # Call auto_unquarantine
            await engine._auto_unquarantine_container(
                quarantine_keys=["test_stable_id"],
                recovery_id="test_stable_id",
                container_name="test-container",
                container_id="test123abc",
            )

            # Verify unquarantine was called
            mock_config.unquarantine_container.assert_called_once_with("test_stable_id")

            # Verify restart history was cleared
            mock_config.clear_restart_history.assert_called_once_with("test_stable_id")

            # Verify event was added
            mock_config.add_event.assert_called_once()
            event = mock_config.add_event.call_args[0][0]
            assert event.event_type == "auto_unquarantine"
            assert event.status == "success"
            assert event.message == (
                "Container automatically removed from quarantine - auto-healed and now healthy"
            )
            assert event.container_name == "test-container (test_stable_id)"
            assert event.container_id == "test123abc"
            assert event.restart_count == 0

            # Verify notification was sent
            mock_notif.send_event_notification.assert_called_once_with(event)

    @pytest.mark.asyncio
    async def test_quarantine_check_reuses_evaluate_health(self):
        """Test that quarantine check reuses _evaluate_container_health for health verification"""
        from app.docker_client.docker_client_wrapper import DockerClientWrapper
        from app.monitor.monitoring_engine import MonitoringEngine

        # Create mock docker client
        mock_docker = Mock(spec=DockerClientWrapper)
        engine = MonitoringEngine(mock_docker)

        # Mock container
        mock_container = Mock()
        mock_container.name = "test-container"

        # Container info - running container
        container_info = {
            "full_id": "test123abc",
            "id": "test123abc",
            "name": "test-container",
            "state": {"Status": "running"},
            "health": {"status": "healthy"},
            "started_at": "2024-01-01T00:00:00Z",
            "labels": {},
        }

        # Create a side_effect that returns container_info when get_container_info is called
        async def mock_to_thread(func, *args):
            if func == mock_docker.get_container_info:
                return container_info
            return func(*args)

        # Mock methods on engine BEFORE entering the with block
        engine.get_stable_identifier = Mock(return_value="test_stable_id")
        engine.should_monitor_container = Mock(return_value=True)
        engine._evaluate_container_health = AsyncMock(return_value=(False, ""))

        with (
            patch("app.monitor.monitoring_engine.config_manager") as mock_config,
            patch("app.monitor.monitoring_engine.notification_manager") as mock_notif,
            patch(
                "app.monitor.monitoring_engine.asyncio.to_thread",
                side_effect=mock_to_thread,
            ),
        ):
            # Given a quarantined container by stable_id
            mock_config.is_maintenance_mode.return_value = False
            mock_config.is_quarantined.side_effect = lambda x: x == "test_stable_id"
            mock_config.get_config.return_value = Mock(
                restart=Mock(mode="health", backoff=Mock(initial_seconds=10)),
                monitor=Mock(interval_seconds=30),
            )
            mock_config.get_custom_health_check.return_value = None
            mock_config.unquarantine_container = Mock()
            mock_config.clear_restart_history = Mock()
            mock_config.add_event = Mock()
            mock_notif.send_event_notification = AsyncMock()

            # Healthy for the required number of consecutive checks
            await until_stable(engine._check_single_container, mock_container)

            # Verify _evaluate_container_health was called on every check
            assert engine._evaluate_container_health.await_count == QUARANTINE_STABLE_CHECKS

            # Verify unquarantine was called (container was healthy)
            mock_config.unquarantine_container.assert_called_once_with("test_stable_id")

    @pytest.mark.asyncio
    async def test_quarantine_check_stays_quarantined_if_unhealthy(self):
        """Test that container stays quarantined if still unhealthy"""
        from app.docker_client.docker_client_wrapper import DockerClientWrapper
        from app.monitor.monitoring_engine import MonitoringEngine

        # Create mock docker client
        mock_docker = Mock(spec=DockerClientWrapper)
        engine = MonitoringEngine(mock_docker)

        # Mock container
        mock_container = Mock()
        mock_container.name = "test-container"

        # Container info - running but will be unhealthy
        container_info = {
            "full_id": "test123abc",
            "id": "test123abc",
            "name": "test-container",
            "state": {"Status": "running"},
            "health": {"status": "unhealthy"},
            "started_at": "2024-01-01T00:00:00Z",
            "labels": {},
        }

        # Create a side_effect that returns container_info when get_container_info is called
        async def mock_to_thread(func, *args):
            if func == mock_docker.get_container_info:
                return container_info
            return func(*args)

        # Mock methods on engine BEFORE entering the with block
        engine.get_stable_identifier = Mock(return_value="test_stable_id")
        engine.should_monitor_container = Mock(return_value=True)
        engine._evaluate_container_health = AsyncMock(
            return_value=(True, "Docker health check reports unhealthy")
        )

        with (
            patch("app.monitor.monitoring_engine.config_manager") as mock_config,
            patch("app.monitor.monitoring_engine.notification_manager") as mock_notif,
            patch(
                "app.monitor.monitoring_engine.asyncio.to_thread",
                side_effect=mock_to_thread,
            ),
        ):
            # Given a quarantined container
            mock_config.is_maintenance_mode.return_value = False
            mock_config.is_quarantined.side_effect = lambda x: x == "test_stable_id"
            mock_config.get_config.return_value = Mock(monitor=Mock(interval_seconds=30))
            mock_config.unquarantine_container = Mock()
            mock_notif.send_event_notification = AsyncMock()

            # Enough checks that a healthy container would have been released
            await until_stable(engine._check_single_container, mock_container)

            # Verify _evaluate_container_health was called on every check
            assert engine._evaluate_container_health.await_count == QUARANTINE_STABLE_CHECKS

            # Verify unquarantine was NOT called (container is still unhealthy)
            mock_config.unquarantine_container.assert_not_called()
