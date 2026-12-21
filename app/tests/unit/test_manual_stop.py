"""
Unit tests for manual-stop handling through Docker's ``stop`` event.

A container stopped through Docker's API exits 143 (or 137), which is not the exit-0 rule's
case. The engine marks it on the ``stop`` event and honours the mark when it finds the container
exited, unless the exit belongs to Autoheal's own restart (tracked by ``RestartTracker``).
"""

import asyncio
import threading
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import docker.errors
import pytest
from fastapi import HTTPException

from app.api.routes.containers import restart_container_manual
from app.config.config_manager import config_manager
from app.docker_client.docker_client_wrapper import (
    DockerClientWrapper,
    RestartInProgressError,
    RestartTracker,
)
from app.monitor.metrics import container_restarts
from app.tests.unit.conftest import (
    BlockingStream,
    FakeContainer,
    cancel_and_wait,
    make_container,
    wait_until,
)

ID = "a" * 64
OTHER_ID = "b" * 64


def stop_event(container_id: str = ID) -> dict[str, Any]:
    return {"Type": "container", "Action": "stop", "Actor": {"ID": container_id}}


def start_event(container_id: str = ID) -> dict[str, Any]:
    return {"Type": "container", "Action": "start", "Actor": {"ID": container_id}}


def exited_container(
    name: str = "web", *, container_id: str = ID, exit_code: int = 143, started_at: str = "run-1"
):
    """A container that exited, the way ``get_container_info`` reports it."""
    container, info = make_container(
        name, container_id=container_id, status="exited", exit_code=exit_code
    )
    info["started_at"] = started_at
    return container, info


class RunContainer(FakeContainer):
    """A container whose inspect reports ``StartedAt``, for ``RestartTracker.begin``."""

    def __init__(
        self, container_id: str = ID, run: str | None = "run-1", *, running: bool | None = None
    ) -> None:
        super().__init__("web", container_id)
        self.attrs: dict[str, dict[str, Any]] = {"State": {"StartedAt": run}}
        if running is not None:
            self.attrs["State"]["Running"] = running

    def reload(self) -> None:
        pass


def run_container(
    container_id: str = ID, run: str | None = "run-1", *, running: bool | None = None
) -> Any:
    return RunContainer(container_id, run, running=running)


def keep_record(
    docker_client,
    container_id: str = ID,
    run: str | None = "run-1",
    *,
    running: bool | None = None,
) -> None:
    """Leave a finished-but-unsettled restart record, as a failed restart does."""
    container = run_container(container_id, run, running=running)
    if run is None:
        container.reload = MagicMock(side_effect=docker.errors.APIError("down"))
    docker_client.restarts.begin(container)
    docker_client.restarts.finish(container_id, keep=True)


@pytest.fixture
def no_backoff(update_config):
    update_config(lambda config: setattr(config.restart.backoff, "enabled", False))


@pytest.fixture
def started(engine, monkeypatch) -> AsyncMock:
    """The auto-discovery start handler, replaced so a start event needs no Docker lookup."""
    process = AsyncMock()
    monkeypatch.setattr(engine._auto_discovery, "process_start_event", process)
    return process


def setup_container(docker_client, **kwargs):
    container, info = exited_container(**kwargs)
    info["health"] = {"status": "unhealthy"}  # a stopped container fails its health checks
    docker_client.add_container(container, info)
    return container


@pytest.mark.asyncio
class TestStopEvent:
    @pytest.mark.parametrize("mode", ["on-failure", "both", "health"])
    async def test_stopped_container_is_not_restarted(
        self, engine, docker_client, update_config, no_backoff, mode
    ):
        update_config(lambda config: setattr(config.restart, "mode", mode))
        container = setup_container(docker_client)

        await engine._handle_docker_event(stop_event())
        await engine._check_single_container(container)

        assert docker_client.restart_calls == []

    @pytest.mark.parametrize("mode", ["on-failure", "both", "health"])
    async def test_crash_with_the_same_exit_code_is_restarted(
        self, engine, docker_client, update_config, no_backoff, mode
    ):
        update_config(lambda config: setattr(config.restart, "mode", mode))
        container = setup_container(docker_client)

        await engine._check_single_container(container)

        assert docker_client.restart_calls == ["web"]

    async def test_mark_is_ignored_without_respect_manual_stop(
        self, engine, docker_client, update_config, no_backoff
    ):
        update_config(lambda config: setattr(config.restart, "respect_manual_stop", False))
        container = setup_container(docker_client)

        await engine._handle_docker_event(stop_event())
        await engine._check_single_container(container)

        assert docker_client.restart_calls == ["web"]

    async def test_start_event_clears_the_mark(self, engine, docker_client, no_backoff, started):
        container = setup_container(docker_client)

        await engine._handle_docker_event(stop_event())
        await engine._handle_docker_event(start_event())
        await engine._check_single_container(container)

        assert docker_client.restart_calls == ["web"]
        started.assert_awaited_once()

    async def test_stop_event_never_reaches_the_label_check(self, engine, started):
        await engine._handle_docker_event(stop_event())

        started.assert_not_awaited()

    @pytest.mark.parametrize(
        "event",
        [
            {"Action": "stop"},
            {"Action": "stop", "Actor": {}},
            {"Action": "stop", "Actor": {"ID": 5}},
            {"Actor": {"ID": ID}},
            {"Action": 1, "Actor": {"ID": ID}},
            {"Action": "die", "Actor": {"ID": ID}},
        ],
    )
    async def test_unusable_events_are_ignored(self, engine, started, event):
        await engine._handle_docker_event(event)

        assert engine._stop_marks == set()
        started.assert_not_awaited()

    async def test_replayed_sequences_leave_the_same_marks(self, engine, started):
        for event in (stop_event(), stop_event(), start_event(), start_event(), stop_event()):
            await engine._handle_docker_event(event)
        assert engine._stop_marks == {ID}

        await engine._handle_docker_event(start_event())
        assert engine._stop_marks == set()

    async def test_late_own_stop_marks_a_running_container_harmlessly(
        self, engine, docker_client, no_backoff
    ):
        container, info = make_container("web", container_id=ID)
        docker_client.add_container(container, info)

        await engine._handle_docker_event(stop_event())
        await engine._check_single_container(container)
        assert engine._stop_marks == set()

        # It later crashes: the stale mark must not hide that
        docker_client.remove_container(container)
        container, info = exited_container(started_at="run-2")
        docker_client.add_container(container, info)
        await engine._check_single_container(container)
        assert docker_client.restart_calls == ["web"]

    async def test_listener_subscribes_to_start_and_stop_only(self, engine, docker_client):
        docker_client.events = BlockingStream()
        engine._running = True
        task = asyncio.create_task(engine._event_listener_loop())
        await wait_until(lambda: docker_client.events_filters)
        engine._running = False
        await cancel_and_wait(task)

        assert docker_client.events_filters[0] == {"type": "container", "event": ["start", "stop"]}

    async def test_stop_event_through_the_listener_marks_the_container(self, engine, docker_client):
        docker_client.events = BlockingStream([stop_event()])
        engine._running = True
        task = asyncio.create_task(engine._event_listener_loop())
        await wait_until(lambda: ID in engine._stop_marks)
        engine._running = False
        await cancel_and_wait(task)


@pytest.mark.asyncio
class TestPollRace:
    """The container is inspected as exited before its stop event has been processed."""

    async def test_with_backoff_the_wait_absorbs_the_race(self, engine, docker_client):
        container = setup_container(docker_client)

        await engine._check_single_container(container)  # event still in the queue
        assert docker_client.restart_calls == []
        assert "web" in engine._recovery.next_allowed_restart

        await engine._handle_docker_event(stop_event())  # released
        await engine._check_single_container(container)

        assert docker_client.restart_calls == []
        assert engine._recovery.next_allowed_restart == {}

    async def test_without_backoff_the_container_is_restarted_known_limitation(
        self, engine, docker_client, no_backoff
    ):
        # KNOWN LIMITATION, not desired behaviour: with backoff off nothing defers the first
        # restart, so an exit seen before its stop event is processed is restarted.
        container = setup_container(docker_client)

        await engine._check_single_container(container)  # event still in the queue

        assert docker_client.restart_calls == ["web"]

    async def test_stop_handled_during_the_inspection_survives_a_running_snapshot(
        self, engine, docker_client, no_backoff, monkeypatch
    ):
        container, info = make_container("web", container_id=ID)  # still running when inspected
        info["started_at"] = "run-1"
        docker_client.add_container(container, info)
        entered, release = threading.Event(), threading.Event()
        real_inspect = docker_client.get_container_info

        def slow_inspect(target, refresh=True):
            snapshot = real_inspect(target, refresh)  # taken before the stop
            entered.set()
            release.wait(5)
            return snapshot

        monkeypatch.setattr(docker_client, "get_container_info", slow_inspect)
        check = asyncio.create_task(engine._check_single_container(container))
        await wait_until(entered.is_set)
        await engine._handle_docker_event(stop_event())  # handled while the inspection is pending
        release.set()
        await check
        assert engine._stop_marks == {ID}

        # The container has exited by the next poll: the stop still counts
        monkeypatch.setattr(docker_client, "get_container_info", real_inspect)
        docker_client.remove_container(container)
        exited, exited_info = exited_container(started_at="run-1")
        docker_client.add_container(exited, exited_info)
        await engine._check_single_container(exited)
        assert docker_client.restart_calls == []

    async def test_stop_marked_while_listing_survives_the_prune(
        self, engine, docker_client, monkeypatch
    ):
        setup_container(docker_client)
        entered, release = threading.Event(), threading.Event()
        real_list = docker_client.list_containers

        def slow_list(*args, **kwargs):
            listed = real_list(*args, **kwargs)  # taken before the other container exists
            entered.set()
            release.wait(5)
            return listed

        monkeypatch.setattr(docker_client, "list_containers", slow_list)
        check = asyncio.create_task(engine._check_containers())
        await wait_until(entered.is_set)
        await engine._handle_docker_event(stop_event(OTHER_ID))  # created and stopped after it
        release.set()
        await check

        assert OTHER_ID in engine._stop_marks


@pytest.mark.asyncio
class TestOwnRestartAttribution:
    async def test_mark_on_the_run_of_a_failed_own_restart_is_ignored(
        self, engine, docker_client, update_config, no_backoff
    ):
        update_config(lambda config: setattr(config.restart, "cooldown_seconds", 0))
        container = setup_container(docker_client, started_at="run-1")
        keep_record(docker_client, run="run-1")  # restart failed after its own stop

        await engine._handle_docker_event(stop_event())
        await engine._check_single_container(container)
        await engine._check_single_container(container)

        assert docker_client.restart_calls == ["web", "web"]
        assert docker_client.restart_record(ID) == (True, "run-1")  # still the same run

    async def test_mark_on_a_later_run_is_honoured_and_settles_the_record(
        self, engine, docker_client, no_backoff
    ):
        container = setup_container(docker_client, started_at="run-2")
        keep_record(docker_client, run="run-1")

        await engine._handle_docker_event(stop_event())
        await engine._check_single_container(container)

        assert docker_client.restart_calls == []
        assert docker_client.restart_record(ID) == (False, None)

    async def test_running_container_settles_the_record_and_a_later_stop_is_honoured(
        self, engine, docker_client, no_backoff
    ):
        keep_record(docker_client, run="run-1")  # restart failed but the container kept running
        running, running_info = make_container("web", container_id=ID)
        running_info["started_at"] = "run-1"
        docker_client.add_container(running, running_info)

        await engine._check_single_container(running)
        assert docker_client.restart_record(ID) == (False, None)

        docker_client.remove_container(running)
        container = setup_container(docker_client, started_at="run-1")
        await engine._handle_docker_event(stop_event())
        await engine._check_single_container(container)
        assert docker_client.restart_calls == []

    @pytest.mark.parametrize("run", [None, "run-1"])
    async def test_unknown_run_or_missing_started_at_is_not_honoured(
        self, engine, docker_client, no_backoff, run
    ):
        container = setup_container(docker_client, started_at="run-2")
        keep_record(docker_client, run=run)
        if run is not None:
            docker_client._info[ID]["started_at"] = None
        await engine._handle_docker_event(stop_event())

        await engine._check_single_container(container)

        assert docker_client.restart_calls == ["web"]

    async def test_missing_started_at_without_a_record_is_not_honoured(
        self, engine, docker_client, no_backoff
    ):
        container = setup_container(docker_client)
        docker_client._info[ID]["started_at"] = None
        await engine._handle_docker_event(stop_event())

        await engine._check_single_container(container)

        assert docker_client.restart_calls == ["web"]

    async def test_failed_restart_of_a_stopped_container_does_not_hide_the_user_stop(
        self, engine, docker_client, no_backoff
    ):
        container = setup_container(docker_client, started_at="run-1")
        await engine._handle_docker_event(stop_event())
        # A restart of the exited container fails. It stopped nothing, so no stop of its own
        # was made and the user's stop must still count.
        keep_record(docker_client, run="run-1", running=False)

        await engine._check_single_container(container)

        assert docker_client.restart_calls == []

    async def test_failed_retry_of_a_run_the_first_attempt_stopped_is_still_recovered(
        self, engine, docker_client, update_config, no_backoff
    ):
        update_config(lambda config: setattr(config.restart, "cooldown_seconds", 0))
        container = setup_container(docker_client, started_at="run-1")
        await engine._handle_docker_event(stop_event())  # the first attempt's own stop
        keep_record(docker_client, run="run-1")  # attempt 1 stopped it, then failed to start it
        keep_record(docker_client, run="run-1", running=False)  # attempt 2 retried it and failed

        await engine._check_single_container(container)

        # The mark is still Autoheal's own, not a user's stop, so recovery carries on
        assert docker_client.restart_calls == ["web"]

    async def test_replayed_start_does_not_clear_a_record(self, engine, docker_client, started):
        keep_record(docker_client)

        await engine._handle_docker_event(start_event())

        assert docker_client.restart_record(ID) == (True, "run-1")

    async def test_paused_container_changes_nothing(self, engine, docker_client, no_backoff):
        container = setup_container(docker_client)
        docker_client._info[ID]["state"]["Status"] = "paused"
        keep_record(docker_client, run="run-0")
        await engine._handle_docker_event(stop_event())

        await engine._check_single_container(container)

        assert engine._stop_marks == {ID}
        assert docker_client.restart_record(ID) == (True, "run-0")

    async def test_absent_containers_lose_their_marks_and_records(self, engine, docker_client):
        kept = setup_container(docker_client)
        gone = FakeContainer("db", OTHER_ID)
        for marked in (ID, OTHER_ID):
            await engine._handle_docker_event(stop_event(marked))
        keep_record(docker_client, OTHER_ID)
        assert kept

        await engine._check_containers()

        assert engine._stop_marks == {ID}
        assert docker_client.restart_record(OTHER_ID) == (False, None)
        assert gone.id == OTHER_ID

    @pytest.mark.parametrize("flow", ["none", "quarantined", "excluded", "maintenance"])
    async def test_quarantine_exclusion_and_maintenance_stay_authoritative(
        self, engine, docker_client, update_config, no_backoff, flow
    ):
        # The mark is ignored here, so only the gate under test can keep the container down.
        # "none" is the control: with no gate, the same container is restarted.
        update_config(lambda config: setattr(config.restart, "respect_manual_stop", False))
        container = setup_container(docker_client)
        await engine._handle_docker_event(stop_event())
        if flow == "quarantined":
            config_manager.quarantine_container("web")
        elif flow == "excluded":
            update_config(lambda config: config.containers.excluded.append("web"))
        elif flow == "maintenance":
            config_manager.enable_maintenance_mode()

        await engine._check_single_container(container)

        assert docker_client.restart_calls == (["web"] if flow == "none" else [])


@pytest.mark.asyncio
class TestSkippedRestart:
    async def test_engine_records_nothing_for_a_restart_already_in_progress(
        self, engine, docker_client, mock_notification_manager
    ):
        container, info = exited_container(exit_code=1)
        docker_client.add_container(container, info)
        docker_client.restart_error = RestartInProgressError(ID)
        engine._recovery.backoff_delays["web"] = 20
        engine._recovery.next_allowed_restart["web"] = engine._recovery._clock()
        engine._recovery.restart_wait_seen["web"] = engine._recovery._check_cycle
        engine._recovery.restart_wait_owner["web"] = ID
        restarts = container_restarts.labels(container_name="web")._value.get()

        await engine._handle_container_restart(container, info, "exited")

        assert docker_client.restart_calls == ["web"]
        assert engine._recovery.backoff_delays["web"] == 20
        assert "web" not in engine._recovery.last_restart_times
        assert config_manager.get_events() == []
        assert config_manager.get_total_restart_count("web") == 0
        mock_notification_manager.send_event_notification.assert_not_awaited()
        assert container_restarts.labels(container_name="web")._value.get() == restarts

        # The wait that was already due is back, so the next poll restarts at once instead of
        # starting a second wait
        docker_client.restart_error = None
        await engine._handle_container_restart(container, info, "exited")
        assert docker_client.restart_calls == ["web", "web"]

    async def test_skipped_first_attempt_leaves_no_backoff_entry(self, engine, docker_client):
        container, info = exited_container(exit_code=1)
        docker_client.add_container(container, info)
        docker_client.restart_error = RestartInProgressError(ID)
        engine._recovery.next_allowed_restart["web"] = engine._recovery._clock()
        engine._recovery.restart_wait_seen["web"] = engine._recovery._check_cycle
        engine._recovery.restart_wait_owner["web"] = ID

        await engine._handle_container_restart(container, info, "exited")

        assert docker_client.restart_calls == ["web"]
        assert "web" not in engine._recovery.backoff_delays

    async def test_skipped_attempt_with_no_pending_wait_leaves_none(
        self, engine, docker_client, no_backoff
    ):
        container, info = exited_container(exit_code=1)
        docker_client.add_container(container, info)
        docker_client.restart_error = RestartInProgressError(ID)

        await engine._handle_container_restart(container, info, "exited")

        assert docker_client.restart_calls == ["web"]
        assert engine._recovery.next_allowed_restart == {}

    async def test_api_restart_in_progress_returns_409(self, monkeypatch, docker_client, engine):
        monkeypatch.setattr("app.api.state.docker_client", docker_client)
        monkeypatch.setattr("app.api.state.monitoring_engine", engine)
        container = setup_container(docker_client)
        docker_client.restart_error = RestartInProgressError(container.id)

        with pytest.raises(HTTPException) as exc_info:
            await restart_container_manual(docker_client, ID)

        assert exc_info.value.status_code == 409


def sdk_container(container_id: str = ID, run: str = "run-1", *, running: bool = True) -> MagicMock:
    container = MagicMock()
    container.id = container_id
    container.name = "web"
    container.attrs = {"State": {"StartedAt": run, "Running": running}}
    return container


@pytest.fixture
def wrapper(monkeypatch) -> DockerClientWrapper:
    monkeypatch.setattr("app.docker_client.docker_client_wrapper.docker.DockerClient", MagicMock())
    return DockerClientWrapper()


class TestRestartGuard:
    def test_success_deletes_the_record(self, wrapper):
        container = sdk_container()

        assert wrapper.restart_container(container) is True

        assert wrapper.restart_record(ID) == (False, None)

    @pytest.mark.parametrize(
        "error", [docker.errors.NotFound("gone"), docker.errors.NullResource()]
    )
    def test_container_that_is_not_there_deletes_the_record(self, wrapper, error):
        container = sdk_container()
        container.restart.side_effect = error

        assert wrapper.restart_container(container) is False

        assert wrapper.restart_record(ID) == (False, None)

    @pytest.mark.parametrize("error", [docker.errors.APIError("500"), TimeoutError("slow")])
    def test_other_failures_keep_the_record_with_the_run(self, wrapper, error):
        container = sdk_container(run="run-7")
        container.restart.side_effect = error

        assert wrapper.restart_container(container) is False

        assert wrapper.restart_record(ID) == (True, "run-7")
        wrapper.restart_container(sdk_container())  # not in flight, so a retry is allowed

    @pytest.mark.parametrize("error", [docker.errors.APIError("500"), TimeoutError("slow")])
    def test_failed_restart_of_a_stopped_container_keeps_no_record(self, wrapper, error):
        container = sdk_container(running=False)
        container.restart.side_effect = error

        assert wrapper.restart_container(container) is False

        assert wrapper.restart_record(ID) == (False, None)

    def test_failed_retry_of_a_run_an_earlier_restart_stopped_keeps_the_record(self, wrapper):
        first = sdk_container()  # running: the restart stops it, then fails to start it
        first.restart.side_effect = docker.errors.APIError("500")
        wrapper.restart_container(first)
        retry = sdk_container(running=False)  # the same run, now exited
        retry.restart.side_effect = docker.errors.APIError("500")

        assert wrapper.restart_container(retry) is False

        assert wrapper.restart_record(ID) == (True, "run-1")

    def test_unreadable_run_is_recorded_as_unknown(self, wrapper):
        container = sdk_container()
        container.reload.side_effect = docker.errors.APIError("down")
        container.restart.side_effect = docker.errors.APIError("500")

        wrapper.restart_container(container)

        assert wrapper.restart_record(ID) == (True, None)

    def test_settling_and_forgetting_go_through_the_wrapper(self, wrapper):
        wrapper.restart_container(sdk_container(OTHER_ID))
        failing = sdk_container()
        failing.restart.side_effect = docker.errors.APIError("500")
        wrapper.restart_container(failing)

        wrapper.settle_restart(ID, running=True, started_at="run-1")
        assert wrapper.restart_record(ID) == (False, None)

        wrapper.restart_container(failing)
        wrapper.forget_absent_restarts({OTHER_ID})
        assert wrapper.restart_record(ID) == (False, None)

    def test_container_without_an_id_is_not_tracked(self, wrapper):
        container = sdk_container()
        container.id = None

        assert wrapper.restart_container(container) is False

    def test_concurrent_restart_of_the_same_container_is_refused(self, wrapper):
        entered, release = threading.Event(), threading.Event()
        first = sdk_container()
        first.restart.side_effect = lambda **_: (entered.set(), release.wait(5))
        worker = threading.Thread(target=wrapper.restart_container, args=(first,))
        worker.start()
        try:
            assert entered.wait(5)

            second = sdk_container()
            with pytest.raises(RestartInProgressError):
                wrapper.restart_container(second)
            second.restart.assert_not_called()

            other = sdk_container(OTHER_ID)  # another container is never blocked
            assert wrapper.restart_container(other) is True
        finally:
            release.set()
            worker.join(5)

        assert wrapper.restart_container(sdk_container()) is True  # released afterwards

    @pytest.mark.asyncio
    async def test_guard_is_released_when_the_awaiting_task_is_cancelled(self, wrapper):
        entered, release = threading.Event(), threading.Event()
        container = sdk_container()
        container.restart.side_effect = lambda **_: (entered.set(), release.wait(5))
        task = asyncio.create_task(asyncio.to_thread(wrapper.restart_container, container))
        await wait_until(entered.is_set)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        with pytest.raises(RestartInProgressError):
            wrapper.restart_container(sdk_container())  # the restart is still running
        release.set()
        await wait_until(lambda: wrapper.restart_record(ID) == (False, None))

        assert wrapper.restart_container(sdk_container()) is True

    def test_unexpected_exception_still_releases_the_guard(self, wrapper):
        container = sdk_container()
        container.restart.side_effect = KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            wrapper.restart_container(container)

        assert wrapper.restart_record(ID) == (True, "run-1")
        wrapper.restart_container(sdk_container())


class TestRestartTracker:
    def test_settle_never_deletes_an_in_flight_record(self):
        tracker = RestartTracker()
        tracker.begin(run_container())

        tracker.settle(ID, running=True, started_at="run-2")
        tracker.settle(ID, running=False, started_at="run-2")
        tracker.forget_absent({OTHER_ID})

        assert tracker.snapshot(ID) == (True, "run-1")

    def test_settle_keeps_the_record_on_the_same_run_and_drops_it_on_a_new_one(self):
        tracker = RestartTracker()
        tracker.begin(run_container())
        tracker.finish(ID, keep=True)

        tracker.settle(ID, running=False, started_at="run-1")
        assert tracker.snapshot(ID) == (True, "run-1")
        tracker.settle(ID, running=False, started_at=None)
        assert tracker.snapshot(ID) == (True, "run-1")
        tracker.settle(ID, running=False, started_at="run-2")
        assert tracker.snapshot(ID) == (False, None)

    def test_unknown_run_is_dropped_only_when_running(self):
        tracker = RestartTracker()
        tracker.begin(run_container(run=None))
        tracker.finish(ID, keep=True)

        tracker.settle(ID, running=False, started_at="run-2")
        assert tracker.snapshot(ID) == (True, None)
        tracker.settle(ID, running=True, started_at="run-2")
        assert tracker.snapshot(ID) == (False, None)

    def test_forget_absent_drops_finished_records_of_unlisted_containers(self):
        tracker = RestartTracker()
        for container_id in (ID, OTHER_ID):
            tracker.begin(run_container(container_id))
            tracker.finish(container_id, keep=True)

        tracker.forget_absent({ID})

        assert tracker.snapshot(ID)[0] is True
        assert tracker.snapshot(OTHER_ID)[0] is False

    def test_finish_of_an_unknown_container_is_harmless(self):
        RestartTracker().finish(ID, keep=True)
