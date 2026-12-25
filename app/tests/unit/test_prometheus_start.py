"""
Unit tests for Prometheus metrics server startup logic.
Verifies that start_http_server is called when prometheus_enabled is True,
regardless of notification settings.
"""

from unittest.mock import patch

import pytest

from app.config.config_manager import AutoHealConfig
from app.main import AutoHealService
from app.tests.unit.test_main_lifecycle import restore_logging  # noqa: F401 - autouse fixture


class TestPrometheusStart:
    """Test Prometheus metrics server startup"""

    @pytest.fixture(autouse=True)
    def setup_mocks(self):
        """Set up common mocks for all tests"""
        # Not autospec: under mutmut it walks every mutant of each class, seconds per test
        self.patchers = [
            patch(f"app.main.{name}", spec=True)
            for name in (
                "DockerClientWrapper",
                "MonitoringEngine",
                "UptimeKumaMonitor",
                "init_api",
                "notification_manager",
                "start_http_server",
            )
        ]
        mocks = [patcher.start() for patcher in self.patchers]
        self.mock_docker, self.mock_engine, _, self.mock_api, _, self.mock_http_server = mocks

        yield

        for patcher in self.patchers:
            patcher.stop()

    def _make_config(self, prometheus_enabled, notifications_enabled, metrics_port):
        """Build a real configuration"""
        config = AutoHealConfig()
        config.observability.prometheus_enabled = prometheus_enabled
        config.observability.metrics_port = metrics_port
        config.notifications.enabled = notifications_enabled
        return config

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("prometheus_enabled", "notifications_enabled", "metrics_port", "started_on"),
        [
            (True, False, 9090, 9090),
            (True, True, 9090, 9090),
            (False, True, 9090, None),
            (True, False, 8080, 8080),
        ],
        ids=["notifications-disabled", "notifications-enabled", "disabled", "configured-port"],
    )
    async def test_metrics_server_follows_the_prometheus_settings(
        self, prometheus_enabled, notifications_enabled, metrics_port, started_on
    ):
        """The server starts when Prometheus is enabled, whatever the notification settings"""
        config = self._make_config(prometheus_enabled, notifications_enabled, metrics_port)
        with patch("app.main.config_manager") as mock_cm:
            mock_cm.get_config.return_value = config

            await AutoHealService().start()

        self.mock_api.assert_called_once_with(
            self.mock_docker.return_value, self.mock_engine.return_value
        )
        self.mock_engine.return_value.start.assert_awaited_once_with()
        if started_on is None:
            self.mock_http_server.assert_not_called()
        else:
            self.mock_http_server.assert_called_once_with(started_on)
