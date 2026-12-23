"""
Docker client wrapper for container operations
Provides interface to Docker API for monitoring and management
"""

import functools
import logging
import os
import re
import socket
import threading
from dataclasses import dataclass
from enum import StrEnum
from http import HTTPStatus
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

import docker
import docker.errors
import docker.utils
import requests
lazy from docker.models.containers import Container

logger = logging.getLogger(__name__)


DEFAULT_DOCKER_URL = "unix://var/run/docker.sock"


class SkipReason(StrEnum):
    """Why a custom health check could not run, so it says nothing about health"""

    HOST_NETWORK = "host_network"
    NO_SHARED_NETWORK = "no_shared_network"
    DOCKER_ERROR = "docker_error"


# What a Docker call raises when Docker refuses it, fails or cannot be reached. OSError covers a
# lost connection, including every requests exception. A health probe raises some of these too,
# so only catch them around Docker calls.
_DOCKER_ERRORS = (docker.errors.DockerException, OSError)


def _daemon_url_from_env() -> str:
    """The daemon URL the SDK reads from DOCKER_HOST, which strips surrounding whitespace"""
    return os.environ.get("DOCKER_HOST", "").strip() or DEFAULT_DOCKER_URL


def _validate_daemon_url(url: str) -> None:
    """Refuse a daemon URL the Docker SDK would reject, before the SDK sees it.

    The SDK's own parser decides, and it rejects a password, a missing scheme and anything
    else it cannot read. Its error repeats the whole value, which would put a password or
    token in the log and in every caller that logs the exception, so it is replaced here
    with a message that never includes the URL.
    """
    try:
        docker.utils.parse_host(url)
    except Exception:
        raise docker.errors.DockerException(
            "The Docker daemon URL is not valid. It must be a unix://, tcp://, http://, "
            "or https:// address without a password. Use DOCKER_TLS_VERIFY and "
            "DOCKER_CERT_PATH for TLS."
        ) from None


def _mask_user(url: str) -> str:
    """Hide the user name in a daemon URL such as ``tcp://user@host`` before it is logged"""
    parts = urlsplit(url)
    if "@" not in parts.netloc:
        return url
    return urlunsplit(parts._replace(netloc="***@" + parts.netloc.rpartition("@")[2]))


def _require_container_id(container: Container) -> str:
    """Return the container's ID; the SDK types it optional but the daemon always sets it."""
    container_id = container.id
    if container_id is None:
        raise ValueError("container has no id")
    return container_id


_LOOPBACK_HOSTS = ("localhost", "127.0.0.1")

# The source of the /etc/hostname bind mount ends in the container's ID: Docker's
# .../containers/<id>/hostname and Podman's .../overlay-containers/<id>/userdata/hostname
_HOSTNAME_SOURCE_ID = re.compile(r"/([0-9a-f]{64})/(?:userdata/)?hostname$")


def _is_loopback_endpoint(endpoint: str) -> bool:
    """Whether the URL host is exactly localhost or 127.0.0.1, which the check replaces"""
    return urlsplit(endpoint).hostname in _LOOPBACK_HOSTS


def _rewrite_loopback_host(endpoint: str, ip_address: str) -> str:
    """Replace the URL host, which must be a loopback host, with ip_address.

    Credentials, port, path, query and fragment are kept as configured.
    """
    parts = urlsplit(endpoint)
    userinfo, at, _ = parts.netloc.rpartition("@")
    port = f":{parts.port}" if parts.port is not None else ""
    return urlunsplit(parts._replace(netloc=f"{userinfo}{at}{ip_address}{port}"))


def _networks(attrs: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The network name to endpoint settings map in a container's inspect data"""
    return attrs.get("NetworkSettings", {}).get("Networks", {})


def _uses_host_networking(container: Container) -> bool:
    """Whether the container shares the host's network namespace and so has no IP of its own."""
    attrs = container.attrs
    return attrs.get("HostConfig", {}).get("NetworkMode") == "host" or "host" in _networks(attrs)


def _first_ip(name: str | None, network_infos: list[dict[str, Any]]) -> str | None:
    """The first IP address in these network entries, or None (after logging why) if none has one."""
    for network_info in network_infos:
        ip_address = network_info.get("IPAddress")
        if ip_address:
            return ip_address
    logger.warning("Cannot get IP address for container %s", name)
    return None


def _container_ip(container: Container) -> str | None:
    """Return the container's IP on a Docker network, or None (after logging why) if it has none."""
    return _first_ip(container.name, list(_networks(container.attrs).values()))


def _container_id_from_mountinfo(lines: list[str]) -> str | None:
    """The container ID in the source of the /etc/hostname mount in /proc/self/mountinfo lines.

    The fourth field of a line is the mounted path within its filesystem and the fifth is
    where it is mounted. A container on another's network (``network_mode: container:X``)
    gets X's hostname file, so this gives X, whose networks are the ones it can reach.
    """
    for line in lines:
        fields = line.split()
        if fields[4:5] == ["/etc/hostname"]:
            match = _HOSTNAME_SOURCE_ID.search(fields[3])
            if match:
                return match.group(1)
    return None


@functools.cache
def _own_container_id() -> str | None:
    """The ID of the container Autoheal runs in, or None when it cannot be identified.

    Read once per process: a container's ID never changes. Its networks can, so they are not
    cached. Neither the cgroup path (``0::/`` under cgroup v2) nor HOSTNAME (overridden by a
    Compose ``hostname:``) identifies the container reliably.
    """
    try:
        lines = Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    container_id = _container_id_from_mountinfo(lines)
    if container_id is None:
        logger.info(
            "Autoheal could not identify its own container; "
            "http and tcp checks use the container's first network address"
        )
    else:
        logger.info(
            "Autoheal runs in container %s; http and tcp checks prefer a network it shares "
            "with the container when Docker reports Autoheal's own networks",
            container_id[:12],
        )
    return container_id


def recovery_identifier[S](stable_id: S, labels: dict[str, str]) -> S | str:
    """
    Key for one running container's recovery state, derived from its labels.

    Restart counts, cooldown, backoff and quarantine belong to a single container,
    so replicas of a scaled Compose service must not share them: every Compose
    container is keyed by its project, service and container number. The project
    and service are taken from their separate labels rather than from the stable
    ID, because ``project_service`` is ambiguous (project ``foo_bar`` with service
    ``baz`` and project ``foo`` with service ``bar_baz`` both give ``foo_bar_baz``).
    An explicit, non-empty ``monitoring.id`` label is the user's chosen identity: it is never
    suffixed, and it is keyed under a ``monitoring.id:`` prefix so it can never equal
    a generated key. Compose project and service names cannot contain ``:`` or ``#``,
    so the delimiters of a generated key are unambiguous.

    Args:
        stable_id: The container's stable identifier
        labels: Container labels

    Returns:
        ``"monitoring.id:{stable_id}"`` for an explicit ``monitoring.id``,
        ``"compose:{project}:{service}#{N}"`` for Compose container number N,
        otherwise ``stable_id``
    """
    if labels.get("monitoring.id"):
        return f"monitoring.id:{stable_id}"
    project = labels.get("com.docker.compose.project")
    service = labels.get("com.docker.compose.service")
    if not (project and service):
        return stable_id
    number = labels.get("com.docker.compose.container-number")
    if isinstance(number, str) and number.isdecimal():
        return f"compose:{project}:{service}#{int(number)}"
    return stable_id


class RestartInProgressError(Exception):
    """A restart of this container is already running"""


@dataclass
class _RestartRecord:
    # StartedAt of the run being restarted, or None when it could not be read. Compared for
    # equality only.
    run: str | None
    in_flight: bool
    # Whether the container was running when the restart began. Only a restart of a running
    # container stops it and so emits a ``stop`` of Autoheal's own. Assumed when it is unknown.
    was_running: bool = True


class RestartTracker:
    """
    Autoheal's own restarts, per container, so the engine can tell its restart's stop from a
    user's, and so one container is never restarted twice at once.

    The lock covers dict operations only, never a Docker call.
    """

    def __init__(self) -> None:
        self._records: dict[str, _RestartRecord] = {}
        self._lock = threading.Lock()

    def begin(self, container: Container) -> str | None:
        """
        Claim the container for a restart and note the run it is on.

        Returns:
            The container's ID, or None when it has none (nothing is tracked then)

        Raises:
            RestartInProgressError: A restart of this container is already running
        """
        container_id = container.id
        if container_id is None:
            return None
        with self._lock:
            previous = self._records.get(container_id)
            if previous is not None and previous.in_flight:
                raise RestartInProgressError(container_id)
            record = self._records[container_id] = _RestartRecord(run=None, in_flight=True)
        try:
            container.reload()
            state = container.attrs["State"]
            record.run = state["StartedAt"]
            # A retry of a run an earlier restart already stopped leaves that stop attributed
            # to Autoheal, even though this attempt stops nothing
            retry_of_stopped_run = (
                previous is not None and previous.was_running and previous.run in (None, record.run)
            )
            record.was_running = state.get("Running", True) or retry_of_stopped_run
        except Exception:
            logger.debug("Could not read the run of container %s before restart", container_id)
        return container_id

    def finish(self, container_id: str, *, keep: bool) -> None:
        """
        End a restart; keep the record unless the container is restarted, definitely not there,
        or was not running (so its restart stopped nothing and left no stop of Autoheal's own)
        """
        with self._lock:
            record = self._records.get(container_id)
            if keep and record is not None and record.was_running:
                record.in_flight = False
            else:
                self._records.pop(container_id, None)

    def snapshot(self, container_id: str) -> tuple[bool, str | None]:
        """Whether there is a record for the container, and the run it was made on"""
        with self._lock:
            record = self._records.get(container_id)
            return (record is not None, record.run if record else None)

    def settle(self, container_id: str, *, running: bool, started_at: str | None) -> None:
        """
        Drop a finished restart's record once the container shows a different run or is running.

        A record that is still in flight, or whose run is unknown, is never dropped on an exit.
        """
        with self._lock:
            record = self._records.get(container_id)
            if record is None or record.in_flight:
                return
            if running or (
                record.run is not None and started_at is not None and started_at != record.run
            ):
                del self._records[container_id]

    def forget_absent(self, listed_ids: set[str | None]) -> None:
        """
        Drop the finished records of containers Docker no longer lists.

        Only call this with a non-empty listing: an empty one may be a failed call.
        """
        with self._lock:
            for container_id in [
                cid
                for cid, record in self._records.items()
                if cid not in listed_ids and not record.in_flight
            ]:
                del self._records[container_id]


class DockerClientWrapper:
    """Wrapper around Docker SDK client with retry logic"""

    def __init__(self, base_url: str | None = None) -> None:
        """
        Initialize Docker client
        Args:
            base_url: Docker daemon URL. When omitted, the standard Docker client
                environment (``DOCKER_HOST``, ``DOCKER_TLS_VERIFY``, ``DOCKER_CERT_PATH``)
                is used, falling back to the local unix socket.
        """
        self._from_env = base_url is None
        self.base_url = base_url or _daemon_url_from_env()
        self._client: docker.DockerClient | None = None
        # Exec checks whose worker is still running, keyed by (container id, command).
        self._exec_in_flight: dict[tuple[str, tuple[str, ...]], threading.Thread] = {}
        self._exec_lock = threading.Lock()
        self._restarts = RestartTracker()
        self._connect()

    def _connect(self) -> None:
        """Connect to Docker daemon with retry logic"""
        if self._from_env:
            # from_env reads the environment on every attempt, so the address is read again too.
            self.base_url = _daemon_url_from_env()
        try:
            _validate_daemon_url(self.base_url)
            if self._from_env:
                # use_context=False: ignore any Docker CLI context, so the daemon is
                # chosen by DOCKER_HOST alone and not by the environment we run in.
                # The bundled type stubs predate docker-py 7.2's use_context argument.
                client = docker.DockerClient.from_env(use_context=False)  # pyright: ignore[reportCallIssue]
            else:
                client = docker.DockerClient(base_url=self.base_url)
            self._client = client
            # Test connection
            try:
                client.ping()
            except Exception:
                # Release the new client's sockets now rather than leaving it to
                # garbage collection. It stays assigned, as before: a closed
                # docker-py client recreates its pools on the next request.
                self._close_client(client)
                raise
            logger.info("Connected to Docker daemon at %s", _mask_user(self.base_url))
        except Exception as e:
            logger.error(  # noqa: TRY400 - daemon outage, retried each cycle; re-raised
                "Failed to connect to Docker daemon: %s", e
            )
            raise

    def _require_client(self) -> docker.DockerClient:
        """Return the SDK client, raising if it is not available.

        Called inside each method's existing ``try`` block so a missing client is
        logged and handled exactly like any other Docker failure.
        """
        if self._client is None:
            raise RuntimeError("Docker client not initialized")
        return self._client

    @staticmethod
    def _close_client(client: docker.DockerClient) -> None:
        """Close an SDK client best-effort: a close error is logged, never raised"""
        try:
            client.close()
        except Exception as e:
            logger.warning("Failed to close Docker client: %s", e)

    def reconnect(self) -> bool:
        """Reconnect to Docker daemon"""
        if self._client is not None:
            # Close the client being replaced so its sockets are released now.
            self._close_client(self._client)
        try:
            self._connect()
        except Exception as e:
            logger.error(  # noqa: TRY400 - daemon outage, already logged by _connect
                "Reconnection failed: %s", e
            )
            return False
        else:
            return True

    def is_connected(self) -> bool:
        """Check if connected to Docker daemon"""
        try:
            if self._client:
                self._client.ping()
                return True
        except Exception as e:
            logger.warning("Connection check failed: %s", e)
        return False

    def list_containers(
        self, all_containers: bool = False, *, raise_errors: bool = False
    ) -> list[Container]:
        """
        List containers
        Args:
            all_containers: If True, list all containers including stopped ones
            raise_errors: If True, re-raise a failed Docker call instead of returning an
                empty list, for callers that must tell "no containers" from "unknown"
        Returns:
            List of Container objects
        """
        try:
            # A container another process removes mid-listing is left out, not an error:
            # docker-py inspects each listed container and would otherwise fail the whole call.
            return self._require_client().containers.list(all=all_containers, ignore_removed=True)
        except Exception as e:
            logger.error(  # noqa: TRY400 - daemon outage, repeats each cycle
                "Failed to list containers: %s", e
            )
            if not self.is_connected():
                self.reconnect()
            if raise_errors:
                raise
            return []

    def get_container(self, container_id: str) -> Container | None:
        """
        Get container by ID or name
        Args:
            container_id: Container ID or name
        Returns:
            Container object or None if not found
        """
        try:
            return self._require_client().containers.get(container_id)
        except docker.errors.NotFound:
            logger.warning("Container %s not found", container_id)
            return None
        except Exception as e:
            logger.error(  # noqa: TRY400 - expected API or connection error
                "Failed to get container %s: %s", container_id, e
            )
            return None

    def get_container_info(self, container: Container, refresh: bool = True) -> dict[str, Any]:
        """
        Get detailed container information
        Args:
            container: Container object
            refresh: If True, reload the container first. Pass False when the
                container was inspected moments ago (e.g. by ``list_containers``)
                to avoid a second round trip.
        Returns:
            Dictionary with container details
        """
        try:
            if refresh:
                container.reload()  # Refresh container state
            attrs = container.attrs

            # Extract relevant information
            labels = attrs.get("Config", {}).get("Labels", {})

            # Get stable identifier with same logic as monitoring_engine
            # Priority 1: Explicit monitoring.id label
            if labels.get("monitoring.id"):
                stable_id = labels["monitoring.id"]
            else:
                # Priority 2: Docker Compose service name (project_service format)
                compose_project = labels.get("com.docker.compose.project")
                compose_service = labels.get("com.docker.compose.service")
                if compose_project and compose_service:
                    stable_id = f"{compose_project}_{compose_service}"
                else:
                    # Priority 3: Container name (fallback)
                    stable_id = container.name

            # Get image info for tracking
            image_id = attrs.get("Image", "")
            try:
                image = container.image
            except docker.errors.ImageNotFound:
                # The container is inspected but its image was removed or pruned; the
                # inspect data still names it.
                image_name = attrs.get("Config", {}).get("Image") or image_id
            else:
                if image is None:
                    raise ValueError("container has no image")
                image_name = image.tags[0] if image.tags else image.id

            container_id = _require_container_id(container)

            # Get network info for uniqueness
            networks = list(_networks(attrs).keys())

            return {
                "id": container_id[:12],  # Short ID
                "full_id": container_id,
                "name": container.name,
                "stable_id": stable_id,  # NEW: Stable identifier for tracking
                # Per-replica key for restart counts and quarantine
                "recovery_id": recovery_identifier(stable_id, labels),
                "image": image_name,
                "image_id": image_id,  # NEW: For version tracking
                "status": container.status,
                "state": attrs.get("State", {}),
                "labels": labels,
                "networks": networks,  # NEW: For handling name conflicts
                "created": attrs.get("Created"),
                "started_at": attrs.get("State", {}).get("StartedAt"),
                "finished_at": attrs.get("State", {}).get("FinishedAt"),
                "exit_code": attrs.get("State", {}).get("ExitCode"),
                # RestartCount is a top-level inspect field, not nested under State.
                "restart_count": attrs.get("RestartCount", 0),
                "health": self._get_health_status(attrs),
                "restart_policy": attrs.get("HostConfig", {}).get("RestartPolicy", {}),
                "compose_project": labels.get("com.docker.compose.project"),  # NEW: Compose project
                "compose_service": labels.get("com.docker.compose.service"),  # NEW: Compose service
            }
        except Exception as e:
            logger.error(  # noqa: TRY400 - no traceback per container when the daemon is down
                "Failed to get container info for %s: %s",
                container.name,
                e,
                exc_info=not isinstance(
                    e, (docker.errors.DockerException, requests.RequestException)
                ),
            )
            return {}

    def _get_health_status(self, attrs: dict[str, Any]) -> dict[str, Any] | None:
        """Extract health status from container attributes"""
        state = attrs.get("State", {})
        health = state.get("Health")

        if health:
            return {
                "status": health.get("Status"),  # healthy, unhealthy, starting
                "failing_streak": health.get("FailingStreak", 0),
                "log": health.get("Log", [])[-1] if health.get("Log") else None,
            }
        return None

    def restart_container(self, container: Container, timeout: int = 10) -> bool:
        """
        Restart a container
        Args:
            container: Container object
            timeout: Timeout in seconds
        Returns:
            True if restart successful, False otherwise
        Raises:
            RestartInProgressError: A restart of this container is already running
        """
        tracked_id = self._restarts.begin(container)
        keep = True  # the daemon may have acted unless it said the container is not there
        try:
            logger.info(
                "Restarting container %s (%s)",
                container.name,
                _require_container_id(container)[:12],
            )
            container.restart(timeout=timeout)
        except Exception as e:
            keep = not isinstance(e, (docker.errors.NotFound, docker.errors.NullResource))
            logger.error(  # noqa: TRY400 - no traceback when the container is already gone
                "Failed to restart container %s: %s", container.name, e, exc_info=keep
            )
            return False
        else:
            keep = False
            return True
        finally:
            # In the worker thread, so the guard frees even if the awaiting caller was cancelled
            if tracked_id is not None:
                self._restarts.finish(tracked_id, keep=keep)

    def restart_record(self, container_id: str) -> tuple[bool, str | None]:
        """Whether Autoheal has an unsettled restart of the container, and the run it was on"""
        return self._restarts.snapshot(container_id)

    def settle_restart(self, container_id: str, *, running: bool, started_at: str | None) -> None:
        """See ``RestartTracker.settle``"""
        self._restarts.settle(container_id, running=running, started_at=started_at)

    def forget_absent_restarts(self, listed_ids: set[str | None]) -> None:
        """See ``RestartTracker.forget_absent``"""
        self._restarts.forget_absent(listed_ids)

    def stop_container(self, container: Container, timeout: int = 10) -> bool:
        """
        Stop a container
        Args:
            container: Container object
            timeout: Timeout in seconds
        Returns:
            True if stop successful, False otherwise
        """
        try:
            logger.info(
                "Stopping container %s (%s)", container.name, _require_container_id(container)[:12]
            )
            container.stop(timeout=timeout)
        except Exception:
            logger.exception("Failed to stop container %s", container.name)
            return False
        else:
            return True

    def execute_command(
        self, container: Container, command: list[str]
    ) -> tuple[int | SkipReason, str]:
        """
        Execute command in container
        Args:
            container: Container object
            command: Command to execute as list
        Returns:
            Tuple of (exit_code, output). The exit code is -1 when the command could not run in
            the container, and SkipReason.DOCKER_ERROR when a Docker error says nothing about it
        """
        try:
            exec_result = container.exec_run(command)
            # Without stream/socket/demux, the SDK returns an int exit code and bytes.
            exit_code = exec_result.exit_code
            output = exec_result.output
            if exit_code is None or not isinstance(output, bytes):
                raise TypeError("unexpected exec_run result")
            # Only the exit code decides health; undecodable bytes must not fail a passing command.
            return exit_code, output.decode("utf-8", errors="replace")
        except Exception as e:
            logger.error(  # noqa: TRY400 - exec check failure repeats each cycle
                "Failed to execute command in container %s: %s", container.name, e
            )
            # Docker answers 409 when the container is stopped, paused or restarting: that is the
            # container's state, and a crashed container must still be restarted. Podman answers
            # 500 for one that is not running. A command that cannot start gives a non-zero exit
            # code instead of an error.
            not_running = isinstance(e, docker.errors.APIError) and (
                e.status_code == HTTPStatus.CONFLICT
                or (e.is_server_error() and container.status in ("exited", "stopped", "dead"))
            )
            if isinstance(e, _DOCKER_ERRORS) and not not_running:
                return SkipReason.DOCKER_ERROR, str(e)
            return -1, str(e)

    def _own_network_ids(self) -> set[str] | None:
        """IDs of the networks Autoheal's own container is on, read on each call.

        None when Autoheal cannot identify or inspect its own container (it runs on the host,
        or the daemon is remote or a proxy refuses the request), uses host networking, or
        reports no network ID: the checks then use the container's first network address.
        Any other Docker error is raised, because that address may be unreachable.
        """
        own_id = _own_container_id()
        if own_id is None:
            return None
        try:
            own = self._require_client().containers.get(own_id)
        except Exception as e:
            refused = isinstance(e, docker.errors.APIError) and e.is_client_error()
            if isinstance(e, _DOCKER_ERRORS) and not refused:
                raise
            logger.debug("Cannot inspect Autoheal's own container %s: %s", own_id[:12], e)
            return None
        if _uses_host_networking(own):
            return None
        networks = _networks(own.attrs).values()
        network_ids = {info["NetworkID"] for info in networks if info.get("NetworkID")}
        return network_ids or None

    def _network_owner(self, container: Container) -> Container | SkipReason | None:
        """The container whose networks ``container`` uses, or a SkipReason when it has none.

        Docker reports no networks for a container on another's network
        (``network_mode: container:<id>``), so that owner is read instead. None when the owner
        no longer exists; any other Docker error is raised.
        """
        mode = container.attrs.get("HostConfig", {}).get("NetworkMode", "")
        if mode == "none":
            return SkipReason.NO_SHARED_NETWORK
        if not mode.startswith("container:"):
            return container
        owner_id = mode.removeprefix("container:")
        try:
            owner = self._require_client().containers.get(owner_id)
        except docker.errors.NotFound:
            logger.warning("Container %s not found", owner_id)
            return None
        return SkipReason.HOST_NETWORK if _uses_host_networking(owner) else owner

    def _reachable_ip(self, container: Container) -> str | SkipReason | None:
        """The container's IPv4 address on a network Autoheal shares with it.

        Networks are tried in Docker's order and matched by ID, not name. Returns
        SkipReason.NO_SHARED_NETWORK when they share none, and None (after logging why) when
        no shared network gives the container an address. When Autoheal's own networks or the
        owner of the container's network are unknown, the container's first network address
        is used, as before.
        """
        own_networks = self._own_network_ids()
        if own_networks is None:
            return _container_ip(container)
        target = self._network_owner(container)
        if target is None:
            return _container_ip(container)
        if isinstance(target, SkipReason):
            return target
        networks = _networks(target.attrs).values()
        shared = [info for info in networks if info.get("NetworkID") in own_networks]
        if not shared:
            return SkipReason.NO_SHARED_NETWORK
        return _first_ip(container.name, shared)

    def _probe_target(
        self, container: Container, endpoint: str | None = None
    ) -> str | SkipReason | Literal[False]:
        """What an http or tcp check probes, or the check's result if it cannot run.

        Makes every Docker call of the check, so a Docker error is never mistaken for a failed
        probe. Returns the URL to request for ``endpoint``, or without one the address to
        connect to, on a network Autoheal shares with the container (see ``_reachable_ip``).
        False when the container has no usable address.
        """
        try:
            container.reload()
            # Before the endpoint is parsed, so a host-network container is always skipped
            if _uses_host_networking(container):
                return SkipReason.HOST_NETWORK
            # Only a localhost endpoint is sent to the container's address. An explicit host
            # is requested as written: it needs neither that address nor a shared network.
            if endpoint is not None and not _is_loopback_endpoint(endpoint):
                return endpoint
            ip_address = self._reachable_ip(container) or False
        except _DOCKER_ERRORS as e:
            logger.warning("Health check for %s could not run, Docker error: %s", container.name, e)
            return SkipReason.DOCKER_ERROR
        if endpoint is None or ip_address is False or isinstance(ip_address, SkipReason):
            return ip_address
        return _rewrite_loopback_host(endpoint, ip_address)

    def check_http_health(
        self,
        container: Container,
        endpoint: str,
        expected_status: int = 200,
        timeout: int = 5,
    ) -> bool | SkipReason:
        """
        Perform HTTP health check on container
        Args:
            container: Container object
            endpoint: HTTP endpoint to check (e.g., "http://localhost:3131/health")
            expected_status: Expected HTTP status code
            timeout: Request timeout
        Returns:
            True if health check passes, False if it fails, or a SkipReason when Autoheal cannot
            reach the container or a Docker error occurs, so the check cannot run
        """
        try:
            target = self._probe_target(container, endpoint)
            if target is False or isinstance(target, SkipReason):
                return target

            # Do not follow redirects: compare the configured endpoint's own status, and never
            # let a redirect send the request to a host the user did not configure.
            response = requests.get(target, timeout=timeout, allow_redirects=False)
        except Exception as e:
            logger.warning("HTTP health check failed for %s: %s", container.name, e)
            return False
        else:
            return response.status_code == expected_status

    def get_events(
        self,
        decode: bool = True,
        filters: dict[str, Any] | None = None,
        since: Any = None,
    ) -> Any:
        """
        Get Docker events stream
        Args:
            decode: Whether to decode JSON events
            filters: Event filters (dict)
            since: Replay events from this time (Unix time or datetime) before streaming
        Returns:
            Generator of events
        """
        try:
            return self._require_client().events(decode=decode, filters=filters, since=since)
        except Exception as e:
            logger.error(  # noqa: TRY400 - stream errors are retried
                "Failed to get events stream: %s", e
            )
            return None

    def check_tcp_health(
        self, container: Container, port: int, timeout: int = 5
    ) -> bool | SkipReason:
        """
        Perform TCP health check on container
        Args:
            container: Container object
            port: TCP port to check
            timeout: Connection timeout
        Returns:
            True if the TCP connection succeeds, False if it fails, or a SkipReason when Autoheal
            cannot reach the container or a Docker error occurs, so the check cannot run
        """
        try:
            ip_address = self._probe_target(container)
            if ip_address is False or isinstance(ip_address, SkipReason):
                return ip_address

            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.settimeout(timeout)
                result = sock.connect_ex((ip_address, port))
        except Exception as e:
            logger.warning("TCP health check failed for %s: %s", container.name, e)
            return False
        else:
            return result == 0

    def check_exec_health(
        self, container: Container, command: list[str], timeout: int = 10
    ) -> bool | SkipReason:
        """
        Perform exec-based health check on container
        Args:
            container: Container object
            command: Command to execute
            timeout: Seconds to wait for the command before reporting it failed
        Returns:
            True if command exits with 0 within the timeout, SkipReason.DOCKER_ERROR when a
            Docker error stopped the check from running, False otherwise
        Note:
            The Docker SDK cannot cancel a running exec, so on timeout the check stops
            waiting and fails, but the command may keep running inside the container.
            While that earlier run is still going, further checks of the same container
            and command fail without starting another exec, so a hung command cannot pile up.
        """
        key = (container.id or "", tuple(command))
        result: list[int | SkipReason] = []

        def run() -> None:
            try:
                result.append(self.execute_command(container, command)[0])
            finally:
                with self._exec_lock:
                    self._exec_in_flight.pop(key, None)

        worker = threading.Thread(target=run, name="exec-health-check", daemon=True)
        with self._exec_lock:
            if key in self._exec_in_flight:
                logger.warning(
                    "Exec health check for %s skipped: a previous run is still in progress",
                    container.name,
                )
                return False
            self._exec_in_flight[key] = worker
        try:
            worker.start()
        except BaseException:
            # run() never started, so nothing else would release the guard.
            with self._exec_lock:
                self._exec_in_flight.pop(key, None)
            raise
        worker.join(timeout)
        if worker.is_alive():
            logger.warning(
                "Exec health check for %s timed out after %s seconds", container.name, timeout
            )
            return False
        if result and isinstance(result[0], SkipReason):
            return result[0]
        return bool(result) and result[0] == 0

    def get_docker_native_health(self, container: Container) -> str | None:
        """
        Get Docker's native health check status
        Args:
            container: Container object
        Returns:
            Health status string or None if no health check defined
        """
        try:
            container.reload()
            info = self.get_container_info(container)
            health = info.get("health")
            if health:
                return health.get("status")
        except Exception as e:
            logger.error(  # noqa: TRY400 - repeats each cycle
                "Failed to get native health for %s: %s", container.name, e
            )
            return None
        else:
            return None

    def close(self) -> None:
        """Close Docker client connection"""
        if self._client:
            self._client.close()
            logger.info("Docker client connection closed")
