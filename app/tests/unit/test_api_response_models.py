"""
HTTP-level shape tests for the events and maintenance response models (issue #310).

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
from app.config.config_manager import AutoHealEvent
from app.tests.unit.conftest import make_container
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

    # Credentials are returned as stored: the Notifications page edits them in place.
    created = _service(bot_token="123:secret", chat_id="42", headers={"X-Key": "v"})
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
    assert await _json("GET", "/api/notifications/config") == {
        "enabled": True,
        "services": [created],
        "event_filters": filters,
    }

    updated = _service(bot_token="456:other", chat_id="42", enabled=False)
    assert await _send(
        "PUT",
        "/api/notifications/services/tg",
        {"type": "telegram", "bot_token": "456:other", "chat_id": "42", "enabled": False},
    ) == {"status": "success", "message": "Notification service 'tg' updated", "service": updated}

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
