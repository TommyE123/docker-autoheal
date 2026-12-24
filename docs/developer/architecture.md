# Architecture

## Overview

Docker Autoheal is a single Python process (FastAPI + asyncio) that talks to the Docker
Engine API, plus a React single-page app served by that same process. There's no
database — all state is JSON files under `/data`.

```text
┌──────────────────────────────────────────────────────────┐
│  docker-autoheal container                                │
│                                                             │
│  ┌────────────────┐        ┌───────────────────────────┐ │
│  │ React UI        │──────▶│ FastAPI app (app/api)      │ │
│  │ (built, served   │       │  - REST endpoints           │ │
│  │  as static files)│       │  - serves the React build   │ │
│  └────────────────┘        └──────────────┬──────────────┘ │
│                                             │                │
│                              ┌──────────────▼──────────────┐│
│                              │ MonitoringEngine             ││
│                              │  (app/monitor)                ││
│                              │  - per-cycle container checks  ││
│                              │  - restarts and quarantine     ││
│                              │  - AutoDiscovery: Docker events││
│                              │  - HealthEvaluator: evaluation ││
│                              │  - RecoveryPolicy: backoff     ││
│                              │  - selection.py: filters       ││
│                              └──────┬─────────────┬──────────┘│
│                                     │             │            │
│                    ┌────────────────▼──┐   ┌──────▼──────────┐│
│                    │ DockerClientWrapper│   │ NotificationMgr  ││
│                    │ (app/docker_client)│   │ (app/notifications)││
│                    └────────┬───────────┘   └──────────────────┘│
│                              │                                   │
│                    ┌─────────▼─────────┐   ┌────────────────────┐│
│                    │ ConfigManager      │   │ UptimeKumaMonitor   ││
│                    │ (app/config)       │   │ (app/monitor,       ││
│                    │  - reads/writes    │   │  app/uptime_kuma)   ││
│                    │    /data/*.json    │   │  optional integration││
│                    └────────────────────┘   └────────────────────┘│
└──────────────────────────────┬──────────────────────────────────┘
                                │
                                ▼
                     /var/run/docker.sock
                                │
                                ▼
                        Docker Engine (host)
```

## Request/monitoring flow

1. **Startup** (`app/main.py`): connects to Docker, constructs the Uptime Kuma monitor,
   constructs the `MonitoringEngine` with that monitor as a constructor argument,
   initializes the API, optionally starts the Prometheus metrics server, starts the
   `NotificationManager`, then starts the monitoring engine and (if enabled) the Uptime
   Kuma monitor. The FastAPI server and the monitoring engine run concurrently as asyncio
   tasks.

2. **Monitoring loop** (`MonitoringEngine._monitor_loop`): every `monitor.interval_seconds`,
   lists all containers (including stopped ones) and evaluates each one:
   - `should_monitor_container`, which calls `should_monitor` in `app/monitor/selection.py`
     — applies the label filter, `include_all`, explicit selection/exclusion, and
     whitelist/blacklist filters.
   - `_evaluate_container_health`, which calls `HealthEvaluator.evaluate` in
     `app/monitor/health.py` — checks exit status, custom health checks, Docker's native
     health status, and (if enabled) the Uptime Kuma monitor's status.
   - `_handle_container_restart` — applies cooldown, backoff, and the restart threshold;
     restarts the container or quarantines it.

   The in-memory restart state (each container's last restart time, backoff delay, pending
   restart wait and healthy run, the cycle count, and the streak of healthy checks that
   releases a quarantined container) lives in `RecoveryPolicy` (`app/monitor/recovery.py`),
   which also decides when a quarantined container is stable enough to release and resets
   its backoff on release. It is synchronous and makes no Docker, configuration or
   notification calls: the engine passes in the configuration it already read and keeps the
   Docker calls, the persisted restart counts and quarantine, events, and notifications.

   In parallel, `AutoDiscovery.listen` (`app/monitor/auto_discovery.py`) subscribes to
   Docker's container `start` and `stop` events (via a background thread feeding an asyncio
   queue) so containers labelled `autoheal=true` are picked up the moment they start, without
   waiting for the next polling cycle. The startup scan and the handling of each start event
   live in the same class. The engine owns the listener task and starts and stops it, and
   handles each event: `start` goes to `AutoDiscovery`, while `stop` only marks the container
   as stopped through Docker's API. A mark is honoured (`respect_manual_stop`) when the
   container is next found exited, unless the exit is that of Autoheal's own restart, which
   `RestartTracker` (`app/docker_client/docker_client_wrapper.py`) identifies by the run's
   `StartedAt`. The same tracker refuses a second concurrent restart of one container
   (`RestartInProgressError`, `409` from the API). Marks are in memory.

3. **REST API** (`app/api/api.py`, routes in `app/api/routes/`): a FastAPI app exposing
   `/api/*` endpoints for containers, configuration, health checks, maintenance mode,
   notifications, and Uptime Kuma integration, plus the built React app,
   served with `FastAPI.frontend()` (browser navigations to client-side routes get
   `index.html`, so React Router works on refresh).

4. **Persistence** (`app/config/config_manager.py`): a `ConfigManager` singleton, guarded
   by a re-entrant lock, that owns `/data/config.json`, `/data/events.json`,
   `/data/quarantine.json`, `/data/maintenance.json`, and `/data/restart_state.json`. There is
   no database — every write goes straight to disk as JSON. A read-modify-write of the
   configuration that spans an `await` must go through `config_manager.mutate()`, whose block
   must not `await` (the lock cannot keep out other coroutines on the event loop thread);
   awaited work comes first.

   Restart counts and history are runtime state in `restart_state.json`, separate from the
   user's settings in `config.json`, so recording a restart never rewrites `config.json`, and
   `update_config()`, `mutate()`, export and import never see them. Older versions kept them
   under `containers` in `config.json`. They are not migrated: the unknown keys are ignored on
   load and drop out of `config.json` the next time it is saved, so the counts and rolling
   restart windows start empty after the first upgrade. At startup a missing
   `restart_state.json` is recreated empty by `initialize_defaults()` (logged at info level)
   and an unreadable one starts empty with a warning.

   A write that fails (full disk, read-only or wrongly permissioned `/data`) is logged and
   raised as `PersistenceError`, and the file keeps its previous contents. Maintenance
   mode, `unquarantine_container()`, `update_config()`, `update_partial_config()`,
   `mutate()`, `import_config()`, `clear_events()` and the custom health check setters then
   restore the previous in-memory state, so the failed change is not applied, and an API
   request gets a 500. A new log level is applied only after it has been saved. Restored
   state can still differ from disk if an earlier save failed and kept its change in memory
   only.
   `quarantine_container()`, `record_restart()`, `add_event()` and `clear_restart_history()`
   keep the new value in memory and raise, so a failed write cannot weaken quarantine
   protection or undo the record of a restart or release that already happened. The next
   successful save of the same file writes it out; if Autoheal restarts first, it is lost.

   The monitoring engine logs failures from those four methods and carries on. A container
   whose quarantine cannot be saved is still quarantined in memory, with the usual event,
   notification and alert. After a restart, the cooldown, event and notification still apply.
   If the health evaluator cannot save a `health_check_skipped` event, it logs the failure
   and still runs the Docker native health check.

   Auto-discovery distinguishes two cases. If saving a new selection to `config.json` fails,
   the selection is rolled back and it returns before recording the event or sending the
   notification. Nothing retries the save on a schedule; the next start event or Autoheal
   startup scan does. The container's monitoring label still applies in the meantime, so it
   is monitored unless the name or label filters reject it. If the selection is saved but the
   event cannot be written, the event stays in memory and the notification is still sent.

   The manual unquarantine route, and the release route for a quarantine key no container
   matches, clear the restart history and record the event best-effort, like the engine: if
   either save fails after the release was saved, they log the failure and still send the
   notification. The change stays in memory, and `restart_state.json` or `events.json` keeps
   its old contents until the next save.

5. **Shutdown** (`app/main.py`): on `SIGTERM`, uvicorn's signal handler runs first. It waits up
   to `UVICORN_GRACEFUL_SHUTDOWN_SECONDS` for in-flight requests, cancels the rest, and only then
   re-raises the signal, which starts `AutoHealService.stop()`. That stops the Uptime Kuma monitor,
   then the monitoring engine and the `NotificationManager` concurrently. Both stops are started
   eagerly (`asyncio.create_task(..., eager_start=True)`), engine first, so each runs up to its
   first await before anything else can run. The engine cancels its monitor-loop and
   event-listener tasks in that first step, so neither can queue a notification once the manager
   has begun draining, and cancelling `stop()` can't skip a stop before it begins. The
   budget and its limits are described in
   [Installation: Shutdown](../user/installation.md#shutdown): worker threads started with
   `asyncio.to_thread` are not stopped by cancellation. `BoundedExecutorShutdownLoop` caps the
   wait for them at `EXECUTOR_SHUTDOWN_TIMEOUT_SECONDS`, and `_exit_bounded` gives any thread
   still running `EXIT_THREAD_GRACE_SECONDS` more before it exits with `os._exit`, keeping the
   exit code and flushing the logs first.

## Stable container identity

Because container IDs (and often names) change when a container is recreated, the
monitoring engine never keys restart counts, quarantine state, or selection on the raw
Docker ID. Instead it resolves a **stable identifier** per container — see
[Labels: stable container identity](../user/labels.md#stable-container-identity) for the
resolution order. This is why a container's restart count in the UI can differ from
Docker's own `State.RestartCount`: the UI shows Docker Autoheal's own tracked count
(`restart_counts` in `restart_state.json`, keyed by recovery identifier, below; the quarantine
threshold uses the timestamps in its `restart_history` over
`max_restarts_window_seconds`), not Docker's native counter,
which resets on recreation and includes restarts from Docker's own `restart:` policy.

Recovery state (restart counts, cooldown, backoff and quarantine) is keyed by a
per-replica *recovery identifier* rather than the stable identifier itself:
`recovery_identifier()` in `app/docker_client/docker_client_wrapper.py`, used by
`MonitoringEngine.get_recovery_identifier()` and exposed by the wrapper as
`info["recovery_id"]` for the API. For a Compose container it builds
`compose:{project}:{service}#{N}` from the separate project and service labels and the
container number *N*, not from the stable identifier, because `project_service` is
ambiguous when both parts contain underscores (`:` and `#` cannot occur in a Compose
project or service name, so the key is unambiguous and cannot collide with another
service's key). It prefixes an explicit `monitoring.id` with
`monitoring.id:`, so it cannot equal any generated key. Otherwise, it is the stable
identifier. Configuration (selection, custom health checks, Uptime Kuma mappings) stays
keyed by the per-service stable identifier.

## Notifications

`MonitoringEngine`, `AutoDiscovery` (for `auto_monitor` events) and the API layer call
`notification_manager.send_event_notification()` after logging an event. The manager
(`app/notifications/notification_manager.py`) checks `notifications.enabled` and the event
filter, then queues the event, so sending never blocks the monitoring loop.

One worker task takes events off that queue and adds each one to a separate queue, or lane, for
every enabled service. It never waits for a send, so a slow or failing service delays only its
own notifications:

- **Lanes:** each lane has its own task, which sends one event at a time, in order, through the
  service type's `_send_<service>` method. Lanes are keyed by service name, so services that share
  a name share a lane. A lane and its task end when no events are left.
- **Limit:** a lane holds at most `MAX_PENDING_PER_SERVICE` events, including the one being sent.
  When it is full, the oldest waiting event is dropped with a warning.
- **Configuration changes:** the service's settings are read when an event is sent. Waiting events
  use the latest settings and are discarded if the service was removed, disabled or renamed.
- **Shutdown:** `stop()` refuses new events, then gives the worker and all lanes one shared
  `SHUTDOWN_DRAIN_TIMEOUT_SECONDS` to finish. It cancels what is left and logs how many
  notifications were dropped, counting an event once for each lane that still held it.

## Frontend

The frontend is a separate React app (`frontend/`) built with Vite and served as static
files by the FastAPI app in production — see [Frontend Development](frontend.md) and
[Project Structure](project-structure.md).
