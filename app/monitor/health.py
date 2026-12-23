"""
Container health evaluation for Docker Autoheal
Decides from a container's state and health checks whether it needs a restart
"""

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

lazy from docker.models.containers import Container

from app.config.config_manager import AutoHealEvent, PersistenceError, config_manager
from app.docker_client.docker_client_wrapper import SkipReason
from app.monitor.metrics import record_health_check
lazy from app.config.config_manager import AutoHealConfig, HealthCheckConfig
lazy from app.monitor.monitoring_engine import DockerClient
lazy from app.monitor.uptime_kuma_monitor import UptimeKumaMonitor

logger = logging.getLogger(__name__)

# Docker native health statuses that are the result of a check
_NATIVE_HEALTH_RESULTS = ("healthy", "unhealthy")

# Why a skipped custom check could not run, and what to do about it
_SKIP_MESSAGES = {
    SkipReason.HOST_NETWORK: (
        "the container uses host networking, so Autoheal cannot reach it. "
        "Use an exec or Docker health check instead"
    ),
    SkipReason.NO_SHARED_NETWORK: (
        "Autoheal and the container share no Docker network, so Autoheal cannot reach it. "
        "Add the container's network to Autoheal, or use an exec or Docker health check instead"
    ),
    SkipReason.DOCKER_ERROR: (
        "a Docker error stopped it from running, so the container's health is unknown. "
        "See Autoheal's log for the error, and check its access to Docker if this continues"
    ),
}


def _metric_label(info: dict[str, Any]) -> str:
    """The container name for metric labels, or its Docker ID when the name is unknown"""
    return info.get("name") or info["full_id"]


@dataclass(frozen=True)
class CustomCheckLookup:
    """
    The custom health check that applies to one container, and why a name-keyed one was skipped

    Attributes:
        check: The check that applies, or None
        key: The key ``check`` is stored under, or None
        skipped_name: The container name, when a check stored under it was not used because it
            could not be attributed to this container alone
        conflicting: Names of the other containers whose stable identifier is ``skipped_name``
        unverifiable: True when Docker could not be listed to rule such containers out
    """

    check: HealthCheckConfig | None = None
    key: str | None = None
    skipped_name: str | None = None
    conflicting: tuple[str, ...] = ()
    unverifiable: bool = False


def _stable_id_owners(
    docker_client: DockerClient, key: str, full_id: str | None
) -> tuple[str, ...] | None:
    """
    Names of the containers other than ``full_id`` whose stable identifier is ``key``

    Lists every container, stopped ones included, because any of them can own a check stored
    under its stable identifier.

    Returns:
        The names (empty when there are none), or None when the list could not be retrieved
        or a listed container could not be inspected
    """
    try:
        containers = docker_client.list_containers(all_containers=True, raise_errors=True)
    except Exception:
        # The wrapper has logged the Docker error
        return None
    owners: list[str] = []
    for container in containers:
        if container.id == full_id:
            continue
        other = docker_client.get_container_info(container, refresh=False)
        other_stable_id = other.get("stable_id")
        if not other_stable_id:
            return None
        if other_stable_id == key:
            owners.append(other.get("name") or other_stable_id)
    return tuple(owners)


def find_custom_health_check(
    docker_client: DockerClient, info: dict[str, Any], stable_id: str | None
) -> CustomCheckLookup:
    """
    Find the custom health check for a container: by stable_id, then name, then full Docker ID

    A check stored under the container's name is used only when no other container has that
    name as its stable identifier, since such a check may be that container's. Docker is
    listed only in that case: when nothing is stored under the stable_id but something is
    stored under a name that differs from it. Blocking; call it from a worker thread.

    Args:
        docker_client: Docker client wrapper, used to list containers
        info: Container information dict
        stable_id: The container's stable identifier

    Returns:
        The lookup result
    """
    if stable_id is not None:
        check = config_manager.get_custom_health_check(stable_id)
        if check:
            return CustomCheckLookup(check=check, key=stable_id)

    name = info.get("name")
    full_id = info.get("full_id")
    skipped = CustomCheckLookup()
    if name is not None and name != stable_id:
        check = config_manager.get_custom_health_check(name)
        if check:
            owners = _stable_id_owners(docker_client, name, full_id)
            if owners == ():
                return CustomCheckLookup(check=check, key=name)
            skipped = CustomCheckLookup(
                skipped_name=name, conflicting=owners or (), unverifiable=owners is None
            )

    if full_id is not None:
        check = config_manager.get_custom_health_check(full_id)
        if check:
            return CustomCheckLookup(
                check=check,
                key=full_id,
                skipped_name=skipped.skipped_name,
                conflicting=skipped.conflicting,
                unverifiable=skipped.unverifiable,
            )
    return skipped


class HealthEvaluator:
    """Evaluates whether a container needs a restart"""

    def __init__(
        self, docker_client: DockerClient, uptime_kuma_monitor: UptimeKumaMonitor | None = None
    ) -> None:
        """
        Initialize the evaluator
        Args:
            docker_client: Docker client wrapper instance. The evaluator keeps this reference
                for its lifetime, so it must be the same client the monitoring engine uses.
            uptime_kuma_monitor: Uptime Kuma monitor, or None when it is not set up
        """
        self.docker_client = docker_client
        self.uptime_kuma_monitor = uptime_kuma_monitor
        # Container ID to the check type and reason last reported as skipped, so the log and
        # event log get one entry per container instead of one per cycle
        self._skipped_checks: dict[str, tuple[str, SkipReason]] = {}

    async def evaluate(
        self,
        container: Container,
        info: dict[str, Any],
        stable_id: str | None,
        *,
        stop_requested: bool = False,
    ) -> tuple[bool | None, str]:
        """
        Evaluate if container needs restart based on health checks
        Args:
            container: Container object
            info: Container information dict
            stable_id: The container's stable identifier
            stop_requested: Whether Docker's ``stop`` event says a user stopped the exited container
        Returns:
            Tuple of (needs_restart: bool | None, reason: str). None means unknown: a Docker error
            stopped the custom check and nothing else calls for a restart, so the container must
            be treated as neither healthy nor unhealthy
        """
        config = config_manager.get_config()
        state = info.get("state", {})
        status = state.get("Status", "").lower()

        if status == "starting":
            logger.debug(
                "Container %s is still starting, skipping health evaluation",
                info.get("name"),
            )
            return False, "Container is starting"

        # Docker reports a paused container as unhealthy, and a created one was never started,
        # so no health check or Uptime Kuma result may restart either
        if status in ["paused", "created"]:
            logger.debug(
                "Container %s is %s, skipping health evaluation",
                info.get("name"),
                status,
            )
            return False, f"Container is {status}"

        if status in ["exited", "stopped", "dead"]:
            stopped_result = self._stopped_container_result(
                config, info, state, stop_requested=stop_requested
            )
            if stopped_result is not None:
                return stopped_result

        needs_restart: bool | None = False
        reason = ""
        if config.restart.mode in ["health", "both"]:
            needs_restart, reason = await self._health_check_result(container, info, stable_id)
            if needs_restart:
                return True, reason

        # Check Uptime-Kuma monitor status (if configured and enabled)
        if (
            self.uptime_kuma_monitor
            and stable_id is not None
            and await self.uptime_kuma_monitor.should_restart_from_uptime_kuma(stable_id)
        ):
            return True, "Uptime-Kuma monitor reports DOWN"

        return needs_restart, reason

    @staticmethod
    def _stopped_container_result(
        config: AutoHealConfig,
        info: dict[str, Any],
        state: dict[str, Any],
        *,
        stop_requested: bool = False,
    ) -> tuple[bool, str] | None:
        """
        Restart decision for an exited container, or None when exit codes alone decide nothing
        Args:
            config: Current configuration
            info: Container information dict
            state: The container's state from ``info``
            stop_requested: Whether a user stopped the container through Docker's API
        Returns:
            Tuple of (needs_restart: bool, reason: str), or None
        """
        exit_code = state.get("ExitCode", 0)
        # If exit code is 0 (clean stop) and we respect manual stops, don't restart, in every
        # mode: health checks of a deliberately stopped container fail by definition
        if exit_code == 0 and config.restart.respect_manual_stop:
            logger.debug(
                "Container %s stopped cleanly (exit 0), respecting manual stop",
                info.get("name"),
            )
            return False, "Manual stop (exit 0)"

        # A stop through Docker's API exits non-zero (143, or 137 after the grace period)
        if stop_requested and config.restart.respect_manual_stop:
            logger.debug(
                "Container %s was stopped through Docker, respecting manual stop",
                info.get("name"),
            )
            return False, "Manual stop (stop requested)"

        # The remaining exit-code restarts apply only to these modes
        if config.restart.mode not in ["on-failure", "both"]:
            return None

        # For non-zero exit codes or if we don't respect manual stops, restart
        if exit_code != 0:
            # Docker sets OOMKilled when any process in the container was OOM killed since it
            # started, so it can stay true when the main process later exits for another reason.
            # Report what Docker recorded, not that the OOM kill caused this exit.
            oom = " (OOM kill recorded by Docker)" if state.get("OOMKilled") else ""
            return True, f"Container exited with code {exit_code}{oom}"
        # exit_code = 0 but respect_manual_stop = False
        return True, "Container stopped (exit 0)"

    @staticmethod
    def _warn_skipped_name_check(info: dict[str, Any], lookup: CustomCheckLookup) -> None:
        """Log why a custom health check stored under the container's name was not applied"""
        if lookup.unverifiable:
            logger.warning(
                "Custom health check stored under '%s' was not applied to container %s: "
                "Docker containers could not be listed to rule out another container with "
                "that stable identifier",
                lookup.skipped_name,
                info.get("name"),
            )
            return
        logger.warning(
            "Custom health check stored under '%s' was not applied to container %s: "
            "'%s' is also the stable identifier of %s, so it may be that container's check. "
            "If it belongs to this container, add it again for this container and delete it "
            "through the other container. A unique monitoring.id label on the other container "
            "also resolves this, but the check under '%s' then applies to this container",
            lookup.skipped_name,
            info.get("name"),
            lookup.skipped_name,
            ", ".join(lookup.conflicting),
            lookup.skipped_name,
        )

    async def _health_check_result(
        self, container: Container, info: dict[str, Any], stable_id: str | None
    ) -> tuple[bool | None, str]:
        """
        Restart decision from the custom and Docker native health checks

        Each check that produces a result is counted once in the health check metrics.
        Args:
            container: Container object
            info: Container information dict
            stable_id: The container's stable identifier
        Returns:
            Tuple of (needs_restart: bool | None, reason: str), as for ``evaluate``
        """
        # Custom health checks are looked up by stable_id, name, then ID for backwards
        # compatibility
        lookup = await asyncio.to_thread(
            find_custom_health_check, self.docker_client, info, stable_id
        )
        if lookup.skipped_name is not None:
            self._warn_skipped_name_check(info, lookup)
        custom_hc = lookup.check
        skip = None
        if custom_hc:
            result = await self.perform_custom_health_check(container, custom_hc)
            skip = result if isinstance(result, SkipReason) else None
            self._note_custom_check_result(info, custom_hc.check_type, skip)
            # A check that could not run says nothing about health, so it is not counted. A
            # passing "docker" check reads the Docker status that is counted below instead.
            if skip is None and (custom_hc.check_type != "docker" or result is False):
                record_health_check(_metric_label(info), failed=not result)
            if result is False:
                return True, f"Custom health check failed ({custom_hc.check_type})"
        else:
            self._skipped_checks.pop(info["full_id"], None)

        # Then check Docker native health
        if self._record_native_health(info):
            return True, "Docker health check reports unhealthy"
        if skip is SkipReason.DOCKER_ERROR:
            return None, "Custom health check could not run (Docker error)"
        return False, ""

    @staticmethod
    def _record_native_health(info: dict[str, Any]) -> bool:
        """
        Count the Docker native health status as one check, when it is a check result
        Args:
            info: Container information dict
        Returns:
            True when the status is unhealthy. "starting" means Docker has no result yet.
        """
        health = info.get("health")
        status = health.get("status") if health else None
        if status not in _NATIVE_HEALTH_RESULTS:
            return False
        unhealthy = status == "unhealthy"
        record_health_check(_metric_label(info), failed=unhealthy)
        return unhealthy

    def forget_absent(self, listed_ids: set[str | None]) -> None:
        """
        Forget the skipped checks of containers Docker no longer lists
        Args:
            listed_ids: Docker IDs of every container Docker listed this cycle. Only
                call this with a non-empty listing: an empty one may be a failed call.
        """
        for container_id in [cid for cid in self._skipped_checks if cid not in listed_ids]:
            del self._skipped_checks[container_id]

    def _note_custom_check_result(
        self, info: dict[str, Any], check_type: str, skip: SkipReason | None
    ) -> None:
        """
        Report a custom check that could not run once per container, and forget it once it can
        Args:
            info: Container information dict
            check_type: The custom check's type
            skip: Why the check could not run, or None when it ran
        """
        container_id = info["full_id"]
        if skip is None:
            self._skipped_checks.pop(container_id, None)
            return
        if self._skipped_checks.get(container_id) == (check_type, skip):
            return
        self._skipped_checks[container_id] = (check_type, skip)
        name = info["name"]
        message = f"Custom {check_type} health check skipped: {_SKIP_MESSAGES[skip]}"
        logger.warning("Container %s: %s", name, message)
        event = AutoHealEvent(
            timestamp=datetime.now(UTC),
            container_name=name,
            container_id=container_id,
            event_type="health_check_skipped",
            restart_count=0,
            status="skipped",
            message=message,
        )
        # A failed save must not stop the Docker native health check that follows
        try:
            config_manager.add_event(event)
        except PersistenceError:
            logger.error(  # noqa: TRY400 - traceback logged where the save failed
                "Could not save the health_check_skipped event for container %s; "
                "it is kept in memory only",
                name,
            )

    async def perform_custom_health_check(
        self, container: Container, health_check: HealthCheckConfig
    ) -> bool | SkipReason:
        """
        Perform custom health check on container
        Args:
            container: Container object
            health_check: Health check configuration
        Returns:
            True if healthy, False if not, or a SkipReason when the check could not run (Autoheal
            cannot reach the container, or a Docker error occurred) and so says nothing about
            its health
        """
        check_type = health_check.check_type

        try:
            if check_type == "http":
                # HealthCheckConfig does not require these for http checks; a missing
                # value fails here and is reported as unhealthy by the handler below.
                endpoint = health_check.http_endpoint
                expected_status = health_check.http_expected_status
                if endpoint is None or expected_status is None:
                    raise ValueError("missing http_endpoint or http_expected_status")
                return await asyncio.to_thread(
                    self.docker_client.check_http_health,
                    container,
                    endpoint,
                    expected_status,
                    health_check.timeout_seconds,
                )
            if check_type == "tcp":
                port = health_check.tcp_port
                if port is None:
                    raise ValueError("missing tcp_port")
                return await asyncio.to_thread(
                    self.docker_client.check_tcp_health,
                    container,
                    port,
                    health_check.timeout_seconds,
                )
            if check_type == "exec":
                command = health_check.exec_command
                if command is None:
                    raise ValueError("missing exec_command")
                return await asyncio.to_thread(
                    self.docker_client.check_exec_health,
                    container,
                    command,
                    health_check.timeout_seconds,
                )
            if check_type == "docker":
                status = await asyncio.to_thread(
                    self.docker_client.get_docker_native_health, container
                )
                # Only an explicit "unhealthy" fails. "starting" has no result yet, and a container
                # without a health check is assumed healthy, as without a custom check
                return status != "unhealthy"
            logger.warning("Unknown health check type: %s", check_type)
        except Exception as e:
            logger.error(  # noqa: TRY400 - bad check settings, repeats each cycle
                "Error performing health check: %s", e
            )
            return False
        else:
            return True
