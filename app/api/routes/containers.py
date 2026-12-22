"""Container management endpoints."""

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException
lazy from docker.models.containers import Container

from app.api import state
from app.api.errors import DockerClientDep, escape_for_log
from app.api.models import (
    ActionResult,
    ContainerDetails,
    ContainerInfo,
    ContainerSelectionRequest,
    QuarantineEntry,
    QuarantineReleaseRequest,
)
from app.config.config_manager import (
    AutoHealEvent,
    ContainersConfig,
    PersistenceError,
    config_manager,
)
from app.docker_client.docker_client_wrapper import RestartInProgressError
from app.docker_client.identity import recovery_keys
from app.monitor.health import find_custom_health_check
from app.monitor.selection import _listed
lazy from app.docker_client.docker_client_wrapper import DockerClientWrapper

logger = logging.getLogger(__name__)

router = APIRouter()


def _inspect_containers(
    docker_client: DockerClientWrapper, include_stopped: bool
) -> list[tuple[Container, Any]]:
    """List containers and inspect each one (blocking: run in a worker thread).

    ``containers.list()`` has just inspected every container it returns, so the
    per-container ``reload()`` in ``get_container_info`` would be a redundant
    second round trip.
    """
    # A failed listing is an error here, not an empty list: the UI would show no containers.
    containers = docker_client.list_containers(all_containers=include_stopped, raise_errors=True)
    return [(c, docker_client.get_container_info(c, refresh=False)) for c in containers]


@router.get("/api/containers", response_model=list[ContainerInfo])
async def list_containers(docker_client: DockerClientDep, include_stopped: bool = False):
    """List all containers with their monitoring status"""
    monitoring_engine = state.monitoring_engine
    inspected = await asyncio.to_thread(_inspect_containers, docker_client, include_stopped)
    result = []

    # Get Uptime Kuma configuration
    config = config_manager.get_config()
    uptime_kuma_enabled = config.uptime_kuma.enabled

    # Use the uptime_kuma_monitor from monitoring_engine if available
    uptime_kuma_monitor = None
    if uptime_kuma_enabled and monitoring_engine:
        uptime_kuma_monitor = monitoring_engine.uptime_kuma_monitor

    for container, info in inspected:
        if not info:
            continue

        stable_id = info.get("stable_id")  # Get stable identifier

        # Check if monitored
        monitored = False
        if monitoring_engine:
            monitored = monitoring_engine.should_monitor_container(container, info)

        # Restart counts and quarantine are stored per replica (recovery_id)
        recovery_id = info.get("recovery_id")

        # Quarantined under recovery_id, or a legacy name or full Docker ID entry
        quarantined = any(
            config_manager.is_quarantined(key)
            for key in recovery_keys(recovery_id, info.get("name"), info.get("full_id"))
        )

        # Get locally tracked restart count (persists across container recreations)
        locally_tracked_restarts = config_manager.get_total_restart_count(recovery_id)

        # Check for Uptime Kuma mapping and status using uptime_kuma_monitor
        uptime_kuma_status = None
        uptime_kuma_monitor_name = None

        if uptime_kuma_enabled and uptime_kuma_monitor:
            # Check if container is mapped
            if uptime_kuma_monitor.is_container_mapped(stable_id):
                # Get the monitor name from mappings
                for mapping in config.uptime_kuma_mappings:
                    if mapping.container_id == stable_id:
                        uptime_kuma_monitor_name = mapping.monitor_friendly_name
                        break

                # Get cached status from uptime_kuma_monitor
                uptime_kuma_status = uptime_kuma_monitor.get_container_status(stable_id)
        elif uptime_kuma_enabled and not uptime_kuma_monitor:
            # Uptime-Kuma integration enabled but monitor not initialized
            uptime_kuma_status = 4  # Indicate unknown status
        else:
            uptime_kuma_status = 5  # Integration disabled

        container_info = ContainerInfo(
            id=info.get("id"),
            stable_id=stable_id,
            name=info.get("name"),
            image=info.get("image"),
            status=info.get("status"),
            state=info.get("state", {}),
            labels=info.get("labels", {}),
            health=info.get("health"),
            restart_count=locally_tracked_restarts,  # Use locally tracked count instead of Docker's
            monitored=monitored,
            quarantined=quarantined,
            uptime_kuma_status=uptime_kuma_status,
            uptime_kuma_monitor_name=uptime_kuma_monitor_name,
        )
        result.append(container_info)

    return result


@router.get(
    "/api/containers/{container_id}",
    response_model=ContainerDetails,
    responses={500: {"description": "Container could not be inspected or identified"}},
)
async def get_container_details(docker_client: DockerClientDep, container_id: str):
    """Get detailed information about a specific container"""
    monitoring_engine = state.monitoring_engine
    container = await asyncio.to_thread(docker_client.get_container, container_id)
    if not container:
        raise HTTPException(status_code=404, detail="Container not found")

    info = await asyncio.to_thread(docker_client.get_container_info, container)
    if not info:
        raise HTTPException(status_code=500, detail="Unable to inspect container")

    # Use stable_id for tracking (persists across recreations)
    full_container_id = info.get("full_id")
    container_name = info.get("name")
    stable_id = info.get("stable_id")
    # Restart counts and quarantine are stored per replica (recovery_id)
    recovery_id = info.get("recovery_id")
    if (
        full_container_id is None
        or container_name is None
        or stable_id is None
        or recovery_id is None
    ):
        raise HTTPException(status_code=500, detail="Unable to resolve container identifiers")

    # Get locally tracked restart counts (using recovery_id)
    recent_restart_count = config_manager.get_restart_count(
        recovery_id, config_manager.get_config().restart.max_restarts_window_seconds
    )
    total_restart_count = config_manager.get_total_restart_count(recovery_id)

    # Check monitoring status
    monitored = False
    if monitoring_engine:
        monitored = monitoring_engine.should_monitor_container(container, info)

    # Quarantined under recovery_id, or a legacy name or full Docker ID entry
    quarantined = any(
        config_manager.is_quarantined(key)
        for key in recovery_keys(recovery_id, container_name, full_container_id)
    )

    # Get custom health check (by stable_id first for correctness, then fallback to name/ID for
    # legacy compat). A name-keyed check that may belong to another container is not shown.
    lookup = await asyncio.to_thread(find_custom_health_check, docker_client, info, stable_id)
    custom_hc = lookup.check

    # Override restart_count in info with locally tracked count
    info["restart_count"] = total_restart_count
    return {
        **info,
        "monitored": monitored,
        "quarantined": quarantined,
        "recent_restart_count": recent_restart_count,
        "total_restart_count": total_restart_count,
        "custom_health_check": custom_hc,
    }


def _stable_id_from_info(info: dict[str, Any] | None) -> str | None:
    """
    Stable identifier for persisting a container selection.

    Uses the ``monitoring.id`` label, then the Compose project and service, then the
    name. None when the container could not be inspected or has none of these.
    """
    if not info:
        return None
    labels = info.get("labels", {})
    monitoring_id = labels.get("monitoring.id")
    compose_project = labels.get("com.docker.compose.project")
    compose_service = labels.get("com.docker.compose.service")

    if monitoring_id:
        return monitoring_id
    if compose_project and compose_service:
        return f"{compose_project}_{compose_service}"
    return info.get("name")


def _apply_selection(
    containers: ContainersConfig,
    cid: str,
    info: dict[str, Any] | None,
    enabled: bool,
) -> None:
    """
    Move one container into the selected (``enabled``) or excluded list and
    out of the opposite one.

    The container is stored by its stable identifier so the choice survives
    recreation. If it could not be resolved, the identifier is stored as-is.

    Every entry that names only this container (stable_id, name, full or short
    Docker ID) is removed from the opposite list. A bare Compose service name is
    not, because it also matches every other container of a service with that
    name, so an excluded one still keeps an enabled container excluded. That
    includes a name or requested identifier equal to the service name (for
    example ``container_name: web`` on service ``web``). The stable_id is always
    removed, as it is the key the application itself stores, even when another
    project's service of that name also matches it (a plain container named
    ``web``, or ``monitoring.id: web``). ``_still_excluded`` reports an entry
    that keeps an enabled container excluded.
    """
    if enabled:
        add_to, remove_from = containers.selected, containers.excluded
        add_label, remove_label = "selected", "excluded"
    else:
        add_to, remove_from = containers.excluded, containers.selected
        add_label, remove_label = "excluded", "selected"

    stable_id = _stable_id_from_info(info)
    if info is None or stable_id is None:
        # Fallback: store the identifier as-is
        if cid not in add_to:
            add_to.append(cid)
            logger.debug("Added container %s to %s list (container not resolved)", cid, add_label)
        # Every copy, as a hand-edited list can hold one more than once
        remove_from[:] = [entry for entry in remove_from if entry != cid]
        return

    container_name = info.get("name")
    if stable_id not in add_to:
        add_to.append(stable_id)
        logger.debug(
            "Added container '%s' with stable_id '%s' to %s list (ID: %s)",
            container_name,
            stable_id,
            add_label,
            cid,
        )

    # Remove from the opposite list if present (check stable_id, name, and both IDs)
    identifiers = (stable_id, container_name, cid, info.get("full_id"), info.get("id"))
    compose_service = info.get("labels", {}).get("com.docker.compose.service")
    for identifier in dict.fromkeys(i for i in identifiers if i is not None):
        if identifier == compose_service and identifier != stable_id:
            # Also matches every other container of that service, so never removed here
            continue
        if identifier in remove_from:
            # Every copy, as a hand-edited list can hold one more than once
            remove_from[:] = [entry for entry in remove_from if entry != identifier]
            logger.debug("Removed '%s' from %s list", identifier, remove_label)


def _still_excluded(containers: ContainersConfig, info: dict[str, Any] | None) -> list[str]:
    """The ``containers.excluded`` entries that match a resolved container; empty if none"""
    if info is None:
        return []
    stable_id = _stable_id_from_info(info)
    return [entry for entry in containers.excluded if _listed([entry], info, stable_id)]


def _selection_conflict_detail(conflicts: dict[str, list[str]]) -> str:
    """Error text for a selection request rejected because containers would stay excluded"""
    parts = [
        f"'{name}' would stay excluded by {', '.join(repr(e) for e in entries)}"
        for name, entries in conflicts.items()
    ]
    return (
        "Nothing was changed: "
        + "; ".join(parts)
        + " in containers.excluded. Such an entry matches a container by its Compose service"
        " name, so it also matches every other container of a service with that name, and is"
        " not removed automatically. If no other container should stay excluded by it, remove"
        " it from containers.excluded and retry: read GET /api/config, remove the entry and PUT"
        " the whole configuration back (PUT replaces the configuration), or import a"
        " configuration."
    )


@router.post(
    "/api/containers/select",
    response_model=ActionResult,
    responses={409: {"description": "A container would stay excluded; nothing was changed"}},
)
async def update_container_selection(
    docker_client: DockerClientDep, request: ContainerSelectionRequest
):
    """Enable or disable auto-heal for specific containers"""
    logger.debug(
        "Container selection request: containers=%s, enabled=%s",
        request.container_ids,
        request.enabled,
    )

    # Resolve every container first. The config snapshot is taken only after
    # the last await, so concurrent selection requests cannot overwrite each
    # other's updates with a stale copy.
    resolved: dict[str, dict[str, Any] | None] = {}
    for cid in request.container_ids:
        container = await asyncio.to_thread(docker_client.get_container, cid)
        resolved[cid] = (
            await asyncio.to_thread(docker_client.get_container_info, container)
            if container
            else None
        )

    config = config_manager.get_config()

    # Applied to a copy and saved only when every container reaches the requested state, so a
    # conflict anywhere in the batch changes nothing. Checked after the whole batch is applied,
    # so the outcome does not depend on the order of the request. Exclusion wins over
    # selection, so only enabling can leave a container short of the requested state.
    for cid in request.container_ids:
        _apply_selection(config.containers, cid, resolved[cid], request.enabled)
    conflicts = (
        {
            (resolved[cid] or {}).get("name") or cid: entries
            for cid in request.container_ids
            if (entries := _still_excluded(config.containers, resolved[cid]))
        }
        if request.enabled
        else {}
    )
    if conflicts:
        raise HTTPException(status_code=409, detail=_selection_conflict_detail(conflicts))

    config_manager.update_config(config)

    logger.info(
        "Container selection updated: %s container(s) %s",
        len(request.container_ids),
        "enabled" if request.enabled else "disabled",
    )

    return {
        "status": "success",
        "message": f"Updated {len(request.container_ids)} containers",
    }


@router.post(
    "/api/containers/{container_id}/restart",
    response_model=ActionResult,
    responses={409: {"description": "A restart of this container is already in progress"}},
)
async def restart_container_manual(docker_client: DockerClientDep, container_id: str):
    """Manually restart a container"""
    container = await asyncio.to_thread(docker_client.get_container, container_id)
    if not container:
        raise HTTPException(status_code=404, detail="Container not found")

    try:
        success = await asyncio.to_thread(docker_client.restart_container, container)
    except RestartInProgressError:
        raise HTTPException(
            status_code=409, detail="A restart of this container is already in progress"
        ) from None

    if success:
        return {
            "status": "success",
            "message": f"Container {container_id} restarted",
        }
    raise HTTPException(status_code=500, detail="Failed to restart container")


@router.post(
    "/api/containers/{container_id}/unquarantine",
    response_model=ActionResult,
    responses={500: {"description": "Container could not be inspected or identified"}},
)
async def unquarantine_container(docker_client: DockerClientDep, container_id: str):
    """Remove container from quarantine"""
    # Get the container to resolve stable_id
    container = await asyncio.to_thread(docker_client.get_container, container_id)
    if not container:
        raise HTTPException(status_code=404, detail="Container not found")

    info = await asyncio.to_thread(docker_client.get_container_info, container)
    if not info:
        raise HTTPException(status_code=500, detail="Unable to inspect container")
    container_name = info.get("name")
    recovery_id = info.get("recovery_id")
    full_container_id = info.get("full_id")
    if container_name is None or recovery_id is None or full_container_id is None:
        raise HTTPException(status_code=500, detail="Unable to resolve container identifiers")

    # Remove from quarantine under recovery_id and any legacy name or full Docker ID entry
    for key in recovery_keys(recovery_id, container_name, full_container_id):
        if config_manager.is_quarantined(key):
            config_manager.unquarantine_container(key)

    await _finish_user_release(
        recovery_id,
        container_name,
        AutoHealEvent(
            timestamp=datetime.now(UTC),
            container_name=f"{container_name} ({recovery_id})",
            container_id=full_container_id,  # Store current ID for reference
            event_type="unquarantine",
            restart_count=0,
            status="success",
            message="Container un-quarantined by user request",
        ),
    )
    return {
        "status": "success",
        "message": f"Container {container_name} removed from quarantine",
    }


async def _finish_user_release(recovery_id: str, label: str, event: AutoHealEvent) -> None:
    """
    The rest of a release the user asked for, once the quarantine entry is removed:
    clear the restart history, record ``event`` and send its notification.

    Args:
        recovery_id: Key the restart history is stored under
        label: Container name or quarantine key, for the log
        event: The ``unquarantine`` event to record and notify
    """
    # The release is already saved, so a failed save below is logged and the rest of the
    # release carries on, as in the engine; the change is kept in memory.
    try:
        config_manager.clear_restart_history(recovery_id)
    except PersistenceError:
        logger.error(  # noqa: TRY400 - traceback logged where the save failed
            "Could not save restart history clear for container %s; it is kept in memory only",
            escape_for_log(label),
        )

    try:
        config_manager.add_event(event)
    except PersistenceError:
        logger.error(  # noqa: TRY400 - traceback logged where the save failed
            "Could not save release event for container %s; it is kept in memory only",
            escape_for_log(label),
        )

    # Send notification for quarantine event
    await state.notification_manager.send_event_notification(event)


def _container_names_by_key(docker_client: DockerClientWrapper) -> tuple[dict[str, str], bool]:
    """
    Map every quarantine key a container, running or stopped, can be filed under to its
    name (blocking: run in a worker thread).

    Uses the same ``recovery_keys`` as the engine and the containers list, so a key maps
    to a container exactly when that container would be treated as quarantined by it.

    Returns:
        The map, and whether every listed container could be inspected
    """
    names: dict[str, str] = {}
    complete = True
    for _container, info in _inspect_containers(docker_client, include_stopped=True):
        if not info:
            complete = False
            continue
        for key in recovery_keys(info.get("recovery_id"), info.get("name"), info.get("full_id")):
            names.setdefault(key, info.get("name") or key)
    return names, complete


@router.get(
    "/api/quarantine",
    response_model=list[QuarantineEntry],
    responses={503: {"description": "A container could not be inspected and may own a key"}},
)
async def list_quarantine(docker_client: DockerClientDep):
    """
    List every stored quarantine key with the name of the container it matches.

    ``container_name`` is null when no container, running or stopped, matches the key:
    its container was removed. If a container could not be inspected, an unmatched key may
    be its own, so the listing is refused with 503. Nothing is pruned here, as a container
    recreated with the same identity is still quarantined under its key.
    """
    keys = sorted(config_manager.get_quarantined_containers())
    if not keys:
        # The common case: skip listing and inspecting every container on each poll
        return []
    names, complete = await asyncio.to_thread(_container_names_by_key, docker_client)
    if not complete and any(key not in names for key in keys):
        raise HTTPException(status_code=503, detail="A container could not be inspected; try again")
    return [{"key": key, "container_name": names.get(key)} for key in keys]


@router.post(
    "/api/quarantine/release",
    response_model=ActionResult,
    responses={
        404: {"description": "No quarantine entry is stored under this key"},
        409: {"description": "A container matches this key; release it as that container"},
        503: {"description": "A container could not be inspected, so nothing was released"},
    },
)
async def release_quarantine_entry(
    docker_client: DockerClientDep, request: QuarantineReleaseRequest
):
    """
    Release a quarantine entry that no container matches.

    The key is sent in the body because it can contain ``#`` and ``:``. A key that any
    container, running or stopped, still matches is refused with 409: a recreated
    container keeps its quarantine until it is released as that container.
    """
    key = request.key
    if not config_manager.is_quarantined(key):
        raise HTTPException(status_code=404, detail="Quarantine entry not found")

    names, complete = await asyncio.to_thread(_container_names_by_key, docker_client)
    if key in names:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Container {names[key]} matches this quarantine entry; release it with"
                f" POST /api/containers/{names[key]}/unquarantine"
            ),
        )
    if not complete:
        # The container that could not be inspected may be the one this key belongs to
        raise HTTPException(status_code=503, detail="A container could not be inspected; try again")
    # Released by another request or the engine while the containers were inspected
    if not config_manager.is_quarantined(key):
        raise HTTPException(status_code=404, detail="Quarantine entry not found")

    config_manager.unquarantine_container(key)
    await _finish_user_release(
        key,
        key,
        AutoHealEvent(
            timestamp=datetime.now(UTC),
            container_name=key,
            container_id=key,  # No container is left; the key is the only reference
            event_type="unquarantine",
            restart_count=0,
            status="success",
            message="Quarantine entry with no container released by user request",
        ),
    )
    logger.info("Quarantine entry %s with no container released", escape_for_log(key))
    return {"status": "success", "message": f"Quarantine entry {key} released"}
