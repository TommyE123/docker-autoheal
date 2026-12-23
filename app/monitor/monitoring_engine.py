"""
Core monitoring engine for Docker Autoheal
Monitors containers and performs auto-healing actions
"""

import asyncio
import logging
import time
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Any, Protocol
lazy from collections.abc import Callable

lazy from docker.models.containers import Container

from app.config.config_manager import (
    AutoHealEvent,
    PersistenceError,
    config_manager,
)
from app.docker_client.docker_client_wrapper import (
    RestartInProgressError,
    SkipReason,
    recovery_identifier,
)
from app.docker_client.identity import recovery_keys
from app.monitor.auto_discovery import AutoDiscovery
from app.monitor.health import HealthEvaluator
from app.monitor.metrics import container_restarts, containers_monitored
from app.monitor.recovery import RecoveryPolicy
from app.monitor.selection import should_monitor
from app.notifications.notification_manager import notification_manager
from app.utils.tasks import cancel_and_wait
lazy from app.monitor.uptime_kuma_monitor import UptimeKumaMonitor

logger = logging.getLogger(__name__)


class DockerClient(Protocol):
    """
    The subset of ``DockerClientWrapper`` the monitoring engine calls.

    Defaults are ``...`` because the real defaults live on the wrapper.

    Declared at the injection boundary so test doubles can satisfy the engine
    without inheriting the real wrapper (whose constructor connects to Docker).
    """

    def is_connected(self) -> bool: ...

    def reconnect(self) -> bool: ...

    def list_containers(
        self, all_containers: bool = ..., *, raise_errors: bool = ...
    ) -> list[Container]: ...

    def get_container(self, container_id: str) -> Container | None: ...

    def get_container_info(self, container: Container, refresh: bool = ...) -> dict[str, Any]: ...

    def restart_container(self, container: Container, timeout: int = ...) -> bool: ...

    def restart_record(self, container_id: str) -> tuple[bool, str | None]: ...

    def settle_restart(
        self, container_id: str, *, running: bool, started_at: str | None
    ) -> None: ...

    def forget_absent_restarts(self, listed_ids: set[str | None]) -> None: ...

    def check_http_health(
        self,
        container: Container,
        endpoint: str,
        expected_status: int = ...,
        timeout: int = ...,
    ) -> bool | SkipReason: ...

    def check_tcp_health(
        self, container: Container, port: int, timeout: int = ...
    ) -> bool | SkipReason: ...

    def check_exec_health(
        self, container: Container, command: list[str], timeout: int = ...
    ) -> bool | SkipReason: ...

    def get_docker_native_health(self, container: Container) -> str | None: ...

    def get_events(self, decode: bool = ..., filters: Any = ..., since: Any = ...) -> Any: ...


class MonitoringEngine:
    """
    Core monitoring engine that checks container health and performs restarts
    """

    def __init__(
        self,
        docker_client: DockerClient,
        uptime_kuma_monitor: UptimeKumaMonitor | None = None,
    ) -> None:
        """
        Initialize monitoring engine
        Args:
            docker_client: Docker client wrapper instance
            uptime_kuma_monitor: Uptime Kuma monitor, or None when it is not set up
        """
        self.docker_client = docker_client
        self._running = False
        self._task: asyncio.Task[None] | None = None
        self._event_task: asyncio.Task[None] | None = None
        # Cooldown, backoff, restart waits, healthy runs, quarantine streaks and the cycle count
        self._recovery = RecoveryPolicy()
        self._health_evaluator = HealthEvaluator(
            docker_client, uptime_kuma_monitor=uptime_kuma_monitor
        )
        self._auto_discovery = AutoDiscovery(docker_client, self._container_identifiers)
        # Containers a Docker ``stop`` event was seen for since their last ``start``. Only the
        # event loop and the monitor loop touch it, both on the event loop thread.
        self._stop_marks: set[str] = set()
        # Containers selected for monitoring so far this cycle, or None once maintenance
        # mode has skipped a check, since the cycle then says nothing about the count
        self._cycle_monitored: int | None = 0
        # IDs counted this cycle and in the last published cycle, and how many containers
        # Docker inspected this cycle. A container that cannot be inspected keeps its place
        # in the count only if it was counted before.
        self._cycle_monitored_ids: set[str | None] = set()
        self._monitored_ids: set[str | None] = set()
        self._cycle_inspected = 0

    @property
    def uptime_kuma_monitor(self) -> UptimeKumaMonitor | None:
        """
        The Uptime Kuma monitor, or None when Uptime Kuma is not set up.

        Passed in by the service at construction. Health evaluation reads it.
        """
        return self._health_evaluator.uptime_kuma_monitor

    @uptime_kuma_monitor.setter
    def uptime_kuma_monitor(self, monitor: UptimeKumaMonitor | None) -> None:
        self._health_evaluator.uptime_kuma_monitor = monitor

    def get_stable_identifier(self, info: dict[str, Any]) -> str | None:
        """
        Get stable identifier for a container with priority fallback.

        Priority:
        1. monitoring.id label (explicit stable ID)
        2. com.docker.compose.service + project (compose service name)
        3. container name

        This handles:
        - Auto-generated names (uses compose service)
        - Name conflicts (uses compose project + service)
        - Explicit tracking (uses monitoring.id label)

        Args:
            info: Container information dict

        Returns:
            Stable identifier string, or None if the container info carries no name
            to fall back to

        Note:
            An empty ``monitoring.id`` label is treated as missing, so the
            identifier falls back to the Compose identity or the name, matching
            container discovery and the containers API.
        """
        labels = info.get("labels", {})

        # Priority 1: Explicit monitoring.id label
        if labels.get("monitoring.id"):
            return labels["monitoring.id"]

        # Priority 2: Docker Compose service name
        compose_project = labels.get("com.docker.compose.project")
        compose_service = labels.get("com.docker.compose.service")
        if compose_project and compose_service:
            return f"{compose_project}_{compose_service}"

        # Priority 3: Container name (fallback)
        return info.get("name")

    def get_recovery_identifier(self, info: dict[str, Any]) -> str | None:
        """
        Get the key for a container's restart count, cooldown, backoff and quarantine.

        Every Compose container is keyed by its project, service and container
        number (see ``recovery_identifier``), so replicas of a scaled service recover
        independently, including ``#1`` for an unscaled service. Configuration (selection, health
        checks, Uptime Kuma mappings) stays keyed by ``get_stable_identifier``.

        Args:
            info: Container information dict

        Returns:
            Recovery identifier string, or None if there is no stable identifier
        """
        return recovery_identifier(self.get_stable_identifier(info), info.get("labels", {}))

    def _container_identifiers(self, info: dict[str, Any]) -> tuple[str, str, str] | None:
        """
        Full ID, name and recovery ID of a container, or None if any is missing.

        ``get_container_info`` returns an empty dict when inspection fails, so the
        identifiers cannot be assumed present.

        Args:
            info: Container information dict

        Returns:
            Tuple of (container_id, container_name, recovery_id), or None
        """
        container_id = info.get("full_id")
        container_name = info.get("name")
        recovery_id = self.get_recovery_identifier(info)
        if not container_id or not container_name or recovery_id is None:
            return None
        return container_id, container_name, recovery_id

    @property
    def is_running(self) -> bool:
        """Whether the monitoring loop is active"""
        return self._running

    async def start(self) -> None:
        """Start the monitoring engine"""
        if self._running:
            logger.warning("Monitoring engine already running")
            return

        self._running = True

        # Taken before the scan so a container started while it runs is replayed, not missed
        events_since = int(time.time())

        # Proactively scan for existing containers with the configured monitoring label
        await self._auto_discovery.scan_existing_containers()

        self._task = asyncio.create_task(self._monitor_loop(), name="monitor-loop")
        self._event_task = asyncio.create_task(
            self._event_listener_loop(events_since), name="docker-event-listener"
        )
        logger.info("Monitoring engine started")
        monitor_config = config_manager.get_config().monitor
        logger.info(
            "Event listener started for auto-monitoring containers with %s=%s label",
            monitor_config.label_key,
            monitor_config.label_value,
        )

    async def stop(self) -> None:
        """Stop the monitoring engine"""
        if not self._running:
            return

        logger.info("Stopping monitoring engine...")
        self._running = False

        # Cancel both tasks before awaiting either: they send notifications, and
        # `AutoHealService._shutdown()` relies on neither resuming once this first await
        # yields (the notification manager stops concurrently with the engine)
        tasks = {
            name: task
            for name, task in (
                ("monitor loop", self._task),
                ("event listener", self._event_task),
            )
            if task
        }
        await cancel_and_wait(*tasks.values())
        for name, task in tasks.items():
            if not task.cancelled() and (error := task.exception()):
                logger.warning("Error stopping %s: %s", name, error)

        logger.info("Monitoring engine stopped")
        logger.info("Event listener stopped")

    async def _monitor_loop(self) -> None:
        """Main monitoring loop"""
        while self._running:
            try:
                config = config_manager.get_config()
                interval = config.monitor.interval_seconds

                # Perform monitoring check
                await self._check_containers()

                # Wait for next interval
                await asyncio.sleep(interval)

            except asyncio.CancelledError:
                if (task := asyncio.current_task()) and task.cancelling():
                    raise
                break
            except Exception:
                logger.exception("Error in monitoring loop")
                await asyncio.sleep(5)  # Brief pause before retry

    async def _check_containers(self) -> None:
        """
        Check all containers and perform auto-healing if needed

        Containers are checked one at a time. The quarantine streaks in ``RecoveryPolicy``
        rely on that: running the checks concurrently would need a per-container lock
        around their read-modify-write.
        """
        # Also ends the quarantine streaks not extended last cycle
        self._recovery.begin_cycle()
        try:
            # Ensure Docker connection is active
            if not self.docker_client.is_connected():
                logger.warning("Docker connection lost, attempting reconnect...")
                if not self.docker_client.reconnect():
                    logger.error("Failed to reconnect to Docker")
                    return

            # A stop mark made while Docker is listing belongs to a container the listing may not
            # show, so only the marks that existed before the call can be pruned afterwards
            marks_before_listing = set(self._stop_marks)

            # Get ALL containers (including stopped) to detect failures
            containers = await asyncio.to_thread(
                self.docker_client.list_containers, all_containers=True
            )

            # A wait belongs to the container that started it; drop those that are gone.
            # list_containers returns [] when the Docker call fails, which says nothing
            # about whether the containers still exist.
            if containers:
                listed_ids = {container.id for container in containers}
                self._recovery.forget_absent(listed_ids)
                self._health_evaluator.forget_absent(listed_ids)
                self._stop_marks.difference_update(marks_before_listing - listed_ids)
                self.docker_client.forget_absent_restarts(listed_ids)

            self._start_cycle()
            for container in containers:
                try:
                    await self._check_single_container(container)
                except Exception:
                    logger.exception("Error checking container %s", container.name)

            # An empty listing may be a failed Docker call, so the last count is kept
            if containers and self._cycle_monitored is not None and self._cycle_inspected:
                containers_monitored.set(self._cycle_monitored)
                self._monitored_ids = self._cycle_monitored_ids

        except Exception:
            logger.exception("Error checking containers")

    def _start_cycle(self) -> None:
        """
        Reset this cycle's container count before the containers are checked

        Kept as a method so pyright doesn't narrow the counter to 0 across the awaited checks,
        which can set it to None when maintenance mode starts mid-cycle.
        """
        self._cycle_monitored = 0
        self._cycle_monitored_ids = set()
        self._cycle_inspected = 0

    async def _check_single_container(self, container: Container) -> None:
        """
        Check a single container and perform auto-healing if needed
        Args:
            container: Container object to check
        """
        # Check if maintenance mode is enabled
        if config_manager.is_maintenance_mode():
            logger.debug("Maintenance mode is enabled, skipping container checks")
            self._cycle_monitored = None
            return

        config = config_manager.get_config()

        # A stop event handled while Docker inspects the container is newer than the inspection
        marked_before_inspect = container.id in self._stop_marks

        # Get container info
        info = await asyncio.to_thread(self.docker_client.get_container_info, container)
        if not info:
            # Inspection failed, so there is nothing to select or check. Keep counting a
            # container that was counted before; one that never was is left out.
            if container.id in self._monitored_ids and self._cycle_monitored is not None:
                self._cycle_monitored += 1
                self._cycle_monitored_ids.add(container.id)
            return
        self._cycle_inspected += 1
        stop_requested = self._settle_stop_state(info, marked_before_inspect=marked_before_inspect)
        container_id = info.get("full_id")
        container_name = info.get("name")

        # Check if container should be monitored
        if not self.should_monitor_container(container, info):
            # No longer monitored: a wait it started would otherwise linger
            self._recovery.forget_container(container_id)
            return
        if self._cycle_monitored is not None:
            self._cycle_monitored += 1
            self._cycle_monitored_ids.add(container.id)

        # Check if container is quarantined (by recovery ID, or a legacy name or ID entry)
        identifiers = self._container_identifiers(info)
        if identifiers is None:
            logger.warning(
                "Skipping container with incomplete identifiers: %s",
                container_name or container_id,
            )
            return
        container_id, container_name, recovery_id = identifiers
        quarantine_keys = [
            key
            for key in recovery_keys(recovery_id, container_name, container_id)
            if config_manager.is_quarantined(key)
        ]

        if quarantine_keys:
            released = await self._check_quarantined_container(
                container, info, quarantine_keys, recovery_id
            )
            if not released:
                logger.debug(
                    "Container %s (recovery_id: %s) is quarantined and not yet stable, skipping",
                    container_name,
                    recovery_id,
                )
            return

        # Check if container needs healing
        needs_restart, reason = await self._evaluate_container_health(
            container, info, stop_requested=stop_requested
        )

        if needs_restart:
            self._recovery.note_unhealthy(recovery_id)
            await self._handle_container_restart(container, info, reason)
        elif needs_restart is None:
            # Not unhealthy, but the healthy run ends here: time without a check that ran must
            # not count towards the backoff reset. The delay itself is kept.
            self._recovery.note_unhealthy(recovery_id)
            logger.debug("Health of container %s is unknown: %s", container_name, reason)
        else:
            running = info.get("state", {}).get("Status", "").lower() == "running"
            self._recovery.note_healthy(recovery_id, container_id, running, config.restart)

    def _settle_stop_state(
        self, info: dict[str, Any], *, marked_before_inspect: bool = True
    ) -> bool:
        """
        Settle the stop mark and Autoheal's restart record against what Docker shows now, and
        say whether a user stopped this exited container.

        The mark is honoured only if the run that exited is not the run of Autoheal's own
        restart: that restart emits its own ``stop``. A record of unknown run, or a missing
        StartedAt, is not honoured, which is the behaviour without stop events.

        A running container clears its mark (a missed ``start`` event), but only a mark that
        existed before the inspection began: one made during it is newer than the snapshot.

        Args:
            info: Container information dict
            marked_before_inspect: Whether the container was marked before it was inspected

        Returns:
            True if the container exited after a user's stop
        """
        container_id = info.get("full_id")
        status = info.get("state", {}).get("Status", "").lower()
        started_at = info.get("started_at")
        if not container_id:
            return False
        if status == "running":
            if marked_before_inspect:
                self._stop_marks.discard(container_id)
            self.docker_client.settle_restart(container_id, running=True, started_at=started_at)
            return False
        if status not in ("exited", "stopped", "dead"):
            return False
        stop_requested = False
        if container_id in self._stop_marks and started_at is not None:
            known, run = self.docker_client.restart_record(container_id)
            stop_requested = not known or (run is not None and run != started_at)
        self.docker_client.settle_restart(container_id, running=False, started_at=started_at)
        return stop_requested

    async def _check_quarantined_container(
        self,
        container: Container,
        info: dict[str, Any],
        quarantine_keys: list[str],
        recovery_id: str,
    ) -> bool:
        """
        Release a quarantined container once it has stayed healthy; True if released.

        A crash-looping container is running for part of every cycle, so a single
        healthy snapshot is not recovery (see ``_quarantine_recovery_confirmed``).

        Args:
            container: Container object
            info: Container information dict
            quarantine_keys: The keys the container is quarantined under
            recovery_id: Recovery identifier for the container

        Returns:
            True if the container was removed from quarantine
        """
        container_id = info["full_id"]
        if info.get("state", {}).get("Status", "").lower() == "running":
            needs_restart, _ = await self._evaluate_container_health(container, info)
            # None is unknown, which must not count towards the release
            if needs_restart is False and self._quarantine_recovery_confirmed(container_id, info):
                await self._auto_unquarantine_container(
                    quarantine_keys, recovery_id, info["name"], container_id
                )
                return True
        return False

    def _quarantine_recovery_confirmed(self, container_id: str, info: dict[str, Any]) -> bool:
        """
        Record one healthy check of a quarantined container; True once it is stable.

        See ``RecoveryPolicy.quarantine_recovery_confirmed``. The configuration is read
        here, after the health check, so the decision uses the latest snapshot.

        Args:
            container_id: Full Docker container ID
            info: Container information dict, known to be running and not needing restart

        Returns:
            True if the container may be released from quarantine
        """
        config = config_manager.get_config()
        return self._recovery.quarantine_recovery_confirmed(
            container_id, info, config.restart.mode, config.monitor.interval_seconds
        )

    def should_monitor_container(self, container: Container, info: dict[str, Any]) -> bool:
        """
        Determine if container should be monitored for auto-healing
        Args:
            container: Container object
            info: Container information dict
        Returns:
            True if container should be monitored, False otherwise
        """
        del container  # Selection depends on ``info`` only; kept for the callers' signature.
        return should_monitor(config_manager.get_config(), info, self.get_stable_identifier(info))

    async def _evaluate_container_health(
        self, container: Container, info: dict[str, Any], *, stop_requested: bool = False
    ) -> tuple[bool | None, str]:
        """
        Evaluate if container needs restart based on health checks
        Args:
            container: Container object
            info: Container information dict
            stop_requested: Whether a user stopped the exited container (see ``_settle_stop_state``)
        Returns:
            Tuple of (needs_restart: bool | None, reason: str); None when the health is unknown
        """
        return await self._health_evaluator.evaluate(
            container, info, self.get_stable_identifier(info), stop_requested=stop_requested
        )

    async def _auto_unquarantine_container(
        self,
        quarantine_keys: list[str],
        recovery_id: str,
        container_name: str,
        container_id: str,
    ) -> None:
        """
        Automatically remove a container from quarantine because it has auto-healed
        Args:
            quarantine_keys: The keys the container is quarantined under; all are removed
            recovery_id: Recovery identifier for the container
            container_name: Container name
            container_id: Container ID
        """
        try:
            # Remove from quarantine under every key it is filed under
            for key in quarantine_keys:
                config_manager.unquarantine_container(key)

            # Also clear the restart count so it starts fresh. The release is already
            # saved, so a failed save here must not skip the rest of it.
            self._persist_best_effort(
                "restart history clear",
                container_name,
                config_manager.clear_restart_history,
                recovery_id,
            )

            # Forget the streak and reset backoff delays; a wait started by another
            # replica sharing this recovery ID is still valid
            self._recovery.note_quarantine_released(
                container_id,
                recovery_id,
                lambda: config_manager.get_config().restart.backoff.initial_seconds,
            )

            # Log the event
            event = AutoHealEvent(
                timestamp=datetime.now(UTC),
                container_name=f"{container_name} ({recovery_id})",
                container_id=container_id,
                event_type="auto_unquarantine",
                restart_count=0,
                status="success",
                message="Container automatically removed from quarantine - auto-healed and now healthy",
            )
            self._persist_best_effort("event", container_name, config_manager.add_event, event)

            # Send notification
            await notification_manager.send_event_notification(event)

            logger.info(
                "Container %s (recovery_id: %s) automatically removed from quarantine - container auto-healed",
                container_name,
                recovery_id,
            )

        except Exception:
            logger.exception("Error auto-unquarantining container %s", container_name)

    async def _current_status(self, container: Container) -> str:
        """Re-read the container's Docker status. It is empty when inspection fails."""
        info = await asyncio.to_thread(self.docker_client.get_container_info, container)
        return str(info.get("state", {}).get("Status", "")).lower()

    def _restore_skipped_restart(
        self,
        recovery_id: str,
        backoff_before: int | None,
        wait_before: tuple[datetime | None, str | None, int | None],
    ) -> None:
        """Put back the delay and the restart wait of a restart that was skipped."""
        if backoff_before is None:
            self._recovery.backoff_delays.pop(recovery_id, None)
        else:
            self._recovery.backoff_delays[recovery_id] = backoff_before
        next_allowed, owner, seen = wait_before
        if next_allowed is not None and seen is not None:
            self._recovery.next_allowed_restart[recovery_id] = next_allowed
            self._recovery.restart_wait_owner[recovery_id] = owner
            self._recovery.restart_wait_seen[recovery_id] = seen

    async def _handle_container_restart(
        self, container: Container, info: dict[str, Any], reason: str
    ) -> None:
        """
        Handle container restart with cooldown, backoff, and threshold logic
        Args:
            container: Container object
            info: Container information dict
            reason: Reason for restart
        """
        config = config_manager.get_config()
        container_id = info.get("full_id")
        container_name = info.get("name")

        # Get recovery identifier: the stable identifier (handles auto-generated names,
        # compose services, explicit IDs), made per replica for scaled Compose services
        identifiers = self._container_identifiers(info)
        if identifiers is None:
            logger.warning(
                "Not restarting container with incomplete identifiers: %s",
                container_name or container_id,
            )
            return
        container_id, container_name, recovery_id = identifiers

        # Use STABLE IDENTIFIER as primary (persists across container recreations)
        # This solves:
        # 1. Container ID bug (IDs change after image updates)
        # 2. Auto-generated names (uses compose service name)
        # 3. Name conflicts (uses compose project + service)

        logger.debug("Using recovery_id '%s' for container %s", recovery_id, container_name)

        # Check cooldown (using recovery_id)
        elapsed = self._recovery.seconds_into_cooldown(recovery_id, config.restart.cooldown_seconds)
        if elapsed is not None:
            logger.debug(
                "Container %s (recovery_id: %s) in cooldown period (%.1fs)",
                container_name,
                recovery_id,
                elapsed,
            )
            return

        # Check restart threshold (using recovery_id for persistence)
        restart_count = config_manager.get_restart_count(
            recovery_id, config.restart.max_restarts_window_seconds
        )

        if restart_count >= config.restart.max_restarts:
            # Quarantine container (by recovery_id). A failed save must not skip the event,
            # notification or alert; the quarantine still applies in memory.
            self._persist_best_effort(
                "quarantine",
                container_name,
                config_manager.quarantine_container,
                recovery_id,
            )

            event = AutoHealEvent(
                timestamp=datetime.now(UTC),
                container_name=f"{container_name} ({recovery_id})",
                container_id=container_id,  # Store current ID for reference
                event_type="quarantine",
                restart_count=restart_count,
                status="quarantined",
                message=f"Container quarantined: exceeded {config.restart.max_restarts} restarts "
                f"in {config.restart.max_restarts_window_seconds}s window",
            )
            self._persist_best_effort("event", container_name, config_manager.add_event, event)

            # Send notification for quarantine event
            await notification_manager.send_event_notification(event)

            logger.warning(
                "Container %s (recovery_id: %s) quarantined after %s restarts",
                container_name,
                recovery_id,
                restart_count,
            )

            # Send alert if configured
            if config.alerts.enabled and config.alerts.notify_on_quarantine:
                await self._send_alert(event)

            return

        # Apply backoff if enabled (using recovery_id). A restart that is skipped below must
        # leave the delay as it was.
        backoff_before = self._recovery.backoff_delays.get(recovery_id)
        if config.restart.backoff.enabled and not self._recovery.restart_wait_elapsed(
            recovery_id, container_id, container_name, config.restart
        ):
            return

        # The restart goes ahead now, so no wait is pending (backoff may also have been
        # disabled while one was). A restart that is skipped below gets the wait back.
        wait_before = (
            self._recovery.next_allowed_restart.get(recovery_id),
            self._recovery.restart_wait_owner.get(recovery_id),
            self._recovery.restart_wait_seen.get(recovery_id),
        )
        self._recovery.clear_restart_wait(recovery_id)

        # The status read at evaluation is stale after a health check or Uptime Kuma query, so
        # read it again. The manual restart route does not check, so a user can still restart a
        # paused container. A failed inspection reports no status and the restart goes ahead.
        current_status = await self._current_status(container)
        if current_status in ("paused", "created"):
            logger.info(
                "Not restarting container %s (recovery_id: %s): it is now %s",
                container_name,
                recovery_id,
                current_status,
            )
            self._restore_skipped_restart(recovery_id, backoff_before, wait_before)
            return

        # Perform restart
        logger.info(
            "Restarting container %s (recovery_id: %s, reason: %s)",
            container_name,
            recovery_id,
            reason,
        )
        try:
            success = await asyncio.to_thread(self.docker_client.restart_container, container)
        except RestartInProgressError:
            logger.info(
                "Not restarting container %s (recovery_id: %s): a restart is already in progress",
                container_name,
                recovery_id,
            )
            self._restore_skipped_restart(recovery_id, backoff_before, wait_before)
            return
        # Counted before the bookkeeping below, so a failure there cannot hide a real restart
        if success:
            container_restarts.labels(container_name=container_name).inc()

        # Record restart (using recovery_id - persists across ID changes and handles all edge
        # cases). The restart has happened, so a failed save must not skip the cooldown,
        # event or notification below; the count is still kept in memory.
        self._persist_best_effort(
            "restart count",
            container_name,
            config_manager.record_restart,
            recovery_id,
            config.restart.max_restarts_window_seconds,
        )
        self._recovery.record_restart(recovery_id)

        # Log event
        event = AutoHealEvent(
            timestamp=datetime.now(UTC),
            container_name=f"{container_name} ({recovery_id})",
            container_id=container_id,
            event_type="restart",
            restart_count=config_manager.get_total_restart_count(recovery_id),
            status="success" if success else "failure",
            message=f"Restart {'successful' if success else 'failed'}: {reason}",
        )
        self._persist_best_effort("event", container_name, config_manager.add_event, event)

        # Send notification for restart event
        await notification_manager.send_event_notification(event)

        if success:
            logger.info(
                "Successfully restarted container %s (recovery_id: %s)",
                container_name,
                recovery_id,
            )
        else:
            logger.error(
                "Failed to restart container %s (recovery_id: %s)",
                container_name,
                recovery_id,
            )

    @staticmethod
    def _persist_best_effort(
        what: str, container_name: str, save: Callable[..., None], *args: Any
    ) -> None:
        """
        Call a ``config_manager`` method whose change must not be lost to a failed save.

        ``quarantine_container``, ``record_restart``, ``add_event`` and
        ``clear_restart_history`` keep the change in memory when the file cannot be
        written, so the failure is logged and the caller carries on.

        Args:
            what: What was being saved, for the log message
            container_name: Container the change belongs to, for the log message
            save: The ``config_manager`` method to call
            *args: Arguments for ``save``
        """
        try:
            save(*args)
        except PersistenceError:
            logger.error(  # noqa: TRY400 - traceback logged where the save failed
                "Could not save %s for container %s; it is kept in memory only",
                what,
                container_name,
            )

    async def _send_alert(self, event: AutoHealEvent) -> None:
        """
        Send alert via webhook
        Args:
            event: Auto-heal event to send
        """
        config = config_manager.get_config()
        webhook_url = config.alerts.webhook

        if not webhook_url:
            return

        try:
            import requests

            payload = {
                "timestamp": event.timestamp.isoformat(),
                "container_id": event.container_id,
                "container_name": event.container_name,
                "event_type": event.event_type,
                "restart_count": event.restart_count,
                "status": event.status,
                "message": event.message,
            }

            response = await asyncio.to_thread(requests.post, webhook_url, json=payload, timeout=5)

            # A 301, 302 or 303 redirect re-sends the POST as a GET without the alert, so the
            # final status says nothing about delivery. 307 and 308 keep the POST and its body.
            # Neither warning names the URL: it, or a redirect target, can hold a token.
            if response.request.method != "POST":
                logger.warning(
                    "Alert delivery not confirmed: a redirect turned the POST into a GET"
                )
            elif HTTPStatus.OK <= response.status_code < HTTPStatus.MULTIPLE_CHOICES:
                logger.info("Alert sent successfully for %s", event.container_name)
            else:
                logger.warning("Alert webhook returned status %s", response.status_code)

        except Exception as e:
            # Log the type only: requests puts URLs, including redirect targets that can't be
            # masked in advance, and any token in them, into its error messages.
            logger.error(  # noqa: TRY400 - a traceback can carry the URL or token
                "Failed to send alert: %s", type(e).__name__
            )

    def get_status(self) -> dict[str, Any]:
        """Get monitoring engine status"""
        return {
            "running": self._running,
            "monitored_containers": len(self._recovery.last_restart_times),
            "quarantined_containers": len(config_manager.get_quarantined_containers()),
        }

    async def _event_listener_loop(self, since: int | None = None) -> None:
        """Listen for Docker container start and stop events (see ``AutoDiscovery.listen``)"""
        await self._auto_discovery.listen(
            since,
            is_running=lambda: self.is_running,
            handle_event=self._handle_docker_event,
            events=("start", "stop"),
        )

    async def _handle_docker_event(self, event: dict[str, Any]) -> None:
        """
        Mark a stopped container, or clear its mark and auto-monitor a started one.

        ``stop`` is emitted only for a stop through Docker's API, not for ``docker kill`` or a
        crash. A ``stop`` never reaches the auto-monitor label check. An error is logged by
        the listener, like any other event's.

        Args:
            event: Docker event dictionary
        """
        action = event.get("Action")
        container_id = event.get("Actor", {}).get("ID")
        if not isinstance(action, str) or not isinstance(container_id, str) or not container_id:
            return
        if action == "stop":
            self._stop_marks.add(container_id)
        elif action == "start":
            self._stop_marks.discard(container_id)
            await self._auto_discovery.process_start_event(event)
