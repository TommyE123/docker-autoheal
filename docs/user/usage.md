# Usage

The web UI lives at `http://<host>:3131` and is the primary way to operate Docker Autoheal day to day.

## Dashboard

The landing page shows:

- Total containers, monitored containers, quarantined containers. The quarantined count
  includes entries whose container was removed; the Containers tab lists those so you can
  release them
- Service status (monitoring active, Docker connection state)
- An **Enter Maintenance Mode** / **Exit Maintenance** toggle — see
  [Maintenance mode](maintenance-mode.md)

### Installing as an app (PWA)

The web UI is a Progressive Web App, so supported browsers can install it as a standalone
app window:

- **Chrome / Edge (desktop):** click the install icon in the address bar, or use the
  browser menu → *Install Docker Autoheal*.
- **Android (Chrome):** menu → *Install app* / *Add to Home screen*.
- **iOS / iPadOS (Safari):** Share → *Add to Home Screen*.

Browsers only offer installation on a secure origin: `https://`, or `http://localhost`.
A plain `http://<host>:3131` address is usually not installable, so put Docker Autoheal behind
an HTTPS reverse proxy for remote installs.

Limitations: the app does not work offline. Only the static UI files are cached, so the
window opens without a network but shows no data. Every `/api/*` request goes straight
to the backend and is never cached, so what you see is always live container state. New
UI versions are picked up automatically; the open page reloads once the update is
installed, so unsaved form input can be lost.

## Containers tab

- Lists every container Docker knows about, with its status, health, and monitoring state
- Click a column heading to sort, and click it again to reverse the order; the list opens
  sorted by name A–Z, with missing values last
- Check/uncheck containers to enable or disable auto-healing for them, independent of
  labels
- Manually restart a container
- Un-quarantine a container
- Release a quarantine entry whose container was removed: the **Quarantine entries with no
  container** card below the table lists them, and only appears when there are some. A
  container recreated with the same identity is still quarantined until it stays healthy
  while monitored and maintenance mode is off, so release an entry only when its container is
  gone for good. A warning is shown when the entries could not be checked
- Add a [custom health check](health-checks.md) to a container

## Events tab

A running log of every decision Docker Autoheal made: restarts (success or failure),
quarantines, auto-unquarantines, and containers auto-added to monitoring because they
started with the `autoheal=true` label. The UI shows the most recent entries (up to
`ui.max_log_entries`, 500 by default). Use the **Event Type**, **Container** and
**Limit** (25, 50 or 100) dropdowns above the list to narrow it; they are applied by
the API and kept across Refresh and the automatic 5-second refresh. **Clear Filters**
resets Event Type and Container but keeps Limit. The API accepts any `limit`, but it can
never return more events than are stored, which is `ui.max_log_entries` (raise that setting to
keep more history; lowering it takes effect when the next event is added, so older stored events
remain until then):

```bash
curl "http://localhost:3131/api/events?limit=100"
```

`GET /api/events` also accepts optional filters, applied before `limit`:

| Parameter    | Meaning                                                                  |
|--------------|--------------------------------------------------------------------------|
| `limit`      | Maximum number of events to return, newest last (default 100, minimum 1) |
| `event_type` | Only events of this exact type, e.g. `restart` or `quarantine`           |
| `container`  | Only events whose container name contains this text (case-insensitive)   |

```bash
curl "http://localhost:3131/api/events?event_type=quarantine&container=web"
```

Clear the log with `DELETE /api/events` or the "Clear Events" control in the UI.

## Configuration tab

Edit monitor settings, restart policy, filters, and observability settings; export or
import the full configuration as JSON. See [Configuration](configuration.md) for what
each field does.

## Notifications tab

Add, edit, test, and delete notification services (Discord, Slack, Telegram, ntfy,
Gotify, Pushover, or a generic webhook), and choose which event types trigger a
notification. See [Notifications](notifications.md).

## REST API

Everything the UI does is backed by a REST API under `/api`. For developers, interactive,
always-current documentation is available at:

```text
http://localhost:3131/api/swagger   # Swagger UI
http://localhost:3131/api/redoc     # ReDoc
http://localhost:3131/api/openapi.json
```

The documentation used to live at `/docs`, `/redoc` and `/openapi.json`. Those paths no
longer exist and do not redirect — update any bookmarks or scripts.

A few endpoints you're likely to use directly:

| Endpoint                                 | Purpose                                                          |
|------------------------------------------|------------------------------------------------------------------|
| `GET /health`                            | Service health check (used by the container's own `HEALTHCHECK`) |
| `GET /api/status`                        | Overall system status and current config (credentials masked)    |
| `GET /api/containers`                    | List containers with monitoring/health/quarantine state          |
| `POST /api/containers/{id}/restart`      | Manually restart a container (`409` if one is in progress)       |
| `POST /api/containers/{id}/unquarantine` | Remove a container from quarantine                               |
| `GET /api/quarantine`                    | Stored quarantine keys, each with its container's name or `null` |
| `POST /api/quarantine/release`           | Release a key no container matches (body `{"key": "..."}`)       |
| `GET /api/events`                        | Recent auto-heal events                                          |
| `GET /api/config` / `PUT /api/config`    | Read/replace full configuration (credentials masked)             |

`POST /api/quarantine/release` returns `404` for a key that isn't stored and `409` while any
container, running or stopped, still matches the key; release that container with
`POST /api/containers/{id}/unquarantine` instead. It returns `503`, and releases nothing, when
a container cannot be inspected. `GET /api/quarantine` also returns `503` in that case if any
key is unmatched, as the key may belong to that container. If Docker is
unreachable or returns an error while listing the containers, both return `500`, like
`GET /api/containers`, and nothing is released.

A release clears the key's restart history and records an `unquarantine` event, as
un-quarantining a container does. It also sends a notification when
notifications are enabled and the event passes the configured filters (the default filters
exclude `unquarantine`); delivery is asynchronous. If saving the cleared history fails, the
release still succeeds and the error is logged, but the history is only cleared in memory and
returns after a restart of Autoheal until a later save succeeds. A failed save of the event is
handled the same way: the event is kept in memory and the notification is still sent.

Restart counts and history are not part of the configuration, so `GET /api/config` doesn't
return them and `PUT /api/config` can't change them. Un-quarantining a container resets them (see
[Configuration](configuration.md#restart-state)).

## See also

- [Labels](labels.md)
- [Health checks](health-checks.md)
- [Monitoring & metrics](monitoring-and-metrics.md)
- [Troubleshooting](troubleshooting.md)
