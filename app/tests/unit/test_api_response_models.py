"""
HTTP-level shape tests for the events and maintenance response models (issue #310).

The endpoint tests call the coroutines directly, which skips ``response_model``
validation, so these go through the ASGI app to pin the exact JSON the frontend
receives and to check the OpenAPI schema now describes each route.
"""

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from app.api.api import app
from app.config.config_manager import AutoHealEvent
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
