"""
Integration tests for manual-stop handling against a real Docker daemon.

Docker emits a ``stop`` event only for a stop through its API (``docker stop``, Compose,
Portainer). ``docker kill`` and a crash emit no ``stop``, and Autoheal's own restart emits
``stop`` before its own ``start``. The order of ``stop`` and ``die`` is not guaranteed (the
daemon logs them from different goroutines), so nothing here depends on it. The unit tests
assume these events; these tests check them against the daemon and run the engine's real
event listener over them.

Requires a real Docker daemon and the ``busybox:1.37`` image; does not require a running
Docker Autoheal instance.
"""

import asyncio
import time
from typing import TYPE_CHECKING

import docker
import pytest
import pytest_asyncio

from app.monitor.monitoring_engine import MonitoringEngine
from app.tests.unit.conftest import cancel_and_wait, wait_until

if TYPE_CHECKING:
    from app.docker_client.docker_client_wrapper import DockerClientWrapper

pytestmark = pytest.mark.integration

IMAGE = "busybox:1.37"
# Exits 143 on SIGTERM, as a typical service does
TERM_TO_143 = ["sh", "-c", "trap 'exit 143' TERM; while :; do sleep 0.2; done"]
CRASH_143 = ["sh", "-c", "sleep 1; exit 143"]
WAIT_SECONDS = 20


def event_history(container, since: int) -> list[str]:
    """Docker's container events for ``container`` since ``since``, in order."""
    client = docker.DockerClient(base_url="unix://var/run/docker.sock")
    try:
        stream = client.events(
            since=since,
            until=int(time.time()) + 1,
            decode=True,
            filters={"type": "container", "container": container.id},
        )
        return [event["Action"].split(":")[0] for event in stream]
    finally:
        client.close()


@pytest.fixture
def engine(real_docker_client: DockerClientWrapper, isolated_config_manager):
    # The restart is not deferred, so the outcome of one poll is decisive
    config = isolated_config_manager.get_config()
    config.restart.backoff.enabled = False
    isolated_config_manager.update_config(config)
    return MonitoringEngine(real_docker_client)


@pytest.fixture
def monitored(isolated_config_manager, disposable_container):
    """Run a busybox container with ``command`` and select it for monitoring."""

    def run(command: list[str]):
        container = disposable_container(image=IMAGE, command=command)
        config = isolated_config_manager.get_config()
        config.containers.selected.append(container.name)
        isolated_config_manager.update_config(config)
        return container

    return run


@pytest.fixture
def restarted(real_docker_client, monkeypatch) -> list[str]:
    """Names of the containers the engine asked Docker to restart (and so did restart)."""
    calls: list[str] = []
    real = real_docker_client.restart_container

    def spy(container, *args, **kwargs):
        calls.append(container.name)
        return real(container, *args, **kwargs)

    monkeypatch.setattr(real_docker_client, "restart_container", spy)
    return calls


@pytest_asyncio.fixture
async def listener(engine):
    """The engine's real event listener, running against the daemon."""
    seen: list[tuple[str, str]] = []
    real_handle = engine._handle_docker_event

    async def recording(event):
        seen.append((event["Actor"]["ID"], event["Action"]))
        await real_handle(event)

    engine._handle_docker_event = recording
    engine._running = True
    task = asyncio.create_task(engine._event_listener_loop(int(time.time())))
    try:
        yield seen
    finally:
        engine._running = False
        await cancel_and_wait(task)


async def exited(container) -> None:
    def is_exited() -> bool:
        container.reload()
        return container.status == "exited"

    await wait_until(is_exited, within=WAIT_SECONDS)


@pytest.mark.asyncio
async def test_docker_stop_exiting_143_is_not_restarted(engine, listener, restarted, monitored):
    since = int(time.time())
    container = monitored(TERM_TO_143)

    await asyncio.to_thread(container.stop)
    await exited(container)
    await wait_until(lambda: (container.id, "stop") in listener, within=WAIT_SECONDS)
    assert container.attrs["State"]["ExitCode"] == 143

    await engine._check_single_container(container)

    assert restarted == []
    container.reload()
    assert container.status == "exited"
    assert "stop" in event_history(container, since)


@pytest.mark.asyncio
async def test_docker_kill_is_not_marked_and_the_container_is_restarted(
    engine, listener, restarted, monitored
):
    since = int(time.time())
    container = monitored(["sleep", "300"])

    await asyncio.to_thread(container.kill)
    await exited(container)
    await asyncio.sleep(1)  # time for any stray event to arrive
    assert container.id not in engine._stop_marks

    await engine._check_single_container(container)

    assert restarted == [container.name]
    container.reload()
    assert container.status == "running"
    history = event_history(container, since)
    assert "stop" not in history
    assert history.index("kill") < history.index("die")


@pytest.mark.asyncio
async def test_crash_exiting_143_is_restarted(engine, listener, restarted, monitored):
    since = int(time.time())
    container = monitored(CRASH_143)

    await exited(container)
    await asyncio.sleep(1)
    assert container.id not in engine._stop_marks
    container.reload()
    assert container.attrs["State"]["ExitCode"] == 143
    crashed_run = container.attrs["State"]["StartedAt"]

    await engine._check_single_container(container)

    assert restarted == [container.name]
    # The restart took effect: the container is on a new run, not just asked to restart
    container.reload()
    assert container.attrs["State"]["StartedAt"] != crashed_run
    assert "stop" not in event_history(container, since)


@pytest.mark.asyncio
async def test_autoheals_own_restart_stops_before_it_starts_and_leaves_no_mark(
    real_docker_client, engine, listener, monitored
):
    since = int(time.time())
    container = monitored(TERM_TO_143)
    await wait_until(lambda: (container.id, "start") in listener, within=WAIT_SECONDS)

    assert await asyncio.to_thread(real_docker_client.restart_container, container) is True
    await wait_until(
        lambda: [a for i, a in listener if i == container.id] == ["start", "stop", "start"],
        within=WAIT_SECONDS,
    )

    assert engine._stop_marks == set()
    assert real_docker_client.restart_record(container.id) == (False, None)
    history = event_history(container, since)
    restart_events = history[history.index("kill") :]
    assert restart_events.index("stop") < restart_events.index("start")
