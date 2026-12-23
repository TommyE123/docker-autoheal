"""
Shared fixtures for the Docker Autoheal unit-test suite.

These tests never touch a real Docker daemon and never touch the real /data
directory:

* ``FakeDockerClient`` stands in for ``DockerClientWrapper`` and serves
  canned container information.
* ``FakeUptimeKumaClient`` stands in for ``UptimeKumaClient`` and serves
  canned monitor data.
* ``isolated_config_manager`` points the global ``config_manager`` singleton at
  a per-test temporary directory and resets its in-memory state, so every test
  starts from the documented defaults.
* ``mock_notification_manager`` replaces ``send_event_notification`` on the global
  notification manager itself, so every module that imported it (the engine, the
  API state, the service, and any added later) is covered and no HTTP request is
  ever attempted.
* ``recorded_sleeps`` replaces ``asyncio.sleep`` so any sleep is recorded rather
  than actually waited for, keeping tests fast and deterministic.
"""

import asyncio
import shutil
import sys
import tempfile
import threading
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, override
from unittest.mock import AsyncMock, MagicMock

import pytest

# Allow running pytest from anywhere in the repository.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from app.config.config_manager import (
    AutoHealConfig,
    RestartState,
    config_manager,
)
from app.docker_client.docker_client_wrapper import (
    DockerClientWrapper,
    RestartTracker,
    SkipReason,
    recovery_identifier,
)
from app.monitor.monitoring_engine import MonitoringEngine
from app.monitor.recovery import QUARANTINE_STABLE_CHECKS
from app.notifications.notification_manager import NotificationManager, notification_manager

# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeContainer:
    """
    Minimal stand-in for ``docker.models.containers.Container``.

    The monitoring engine only ever uses ``.name`` / ``.id`` directly and
    otherwise passes the object back to the Docker client wrapper, so a simple
    value object is enough.
    """

    def __init__(self, name: str, container_id: str, status: str = "running"):
        self.name = name
        self.id = container_id
        self.status = status

    @override
    def __repr__(self) -> str:  # pragma: no cover - debugging aid only
        return f"<FakeContainer {self.name} {self.id[:12]}>"


INCOMPLETE_INFO_CASES = [
    # Compose labels keep the stable and recovery IDs resolvable without a name
    (
        "name",
        {
            "autoheal": "true",
            "com.docker.compose.project": "stack",
            "com.docker.compose.service": "web",
        },
    ),
    ("name", {"autoheal": "true"}),
    ("full_id", {"autoheal": "true"}),
]


def make_container(  # noqa: PLR0913 - keyword-only options mirror the info dict fields
    name: str = "web",
    *,
    container_id: str = "a" * 64,
    status: str = "running",
    labels: dict[str, str] | None = None,
    health: dict[str, Any] | None = None,
    exit_code: int = 0,
    stable_id: str | None = None,
) -> tuple[FakeContainer, dict[str, Any]]:
    """
    Build a ``(container, info)`` pair shaped like the real
    ``DockerClientWrapper.get_container_info`` output.

    Args:
        name: Container name.
        container_id: Full (64 character) container ID.
        status: Docker state status, e.g. ``running``/``exited``/``starting``.
        labels: Container labels. Defaults to ``{"autoheal": "true"}`` so the
            container is monitored under the default configuration.
        health: Docker native health dict, e.g. ``{"status": "unhealthy"}``.
        exit_code: Exit code reported in the container state.
        stable_id: Optional ``monitoring.id`` label value, so a test can use a
            stable ID that is neither the name nor the Docker ID.

    Returns:
        Tuple of the fake container object and its info dictionary.
    """
    labels = {"autoheal": "true"} if labels is None else labels
    if stable_id is not None:
        labels = {**labels, "monitoring.id": stable_id}
    container = FakeContainer(name=name, container_id=container_id, status=status)

    if "monitoring.id" in labels:
        stable_id = labels["monitoring.id"]
    elif labels.get("com.docker.compose.project") and labels.get("com.docker.compose.service"):
        stable_id = f"{labels['com.docker.compose.project']}_{labels['com.docker.compose.service']}"
    else:
        stable_id = name

    info = {
        "id": container_id[:12],
        "full_id": container_id,
        "name": name,
        "stable_id": stable_id,
        "recovery_id": recovery_identifier(stable_id, labels),
        "image": "example:latest",
        "image_id": "sha256:" + ("b" * 64),
        "status": status,
        "state": {"Status": status, "ExitCode": exit_code},
        "labels": labels,
        "networks": ["bridge"],
        "created": "2024-01-01T00:00:00Z",
        "started_at": "2024-01-01T00:00:00Z",
        "finished_at": "0001-01-01T00:00:00Z",
        "exit_code": exit_code,
        "restart_count": 0,
        "health": health,
        "restart_policy": {"Name": "no"},
        "compose_project": labels.get("com.docker.compose.project"),
        "compose_service": labels.get("com.docker.compose.service"),
    }
    return container, info


async def after_backoff(engine: MonitoringEngine, action, *args) -> None:
    """
    Run ``action`` and, if it left a restart waiting out its backoff, run it again
    once that wait has elapsed.

    The engine no longer sleeps for the backoff delay; it records when the next
    restart is allowed and skips the restart until then. Tests that care about
    the restart rather than the wait use this instead of sleeping.
    """
    await action(*args)
    if engine._recovery.next_allowed_restart:
        elapsed = datetime.now(UTC) - timedelta(seconds=1)
        for recovery_id in engine._recovery.next_allowed_restart:
            engine._recovery.next_allowed_restart[recovery_id] = elapsed
        await action(*args)


async def until_stable(action, *args) -> None:
    """Run ``action`` once per healthy check a quarantined container needs to be released."""
    for _ in range(QUARANTINE_STABLE_CHECKS):
        await action(*args)


class FakeDockerClient:
    """
    In-memory fake of :class:`DockerClientWrapper`.

    Only the surface actually used by the monitoring engine is implemented.
    Every method records its calls so tests can assert on observable
    behaviour (e.g. "the container was restarted once").
    """

    def __init__(self) -> None:
        self._containers: list[FakeContainer] = []
        self._info: dict[str, dict[str, Any]] = {}
        self.connected = True
        self.reconnect_succeeds = True
        self.restart_results: dict[str, bool] = {}
        self.restart_calls: list[str] = []
        self.reconnect_calls = 0
        self.list_containers_error: Exception | None = None
        self.events: Any = []
        self.events_since: list[Any] = []
        self.events_filters: list[Any] = []
        # Autoheal's own restarts; tests seed it with ``restarts.begin``/``finish``
        self.restarts = RestartTracker()
        self.restart_error: Exception | None = None
        self.health_results: dict[str, bool | SkipReason] = {}
        self.native_health: dict[str, str | None] = {}
        self.health_check_error: Exception | None = None
        self.info_errors: dict[str, Exception] = {}

    # -- test helpers -------------------------------------------------------

    def add_container(self, container: FakeContainer, info: dict[str, Any]) -> None:
        """Register a container and the info dict the wrapper would return."""
        self._containers.append(container)
        self._info[container.id] = info

    def remove_container(self, container: FakeContainer) -> None:
        """
        Simulate a container disappearing between listing and inspection.

        The real wrapper returns an empty dict when ``container.reload()``
        raises (for example ``docker.errors.NotFound``), so the fake does the
        same.
        """
        self._containers = [c for c in self._containers if c.id != container.id]
        self._info.pop(container.id, None)

    # -- DockerClientWrapper surface ---------------------------------------

    def is_connected(self) -> bool:
        return self.connected

    def reconnect(self) -> bool:
        self.reconnect_calls += 1
        if self.reconnect_succeeds:
            self.connected = True
        return self.reconnect_succeeds

    def list_containers(
        self, all_containers: bool = False, *, raise_errors: bool = False
    ) -> list[Any]:
        # Raises whatever ``raise_errors`` says, so a test can fail the listing on any path
        del raise_errors
        if self.list_containers_error is not None:
            raise self.list_containers_error
        if all_containers:
            return list(self._containers)
        return [c for c in self._containers if c.status == "running"]

    def get_container(self, container_id: str) -> Any:
        # Returns FakeContainer, which stands in for docker's Container.
        for container in self._containers:
            if container_id in (container.id, container.name):
                return container
        return None

    def get_container_info(self, container: Any, refresh: bool = True) -> dict[str, Any]:
        if container.id in self.info_errors:
            raise self.info_errors[container.id]
        # Mirrors the wrapper's behaviour of returning {} when inspection fails
        # (which is what happens when a container disappears).
        return deepcopy(self._info.get(container.id, {}))

    def restart_container(self, container: Any, timeout: int = 10) -> bool:
        self.restart_calls.append(container.name)
        if self.restart_error is not None:
            raise self.restart_error
        return self.restart_results.get(container.name, True)

    def restart_record(self, container_id: str) -> tuple[bool, str | None]:
        return self.restarts.snapshot(container_id)

    def settle_restart(self, container_id: str, *, running: bool, started_at: str | None) -> None:
        self.restarts.settle(container_id, running=running, started_at=started_at)

    def forget_absent_restarts(self, listed_ids: set[str | None]) -> None:
        self.restarts.forget_absent(listed_ids)

    def check_http_health(
        self, container: Any, endpoint: str, expected_status: int = 200, timeout: int = 5
    ) -> bool | SkipReason:
        if self.health_check_error is not None:
            raise self.health_check_error
        return self.health_results.get(container.name, True)

    def check_tcp_health(self, container: Any, port: int, timeout: int = 5) -> bool | SkipReason:
        if self.health_check_error is not None:
            raise self.health_check_error
        return self.health_results.get(container.name, True)

    def check_exec_health(
        self, container: Any, command: list[str], timeout: int = 10
    ) -> bool | SkipReason:
        if self.health_check_error is not None:
            raise self.health_check_error
        return self.health_results.get(container.name, True)

    def get_docker_native_health(self, container: Any) -> str | None:
        if self.health_check_error is not None:
            raise self.health_check_error
        return self.native_health.get(container.name)

    def get_events(self, decode: bool = True, filters: Any = None, since: Any = None) -> Any:
        self.events_since.append(since)
        self.events_filters.append(filters)
        if callable(self.events):
            return self.events()
        return self.events


class BlockingStream:
    """An event stream that blocks like Docker's until it is closed."""

    def __init__(self, events=(), close_error=None):
        self._events = list(events)
        self._closed = threading.Event()
        self._close_error = close_error
        self.close_calls = 0

    def __iter__(self):
        yield from self._events
        self._closed.wait(timeout=5)

    def close(self):
        self.close_calls += 1
        if self._close_error is not None:
            raise self._close_error
        self._closed.set()

    def release(self):
        self._closed.set()


async def wait_until(condition, within=5.0):
    """Yield to the loop until ``condition()`` holds."""
    deadline = asyncio.get_running_loop().time() + within
    while not condition():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.01)


async def cancel_and_wait(task, within=10.0):
    """Cancel a task and wait for it, asserting it ended as cancelled."""
    task.cancel()
    done, _ = await asyncio.wait({task}, timeout=within)
    assert task in done
    assert task.cancelled()


def event_threads():
    return [t for t in threading.enumerate() if t.name == "docker-events" and t.is_alive()]


class FakeUptimeKumaClient:
    """
    In-memory fake of :class:`UptimeKumaClient`.

    Covers the surface used by ``app/api/api.py`` and ``UptimeKumaMonitor``:
    ``connect``, ``get_all_monitors``, and ``get_monitor_status_by_name``.
    """

    def __init__(
        self,
        connect_result: bool = True,
        monitors: list[dict[str, Any]] | None = None,
        statuses: dict[str, Any] | None = None,
        get_all_monitors_error: Exception | None = None,
        get_all_monitors_fails: bool = False,
    ) -> None:
        self.connect_result = connect_result
        self.monitors = monitors if monitors is not None else []
        # monitor_friendly_name -> status (or exception to raise)
        self.statuses = statuses if statuses is not None else {}
        self.status_calls: list[str] = []
        # Support tests that expect get_all_monitors to report errors or call counts
        self.get_all_monitors_error = get_all_monitors_error
        # Models a failed request: the real client returns None (not []) for it
        self.get_all_monitors_fails = get_all_monitors_fails
        self.get_all_monitors_calls = 0
        self.close_calls = 0

    async def __aenter__(self) -> FakeUptimeKumaClient:
        return self

    async def __aexit__(self, *exc_info) -> None:
        await self.close()

    async def close(self) -> None:
        self.close_calls += 1

    async def connect(self) -> bool:
        return self.connect_result

    async def get_all_monitors(self):
        self.get_all_monitors_calls += 1
        if self.get_all_monitors_error is not None:
            raise self.get_all_monitors_error
        if self.get_all_monitors_fails:
            return None
        return self.monitors

    async def get_monitor_status_by_name(self, name: str):
        self.status_calls.append(name)
        result = self.statuses.get(name)
        if isinstance(result, Exception):
            raise result
        return result


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _autoheal_container_unknown(monkeypatch):
    """Keep the host's own container ID, read from /proc/self/mountinfo, out of unit tests.

    Otherwise a real http or tcp check would compare networks with whatever container the tests
    run in. Tests of shared-network selection patch an ID of their own.
    """
    monkeypatch.setattr("app.docker_client.docker_client_wrapper._own_container_id", lambda: None)


@pytest.fixture(autouse=True)
def isolated_config_manager():
    """
    Isolate the global ``config_manager`` singleton for each test.

    The singleton is created at import time and persists to disk, so without
    this fixture tests would share state and write to the real data directory.
    """
    temp_dir = Path(tempfile.mkdtemp(prefix="autoheal-unit-test-"))

    original = {
        "DATA_DIR": config_manager.DATA_DIR,
        "CONFIG_FILE": config_manager.CONFIG_FILE,
        "EVENTS_FILE": config_manager.EVENTS_FILE,
        "RESTART_STATE_FILE": config_manager.RESTART_STATE_FILE,
        "QUARANTINE_FILE": config_manager.QUARANTINE_FILE,
        "MAINTENANCE_FILE": config_manager.MAINTENANCE_FILE,
        "_config": config_manager._config,
        "_event_log": config_manager._event_log,
        "_custom_health_checks": config_manager._custom_health_checks,
        "_restart_state": config_manager._restart_state,
        "_quarantined_containers": config_manager._quarantined_containers,
        "_maintenance_mode": config_manager._maintenance_mode,
        "_maintenance_start_time": config_manager._maintenance_start_time,
    }

    config_manager.DATA_DIR = temp_dir
    config_manager._update_file_paths()
    config_manager._config = AutoHealConfig()
    config_manager._event_log = []
    config_manager._custom_health_checks = {}
    config_manager._restart_state = RestartState()
    config_manager._quarantined_containers = set()
    config_manager._maintenance_mode = False
    config_manager._maintenance_start_time = None

    try:
        yield config_manager
    finally:
        for attribute, value in original.items():
            setattr(config_manager, attribute, value)
        shutil.rmtree(temp_dir, ignore_errors=True)


@pytest.fixture
def update_config():
    """
    Return a helper that mutates and persists the active configuration.

    ``config_manager.get_config()`` hands back a deep copy, so configuration
    changes have to be written back through ``update_config``.
    """

    def _update(mutator):
        config = config_manager.get_config()
        mutator(config)
        config_manager.update_config(config)
        return config

    return _update


@pytest.fixture
def docker_client() -> FakeDockerClient:
    """A fake Docker client wrapper with no containers registered."""
    return FakeDockerClient()


@pytest.fixture(autouse=True)
def mock_notification_manager(monkeypatch) -> NotificationManager:
    """
    Stop the notification manager sending anything, and return it.

    ``send_event_notification`` is replaced on the shared singleton itself rather than
    on one module's reference to it, so a module that imports the singleton by name is
    covered whichever module it lives in. Tests that need a real manager build their
    own and patch the module names they exercise.

    The replacement goes into the instance ``__dict__``: ``monkeypatch.setattr`` on an
    instance would put the original bound method back on teardown and leave it shadowing
    the class, so a later patch of the class method would not reach the singleton.
    """
    monkeypatch.setitem(vars(notification_manager), "send_event_notification", AsyncMock())
    return notification_manager


@pytest.fixture(autouse=True)
def recorded_sleeps(monkeypatch) -> list[float]:
    """
    Replace ``asyncio.sleep`` with a recorder.

    The restart backoff no longer sleeps (see ``after_backoff``), so a recorded
    sleep during a monitoring cycle means something is blocking it.
    """
    delays: list[float] = []
    real_sleep = asyncio.sleep

    async def fake_sleep(delay, *args, **kwargs):
        delays.append(delay)
        # Yield control without actually waiting.
        return await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    return delays


@pytest.fixture
def engine(docker_client: FakeDockerClient) -> MonitoringEngine:
    """A monitoring engine wired to the fake Docker client."""
    return MonitoringEngine(docker_client)


@pytest.fixture
def wrapper_spec() -> MagicMock:
    """A strict mock limited to the real DockerClientWrapper API."""
    return MagicMock(spec=DockerClientWrapper)
