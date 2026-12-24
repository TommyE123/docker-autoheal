"""
Seeded random operations against the real monitoring engine, checking after every step that no
restart, quarantine or release breaks a safety rule.

The model records only what a user did and what the engine was seen to do. A failure shows the
seed and the operations so far; the same seed always replays the same operations.
"""

import asyncio
import itertools
import random
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any, override

import pytest

from app.config import config_manager as config_module
from app.monitor.monitoring_engine import MonitoringEngine
from app.tests.unit.conftest import FakeDockerClient, make_container

INTERVAL, COOLDOWN, WINDOW, MAX_RESTARTS = 10, 30, 300, 2
BACKOFF_INITIAL, BACKOFF_MAX = 5, 20
SEEDS, STEPS = (6, 7, 25, 89), 400  # Few, as mutation testing reruns them often

OPERATIONS = {  # and how often each is picked
    "cycle": 60,
    "cycle while listing fails": 2,
    "cycle while restarts fail": 3,
    "cycle while in maintenance": 3,
    "cycle while excluding": 5,
    "advance clock": 2,
    "crash": 4,
    "user stop": 3,
    "start": 8,
    "healthy": 8,
    "unhealthy": 6,
    "pause or unpause": 3,
    "recreate": 1,
    "quarantine": 1,
    "unquarantine": 1,
}


class Simulation(FakeDockerClient):
    """A Docker with three containers, two sharing a ``monitoring.id``, and the engine on it."""

    def __init__(self, seed, config_manager, caplog):
        super().__init__()
        self.rng = random.Random(seed)  # noqa: S311 - repeatable, not security
        self.config = config_manager
        self.caplog = caplog
        self.now = datetime(2026, 1, 1, tzinfo=UTC)
        self.log = [f"seed {seed}"]
        self.problems = []
        self.seen = Counter()
        self.engine = MonitoringEngine(self)
        self.engine._recovery._clock = lambda: self.now
        self.time = lambda: datetime.timestamp(self.now)  # The configuration's ``time.time``
        self.ids = (f"{number:064x}" for number in itertools.count(1))
        self.excluded = None
        self.user_stopped = set()
        self.restart_times = defaultdict(list)  # by recovery ID, since its last release
        self.last_restart = {}
        self.healthy_cycles = Counter()  # by container ID and StartedAt, consecutive
        for name, stable_id in (("web", None), ("replica-1", "shared"), ("replica-2", "shared")):
            self.run(self.create(name, stable_id))

    # -- Docker -------------------------------------------------------------

    def create(self, name, stable_id):
        health = {"status": "healthy"}
        container, info = make_container(
            name, container_id=next(self.ids), status="created", stable_id=stable_id, health=health
        )
        self.add_container(container, info)
        return container

    def status(self, container):
        return self._info[container.id]["state"]["Status"]

    def set_status(self, container, status, exit_code=0):
        self._info[container.id]["state"].update(Status=status, ExitCode=exit_code)

    def run(self, container):
        self._info[container.id]["started_at"] = self.now.isoformat()
        self.set_status(container, "running")
        self.user_stopped.discard(container.id)

    @override
    def list_containers(self, all_containers=False, *, raise_errors=False) -> list[Any]:
        # The real wrapper returns an empty list when the Docker call fails
        return [] if "listing fails" in self.operation else list(self._containers)

    @override
    def restart_container(self, container, timeout=10):
        self.check_restart(container)
        if "restarts fail" not in self.operation:
            self.run(container)
            return True
        if self.status(container) == "running":
            self.set_status(container, "exited", exit_code=137)
        return False

    # -- operations ---------------------------------------------------------

    async def step(self):
        self.now += timedelta(seconds=1)  # So that no two runs share a StartedAt
        self.operation = self.rng.choices(list(OPERATIONS), list(OPERATIONS.values()))[0]
        container = self.rng.choice(self._containers)
        self.log.append(f"{self.operation} ({container.name})")
        if "cycle" in self.operation:
            await self.cycle(container)
        else:
            await self.change(container)
        self.check_state()
        # The engine logs an unexpected exception and carries on
        self.problems += [repr(r.exc_info[1]) for r in self.caplog.records if r.exc_info]
        self.caplog.clear()
        assert not self.problems, "\n".join([*self.problems, "after:", *self.log])

    async def change(self, container):
        info, status = self._info[container.id], self.status(container)
        recovery_id = info["recovery_id"]
        event = {"Action": self.operation.removeprefix("user "), "Actor": {"ID": container.id}}
        match self.operation:
            case "advance clock":
                self.now += timedelta(seconds=self.rng.randrange(WINDOW))
            case "crash" if status == "running":
                self.set_status(container, "exited", exit_code=1)
            case "user stop" if status == "running":
                self.set_status(container, "exited", exit_code=143)
                self.user_stopped.add(container.id)
                await self.engine._handle_docker_event(event)
            case "start" if status != "paused":  # Of a running container: a user's restart
                self.run(container)
                await self.engine._handle_docker_event(event)
            case "healthy" | "unhealthy":
                info["health"]["status"] = self.operation
            case "pause or unpause" if status in ("running", "paused"):
                self.set_status(container, "paused" if status == "running" else "running")
            case "recreate":
                self.remove_container(container)
                self.create(container.name, info["labels"].get("monitoring.id"))
            case "quarantine":
                self.config.quarantine_container(recovery_id)
            case "unquarantine":  # What the API's release does
                self.config.unquarantine_container(recovery_id)
                self.config.clear_restart_history(recovery_id)
                self.restart_times[recovery_id].clear()

    async def cycle(self, chosen):
        self.now += timedelta(seconds=INTERVAL)
        self.config._maintenance_mode = maintenance = "maintenance" in self.operation
        self.excluded = chosen.name if "excluding" in self.operation else None
        self.config._config.containers.excluded = [self.excluded] if self.excluded else []
        listing_fails = "listing fails" in self.operation
        quarantined = self.config.get_quarantined_containers()
        for container in self._containers:
            info, status = self._info[container.id], self.status(container)
            healthy = status == "running" and info["health"]["status"] == "healthy"
            checked = not (maintenance or listing_fails or container.name == self.excluded)
            run = container.id, info["started_at"]
            count = self.healthy_cycles[run] if info["recovery_id"] in quarantined else 0
            self.healthy_cycles[run] = count + 1 if healthy and checked else 0
        await self.engine._check_containers()
        if maintenance and quarantined != self.config.get_quarantined_containers():
            self.problems.append("maintenance changed the quarantine")
        owners = set(self.engine._recovery.restart_wait_owner.values())
        if not listing_fails and not owners <= {container.id for container in self._containers}:
            self.problems.append("a restart wait belongs to a container that is gone")

    # -- rules: problems are collected, because the engine catches exceptions --

    def in_cooldown(self, recovery_id):
        last = self.last_restart.get(recovery_id, datetime.min.replace(tzinfo=UTC))
        return self.now - last < timedelta(seconds=COOLDOWN)

    def restarts_in_window(self, recovery_id):
        start = self.now - timedelta(seconds=WINDOW)
        return sum(time > start for time in self.restart_times[recovery_id])

    def check_restart(self, container):
        recovery_id, status = self._info[container.id]["recovery_id"], self.status(container)
        rules = {
            "excluded": container.name == self.excluded,
            "in maintenance": self.config.is_maintenance_mode(),
            status: status in ("paused", "created"),
            "quarantined": self.config.is_quarantined(recovery_id),
            "stopped by the user": container.id in self.user_stopped,
            "in its cooldown": self.in_cooldown(recovery_id),
            "at the restart limit": self.restarts_in_window(recovery_id) >= MAX_RESTARTS,
        }
        self.problems += [f"restarted {container.name} while {why}" for why in rules if rules[why]]
        self.restart_times[recovery_id].append(self.now)
        self.last_restart[recovery_id] = self.now

    async def notified(self, event):  # Called at the moment of the restart or release
        info = self._info[event.container_id]
        recovery_id = info["recovery_id"]
        self.seen[event.event_type] += 1
        if event.event_type == "quarantine":
            if self.in_cooldown(recovery_id):
                self.problems.append(f"quarantined {recovery_id} in its cooldown")
            if (count := self.restarts_in_window(recovery_id)) != MAX_RESTARTS:
                self.problems.append(f"quarantined {recovery_id} after {count} restarts")
        elif event.event_type == "auto_unquarantine":
            self.restart_times[recovery_id].clear()
            if (count := self.healthy_cycles[event.container_id, info["started_at"]]) < 3:
                self.problems.append(f"released {recovery_id} after {count} healthy cycles")

    def check_state(self):
        recovery = self.engine._recovery
        waits = recovery.next_allowed_restart.keys()
        if not waits == recovery.restart_wait_owner.keys() == recovery.restart_wait_seen.keys():
            self.problems.append("the restart wait records disagree")
        for delay in recovery.backoff_delays.values():
            if not BACKOFF_INITIAL <= delay <= BACKOFF_MAX:
                self.problems.append(f"backoff out of range: {delay}")


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", SEEDS)
async def test_random_operations_break_no_recovery_rule(
    seed, isolated_config_manager, mock_notification_manager, monkeypatch, caplog
):
    manager = isolated_config_manager
    for save in ("restart_state", "config", "events", "quarantine"):
        monkeypatch.setitem(vars(manager), f"_save_{save}", lambda: None)
    config = manager._config
    config.monitor.interval_seconds = INTERVAL
    config.restart.mode = "both"
    config.restart.cooldown_seconds = COOLDOWN
    config.restart.max_restarts = MAX_RESTARTS
    config.restart.max_restarts_window_seconds = WINDOW
    config.restart.backoff.initial_seconds = BACKOFF_INITIAL
    config.restart.backoff.max_seconds = BACKOFF_MAX

    async def run_inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    sim = Simulation(seed, manager, caplog)
    monkeypatch.setattr(asyncio, "to_thread", run_inline)
    monkeypatch.setattr(config_module, "time", sim)
    monkeypatch.setitem(vars(mock_notification_manager), "send_event_notification", sim.notified)
    for _ in range(STEPS):
        await sim.step()

    # Without all three, the checks above would prove little
    assert set(sim.seen) >= {"restart", "quarantine", "auto_unquarantine"}, sim.seen
