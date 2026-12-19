"""Uptime-Kuma integration endpoints."""

import asyncio
import logging
from typing import Annotated, Any

from fastapi import APIRouter, Body, HTTPException

from app.api import state
from app.api.errors import (
    JSON_OBJECT_BODY,
    DockerClientDep,
    escape_for_log,
    invalid_input_as_422,
    require_json_object,
)
from app.api.models import (
    SuccessResult,
    UptimeKumaEnableResult,
    UptimeKumaMappingResult,
    UptimeKumaMappings,
    UptimeKumaMonitors,
    UptimeKumaTestResult,
)
from app.config.config_manager import UptimeKumaConfig, UptimeKumaMapping, config_manager
from app.config.credentials import restore_uptime_kuma_token

logger = logging.getLogger(__name__)

router = APIRouter()


def _stripped(value: Any) -> Any:
    """Strip surrounding whitespace from string values; pass anything else through."""
    return value.strip() if isinstance(value, str) else value


# ``monitor_count`` is only returned on success, so unset fields are left out of the response.
@router.post(
    "/api/uptime-kuma/test-connection",
    response_model=UptimeKumaTestResult,
    response_model_exclude_unset=True,
    openapi_extra=JSON_OBJECT_BODY,
)
async def test_uptime_kuma_connection(config_data: Annotated[Any, Body()]):
    """Test connection to Uptime-Kuma server"""
    config_data = require_json_object(config_data)
    # Imported here (rather than at module level) so that patching
    # ``app.uptime_kuma.uptime_kuma_client.UptimeKumaClient`` in tests is
    # picked up on every call.
    from app.uptime_kuma.uptime_kuma_client import UptimeKumaClient

    server_url = _stripped(config_data.get("server_url")) or ""
    # A masked token only resolves to the stored token for the stored server URL.
    with invalid_input_as_422():
        api_token = restore_uptime_kuma_token(
            server_url,
            _stripped(config_data.get("api_token")) or "",
            config_manager.get_config().uptime_kuma,
        )

    try:
        async with UptimeKumaClient(
            server_url,
            api_token,  # password (API key or user password)
            _stripped(config_data.get("username", "")),  # username (optional, empty for API key)
        ) as client:
            success = await client.connect()

            if success:
                # Fetch monitors to validate full access
                monitors = await client.get_all_monitors()
                if monitors is None:
                    return {
                        "success": False,
                        "message": "Unable to fetch monitors from Uptime-Kuma",
                    }
                return {
                    "success": True,
                    "message": "Connection successful",
                    "monitor_count": len(monitors),
                }
    except Exception as e:
        # Name the exception type only: the message can embed the server URL or token.
        logger.error("Uptime-Kuma connection test failed: %s", type(e).__name__)
        return {"success": False, "message": f"Connection error: {type(e).__name__}"}
    else:
        return {
            "success": False,
            "message": "Connection failed - check URL and credentials",
        }


async def _inspect_containers_for_mapping(docker_client: Any) -> list[Any]:
    """Inspect every container for auto-mapping, or fail with 503 before anything is saved."""
    # Stopped containers are included (as on the Containers page) so their
    # automatic mappings survive a re-enable. A Docker failure must not look like "no
    # containers" or "container without an identity": either would delete existing automatic
    # mappings, so both fail the request before anything is saved.
    try:
        containers = await asyncio.to_thread(
            docker_client.list_containers, all_containers=True, raise_errors=True
        )
    except Exception as exc:
        logger.error("Could not list Docker containers to auto-map Uptime-Kuma monitors: %s", exc)
        raise HTTPException(
            status_code=503,
            detail="Unable to list Docker containers to map them; try again once Docker responds",
        ) from exc
    container_infos = []
    for container in containers:
        info = await asyncio.to_thread(docker_client.get_container_info, container)
        if not info or not info.get("stable_id"):
            raise HTTPException(
                status_code=503,
                detail=(
                    f"Unable to inspect container '{container.name}' to map it; "
                    "try again once Docker responds"
                ),
            )
        container_infos.append(info)
    return container_infos


@router.post(
    "/api/uptime-kuma/enable",
    response_model=UptimeKumaEnableResult,
    openapi_extra=JSON_OBJECT_BODY,
    responses={
        400: {"description": "server_url and api_token are required"},
        409: {"description": "The stored Uptime-Kuma credentials changed during the request"},
        502: {"description": "Uptime-Kuma monitors could not be fetched"},
        503: {"description": "Docker could not be listed or a container could not be inspected"},
    },
)
async def enable_uptime_kuma_integration(
    docker_client: DockerClientDep, integration_config: Annotated[Any, Body()]
):
    """Enable Uptime-Kuma integration and fetch monitors"""
    integration_config = require_json_object(integration_config)
    from app.uptime_kuma.matching import MonitorInfo, match_uptime_kuma_monitors
    from app.uptime_kuma.uptime_kuma_client import UptimeKumaClient

    server_url = integration_config.get("server_url")
    api_token = integration_config.get("api_token")
    if not (
        isinstance(server_url, str)
        and server_url.strip()
        and isinstance(api_token, str)
        and api_token.strip()
    ):
        raise HTTPException(status_code=400, detail="server_url and api_token are required")
    server_url = server_url.strip()
    # A masked token only resolves to the stored token for the stored server URL; the real
    # token is what gets saved.
    submitted_token = api_token.strip()
    with invalid_input_as_422():
        api_token = restore_uptime_kuma_token(
            server_url, submitted_token, config_manager.get_config().uptime_kuma
        )
    # Validate every supplied field before contacting Uptime-Kuma: mutate() does not validate,
    # so a bad value would be saved and then reset the whole section (URL and token included)
    # on the next load.
    with invalid_input_as_422():
        validated = UptimeKumaConfig(
            server_url=server_url,
            api_token=api_token,
            username=_stripped(integration_config.get("username", "")),
            auto_restart_on_down=integration_config.get("auto_restart_on_down", True),
        )
    username = validated.username
    auto_restart_on_down = validated.auto_restart_on_down

    monitoring_engine = state.monitoring_engine

    # Fetch monitors
    async with UptimeKumaClient(
        server_url,
        api_token,  # password (API key or user password)
        username,  # username (optional, empty for API key)
    ) as client:
        monitors = await client.get_all_monitors()
    if monitors is None:
        # A failed fetch is not an empty monitor list: continuing would enable the
        # integration and delete every existing auto-mapping.
        raise HTTPException(status_code=502, detail="Unable to fetch monitors from Uptime-Kuma")

    container_infos = await _inspect_containers_for_mapping(docker_client)

    # The matcher only needs each monitor's friendly name.
    monitor_infos: list[MonitorInfo] = [{"friendly_name": m["friendly_name"]} for m in monitors]
    matches = match_uptime_kuma_monitors(container_infos, monitor_infos)
    auto_mappings = [
        UptimeKumaMapping(
            container_id=match["container_id"],
            monitor_friendly_name=match["monitor_friendly_name"],
            auto_mapped=True,
        )
        for match in matches
    ]

    # Applied in one mutate() after all the awaits above, so a change made
    # meanwhile (such as a manual mapping) is merged rather than overwritten.
    with config_manager.mutate() as config:
        # The masked token was resolved before the awaits above; resolve it again against
        # the fresh copy so a token rotated or cleared meanwhile is not silently undone.
        with invalid_input_as_422():
            current_token = restore_uptime_kuma_token(
                server_url, submitted_token, config.uptime_kuma
            )
        if current_token != api_token:
            raise HTTPException(
                status_code=409,
                detail="The Uptime-Kuma credentials changed while this request ran; try again",
            )
        config.uptime_kuma.enabled = True
        config.uptime_kuma.server_url = server_url
        config.uptime_kuma.username = username
        config.uptime_kuma.api_token = api_token
        config.uptime_kuma.auto_restart_on_down = auto_restart_on_down

        # Manual mappings are explicit user decisions: keep them and let them
        # win over any freshly generated auto-mapping for the same container.
        manual_mappings = [
            mapping for mapping in config.uptime_kuma_mappings if not mapping.auto_mapped
        ]
        manual_container_ids = {mapping.container_id for mapping in manual_mappings}
        auto_mappings = [
            mapping for mapping in auto_mappings if mapping.container_id not in manual_container_ids
        ]

        config.uptime_kuma_mappings = manual_mappings + auto_mappings

    # Restart Uptime-Kuma monitor
    if monitoring_engine and monitoring_engine.uptime_kuma_monitor:
        await monitoring_engine.uptime_kuma_monitor.stop()
        await monitoring_engine.uptime_kuma_monitor.start()

    logger.info(
        "Uptime-Kuma integration enabled with %s auto-mappings using monitoring interval: %ss",
        len(auto_mappings),
        config.monitor.interval_seconds,
    )

    return {
        "success": True,
        "monitors": monitors,
        "auto_mappings": [m.model_dump() for m in auto_mappings],
    }


@router.get(
    "/api/uptime-kuma/monitors",
    response_model=UptimeKumaMonitors,
    responses={
        400: {"description": "Uptime-Kuma integration not enabled"},
        502: {"description": "Uptime-Kuma monitors could not be fetched"},
    },
)
async def get_uptime_kuma_monitors():
    """Get all Uptime-Kuma monitors"""
    from app.uptime_kuma.uptime_kuma_client import UptimeKumaClient

    config = config_manager.get_config()

    if not config.uptime_kuma.enabled:
        raise HTTPException(status_code=400, detail="Uptime-Kuma integration not enabled")

    async with UptimeKumaClient(
        config.uptime_kuma.server_url,
        config.uptime_kuma.api_token,  # password (API key or user password)
        config.uptime_kuma.username,  # username (optional, empty for API key)
    ) as client:
        monitors = await client.get_all_monitors()
    if monitors is None:
        raise HTTPException(status_code=502, detail="Unable to fetch monitors from Uptime-Kuma")
    return {"monitors": monitors}


@router.get("/api/uptime-kuma/mappings", response_model=UptimeKumaMappings)
async def get_uptime_kuma_mappings():
    """Get all container-to-monitor mappings"""
    config = config_manager.get_config()
    return {"mappings": [m.model_dump() for m in config.uptime_kuma_mappings]}


@router.post(
    "/api/uptime-kuma/mappings",
    response_model=UptimeKumaMappingResult,
    responses={
        400: {"description": "container_id and monitor_friendly_name are required"},
        404: {"description": "Container not found"},
        500: {"description": "Container could not be mapped"},
    },
)
async def create_uptime_kuma_mapping(docker_client: DockerClientDep, mapping: dict):
    """Create a container-to-monitor mapping, replacing any existing one for that container"""
    container_ref = mapping.get("container_id")
    monitor_name = mapping.get("monitor_friendly_name")
    if not (
        isinstance(container_ref, str)
        and container_ref.strip()
        and isinstance(monitor_name, str)
        and monitor_name.strip()
    ):
        raise HTTPException(
            status_code=400, detail="container_id and monitor_friendly_name are required"
        )

    # Get the container to resolve stable_id
    container = await asyncio.to_thread(docker_client.get_container, container_ref)
    if not container:
        raise HTTPException(status_code=404, detail="Container not found")

    info = await asyncio.to_thread(docker_client.get_container_info, container)
    stable_id = info.get("stable_id") if info else None
    if stable_id is None:
        raise HTTPException(status_code=500, detail="Unable to resolve container stable identifier")

    new_mapping = UptimeKumaMapping(
        container_id=stable_id,
        monitor_friendly_name=monitor_name,
        auto_mapped=False,
    )

    # A container has one mapping: a repeat for the same stable_id replaces the existing
    # one (idempotent, and re-points the container at another monitor) instead of
    # adding a duplicate. Done in one mutate() so concurrent changes are merged.
    with config_manager.mutate() as config:
        config.uptime_kuma_mappings = [
            m for m in config.uptime_kuma_mappings if m.container_id != stable_id
        ] + [new_mapping]

    logger.info(
        "Created Uptime-Kuma mapping: %s -> %s",
        escape_for_log(container_ref),
        escape_for_log(monitor_name),
    )

    return {"success": True, "mapping": new_mapping.model_dump()}


@router.delete("/api/uptime-kuma/mappings/{container_id}", response_model=SuccessResult)
async def delete_uptime_kuma_mapping(container_id: str):
    """Delete a container-to-monitor mapping (container_id is actually stable_id)"""
    config = config_manager.get_config()
    config.uptime_kuma_mappings = [
        m for m in config.uptime_kuma_mappings if m.container_id != container_id
    ]
    config_manager.update_config(config)

    logger.info("Deleted Uptime-Kuma mapping for stable_id: %s", escape_for_log(container_id))
    return {"success": True}


@router.post("/api/uptime-kuma/disable", response_model=SuccessResult)
async def disable_uptime_kuma_integration():
    """Disable Uptime-Kuma integration"""
    monitoring_engine = state.monitoring_engine
    config = config_manager.get_config()
    config.uptime_kuma.enabled = False
    config_manager.update_config(config)

    # Stop monitoring
    if monitoring_engine and monitoring_engine.uptime_kuma_monitor:
        await monitoring_engine.uptime_kuma_monitor.stop()

    logger.info("Uptime-Kuma integration disabled")
    return {"success": True}
