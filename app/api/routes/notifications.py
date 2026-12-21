"""Notification configuration and service management endpoints."""

import logging
from typing import Annotated, Any

from fastapi import APIRouter, Body, HTTPException
from pydantic import ValidationError

from app.api import state
from app.api.errors import JSON_OBJECT_BODY, invalid_input_as_422, require_json_object
from app.api.models import (
    ActionResult,
    NotificationsConfigInfo,
    NotificationsConfigUpdate,
    NotificationServiceChange,
)
from app.config.config_manager import NotificationsConfig, NotificationService, config_manager
from app.config.credentials import mask_service, restore_service, restore_services

logger = logging.getLogger(__name__)

router = APIRouter()


def _masked_services(services: list[NotificationService]) -> list[dict[str, Any]]:
    return [mask_service(service).model_dump() for service in services]


@router.get("/api/notifications/config", response_model=NotificationsConfigInfo)
async def get_notifications_config():
    """Get current notification configuration, with credentials masked"""
    config = config_manager.get_config()
    return {
        "enabled": config.notifications.enabled,
        "services": _masked_services(config.notifications.services),
        "event_filters": config.notifications.event_filters,
    }


@router.put(
    "/api/notifications/config",
    response_model=NotificationsConfigUpdate,
    openapi_extra=JSON_OBJECT_BODY,
)
async def update_notifications_config(notifications_config: Annotated[Any, Body()]):
    """Update notification configuration"""
    notifications_config = require_json_object(notifications_config)
    config = config_manager.get_config()
    stored_services = config.notifications.services

    updates = {
        key: notifications_config[key]
        for key in ("enabled", "event_filters", "services")
        if key in notifications_config
    }
    # Validate the merged section as one model, so a bad value is rejected here instead of
    # being saved and then reset (with every configured service) the next time the config loads.
    with invalid_input_as_422():
        notifications = NotificationsConfig.model_validate(
            {**config.notifications.model_dump(), **updates}
        )
        if "services" in updates:
            # Submitted services are matched to the stored ones by name.
            notifications.services = restore_services(notifications.services, stored_services)
    config.notifications = notifications

    config_manager.update_config(config)

    return {
        "status": "success",
        "message": "Notification configuration updated",
        "config": {
            "enabled": config.notifications.enabled,
            "services": _masked_services(config.notifications.services),
            "event_filters": config.notifications.event_filters,
        },
    }


@router.post(
    "/api/notifications/services",
    response_model=NotificationServiceChange,
    openapi_extra=JSON_OBJECT_BODY,
)
async def add_notification_service(service: Annotated[Any, Body()]):
    """Add a new notification service"""
    service = require_json_object(service)
    config = config_manager.get_config()

    # Validate and create service
    with invalid_input_as_422():
        new_service = NotificationService(**service)

    # Check if service with same name already exists
    for existing in config.notifications.services:
        if existing.name == new_service.name:
            raise HTTPException(
                status_code=400,
                detail=f"Service with name '{new_service.name}' already exists",
            )

    # A new service has no stored credential, so a masked value cannot be kept.
    with invalid_input_as_422():
        new_service = restore_service(new_service, None)

    config.notifications.services.append(new_service)
    config_manager.update_config(config)

    return {
        "status": "success",
        "message": f"Notification service '{new_service.name}' added",
        "service": mask_service(new_service).model_dump(),
    }


@router.put(
    "/api/notifications/services/{service_name}",
    response_model=NotificationServiceChange,
    openapi_extra=JSON_OBJECT_BODY,
)
async def update_notification_service(service_name: str, service: Annotated[Any, Body()]):
    """Update an existing notification service"""
    service = require_json_object(service)
    config = config_manager.get_config()
    services = config.notifications.services

    matches = [i for i, s in enumerate(services) if s.name == service_name]
    if not matches:
        raise HTTPException(status_code=404, detail=f"Service '{service_name}' not found")
    if len(matches) > 1:
        # Which entry the body is meant for cannot be told, so change none of them.
        raise HTTPException(
            status_code=422,
            detail=(
                f"Several services are named '{service_name}'; "
                "give them distinct names in the configuration first"
            ),
        )
    index = matches[0]

    # Preserve name if not provided
    if "name" not in service:
        service["name"] = service_name
    # A rename onto another service's name would create the duplicate rejected above.
    if service["name"] != service_name and any(s.name == service["name"] for s in services):
        raise HTTPException(
            status_code=400, detail=f"Service with name '{service['name']}' already exists"
        )
    # The body replaces the whole service: a field it leaves out is cleared. Masked values
    # are restored from the service being updated, even when it is renamed.
    with invalid_input_as_422():
        updated_service = restore_service(NotificationService(**service), services[index])
    services[index] = updated_service

    config_manager.update_config(config)

    return {
        "status": "success",
        "message": f"Notification service '{service_name}' updated",
        "service": mask_service(updated_service).model_dump(),
    }


@router.delete("/api/notifications/services/{service_name}", response_model=ActionResult)
async def delete_notification_service(service_name: str):
    """Delete a notification service"""
    config = config_manager.get_config()

    # Find and remove service
    original_count = len(config.notifications.services)
    config.notifications.services = [
        s for s in config.notifications.services if s.name != service_name
    ]

    if len(config.notifications.services) == original_count:
        raise HTTPException(status_code=404, detail=f"Service '{service_name}' not found")

    config_manager.update_config(config)
    return {
        "status": "success",
        "message": f"Notification service '{service_name}' deleted",
    }


@router.post(
    "/api/notifications/test",
    response_model=ActionResult,
    openapi_extra=JSON_OBJECT_BODY,
    responses={
        400: {"description": "Test notification was not delivered"},
        422: {"description": "Service values are invalid"},
        500: {"description": "Unexpected error while sending the test notification"},
    },
)
async def test_unsaved_notification_service(service: Annotated[Any, Body()]):
    """Send a test notification from unsaved service values, without persisting them"""
    # The body is bound as ``Any`` and checked by hand: FastAPI's own validation errors echo the
    # submitted input, which can contain tokens and webhook URLs.
    if not isinstance(service, dict):
        raise HTTPException(status_code=422, detail="Request body must be a JSON object")
    try:
        parsed = NotificationService.model_validate(service)
    except ValidationError as e:
        # Report field locations and messages only: pydantic errors echo the submitted input.
        errors = [{"loc": err["loc"], "msg": err["msg"]} for err in e.errors(include_input=False)]
        raise HTTPException(status_code=422, detail=errors) from None

    # A masked value only resolves to the credential of the one stored service with this name,
    # and only for that service's own destination. A name shared by several is ambiguous.
    with invalid_input_as_422():
        (parsed,) = restore_services([parsed], config_manager.get_config().notifications.services)

    try:
        result = await state.notification_manager.send_test(parsed)

        if result["success"]:
            return {"status": "success", "message": result["message"]}
        raise HTTPException(status_code=400, detail=result["message"])

    except HTTPException:
        raise
    except Exception as e:
        logger.error(  # noqa: TRY400 - a traceback can carry the URL or token
            "Error testing notification: %s", type(e).__name__, exc_info=False
        )
        raise HTTPException(
            status_code=500, detail="Failed to send test notification, see logs"
        ) from None


@router.post(
    "/api/notifications/test/{service_name}",
    response_model=ActionResult,
    responses={
        400: {"description": "Service not found, disabled, or the test was not delivered"},
        500: {"description": "Unexpected error while sending the test notification"},
    },
)
async def test_notification_service(service_name: str):
    """Send a test notification to verify configuration"""
    try:
        result = await state.notification_manager.test_notification(service_name)

        if result["success"]:
            return {"status": "success", "message": result["message"]}
        raise HTTPException(status_code=400, detail=result["message"])

    except HTTPException:
        raise
    except Exception as e:
        # Name the exception type only: the message can embed the service URL or token.
        logger.error(  # noqa: TRY400 - a traceback can carry the URL or token
            "Error testing notification: %s", type(e).__name__, exc_info=False
        )
        raise HTTPException(
            status_code=500, detail="Failed to send test notification, see logs"
        ) from None
