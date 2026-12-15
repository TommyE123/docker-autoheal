"""
HTTP-level shape tests for the API response models (issue #310).

The endpoint tests call the coroutines directly, which skips ``response_model``
validation, so these go through the ASGI app to pin the exact JSON the frontend
receives and to check the OpenAPI schema now describes each route.
"""

import json
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.api.api import app
from app.config.config_manager import AutoHealEvent, HealthCheckConfig, config_manager
from app.tests.unit.conftest import FakeUptimeKumaClient, make_container
from app.tests.unit.test_api_routing import _request

pytestmark = pytest.mark.asyncio


async def _json(method: str, path: str) -> Any:
    status, body, _ = await _request(method, path)
    assert status == 200
    return json.loads(body)


def _openapi_response_schema(method: str, path: str) -> dict[str, Any]:
    responses = app.openapi()["paths"][path][method]["responses"]
    return responses["200"]["content"]["application/json"]["schema"]


async def test_enable_includes_start_time_and_disable_omits_it(isolated_config_manager):
    enabled = await _json("POST", "/api/maintenance/enable")
    assert set(enabled) == {"status", "message", "maintenance_mode", "maintenance_start_time"}
    assert enabled["maintenance_mode"] is True
    assert isinstance(enabled["maintenance_start_time"], str)

    assert await _json("POST", "/api/maintenance/disable") == {
        "status": "success",
        "message": "Maintenance mode disabled",
        "maintenance_mode": False,
    }


async def test_maintenance_status_keeps_null_start_time(isolated_config_manager):
    assert await _json("GET", "/api/maintenance/status") == {
        "maintenance_mode": False,
        "maintenance_start_time": None,
    }


async def test_events_shape_and_clear(isolated_config_manager):
    timestamp = datetime(2024, 1, 1, 12, 0, tzinfo=UTC)
    isolated_config_manager.add_event(
        AutoHealEvent(
            timestamp=timestamp,
            container_id="abc",
            container_name="web",
            event_type="restart",
            restart_count=2,
            status="success",
            message="restarted",
        )
    )

    assert await _json("GET", "/api/events") == [
        {
            "timestamp": timestamp.isoformat(),
            "container_id": "abc",
            "container_name": "web",
            "event_type": "restart",
            "restart_count": 2,
            "status": "success",
            "message": "restarted",
        }
    ]
    assert await _json("DELETE", "/api/events") == {
        "status": "success",
        "message": "All events cleared",
    }
    assert await _json("GET", "/api/events") == []


@pytest.mark.parametrize(
    ("method", "path", "model"),
    [
        ("delete", "/api/events", "ActionResult"),
        ("post", "/api/healthchecks", "ActionResult"),
        ("delete", "/api/healthchecks/{container_id}", "ActionResult"),
        ("get", "/api/healthchecks/{container_id}", "HealthCheckConfig"),
        ("get", "/api/notifications/config", "NotificationsConfigInfo"),
        ("put", "/api/notifications/config", "NotificationsConfigUpdate"),
        ("post", "/api/notifications/services", "NotificationServiceChange"),
        ("put", "/api/notifications/services/{service_name}", "NotificationServiceChange"),
        ("delete", "/api/notifications/services/{service_name}", "ActionResult"),
        ("post", "/api/notifications/test", "ActionResult"),
        ("post", "/api/notifications/test/{service_name}", "ActionResult"),
        ("post", "/api/uptime-kuma/test-connection", "UptimeKumaTestResult"),
        ("post", "/api/uptime-kuma/enable", "UptimeKumaEnableResult"),
        ("get", "/api/uptime-kuma/monitors", "UptimeKumaMonitors"),
        ("get", "/api/uptime-kuma/mappings", "UptimeKumaMappings"),
        ("post", "/api/uptime-kuma/mappings", "UptimeKumaMappingResult"),
        ("delete", "/api/uptime-kuma/mappings/{container_id}", "SuccessResult"),
        ("post", "/api/uptime-kuma/disable", "SuccessResult"),
        ("get", "/api/containers/{container_id}", "ContainerDetails"),
        ("post", "/api/containers/select", "ActionResult"),
        ("post", "/api/containers/{container_id}/restart", "ActionResult"),
        ("post", "/api/containers/{container_id}/unquarantine", "ActionResult"),
        ("get", "/health", "HealthCheck"),
        ("put", "/api/config", "ActionResult"),
        ("put", "/api/config/monitor", "ActionResult"),
        ("put", "/api/config/restart", "ActionResult"),
        ("put", "/api/config/observability", "ActionResult"),
        ("post", "/api/config/import", "ActionResult"),
        ("post", "/api/maintenance/enable", "MaintenanceChange"),
        ("post", "/api/maintenance/disable", "MaintenanceChange"),
        ("get", "/api/maintenance/status", "MaintenanceStatus"),
    ],
)
async def test_openapi_references_the_response_model(method, path, model):
    schema = _openapi_response_schema(method, path)
    assert schema == {"$ref": f"#/components/schemas/{model}"}


async def test_openapi_events_list_references_event_info():
    schema = _openapi_response_schema("get", "/api/events")
    assert schema["type"] == "array"
    assert schema["items"] == {"$ref": "#/components/schemas/EventInfo"}


@pytest.fixture
def web_container(monkeypatch, docker_client, engine, isolated_config_manager):
    """A container "web" known to the fake Docker client and the monitoring engine."""
    monkeypatch.setattr("app.api.state.docker_client", docker_client)
    monkeypatch.setattr("app.api.state.monitoring_engine", engine)
    container, info = make_container(name="web", container_id="a" * 64)
    docker_client.add_container(container, info)


async def test_healthchecks_openapi_lists_checks_by_container(isolated_config_manager):
    schema = _openapi_response_schema("get", "/api/healthchecks")
    assert schema["type"] == "object"
    assert schema["additionalProperties"] == {"$ref": "#/components/schemas/HealthCheckConfig"}


async def test_healthchecks_add_get_list_delete_shape(web_container):
    check = {"container_id": "web", "check_type": "tcp", "tcp_port": 8080}
    expected = {
        "container_id": "web",
        "check_type": "tcp",
        "timeout_seconds": 10,
        "http_endpoint": None,
        "http_expected_status": 200,
        "tcp_port": 8080,
        "exec_command": None,
    }
    status, body, _ = await _request(
        "POST",
        "/api/healthchecks",
        request_headers={"content-type": "application/json"},
        body=json.dumps(check).encode(),
    )
    assert status == 200
    assert json.loads(body) == {
        "status": "success",
        "message": "Health check added for container web",
    }
    assert await _json("GET", "/api/healthchecks/web") == expected
    assert await _json("GET", "/api/healthchecks") == {"web": expected}
    assert await _json("DELETE", "/api/healthchecks/web") == {
        "status": "success",
        "message": "Health check removed for container web",
    }
    assert await _json("GET", "/api/healthchecks") == {}


async def _send(method: str, path: str, body: dict[str, Any]) -> Any:
    status, raw, _ = await _request(
        method,
        path,
        request_headers={"content-type": "application/json"},
        body=json.dumps(body).encode(),
    )
    assert status == 200
    return json.loads(raw)


def _service(**fields: Any) -> dict[str, Any]:
    """A notification service as the API returns it: every field present, unset ones null."""
    empty = dict.fromkeys(
        (
            "url",
            "headers",
            "username",
            "password",
            "bot_token",
            "chat_id",
            "topic",
            "server_url",
            "access_token",
            "app_token",
            "user_key",
            "api_token",
        )
    )
    return {"name": "tg", "type": "telegram", "enabled": True, **empty, **fields}


async def test_notifications_service_lifecycle_shape(isolated_config_manager):
    filters = ["restart"]
    assert await _send(
        "PUT", "/api/notifications/config", {"enabled": True, "event_filters": filters}
    ) == {
        "status": "success",
        "message": "Notification configuration updated",
        "config": {"enabled": True, "services": [], "event_filters": filters},
    }

    # Credentials come back masked (header keys stay visible); the real values are stored.
    created = _service(bot_token="********", chat_id="42", headers={"X-Key": "********"})
    assert await _send(
        "POST",
        "/api/notifications/services",
        {
            "name": "tg",
            "type": "telegram",
            "bot_token": "123:secret",
            "chat_id": "42",
            "headers": {"X-Key": "v"},
        },
    ) == {"status": "success", "message": "Notification service 'tg' added", "service": created}
    stored = isolated_config_manager.get_config().notifications.services[0]
    assert (stored.bot_token, stored.headers) == ("123:secret", {"X-Key": "v"})
    assert await _json("GET", "/api/notifications/config") == {
        "enabled": True,
        "services": [created],
        "event_filters": filters,
    }

    updated = _service(bot_token="********", chat_id="42", enabled=False)
    assert await _send(
        "PUT",
        "/api/notifications/services/tg",
        {"type": "telegram", "bot_token": "456:other", "chat_id": "42", "enabled": False},
    ) == {"status": "success", "message": "Notification service 'tg' updated", "service": updated}
    assert isolated_config_manager.get_config().notifications.services[0].bot_token == "456:other"

    assert await _json("DELETE", "/api/notifications/services/tg") == {
        "status": "success",
        "message": "Notification service 'tg' deleted",
    }
    assert (await _json("GET", "/api/notifications/config"))["services"] == []


async def test_notifications_test_endpoints_shape(isolated_config_manager, monkeypatch):
    sent = AsyncMock(return_value={"success": True, "message": "Test sent"})
    monkeypatch.setattr("app.api.state.notification_manager.test_notification", sent)
    monkeypatch.setattr("app.api.state.notification_manager.send_test", sent)
    expected = {"status": "success", "message": "Test sent"}

    assert await _json("POST", "/api/notifications/test/tg") == expected
    assert (
        await _send("POST", "/api/notifications/test", {"name": "tg", "type": "telegram"})
        == expected
    )


def _use_kuma_client(monkeypatch, client: FakeUptimeKumaClient) -> None:
    monkeypatch.setattr(
        "app.uptime_kuma.uptime_kuma_client.UptimeKumaClient", lambda *a, **k: client
    )


async def test_uptime_kuma_test_connection_shape(isolated_config_manager, monkeypatch):
    body = {"server_url": "http://kuma.example", "api_token": "token"}
    _use_kuma_client(monkeypatch, FakeUptimeKumaClient(monitors=[{"id": 1}, {"id": 2}]))
    assert await _send("POST", "/api/uptime-kuma/test-connection", body) == {
        "success": True,
        "message": "Connection successful",
        "monitor_count": 2,
    }

    # A failed test has never carried ``monitor_count``: it must stay absent, not become null.
    _use_kuma_client(monkeypatch, FakeUptimeKumaClient(connect_result=False))
    assert await _send("POST", "/api/uptime-kuma/test-connection", body) == {
        "success": False,
        "message": "Connection failed - check URL and credentials",
    }


async def test_uptime_kuma_integration_lifecycle_shape(web_container, monkeypatch):
    # The monitor keys are not fixed, so every key the client returns must pass through.
    monitors = [{"friendly_name": "web", "id": 7, "status": 1, "extra": {"a": [1]}}]
    _use_kuma_client(monkeypatch, FakeUptimeKumaClient(monitors=monitors))
    auto = {"container_id": "web", "monitor_friendly_name": "web", "auto_mapped": True}

    enabled = await _send(
        "POST",
        "/api/uptime-kuma/enable",
        {"server_url": "http://kuma.example", "api_token": "token"},
    )
    assert enabled["success"] is True
    assert enabled["monitors"] == monitors
    stable_id = enabled["auto_mappings"][0]["container_id"]
    assert enabled["auto_mappings"] == [{**auto, "container_id": stable_id}]

    assert await _json("GET", "/api/uptime-kuma/monitors") == {"monitors": monitors}
    assert await _json("GET", "/api/uptime-kuma/mappings") == {
        "mappings": [{**auto, "container_id": stable_id}]
    }

    manual = {"container_id": stable_id, "monitor_friendly_name": "other", "auto_mapped": False}
    assert await _send(
        "POST",
        "/api/uptime-kuma/mappings",
        {"container_id": "web", "monitor_friendly_name": "other"},
    ) == {"success": True, "mapping": manual}
    assert await _json("GET", "/api/uptime-kuma/mappings") == {"mappings": [manual]}

    assert await _json("DELETE", f"/api/uptime-kuma/mappings/{stable_id}") == {"success": True}
    assert await _json("GET", "/api/uptime-kuma/mappings") == {"mappings": []}
    assert await _json("POST", "/api/uptime-kuma/disable") == {"success": True}


async def test_uptime_kuma_error_and_empty_monitor_shapes(web_container, monkeypatch):
    body = {"server_url": "http://kuma.example", "api_token": "token"}
    _use_kuma_client(monkeypatch, FakeUptimeKumaClient(get_all_monitors_error=OSError("boom")))
    assert await _send("POST", "/api/uptime-kuma/test-connection", body) == {
        "success": False,
        "message": "Connection error: OSError",
    }

    _use_kuma_client(monkeypatch, FakeUptimeKumaClient(monitors=[]))
    assert (await _send("POST", "/api/uptime-kuma/enable", body))["monitors"] == []

    # A failed fetch returns None from the client: both routes reject it.
    _use_kuma_client(monkeypatch, FakeUptimeKumaClient(get_all_monitors_fails=True))
    status, raw, _ = await _request(
        "POST",
        "/api/uptime-kuma/enable",
        request_headers={"content-type": "application/json"},
        body=json.dumps(body).encode(),
    )
    assert status == 502
    assert json.loads(raw) == {"detail": "Unable to fetch monitors from Uptime-Kuma"}
    status, raw, _ = await _request("GET", "/api/uptime-kuma/monitors")
    assert status == 502
    assert json.loads(raw) == {"detail": "Unable to fetch monitors from Uptime-Kuma"}


async def test_container_details_keep_every_key(web_container):
    # Every key of ``get_container_info`` plus the monitoring state must survive the model.
    assert await _json("GET", "/api/containers/web") == {
        "id": "aaaaaaaaaaaa",
        "full_id": "a" * 64,
        "name": "web",
        "stable_id": "web",
        "recovery_id": "web",
        "image": "example:latest",
        "image_id": "sha256:" + "b" * 64,
        "status": "running",
        "state": {"Status": "running", "ExitCode": 0},
        "labels": {"autoheal": "true"},
        "networks": ["bridge"],
        "created": "2024-01-01T00:00:00Z",
        "started_at": "2024-01-01T00:00:00Z",
        "finished_at": "0001-01-01T00:00:00Z",
        "exit_code": 0,
        "restart_count": 0,
        "health": None,
        "restart_policy": {"Name": "no"},
        "compose_project": None,
        "compose_service": None,
        "monitored": True,
        "quarantined": False,
        "recent_restart_count": 0,
        "total_restart_count": 0,
        "custom_health_check": None,
    }


async def test_container_details_pass_through_unknown_keys_and_health_check(
    web_container, docker_client, isolated_config_manager
):
    config_manager.add_custom_health_check(
        HealthCheckConfig(container_id="web", check_type="tcp", tcp_port=8080)
    )
    original = docker_client.get_container_info

    def with_extra(container, refresh=True):
        return {**original(container, refresh), "future_key": {"nested": [1]}}

    docker_client.get_container_info = with_extra
    details = await _json("GET", "/api/containers/web")
    assert details["future_key"] == {"nested": [1]}
    assert details["custom_health_check"] == {
        "container_id": "web",
        "check_type": "tcp",
        "timeout_seconds": 10,
        "http_endpoint": None,
        "http_expected_status": 200,
        "tcp_port": 8080,
        "exec_command": None,
    }


async def test_container_action_routes_shape(web_container):
    assert await _send(
        "POST", "/api/containers/select", {"container_ids": ["web"], "enabled": True}
    ) == {"status": "success", "message": "Updated 1 containers"}
    assert await _json("POST", "/api/containers/web/restart") == {
        "status": "success",
        "message": "Container web restarted",
    }
    assert await _json("POST", "/api/containers/web/unquarantine") == {
        "status": "success",
        "message": "Container web removed from quarantine",
    }


async def test_config_update_routes_shape(isolated_config_manager):
    config = config_manager.get_config().model_dump(mode="json")
    assert await _send("PUT", "/api/config", config) == {
        "status": "success",
        "message": "Configuration updated",
    }
    assert await _send("PUT", "/api/config/monitor", config["monitor"]) == {
        "status": "success",
        "message": "Monitor configuration updated",
    }
    assert await _send("PUT", "/api/config/restart", config["restart"]) == {
        "status": "success",
        "message": "Restart configuration updated",
    }
    assert await _send("PUT", "/api/config/observability", {"prometheus_enabled": True}) == {
        "status": "success",
        "message": "Observability configuration updated",
    }


async def test_config_import_shape(isolated_config_manager):
    boundary = "b"
    exported = config_manager.export_config().encode()
    body = (
        (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="config.json"\r\n'
            "Content-Type: application/json\r\n\r\n"
        ).encode()
        + exported
        + f"\r\n--{boundary}--\r\n".encode()
    )
    status, raw, _ = await _request(
        "POST",
        "/api/config/import",
        {"content-type": f"multipart/form-data; boundary={boundary}"},
        body=body,
    )
    assert status == 200
    assert json.loads(raw) == {
        "status": "success",
        "message": "Configuration imported successfully",
    }


async def test_health_shape(isolated_config_manager):
    body = await _json("GET", "/health")
    assert set(body) == {"status", "timestamp", "docker_connected", "monitoring_active"}
    assert body["status"] == "healthy"
    assert isinstance(body["timestamp"], str)
    assert body["docker_connected"] is False
    assert body["monitoring_active"] is False


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("put", "/api/notifications/config"),
        ("post", "/api/notifications/services"),
        ("put", "/api/notifications/services/{service_name}"),
        ("post", "/api/uptime-kuma/test-connection"),
        ("post", "/api/uptime-kuma/enable"),
        ("post", "/api/notifications/test"),
    ],
)
async def test_openapi_keeps_free_form_object_request_bodies(method, path):
    body = app.openapi()["paths"][path][method]["requestBody"]

    schema = body["content"]["application/json"]["schema"]
    assert body["required"] is True
    assert (schema["type"], schema["additionalProperties"]) == ("object", True)
