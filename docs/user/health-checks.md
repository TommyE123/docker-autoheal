# Health Checks

Docker Autoheal decides whether a container needs healing based on `restart.mode`
(see [Configuration](configuration.md)):

- **`on-failure`** — restart when the container exits with a non-zero code (and hasn't
  hit its restart threshold / isn't in its cooldown period)
- **`health`** — restart when a health check reports the container unhealthy
- **`both`** (default is `on-failure`; `both` combines the two) — restart on either
  condition

A container that exits cleanly (exit code `0`) is **not** restarted by default —
`restart.respect_manual_stop` treats that as an intentional stop. This applies in every
restart mode, so a cleanly stopped container is not restarted because its custom health
check or Uptime Kuma monitor reports it down.

A **paused** container, or one that was **created** but never started, is also left alone in
every restart mode, and `restart.respect_manual_stop` does not change that. Docker reports a
paused container as `unhealthy`, and a restart would wait out the stop timeout and then
SIGKILL the frozen process. No custom check, Docker health status or Uptime Kuma DOWN status
restarts it. After an unpause, a container can still be restarted if Uptime Kuma keeps
reporting it DOWN. Cooldown, backoff and quarantine limit those restarts as for any other
container. The default backoff delays the first one by a wait, and `restart.backoff.enabled`
set to `false` removes that delay.

When a container exits with a non-zero code in `on-failure` or `both` mode and Docker has
recorded an out-of-memory kill, the restart reason, event log and notifications read, for
example, `Container exited with code 137 (OOM kill recorded by Docker)`. Docker sets that flag
when any process in the container was OOM killed since it started, so the exit itself may have
another cause. In `health` mode the failing check supplies the reason, and a stop that
`restart.respect_manual_stop` honours does not produce a restart reason.

A container stopped through Docker's API (`docker stop`, Compose, Portainer) is treated the
same way even when it exits with another code, such as `143` (SIGTERM) or `137` (SIGKILL
after the stop timeout). Docker Autoheal learns of such a stop from Docker's `stop` event.
This is a change: a container that exits `143` after `docker stop` used to be restarted. Set
`restart.respect_manual_stop` to `false` to keep restarting it. Limits:

- The stops are remembered in memory only. A stop made while Docker Autoheal was down, or
  before it started, is not replayed.
- `docker kill` and crashes are not manual stops, even with exit code `143`; they are
  restarted as before.
- A stop of a container while Docker Autoheal is restarting that same container is taken for
  Docker Autoheal's own, so the container is restarted.
- With `restart.backoff.enabled` set to `false`, a container found exited before Docker
  Autoheal has processed its stop event can be restarted. The default backoff delays the
  first restart by one check, which looks again.
- A stop that arrives while a custom health check is running is not seen until the next
  check, so a container whose check fails in that window can be restarted once.
- A stop is only misread if the container's next `start` event is lost or not yet processed
  and the container exits again first.

## Docker's native health check

If a container defines a `HEALTHCHECK` (in its Dockerfile or Compose `healthcheck:`
block), Docker Autoheal reads Docker's reported health status directly — no extra
configuration needed:

```yaml
services:
  webapp:
    image: nginx:alpine
    labels:
      autoheal: "true"
    healthcheck:
      test: ["CMD", "wget", "--quiet", "--tries=1", "--spider", "http://localhost/"]
      interval: 30s
      timeout: 10s
      retries: 3
```

The `test` command runs inside `webapp`'s own container, not inside Docker Autoheal's — make sure
whatever tool you use is actually installed in that image (`wget` here, because it ships
with `nginx:alpine`'s BusyBox base; the common `nginx:latest`/Debian image has neither
`curl` nor `wget` installed by default).

## Custom health checks

For containers without a Docker-native `HEALTHCHECK`, you can define a custom check through
the API. The web UI does not manage custom checks. For example:

```bash
curl -X POST http://localhost:3131/api/healthchecks \
  -H "Content-Type: application/json" \
  -d '{
    "container_id": "my-container",
    "check_type": "http",
    "http_endpoint": "http://localhost:8080/health",
    "http_expected_status": 200,
    "timeout_seconds": 10
  }'
```

`localhost` in the endpoint is replaced with the container's address. See the networking note
below.

Supported `check_type` values:

| Type     | Checks                                                                                              |
|----------|-----------------------------------------------------------------------------------------------------|
| `http`   | Requests `http_endpoint` and compares the response status to `http_expected_status` (default `200`) |
| `tcp`    | Attempts a TCP connection to `tcp_port` on the container                                            |
| `exec`   | Runs `exec_command` inside the container and checks its exit code                                   |
| `docker` | Defers to Docker's native health status (equivalent to not setting a custom check)                  |

HTTP checks do not follow redirects, so `http_expected_status` is compared with the status of
the configured endpoint itself (for example `302`). Only a host of exactly `localhost` or
`127.0.0.1` is replaced with the container's IP address; the rest of the URL is sent as written.
`http` and `tcp` checks connect to the container's IP address, so Autoheal must share a Docker
network with the container. A `localhost` endpoint only works when they share one: with Compose,
add the container's network to Autoheal's `networks:`. Autoheal uses an address on a shared
network, whichever network Docker lists first. An `http` endpoint with any other host is
requested as written, so it can still fail and restart the container without a shared network.
A check is skipped, not failed, when the container uses host networking (`network_mode: host`),
or when it is a `tcp` check or a `localhost` `http` check and the container shares no network
with Autoheal. A skipped check never causes a restart, backoff or quarantine, and the container
is judged by its Docker health status and exit code as if it had no custom check. That includes
a quarantined container: a skipped check counts as healthy towards its release, so a container
whose check can never reach it is not held in quarantine for good. Autoheal logs a warning with
the reason and records a `health_check_skipped` event once for the container. It records another
event if the check type or the reason changes. If the check runs or is removed,
it records another event the next time the check is skipped. That event appears in the event log
only and is never sent as a notification. Use an `exec` check or a Docker `HEALTHCHECK` instead.

An `http`, `tcp` or `exec` check is also skipped, and reported in the same way, when a Docker
error stops it from running: Docker cannot be reached, refuses the request, or no longer has the
container. The container's health is then unknown. Its Docker health status and Uptime Kuma can
still restart it, but unlike the skips above, the check does not count as healthy: it does not
count towards release from quarantine or reset the restart backoff. If Docker always refuses an
`exec` check, for example through a socket proxy, that check never restarts the container, and a
quarantined container stays there until you release it. An `exec` check still fails, rather than
being skipped, when Docker reports that the container is stopped, paused or restarting, or
answers with a server error for a container that has already exited.

When Autoheal cannot identify its own container (it runs outside Docker or talks to a remote
daemon) or itself uses host networking, it cannot tell which networks it shares, so a check uses
the container's first network address, as earlier versions did, and fails rather than being
skipped if that network is unreachable.
An `exec` check that has not finished after `timeout_seconds` is reported as failed, although
Docker cannot stop the command, so it may keep running inside the container. Until it
finishes, later checks of the same container and command fail without starting another one.

Each type must supply the fields it uses (`http_endpoint` and `http_expected_status` for `http`,
`tcp_port` for `tcp`, `exec_command` for `exec`), and `check_type` must be one of the values
above. The values must also be usable: `tcp_port` between 1 and 65535, `exec_command` a
non-empty list whose first entry (the command) is not blank, and `http_endpoint` not
empty. `POST /api/healthchecks` returns `422` for anything else, rather than accepting a check
that could never pass and would restart the container every cycle.

A check already saved in `config.json` that fails these rules (including an unknown
`check_type`, or an unusable value such as `tcp_port: 0`) is skipped with a warning when the
configuration loads, so it no longer restarts the container and does not affect other checks. It
is removed from `config.json` the next time the configuration is saved. Importing a configuration
that contains one is rejected as a whole.

A custom check runs once per monitoring cycle (`monitor.interval_seconds`), only when `restart.mode`
is `health` or `both` (not in the default `on-failure` mode). It has no retry or interval setting
of its own. One failed check marks the container unhealthy for that cycle, and
the [restart behavior](#restart-behavior-once-a-check-fails) below, in particular the backoff
wait, decides when it is actually restarted. Earlier versions accepted `interval_seconds` and
`retries` on a custom check but ignored them. They are still accepted, in `POST /api/healthchecks`,
in `config.json` and when importing a configuration, and are dropped when the configuration is
next saved.

If a custom health check is configured, it's evaluated in addition to Docker's native
health status — either one reporting unhealthy is enough to trigger a restart.

Manage custom health checks with `GET /api/healthchecks`, `GET /api/healthchecks/{id}`,
and `DELETE /api/healthchecks/{id}`.

A check is stored under the container's [stable identifier](labels.md#stable-container-identity).
A check stored under the container's name or full Docker ID, for example one added before the
container got a `monitoring.id` label or moved into Compose, still applies, and
`GET /api/healthchecks/{id}`, `DELETE /api/healthchecks/{id}` and the container details find it.
A check stored under the name is used only when no other container, running or stopped, has
that name as its stable identifier, because the check may be that container's. To rule this
out, Docker Autoheal lists all containers, but only when nothing is stored under the stable
identifier and a check is stored under a name that differs from it. If another container has
that stable identifier, the check is not applied to this container: the monitoring engine logs
a warning each cycle, the details don't show it, and `GET` and `DELETE` return `409` naming
the other container, unless a check stored under the full Docker ID applies instead. If the
check belongs to this container, add it again for this container, which stores it under this
container's stable identifier, then delete it through the other container. Setting a unique
`monitoring.id` label on the other container also resolves the ambiguity, but the check then
applies to this container and the other container no longer has it. If Docker cannot be listed,
the check is skipped in the same way, and `GET` and `DELETE` return `503` without changing
anything.

## Restart behavior once a check fails

1. **Cooldown** — if the container was restarted more recently than
   `restart.cooldown_seconds` ago, Docker Autoheal waits.
2. **Backoff** — if `restart.backoff.enabled`, Docker Autoheal waits an increasing delay
   (`initial_seconds`, then multiplied by `multiplier` on each subsequent restart of that
   container, up to `max_seconds`) before restarting. The delay goes back to
   `initial_seconds` once the container has stayed healthy for longer than the delay it
   would otherwise wait, so a container that crashes soon after each restart keeps
   escalating. The wait doesn't pause monitoring: other containers keep
   being checked, and the restart happens on the first monitoring cycle after the delay
   has passed, if the container is still unhealthy then. Because that is checked once per
   `monitor.interval_seconds`, the effective wait is rounded up to a whole interval. If the
   container is seen healthy at any check during the wait, the wait is cancelled and a later
   failure starts a new one, so a container that alternates between healthy and unhealthy on
   every check is not restarted. The same holds if the failure wasn't observed on every
   cycle, for example while the container was quarantined, during maintenance mode, or when
   the Docker connection was unavailable: the old wait is dropped and the next failure
   starts a fresh one, with the same delay, instead of restarting at once.
3. **Threshold and quarantine** — once a container has been restarted `max_restarts`
   times within `max_restarts_window_seconds`, it's **quarantined**: Docker Autoheal stops
   trying to restart it until you intervene, or until it becomes healthy on its own (see
   below).
4. **Auto-unquarantine** — on every monitoring cycle, Docker Autoheal re-checks quarantined
   containers. One that has been running and passing its health check(s) for 3
   consecutive checks of the same run, and has been up for at least 3 monitoring
   intervals, is removed from quarantine and its restart count reset. A single healthy
   snapshot isn't enough, since a crash-looping container is running between crashes,
   and Docker health `starting` doesn't count as healthy in the `health` and `both`
   modes. The check count is kept in memory, so restarting Docker Autoheal starts it again
   from zero (the container stays quarantined meanwhile). You can also un-quarantine
   manually from the UI or `POST /api/containers/{id}/unquarantine`.

## See also

- [Labels](labels.md)
- [Configuration](configuration.md)
- [Notifications](notifications.md) — get alerted on restarts and quarantines
