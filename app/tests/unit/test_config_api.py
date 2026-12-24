"""
Unit tests for the configuration endpoints in ``app/api/routes/config.py``.

Endpoint functions are called directly (matching ``test_events_api.py``)
rather than through an HTTP client - ``config_manager`` is isolated per test
(see ``conftest.py``).
"""

import json
import logging
from io import BytesIO, StringIO
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException, UploadFile

from app.api.api import app
from app.api.routes.config import (
    export_config,
    get_config,
    update_monitor_config,
    update_observability_config,
    update_restart_config,
)
from app.api.routes.config import import_config as api_import_config
from app.api.routes.config import update_config as api_update_config
from app.config.config_manager import (
    AutoHealConfig,
    HealthCheckConfig,
    MonitorConfig,
    NotificationService,
    PersistenceError,
    RestartConfig,
    config_manager,
)
from app.config.credentials import PLACEHOLDER
from app.utils.log_format import JsonFormatter


def _store_custom_config() -> AutoHealConfig:
    """Store and return a configuration in which no section has its default value."""
    config = AutoHealConfig.model_validate(
        {
            "monitor": {"interval_seconds": 42},
            "containers": {"selected": ["web"]},
            "restart": {"max_restarts": 9},
            "filters": {"whitelist_names": ["web*"]},
            "ui": {"max_log_entries": 50},
            "alerts": {"webhook": "https://alerts.invalid/hook"},
            "observability": {"prometheus_enabled": False, "log_format": "text"},
            "uptime_kuma": {"server_url": "http://kuma.example"},
            "uptime_kuma_mappings": [{"container_id": "web", "monitor_friendly_name": "web"}],
            "notifications": {"enabled": True},
        }
    )
    defaults = AutoHealConfig()
    # A section added later must be customised above, or a reset of it would go unnoticed.
    unchanged = [
        n for n in AutoHealConfig.model_fields if getattr(config, n) == getattr(defaults, n)
    ]
    assert unchanged == []
    config_manager.update_config(config)
    return config


@pytest.mark.asyncio
class TestConfigurationEndpoints:
    async def test_get_config_returns_current_config(self):
        config = config_manager.get_config()
        config.monitor.interval_seconds = 42
        config_manager.update_config(config)

        result = await get_config()

        assert result.monitor.interval_seconds == 42

    async def test_update_config_persists_full_config(self):
        new_config = config_manager.get_config()
        new_config.monitor.interval_seconds = 99

        result = await api_update_config(new_config.model_dump())

        assert result["status"] == "success"
        assert config_manager.get_config().monitor.interval_seconds == 99

    async def test_get_config_does_not_return_restart_state(self):
        """Restart counts and history live in restart_state.json, not the configuration."""
        config_manager.record_restart("web")

        result = (await get_config()).model_dump()

        assert "restart_counts" not in result["containers"]
        assert "restart_history" not in result["containers"]

    async def test_update_config_leaves_restart_state_alone(self):
        """A PUT body, even one carrying the old restart keys, cannot change restart state."""
        config_manager.record_restart("web")
        body = config_manager.get_config().model_dump()
        body["monitor"]["interval_seconds"] = 77
        body["containers"]["restart_counts"] = {"web": 99, "fake": 5}
        body["containers"]["restart_history"] = {"web": [1.0], "fake": [2.0]}

        await api_update_config(body)

        assert config_manager.get_config().monitor.interval_seconds == 77
        assert config_manager.get_total_restart_count("web") == 1
        assert config_manager.get_total_restart_count("fake") == 0
        assert config_manager.get_restart_count("web", window_seconds=60) == 1

    async def test_update_monitor_config_only_changes_monitor_section(self):
        expected = _store_custom_config()
        expected.monitor = MonitorConfig(interval_seconds=15)

        await update_monitor_config(MonitorConfig(interval_seconds=15))

        assert config_manager.get_config() == expected

    async def test_update_restart_config_only_changes_restart_section(self):
        expected = _store_custom_config()
        expected.restart = RestartConfig(mode="both", max_restarts=7)

        await update_restart_config({"mode": "both", "max_restarts": 7})

        assert config_manager.get_config() == expected

    @pytest.mark.parametrize("mode", ["on_failure", "ON-FAILURE", "", "SECRET-MODE-123", 5, None])
    async def test_update_restart_config_with_invalid_mode_returns_422(self, mode):
        before = config_manager.get_config().restart.model_dump()

        with pytest.raises(HTTPException) as exc_info:
            await update_restart_config({"mode": mode})

        assert exc_info.value.status_code == 422
        assert exc_info.value.detail.startswith("mode: ")
        assert "SECRET-MODE-123" not in exc_info.value.detail
        assert config_manager.get_config().restart.model_dump() == before

    @pytest.mark.parametrize("mode", ["on-failure", "health", "both"])
    async def test_update_restart_config_accepts_each_recognised_mode(self, mode):
        await update_restart_config({"mode": mode})

        assert config_manager.get_config().restart.mode == mode

    async def test_import_config_with_invalid_restart_mode_returns_422(self):
        before = config_manager.get_config()
        payload = {"restart": {"mode": "SECRET-MODE-123"}}
        upload = UploadFile(file=BytesIO(json.dumps(payload).encode()), filename="config.json")

        with pytest.raises(HTTPException) as exc_info:
            await api_import_config(upload)

        assert exc_info.value.status_code == 422
        assert exc_info.value.detail.startswith("restart.mode: ")
        assert "SECRET-MODE-123" not in exc_info.value.detail
        assert config_manager.get_config() == before

    @pytest.mark.parametrize(
        ("endpoint", "payload"),
        [
            (api_update_config, None),
            (update_monitor_config, MonitorConfig(interval_seconds=15)),
            (update_restart_config, {"mode": "both", "max_restarts": 7}),
        ],
    )
    async def test_configuration_update_errors_propagate(self, monkeypatch, endpoint, payload):
        monkeypatch.setattr(
            config_manager,
            "update_config",
            MagicMock(side_effect=RuntimeError("disk error")),
        )

        with pytest.raises(RuntimeError, match="disk error"):
            await endpoint(payload) if payload is not None else await endpoint(
                config_manager.get_config().model_dump()
            )


@pytest.mark.asyncio
class TestObservabilityConfig:
    @pytest.fixture(autouse=True)
    def restore_logger_levels(self):
        # The endpoint mutates the root, uvicorn, uvicorn.access, and
        # uvicorn.error logger levels as a side effect; restore them so these
        # tests don't leak state into the rest of the suite.
        logger_names = (None, "uvicorn", "uvicorn.access", "uvicorn.error")
        original_levels = {name: logging.getLogger(name).level for name in logger_names}
        try:
            yield
        finally:
            for name, level in original_levels.items():
                logging.getLogger(name).setLevel(level)

    async def test_update_observability_config_updates_log_level(self):
        result = await update_observability_config({"log_level": "DEBUG"})

        assert result["status"] == "success"
        assert config_manager.get_config().observability.log_level == "DEBUG"
        assert logging.getLogger().level == logging.DEBUG

    async def test_update_observability_config_keeps_the_log_level_when_the_save_fails(
        self, monkeypatch
    ):
        logging.getLogger().setLevel(logging.INFO)
        original_log_level = config_manager.get_config().observability.log_level
        missing = config_manager.DATA_DIR / "missing-parent" / "config.json"
        monkeypatch.setattr(config_manager, "CONFIG_FILE", missing)

        with pytest.raises(PersistenceError):
            await update_observability_config({"log_level": "DEBUG"})

        assert config_manager.get_config().observability.log_level == original_log_level
        assert logging.getLogger().level == logging.INFO

    async def test_update_observability_config_unrecognized_log_level_falls_back_to_info(
        self,
    ):
        logging.getLogger().setLevel(logging.DEBUG)

        result = await update_observability_config({"log_level": "NOT_A_LEVEL"})

        assert result["status"] == "success"
        assert config_manager.get_config().observability.log_level == "NOT_A_LEVEL"
        assert logging.getLogger().level == logging.INFO

    async def test_update_observability_config_updates_prometheus_enabled_only(self, monkeypatch):
        apply_level, apply_format = MagicMock(), MagicMock()
        monkeypatch.setattr("app.api.routes.config.apply_log_level", apply_level)
        monkeypatch.setattr("app.api.routes.config.apply_log_format", apply_format)
        original_log_level = config_manager.get_config().observability.log_level

        await update_observability_config({"prometheus_enabled": False})

        updated = config_manager.get_config().observability
        assert updated.prometheus_enabled is False
        assert updated.log_level == original_log_level
        # What was not sent must not be re-applied to the running loggers
        apply_level.assert_not_called()
        apply_format.assert_not_called()

    async def test_update_observability_config_updates_log_format_only(self):
        original_prometheus_enabled = config_manager.get_config().observability.prometheus_enabled

        await update_observability_config({"log_format": "text"})

        updated = config_manager.get_config().observability
        assert updated.log_format == "text"
        assert updated.prometheus_enabled == original_prometheus_enabled

    async def test_update_observability_config_applies_log_format_after_save(self):
        root = logging.getLogger()
        handler = logging.StreamHandler(StringIO())
        root.addHandler(handler)
        try:
            await update_observability_config({"log_format": "json"})
            assert isinstance(handler.formatter, JsonFormatter)

            await update_observability_config({"log_format": "text"})
            assert not isinstance(handler.formatter, JsonFormatter)
        finally:
            root.removeHandler(handler)

    async def test_update_observability_config_leaves_log_format_when_save_fails(self):
        root = logging.getLogger()
        handler = logging.StreamHandler(StringIO())
        root.addHandler(handler)
        try:
            with (
                patch.object(config_manager, "update_config", side_effect=OSError("disk full")),
                pytest.raises(OSError, match="disk full"),
            ):
                await update_observability_config({"log_format": "json"})
            assert not isinstance(handler.formatter, JsonFormatter)
        finally:
            root.removeHandler(handler)

    async def test_update_observability_config_only_changes_the_fields_sent(self):
        expected = _store_custom_config()
        expected.observability.log_level = "WARNING"

        await update_observability_config({"log_level": "WARNING"})

        assert config_manager.get_config() == expected

    @pytest.mark.parametrize(
        "body",
        [{"log_level": 5}, {"prometheus_enabled": "abc"}, {"log_format": ["json"]}],
        ids=["log-level-not-string", "prometheus-not-bool", "log-format-not-string"],
    )
    async def test_update_observability_config_with_invalid_body_returns_422(self, body):
        before = config_manager.get_config().observability.model_dump()

        with pytest.raises(HTTPException) as exc_info:
            await update_observability_config(body)

        assert exc_info.value.status_code == 422
        assert config_manager.get_config().observability.model_dump() == before

    async def test_log_level_change_log_line_cannot_be_forged(self, caplog):
        with caplog.at_level("INFO", logger="app.api.routes.config"):
            await update_observability_config({"log_level": "INFO\nFORGED log line"})

        message = next(
            r.getMessage() for r in caplog.records if "Log level changed" in r.getMessage()
        )
        assert "\n" not in message
        assert "INFO\\nFORGED log line" in message

    async def test_update_observability_config_unexpected_error_propagates(self, monkeypatch):
        monkeypatch.setattr(
            config_manager,
            "update_config",
            MagicMock(side_effect=RuntimeError("disk error")),
        )

        with pytest.raises(RuntimeError, match="disk error"):
            await update_observability_config({"log_level": "DEBUG"})


@pytest.mark.asyncio
class TestConfigExportImport:
    async def test_export_config_returns_current_config_as_downloadable_json(self):
        config = config_manager.get_config()
        config.monitor.interval_seconds = 77
        config_manager.update_config(config)

        response = await export_config()

        assert response.status_code == 200
        assert "attachment; filename=autoheal-config-" in response.headers["content-disposition"]
        body = json.loads(bytes(response.body))
        assert body["monitor"]["interval_seconds"] == 77

    async def test_export_config_failure_propagates(self, monkeypatch):
        monkeypatch.setattr(
            config_manager,
            "export_config",
            MagicMock(side_effect=RuntimeError("disk error")),
        )

        with pytest.raises(RuntimeError, match="disk error"):
            await export_config()

    async def test_import_config_applies_uploaded_configuration(self):
        new_config = config_manager.get_config()
        new_config.monitor.interval_seconds = 123
        payload = new_config.model_dump_json()
        upload = UploadFile(file=BytesIO(payload.encode("utf-8")), filename="config.json")

        result = await api_import_config(upload)

        assert result["status"] == "success"
        assert config_manager.get_config().monitor.interval_seconds == 123

    @pytest.mark.parametrize(
        ("payload", "detail"),
        [
            ([], "Configuration must be a JSON object"),
            ("just a string", "Configuration must be a JSON object"),
            (
                {"custom_health_checks": []},
                "custom_health_checks must be an object whose values are health check objects",
            ),
            (
                {"custom_health_checks": {"web": "not-an-object"}},
                "custom_health_checks must be an object whose values are health check objects",
            ),
        ],
        ids=["root-array", "root-string", "custom-checks-array", "custom-check-not-object"],
    )
    async def test_import_config_with_wrong_structure_returns_422(self, payload, detail):
        config_manager.add_custom_health_check(
            HealthCheckConfig(container_id="web", check_type="tcp", tcp_port=8080)
        )
        before = config_manager.get_config()
        checks_before = config_manager.get_all_custom_health_checks()
        upload = UploadFile(file=BytesIO(json.dumps(payload).encode()), filename="config.json")

        with pytest.raises(HTTPException) as exc_info:
            await api_import_config(upload)

        assert exc_info.value.status_code == 422
        assert exc_info.value.detail == detail
        assert config_manager.get_config() == before
        assert config_manager.get_all_custom_health_checks() == checks_before

    async def test_import_config_422_does_not_echo_a_submitted_check_type(self):
        config_manager.add_custom_health_check(
            HealthCheckConfig(container_id="web", check_type="tcp", tcp_port=8080)
        )
        checks_before = config_manager.get_all_custom_health_checks()
        payload = {
            "custom_health_checks": {
                "web": {"container_id": "web", "check_type": "SECRET-VALUE-123"}
            }
        }
        upload = UploadFile(file=BytesIO(json.dumps(payload).encode()), filename="config.json")

        with pytest.raises(HTTPException) as exc_info:
            await api_import_config(upload)

        assert exc_info.value.status_code == 422
        assert exc_info.value.detail == (
            "Value error, Unknown check_type; expected one of: http, tcp, exec, docker"
        )
        assert "SECRET-VALUE-123" not in exc_info.value.detail
        assert config_manager.get_all_custom_health_checks() == checks_before

    @pytest.mark.parametrize(
        ("content", "detail"),
        [
            (b"not valid json", "File is not valid JSON"),
            (b"\xff\xfe not utf-8", "File must be UTF-8 encoded JSON"),
        ],
        ids=["not-json", "not-utf8"],
    )
    async def test_import_config_unreadable_file_returns_422(self, content, detail):
        upload = UploadFile(file=BytesIO(content), filename="config.json")

        with pytest.raises(HTTPException) as exc_info:
            await api_import_config(upload)

        assert exc_info.value.status_code == 422
        assert exc_info.value.detail == detail


def _store_credentials() -> None:
    config = config_manager.get_config()
    config.alerts.webhook = "https://alerts.invalid/secret-alert"
    config.uptime_kuma.server_url = "http://kuma.example"
    config.uptime_kuma.api_token = "secret-kuma-token"
    config.notifications.services = [
        NotificationService(
            name="Ntfy", type="ntfy", topic="alerts", access_token="secret-ntfy-token"
        )
    ]
    config_manager.update_config(config)


def _upload(payload: dict[str, Any]) -> UploadFile:
    return UploadFile(file=BytesIO(json.dumps(payload).encode()), filename="config.json")


@pytest.mark.asyncio
class TestConfigCredentialMasking:
    async def test_get_config_masks_credentials(self):
        _store_credentials()

        result = await get_config()

        assert result.alerts.webhook == PLACEHOLDER
        assert result.uptime_kuma.api_token == PLACEHOLDER
        assert result.uptime_kuma.server_url == "http://kuma.example"
        assert result.notifications.services[0].access_token == PLACEHOLDER
        assert result.notifications.services[0].topic == "alerts"

    async def test_put_of_the_masked_config_keeps_the_stored_credentials(self):
        _store_credentials()
        before = config_manager.get_config()
        body = (await get_config()).model_dump()
        body["monitor"]["interval_seconds"] = 55

        await api_update_config(body)

        after = config_manager.get_config()
        assert after.monitor.interval_seconds == 55
        assert after.model_copy(update={"monitor": before.monitor}) == before

    async def test_put_with_a_placeholder_and_nothing_stored_returns_422(self):
        before = config_manager.get_config()

        with pytest.raises(HTTPException) as exc_info:
            await api_update_config({"alerts": {"webhook": PLACEHOLDER}})

        assert exc_info.value.status_code == 422
        assert exc_info.value.detail.startswith("alerts.webhook: the masked value")
        assert config_manager.get_config() == before

    async def test_put_422_does_not_echo_a_rejected_credential(self):
        with pytest.raises(HTTPException) as exc_info:
            await api_update_config({"uptime_kuma": {"api_token": ["secret-kuma-token"]}})

        assert exc_info.value.status_code == 422
        assert exc_info.value.detail.startswith("uptime_kuma.api_token: ")
        assert "secret-kuma-token" not in exc_info.value.detail

    async def test_put_config_documents_the_config_model_as_its_body(self):
        body = app.openapi()["paths"]["/api/config"]["put"]["requestBody"]

        assert body["required"] is True
        schema = body["content"]["application/json"]["schema"]
        assert schema["$ref"] == "#/components/schemas/AutoHealConfig"

    async def test_export_returns_the_stored_credentials(self):
        _store_credentials()

        body = json.loads(bytes((await export_config()).body))

        assert body["alerts"]["webhook"] == "https://alerts.invalid/secret-alert"
        assert body["uptime_kuma"]["api_token"] == "secret-kuma-token"
        assert body["notifications"]["services"][0]["access_token"] == "secret-ntfy-token"

    async def test_import_of_a_masked_file_restores_matching_credentials(self):
        _store_credentials()
        before = config_manager.get_config()
        payload = (await get_config()).model_dump()
        payload["monitor"]["interval_seconds"] = 66

        await api_import_config(_upload(payload))

        after = config_manager.get_config()
        assert after.monitor.interval_seconds == 66
        assert after.model_copy(update={"monitor": before.monitor}) == before

    async def test_import_of_a_masked_file_into_a_fresh_install_returns_422(self):
        _store_credentials()
        payload = (await get_config()).model_dump()
        config_manager.update_config(type(config_manager.get_config())())
        before = config_manager.get_config()

        with pytest.raises(HTTPException) as exc_info:
            await api_import_config(_upload(payload))

        assert exc_info.value.status_code == 422
        assert exc_info.value.detail.startswith("alerts.webhook: the masked value")
        assert config_manager.get_config() == before

    async def test_import_of_an_export_restores_every_credential(self):
        _store_credentials()
        exported = json.loads(bytes((await export_config()).body))
        stored = config_manager.get_config()
        config_manager.update_config(type(stored)())

        await api_import_config(_upload(exported))

        assert config_manager.get_config() == stored
