"""
Docker client wrapper for container operations
Provides interface to Docker API for monitoring and management
"""

import logging
import os
import socket
import threading
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import docker
import docker.errors
import docker.utils
import requests
lazy from docker.models.containers import Container

logger = logging.getLogger(__name__)


DEFAULT_DOCKER_URL = "unix://var/run/docker.sock"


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


def _rewrite_loopback_host(endpoint: str, ip_address: str) -> str:
    """Replace the URL host with ip_address if it is exactly localhost or 127.0.0.1.

    Credentials, port, path, query and fragment are kept as configured.
    """
    parts = urlsplit(endpoint)
    if parts.hostname not in ("localhost", "127.0.0.1"):
        return endpoint
    userinfo, at, _ = parts.netloc.rpartition("@")
    port = f":{parts.port}" if parts.port is not None else ""
    return urlunsplit(parts._replace(netloc=f"{userinfo}{at}{ip_address}{port}"))


def _uses_host_networking(container: Container) -> bool:
    """Whether the container shares the host's network namespace and so has no IP of its own."""
    attrs = container.attrs
    networks = attrs.get("NetworkSettings", {}).get("Networks", {})
    return attrs.get("HostConfig", {}).get("NetworkMode") == "host" or "host" in networks


def _container_ip(container: Container) -> str | None:
    """Return the container's IP on a Docker network, or None (after logging why) if it has none."""
    networks = container.attrs.get("NetworkSettings", {}).get("Networks", {})
    for network_info in networks.values():
        ip_address = network_info.get("IPAddress")
        if ip_address:
            return ip_address
    logger.warning("Cannot get IP address for container %s", container.name)
    return None


def recovery_identifier[S](stable_id: S, labels: dict) -> S | str:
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
            logger.error("Failed to connect to Docker daemon: %s", e)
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
            logger.error("Reconnection failed: %s", e)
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
            logger.error("Failed to list containers: %s", e)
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
            logger.error("Failed to get container %s: %s", container_id, e)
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
            networks = list(attrs.get("NetworkSettings", {}).get("Networks", {}).keys())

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
            logger.error("Failed to get container info for %s: %s", container.name, e)
            return {}

    def _get_health_status(self, attrs: dict) -> dict[str, Any] | None:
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
            logger.error("Failed to restart container %s: %s", container.name, e)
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
        except Exception as e:
            logger.error("Failed to stop container %s: %s", container.name, e)
            return False
        else:
            return True

    def execute_command(self, container: Container, command: list[str]) -> tuple[int, str]:
        """
        Execute command in container
        Args:
            container: Container object
            command: Command to execute as list
        Returns:
            Tuple of (exit_code, output)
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
            logger.error("Failed to execute command in container %s: %s", container.name, e)
            return -1, str(e)

    def check_http_health(
        self,
        container: Container,
        endpoint: str,
        expected_status: int = 200,
        timeout: int = 5,
    ) -> bool | None:
        """
        Perform HTTP health check on container
        Args:
            container: Container object
            endpoint: HTTP endpoint to check (e.g., "http://localhost:3131/health")
            expected_status: Expected HTTP status code
            timeout: Request timeout
        Returns:
            True if health check passes, False if it fails, None if it cannot run because the
            container uses host networking and Autoheal cannot reach it
        """
        try:
            container.reload()
            if _uses_host_networking(container):
                return None
            ip_address = _container_ip(container)
            if not ip_address:
                return False

            # Replace localhost/127.0.0.1 with container IP
            endpoint = _rewrite_loopback_host(endpoint, ip_address)

            # Do not follow redirects: compare the configured endpoint's own status, and never
            # let a redirect send the request to a host the user did not configure.
            response = requests.get(endpoint, timeout=timeout, allow_redirects=False)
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
            logger.error("Failed to get events stream: %s", e)
            return None

    def check_tcp_health(self, container: Container, port: int, timeout: int = 5) -> bool | None:
        """
        Perform TCP health check on container
        Args:
            container: Container object
            port: TCP port to check
            timeout: Connection timeout
        Returns:
            True if the TCP connection succeeds, False if it fails, None if the check cannot run
            because the container uses host networking and Autoheal cannot reach it
        """
        try:
            container.reload()
            if _uses_host_networking(container):
                return None
            ip_address = _container_ip(container)
            if not ip_address:
                return False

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
    ) -> bool:
        """
        Perform exec-based health check on container
        Args:
            container: Container object
            command: Command to execute
            timeout: Seconds to wait for the command before reporting it failed
        Returns:
            True if command exits with 0 within the timeout, False otherwise
        Note:
            The Docker SDK cannot cancel a running exec, so on timeout the check stops
            waiting and fails, but the command may keep running inside the container.
            While that earlier run is still going, further checks of the same container
            and command fail without starting another exec, so a hung command cannot pile up.
        """
        key = (container.id or "", tuple(command))
        result: list[int] = []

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
            logger.error("Failed to get native health for %s: %s", container.name, e)
            return None
        else:
            return None

    def close(self) -> None:
        """Close Docker client connection"""
        if self._client:
            self._client.close()
            logger.info("Docker client connection closed")
