"""
Unit tests for Prometheus metrics server startup logic.
Verifies that start_http_server is called when prometheus_enabled is True,
regardless of notification settings.
"""

from unittest.mock import patch

import pytest

from app.config.config_manager import AutoHealConfig
from app.main import AutoHealService


class TestPrometheusStart:
    """Test Prometheus metrics server startup"""

    @pytest.fixture(autouse=True)
    def setup_mocks(self):
        """Set up common mocks for all tests"""
        self.patchers = [
            patch(f"app.main.{name}", autospec=True)
            for name in (
                "DockerClientWrapper",
                "MonitoringEngine",
                "UptimeKumaMonitor",
                "init_api",
                "notification_manager",
                "start_http_server",
            )
        ]
        self.mock_http_server = [patcher.start() for patcher in self.patchers][-1]

        yield

        for patcher in self.patchers:
            patcher.stop()

    def _make_config(self, prometheus_enabled=True, notifications_enabled=False, metrics_port=9090):
        """Build a real configuration"""
        config = AutoHealConfig()
        config.observability.prometheus_enabled = prometheus_enabled
        config.observability.metrics_port = metrics_port
        config.notifications.enabled = notifications_enabled
        return config

    @pytest.mark.asyncio
    async def test_prometheus_starts_when_enabled_notifications_disabled(self):
        """Prometheus server should start when prometheus_enabled=True even if notifications are disabled"""
        config = self._make_config(prometheus_enabled=True, notifications_enabled=False)
        with patch("app.main.config_manager") as mock_cm:
            mock_cm.get_config.return_value = config

            service = AutoHealService()
            await service.start()

            self.mock_http_server.assert_called_once_with(9090)

    @pytest.mark.asyncio
    async def test_prometheus_starts_when_enabled_notifications_enabled(self):
        """Prometheus server should start when both prometheus and notifications are enabled"""
        config = self._make_config(prometheus_enabled=True, notifications_enabled=True)
        with patch("app.main.config_manager") as mock_cm:
            mock_cm.get_config.return_value = config

            service = AutoHealService()
            await service.start()

            self.mock_http_server.assert_called_once_with(9090)

    @pytest.mark.asyncio
    async def test_prometheus_does_not_start_when_disabled(self):
        """Prometheus server should NOT start when prometheus_enabled=False"""
        config = self._make_config(prometheus_enabled=False, notifications_enabled=True)
        with patch("app.main.config_manager") as mock_cm:
            mock_cm.get_config.return_value = config

            service = AutoHealService()
            await service.start()

            self.mock_http_server.assert_not_called()

    @pytest.mark.asyncio
    async def test_prometheus_uses_configured_port(self):
        """Prometheus server should use the configured metrics_port"""
        config = self._make_config(prometheus_enabled=True, metrics_port=8080)
        with patch("app.main.config_manager") as mock_cm:
            mock_cm.get_config.return_value = config

            service = AutoHealService()
            await service.start()

            self.mock_http_server.assert_called_once_with(8080)
