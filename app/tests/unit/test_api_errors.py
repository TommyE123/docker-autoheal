"""
Tests for the shared API error handling in ``app/api/errors.py``.

These drive the real ASGI app, because the behaviour under test (a generic 500, a 503 when
Docker is unavailable, a 422 for model validation) is produced by the app-level handlers
and the ``get_docker_client`` dependency, not by the route functions themselves.
"""

import json
import logging
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import docker.errors
import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.api.errors import (
    INTERNAL_ERROR_DETAIL,
    escape_for_log,
    get_docker_client,
    invalid_input_as_422,
)
from app.config.config_manager import AutoHealEvent, HealthCheckConfig, config_manager
from app.config.credentials import MaskedCredentialError
from app.docker_client.docker_client_wrapper import DockerClientWrapper
from app.tests.unit.conftest import make_container
from app.tests.unit.test_api_routing import _request

SECRET = "tk_internal_secret_value"


async def _call(method: str, path: str, payload: object = None):
    status, body, _headers = await _request(
        method,
        path,
        request_headers={"content-type": "application/json"},
        body=b"" if payload is None else json.dumps(payload).encode(),
        raise_app_exceptions=False,
    )
    return status, body.decode()


def _boom(*_args, **_kwargs):
    raise RuntimeError(SECRET)


class TestUnexpectedErrors:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", ["/api/containers", "/api/status"])
    async def test_docker_failure_returns_generic_500(self, monkeypatch, path):
        docker_client = MagicMock()
        docker_client.list_containers.side_effect = RuntimeError(SECRET)
        monkeypatch.setattr("app.api.state.docker_client", docker_client)

        status, text = await _call("GET", path)

        assert status == 500
        assert json.loads(text) == {"detail": INTERNAL_ERROR_DETAIL}
        assert SECRET not in text

    @pytest.mark.asyncio
    async def test_failed_docker_listing_is_a_500_not_an_empty_list(self, monkeypatch):
        """The real wrapper swallows a failed listing into [] unless the route asks it to raise."""
        sdk_client = MagicMock()
        sdk_client.ping.return_value = True
        sdk_client.containers.list.side_effect = docker.errors.APIError(SECRET)
        with patch(
            "app.docker_client.docker_client_wrapper.docker.DockerClient",
            return_value=sdk_client,
        ):
            wrapper = DockerClientWrapper(base_url="unix://var/run/docker.sock")
        monkeypatch.setattr("app.api.state.docker_client", wrapper)

        status, text = await _call("GET", "/api/containers")

        assert status == 500
        assert json.loads(text) == {"detail": INTERNAL_ERROR_DETAIL}
        assert SECRET not in text

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error_type", [RuntimeError, ValueError])
    @pytest.mark.parametrize(
        ("method", "path", "payload", "broken_method"),
        [
            ("GET", "/api/events", None, "get_events"),
            ("DELETE", "/api/events", None, "clear_events"),
            ("POST", "/api/maintenance/enable", None, "enable_maintenance_mode"),
            ("POST", "/api/maintenance/disable", None, "disable_maintenance_mode"),
            ("GET", "/api/maintenance/status", None, "get_maintenance_start_time"),
            ("GET", "/api/config/export", None, "export_config"),
            ("GET", "/api/notifications/config", None, "get_config"),
            (
                "POST",
                "/api/healthchecks",
                {"container_id": "web", "check_type": "docker"},
                "add_custom_health_check",
            ),
            ("GET", "/api/healthchecks/web", None, "get_custom_health_check"),
            ("DELETE", "/api/healthchecks/web", None, "remove_custom_health_check"),
        ],
    )
    async def test_internal_exception_text_is_not_returned(  # noqa: PLR0913, PLR0917 - columns and fixtures
        self,
        monkeypatch,
        caplog,
        docker_client,
        engine,
        method,
        path,
        payload,
        broken_method,
        error_type,
    ):
        # The health check routes need a container, and the delete a stored check.
        docker_client.add_container(*make_container(name="web"))
        monkeypatch.setattr("app.api.state.docker_client", docker_client)
        monkeypatch.setattr("app.api.state.monitoring_engine", engine)
        config_manager.add_custom_health_check(
            HealthCheckConfig(container_id="web", check_type="docker")
        )

        def fail(*_args, **_kwargs):
            raise error_type(SECRET)

        monkeypatch.setattr(config_manager, broken_method, fail)

        with caplog.at_level(logging.ERROR, logger="app.api.errors"):
            status, text = await _call(method, path, payload)

        assert status == 500
        assert json.loads(text) == {"detail": INTERNAL_ERROR_DETAIL}
        assert SECRET not in text
        record = next(r for r in caplog.records if r.name == "app.api.errors")
        assert record.exc_info is not None
        assert record.exc_info[0] is error_type

    @pytest.mark.asyncio
    async def test_failure_is_logged_with_request_and_traceback(self, monkeypatch, caplog):
        monkeypatch.setattr(config_manager, "get_events", _boom)

        with caplog.at_level(logging.ERROR, logger="app.api.errors"):
            await _call("GET", "/api/events")

        record = next(r for r in caplog.records if r.name == "app.api.errors")
        assert record.getMessage() == "Unhandled error on GET /api/events"
        assert record.levelno == logging.ERROR
        assert record.exc_info is not None
        assert record.exc_info[0] is RuntimeError

    @pytest.mark.asyncio
    async def test_control_characters_in_the_path_are_escaped_in_the_logged_path(
        self, monkeypatch, caplog
    ):
        monkeypatch.setattr("app.api.state.docker_client", MagicMock(get_container=_boom))

        with caplog.at_level(logging.ERROR, logger="app.api.errors"):
            await _call("POST", "/api/containers/x\x1b[31mforged/restart")

        message = next(r for r in caplog.records if r.name == "app.api.errors").getMessage()
        assert "\x1b" not in message
        assert "x\\x1b[31mforged" in message


@pytest.mark.asyncio
async def test_config_the_save_refuses_is_a_422_without_the_value(isolated_config_manager):
    """A backstop: the routes validate their own input before saving."""
    isolated_config_manager._config.alerts.webhook = [SECRET]
    isolated_config_manager._config.uptime_kuma.enabled = True

    status, text = await _call("POST", "/api/uptime-kuma/disable")

    assert status == 422
    assert json.loads(text) == {"detail": "alerts.webhook: Input should be a valid string"}
    assert isolated_config_manager.get_config().uptime_kuma.enabled is True


def _break_file(monkeypatch, attribute: str) -> None:
    """Point one of the config manager's files into a missing directory, so saving it fails."""
    path = getattr(config_manager, attribute)
    monkeypatch.setattr(config_manager, attribute, path.parent / "missing-parent" / path.name)


@pytest.mark.asyncio
class TestPersistenceFailures:
    """A state file that cannot be written gives a 500, not a success, and changes nothing."""

    @pytest.mark.parametrize("start_enabled", [True, False], ids=["disable", "enable"])
    async def test_failed_maintenance_save_returns_500_and_keeps_the_mode(
        self, monkeypatch, start_enabled
    ):
        if start_enabled:
            config_manager.enable_maintenance_mode()
        started = config_manager.get_maintenance_start_time()
        _break_file(monkeypatch, "MAINTENANCE_FILE")
        action = "disable" if start_enabled else "enable"

        status, text = await _call("POST", f"/api/maintenance/{action}")

        assert status == 500
        assert json.loads(text) == {"detail": INTERNAL_ERROR_DETAIL}
        assert config_manager.is_maintenance_mode() is start_enabled
        assert config_manager.get_maintenance_start_time() == started
        status, text = await _call("GET", "/api/maintenance/status")
        assert json.loads(text)["maintenance_mode"] is start_enabled

    async def test_failed_unquarantine_save_returns_500_and_keeps_the_quarantine(
        self, monkeypatch, docker_client, mock_notification_manager
    ):
        container, info = make_container(name="web", container_id="a" * 64)
        docker_client.add_container(container, info)
        monkeypatch.setattr("app.api.state.docker_client", docker_client)
        config_manager.quarantine_container("web")
        config_manager.record_restart("web")
        _break_file(monkeypatch, "QUARANTINE_FILE")

        status, _text = await _call("POST", f"/api/containers/{'a' * 64}/unquarantine")

        assert status == 500
        assert config_manager.is_quarantined("web") is True
        assert config_manager.get_total_restart_count("web") == 1
        assert config_manager.get_events() == []
        mock_notification_manager.send_event_notification.assert_not_awaited()

    async def test_failed_restart_history_clear_after_release_still_completes_the_release(
        self, monkeypatch, docker_client, mock_notification_manager, caplog
    ):
        """The release is saved before the history clear fails, so the release completes.

        The clear is best effort, as in the engine: it is kept in memory, the failure is
        logged, and the event and notification still go out. restart_state.json keeps
        the old counts until the next save (see architecture.md).
        """
        container, info = make_container(name="web", container_id="a" * 64)
        docker_client.add_container(container, info)
        monkeypatch.setattr("app.api.state.docker_client", docker_client)
        config_manager.quarantine_container("web")
        config_manager.record_restart("web")
        quarantine_file = config_manager.QUARANTINE_FILE
        restart_state_file = config_manager.RESTART_STATE_FILE
        _break_file(monkeypatch, "RESTART_STATE_FILE")

        status, _text = await _call("POST", f"/api/containers/{'a' * 64}/unquarantine")

        assert status == 200
        assert config_manager.is_quarantined("web") is False
        assert "web" not in json.loads(quarantine_file.read_text())
        assert config_manager.get_total_restart_count("web") == 0
        saved_counts = json.loads(restart_state_file.read_text())["restart_counts"]
        assert saved_counts == {"web": 1}
        assert [event.event_type for event in config_manager.get_events()] == ["unquarantine"]
        mock_notification_manager.send_event_notification.assert_awaited_once()
        assert "Could not save restart history clear for container web" in caplog.text

    async def test_failed_events_clear_returns_500_and_keeps_the_file(self, monkeypatch):
        config_manager.add_event(
            AutoHealEvent(
                timestamp=datetime.now(UTC),
                container_id="web",
                container_name="web",
                event_type="restart",
                restart_count=1,
                status="success",
                message="container restarted",
            )
        )
        events_file = config_manager.EVENTS_FILE
        saved_before = events_file.read_bytes()
        _break_file(monkeypatch, "EVENTS_FILE")

        status, text = await _call("DELETE", "/api/events")

        assert status == 500
        assert json.loads(text) == {"detail": INTERNAL_ERROR_DETAIL}
        assert events_file.read_bytes() == saved_before


class TestEscapeForLog:
    @pytest.mark.parametrize(
        ("raw", "escaped"),
        [
            ("plain text", "plain text"),
            ("line1\nline2", "line1\\nline2"),
            ("a\r\nb", "a\\r\\nb"),
            ("\x1b[31mred", "\\x1b[31mred"),
            ("tab\there", "tab\\there"),
            ("Café ☕ 監視", "Café ☕ 監視"),
        ],
        ids=["plain", "newline", "crlf", "escape", "tab", "non-ascii-kept"],
    )
    def test_escapes_control_characters_and_keeps_printable_text(self, raw, escaped):
        assert escape_for_log(raw) == escaped


class TestDockerClientDependency:
    def test_returns_the_initialised_client(self, monkeypatch):
        client = MagicMock()
        monkeypatch.setattr("app.api.state.docker_client", client)

        assert get_docker_client() is client

    def test_raises_503_when_not_initialised(self, monkeypatch):
        monkeypatch.setattr("app.api.state.docker_client", None)

        with pytest.raises(HTTPException) as exc_info:
            get_docker_client()

        assert exc_info.value.status_code == 503
        assert exc_info.value.detail == "Docker client not initialized"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "path", "payload"),
        [
            ("GET", "/api/containers", None),
            ("GET", "/api/containers/web", None),
            ("POST", "/api/containers/select", {"container_ids": ["web"], "enabled": True}),
            ("POST", "/api/containers/web/restart", None),
            ("POST", "/api/containers/web/unquarantine", None),
            ("POST", "/api/healthchecks", {"container_id": "web", "check_type": "docker"}),
            ("GET", "/api/healthchecks/web", None),
            ("DELETE", "/api/healthchecks/web", None),
            (
                "POST",
                "/api/uptime-kuma/mappings",
                {"container_id": "web", "monitor_friendly_name": "Web"},
            ),
            (
                "POST",
                "/api/uptime-kuma/enable",
                {"server_url": "http://kuma.example", "api_token": "token"},
            ),
        ],
    )
    async def test_docker_routes_answer_503_when_docker_is_unavailable(
        self, monkeypatch, method, path, payload
    ):
        monkeypatch.setattr("app.api.state.docker_client", None)

        status, text = await _call(method, path, payload)

        assert status == 503
        assert json.loads(text) == {"detail": "Docker client not initialized"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "path", "payload"),
        [
            ("POST", "/api/containers/select", {"container_ids": "not-a-list", "enabled": "x"}),
            ("POST", "/api/healthchecks", {"container_id": "web", "check_type": "carrier-pigeon"}),
            ("POST", "/api/uptime-kuma/mappings", {}),
            ("POST", "/api/uptime-kuma/enable", {}),
        ],
        ids=["select", "healthchecks", "mappings", "enable"],
    )
    async def test_docker_availability_is_checked_before_the_request_body(
        self, monkeypatch, method, path, payload
    ):
        """An invalid body gets 503, not 422 or 400, while Docker is unavailable."""
        monkeypatch.setattr("app.api.state.docker_client", None)

        status, text = await _call(method, path, payload)

        assert status == 503
        assert json.loads(text) == {"detail": "Docker client not initialized"}


class TestModelValidationErrors:
    @pytest.mark.asyncio
    async def test_http_exceptions_keep_their_status_and_detail(self, monkeypatch):
        monkeypatch.setattr(
            "app.api.state.docker_client", MagicMock(get_container=lambda _id: None)
        )

        status, text = await _call("GET", "/api/containers/missing")

        assert status == 404
        assert json.loads(text) == {"detail": "Container not found"}

    @pytest.mark.asyncio
    async def test_server_side_validation_failure_is_a_generic_500(self, monkeypatch, caplog):
        """A model built from server data failing validation is not the client's fault."""
        docker_client = MagicMock()
        docker_client.list_containers.return_value = [object()]
        docker_client.get_container_info.return_value = {"stable_id": "web", "name": None}
        monkeypatch.setattr("app.api.state.docker_client", docker_client)

        with caplog.at_level(logging.ERROR, logger="app.api.errors"):
            status, text = await _call("GET", "/api/containers")

        assert status == 500
        assert json.loads(text) == {"detail": INTERNAL_ERROR_DETAIL}
        assert any(
            r.exc_info and r.exc_info[0] is ValidationError
            for r in caplog.records
            if r.name == "app.api.errors"
        )

    @pytest.mark.asyncio
    async def test_export_is_403_when_disabled(self):
        config = config_manager.get_config().model_copy(deep=True)
        config.ui.allow_export_json = False
        with patch.object(config_manager, "get_config", return_value=config):
            status, body, _headers = await _request("GET", "/api/config/export")

        assert status == 403
        assert json.loads(body)["detail"] == "Configuration export is disabled"

    @pytest.mark.asyncio
    async def test_import_is_403_when_disabled_and_config_is_untouched(self):
        config = config_manager.get_config().model_copy(deep=True)
        config.ui.allow_import_json = False
        with (
            patch.object(config_manager, "get_config", return_value=config),
            patch.object(config_manager, "import_config") as import_config,
        ):
            status, body, _headers = await _request(
                "POST",
                "/api/config/import",
                request_headers={"content-type": "multipart/form-data; boundary=b"},
                body=(
                    b'--b\r\nContent-Disposition: form-data; name="file"; filename="c.json"\r\n'
                    b"Content-Type: application/json\r\n\r\n{}\r\n--b--\r\n"
                ),
            )

        assert status == 403
        assert json.loads(body)["detail"] == "Configuration import is disabled"
        import_config.assert_not_called()

    @pytest.mark.asyncio
    async def test_invalid_config_import_is_422(self):
        status, body, _headers = await _request(
            "POST",
            "/api/config/import",
            request_headers={"content-type": "multipart/form-data; boundary=b"},
            body=(
                b'--b\r\nContent-Disposition: form-data; name="file"; filename="c.json"\r\n'
                b'Content-Type: application/json\r\n\r\n{"monitor": {"interval_seconds": "x"}}\r\n--b--\r\n'
            ),
            raise_app_exceptions=False,
        )

        assert status == 422
        assert "monitor.interval_seconds" in json.loads(body)["detail"]

    @pytest.mark.asyncio
    async def test_invalid_service_is_422_without_echoing_credentials(self, caplog):
        payload = {
            "name": "Ntfy",
            "type": "ntfy",
            "topic": "alerts",
            "access_token": {"value": SECRET},
        }

        with caplog.at_level(logging.DEBUG):
            status, text = await _call("POST", "/api/notifications/services", payload)

        detail = json.loads(text)["detail"]
        assert status == 422
        assert isinstance(detail, str)
        assert "access_token" in detail
        assert SECRET not in text
        assert SECRET not in caplog.text

    @pytest.mark.asyncio
    async def test_missing_required_field_is_422(self):
        status, text = await _call("POST", "/api/notifications/services", {"name": "No Type"})

        assert status == 422
        assert json.loads(text)["detail"] == "type: Field required"

    def test_masked_credential_error_is_a_422_with_its_message(self):
        with pytest.raises(HTTPException) as exc_info, invalid_input_as_422():
            raise MaskedCredentialError("headers.Authorization")

        assert exc_info.value.status_code == 422
        assert exc_info.value.detail == str(MaskedCredentialError("headers.Authorization"))
        assert exc_info.value.__suppress_context__ is True

    def test_other_value_errors_are_not_turned_into_422(self):
        with pytest.raises(ValueError, match="server fault"), invalid_input_as_422():
            raise ValueError("server fault")
