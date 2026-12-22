# Configuration

Docker Autoheal has **no environment-variable configuration** for its behaviour. All settings live in
`/data/config.json` and can be changed through the web UI, the REST API, or by editing
the file directly (the service reloads it on restart). Sensible defaults are written to
`/data/config.json` the first time the service starts.

> The only environment variables Docker Autoheal's own code reads are `AUTOHEAL_PUBLIC_PORT` and
> `AUTOHEAL_PUBLIC_HOST`. They change only the UI URL printed in the startup logs (the host
> and published port), not any setting. (Libraries it uses may read their own variables; those
> aren't Autoheal settings.)
>
> If you've seen older documentation or blog posts referencing environment variables like
> `AUTOHEAL_INTERVAL` or `AUTOHEAL_LOG_LEVEL` — those do not exist in the current
> application. Use the web UI's **Configuration** tab or the `/api/config` endpoints
> instead.

## Changing configuration

**Via the web UI (recommended):** open `http://<host>:3131`, go to **Configuration**, and
use the Monitor Settings / Restart Policy / Filters / Observability sections. Changes save
immediately.

**Via the API:**

```bash
# Read current configuration (credentials are masked)
curl http://localhost:3131/api/config

# Update just the monitor settings
curl -X PUT http://localhost:3131/api/config/monitor \
  -H "Content-Type: application/json" \
  -d '{"interval_seconds": 15, "label_key": "autoheal", "label_value": "true", "include_all": false}'
```

**Masked credentials:** `GET /api/config`, `GET /api/status`, and the notification endpoints
return each set credential as `********`: `alerts.webhook`, `uptime_kuma.api_token`, and the
notification service credentials listed in
[Notifications](notifications.md#masked-credentials). Sending `********` back with
`PUT /api/config` keeps the stored value, as long as the destination is unchanged (the same
`uptime_kuma.server_url` for the token, the same service name and destination for a
notification service, whose `server_url` password is masked as well). Otherwise the request is
rejected with HTTP 422. A real credential that is literally `********` can't be saved. A
`PUT /api/config` body that is valid JSON but fails validation returns a 422 whose `detail` is
a single string, not a list of field errors, so the response never repeats the submitted
values.

**Export/import:** the Configuration tab has Export (downloads the current config as
JSON) and Import (uploads a JSON file to replace it) — useful for backups or moving
configuration between environments. The export is the one route that returns the stored
credentials, so keep the file private. Importing an export restores them. A file with masked
values (`********`, for example a saved `GET /api/config` response) only imports when this
instance already has the matching credential, for the same service name and destination;
otherwise the import is rejected with HTTP 422 and nothing changes. Restart counts and history
are not part of the configuration: an export doesn't include them, and an import leaves the
target's own restart state as it is. The `restart_counts` and `restart_history` keys in an
export from an older version are ignored.

**Request size limits:** the API rejects request bodies over 1 MiB with HTTP 413, and
the Import upload is limited to 2 MiB. Import accepts exactly one file; more files or any
other form field return HTTP 400.

## Configuration reference

### `monitor`

| Field              | Default    | Description                                             |
|--------------------|------------|---------------------------------------------------------|
| `interval_seconds` | `30`       | How often (in seconds) containers are checked           |
| `label_key`        | `autoheal` | Label key used to select containers for monitoring      |
| `label_value`      | `true`     | Label value that marks a container for monitoring       |
| `include_all`      | `false`    | If `true`, monitor every container regardless of labels |

### `restart`

| Field                         | Default      | Description                                                                                    |
|-------------------------------|--------------|------------------------------------------------------------------------------------------------|
| `mode`                        | `on-failure` | `on-failure` (restart on non-zero exit), `health` (restart on failing health check), or `both` |
| `cooldown_seconds`            | `60`         | Minimum time between restart attempts for the same container                                   |
| `max_restarts`                | `3`          | Restarts allowed within the window below before quarantine                                     |
| `max_restarts_window_seconds` | `600`        | Time window the restart threshold is measured over                                             |
| `respect_manual_stop`         | `true`       | Don't restart a container that exited with code 0 or was stopped through Docker's API          |
| `backoff.enabled`             | `true`       | Apply exponential backoff between restart attempts                                             |
| `backoff.initial_seconds`     | `10`         | Delay before the first backed-off restart                                                      |
| `backoff.multiplier`          | `2.0`        | Multiplier applied to the delay after each restart                                             |
| `backoff.max_seconds`         | `300`        | Upper limit on the backoff delay                                                               |

Any other `mode` value is rejected: the API and config import return HTTP 422, and a saved
`config.json` with one resets the whole `restart` section to its defaults when loaded (a
warning is logged).

### `filters`

Whitelist/blacklist containers by name pattern (glob-style, e.g. `web-*`) or by label
key/value pairs, independent of the `autoheal` label:

| Field              | Description                                                          |
|--------------------|----------------------------------------------------------------------|
| `whitelist_names`  | Only monitor containers whose name matches one of these patterns     |
| `blacklist_names`  | Never monitor containers whose name matches one of these patterns    |
| `whitelist_labels` | Only monitor containers matching at least one of these label filters |
| `blacklist_labels` | Never monitor containers matching one of these label filters         |

A label filter is a set of key/value pairs, and a container matches it only when it carries
every pair. For example, `{"tier": "prod", "team": "a"}` does not match a container labelled only
`tier=prod`.

If you edit these lists by hand, quote every name and label value: `["db*"]`, `[{"tier": "1"}]`.
When the service starts, it keeps every valid entry and logs a warning for each mistake:

- Mistakes in the name lists are handled in the same way as in
  [`containers.excluded`](#container-selection-and-restart-counts).
- An unquoted whole number, `true` or `false` as a label value is read as text, so `{"tier": 1}` is
  read as `{"tier": "1"}`.
- A label filter with any other invalid value, such as `null` or `1.5`, is skipped as a whole, and
  is removed from the file by the next save. If it was in a blacklist, containers that only it
  matched can be monitored.
- A single label filter without the list brackets, such as `{"tier": "1"}`, is read as a list of
  one.
- `null` in place of a list is treated as empty.

**The service does not start**, and leaves `config.json` unchanged, if `filters` is not an object,
if any of the four lists cannot be read, such as `"db*, web*"`, or if every entry of a whitelist is
invalid. An empty whitelist means no restriction, so the service could otherwise restart containers
you had kept out. The container log (`docker logs`) says what to correct.

These filters are applied after container selection is otherwise determined, in this order:

1. An explicit UI/API exclusion (`containers.excluded`) always wins — the container is never
   monitored.
2. An explicit UI/API selection (`containers.selected`) always wins next — the container is
   monitored regardless of `include_all`, the `autoheal` label, or these filters.
3. Otherwise, if `monitor.include_all` is `false`, the container must carry the configured
   monitoring label/value to be considered at all.
4. Only containers that reach this point are checked against the filters: blacklists (names,
   then labels) before whitelists (names, then labels).

The configured monitoring label (`monitor.label_key` / `monitor.label_value`) is not itself
an explicit selection/exclusion mechanism and does not override these filters. However,
automatic discovery of a container carrying that label adds its stable identifier to
`containers.selected`, which then acts as an explicit selection (step 2 above): it takes
precedence over the filters, and removing the label later does not remove the selection —
remove it explicitly via the UI/API. See [Labels](labels.md#include_all-mode) for the full
precedence.

### `ui`

| Field                                     | Default   | Description                                                                                              |
|-------------------------------------------|-----------|----------------------------------------------------------------------------------------------------------|
| `listen_address`                          | `0.0.0.0` | Address the web UI/API binds to                                                                          |
| `listen_port`                             | `3131`    | Port the web UI/API binds to                                                                             |
| `max_log_entries`                         | `500`     | Maximum number of events kept in the in-memory/persisted event log; applied when the next event is added |
| `allow_export_json` / `allow_import_json` | `true`    | When `false`, export / import returns `403` and the UI disables the matching control                     |

### `alerts`

| Field                  | Default  | Description                                                                                 |
|------------------------|----------|---------------------------------------------------------------------------------------------|
| `enabled`              | `true`   | Enable the legacy webhook alert (separate from the [notification system](notifications.md)) |
| `webhook`              | *(none)* | Webhook URL that receives a JSON payload when a container is quarantined                    |
| `notify_on_quarantine` | `true`   | Send the webhook alert on quarantine events                                                 |

### `observability`

| Field                | Default | Description                                                                                |
|----------------------|---------|--------------------------------------------------------------------------------------------|
| `prometheus_enabled` | `true`  | Expose the Prometheus `/metrics` endpoint                                                  |
| `metrics_port`       | `9090`  | Port the metrics server listens on                                                         |
| `log_level`          | `INFO`  | `DEBUG`, `INFO`, `WARNING`, `ERROR`, or `CRITICAL`                                         |
| `log_format`         | `json`  | `json` writes one JSON object per line; any other value, such as `text`, writes plain text |

> **Upgrading:** `log_format` used to have no effect, and logs were always plain text. It now takes
> effect, so installs on the default or a saved `json` value write JSON logs. To keep the previous
> output, send `{"log_format": "text"}` to `PUT /api/config/observability`.

### `uptime_kuma` (optional integration)

Docker Autoheal can optionally treat an [Uptime Kuma](https://github.com/louislam/uptime-kuma)
monitor's status as an additional health signal. Configure it from **Configuration →
Uptime Kuma** in the UI, or via `/api/uptime-kuma/*`:

| Field                    | Default  | Description                                                            |
|--------------------------|----------|------------------------------------------------------------------------|
| `enabled`                | `false`  | Enable the integration                                                 |
| `server_url`             | *(none)* | Uptime Kuma server URL, e.g. `http://localhost:3001`                   |
| `username` / `api_token` | *(none)* | Credentials (API key or username/password); `api_token` is masked      |
| `auto_restart_on_down`   | `true`   | Restart the mapped container when its Uptime Kuma monitor reports DOWN |

Containers are mapped to Uptime Kuma monitors automatically when you enable the
integration, or manually via **Configuration → Uptime Kuma → Mappings**. A container has
one mapping: creating a mapping for a container that already has one (via the UI or
`POST /api/uptime-kuma/mappings`) replaces it rather than adding a second.

Enabling the integration matches stopped containers as well as running ones, so a stopped
container keeps its automatic mapping. If Docker cannot be listed, or a container cannot be
inspected, enabling fails with a 503 error and changes nothing, so no existing mapping is
lost; try again once Docker responds. Because stopped containers count, a stopped replica of
a Compose service that shares a monitor with a running one makes that monitor ambiguous, so
neither is mapped: remove the stopped container or map it manually. A Docker host with no
containers still enables normally, and manual mappings are always kept.

Auto-mapping compares a monitor's name against the container name and, for Docker Compose
containers, the Compose service name — so `vpn-apps-trawl-1` matches a monitor named
`Trawl`. The comparison ignores case and treats hyphens, underscores and spaces as
equivalent, and the container name takes precedence over the Compose service name. Names
are never matched approximately: if a monitor could belong to more than one container, or
a container to more than one monitor, it is left unmapped and the reason is logged — map
it manually instead. The same applies to a scaled Compose service, whose replicas all share
one stable identifier: if they match different monitors, none of them is mapped.

A mapping identifies its monitor by name only, so give every mapped monitor a unique name
in Uptime Kuma. If several monitors share the mapped name, Docker Autoheal cannot tell
which one belongs to the container: until the name is unique again it ignores their status,
so Uptime Kuma cannot trigger a restart for that container, and logs a warning.

Review the auto-mappings after enabling the integration. A short, generic Compose service
name such as `web` or `db` can coincidentally match a monitor for an entirely unrelated
target, and `auto_restart_on_down` is on by default — so an unrelated monitor going DOWN
would restart your container. Remove any mapping you didn't expect.

## Container selection and restart counts

`containers.selected` and `containers.excluded` are managed automatically by the application
(via the UI, labels, and the monitoring engine) — you normally don't need to edit them directly.
Restart counts and the restart timestamps used for the `max_restarts_window_seconds` window are
runtime state, kept in `/data/restart_state.json` rather than in `config.json` (see
[Restart state](#restart-state)). Restart counts persist across container recreation because
they are keyed by an identifier derived from the *stable identifier*
(see [Labels](labels.md#stable-container-identity)), not Docker's own container ID. Each
replica of a scaled Compose service has its own restart count, keyed
`compose:{project}:{service}#{N}` for replica *N* (see [Labels](labels.md#scaled-compose-services)).

Enabling or disabling a container (`POST /api/containers/select`) removes it from the opposite
list under its stable identifier, name, and full or short Docker ID. An entry in
`containers.excluded` can also be a bare Compose service name, such as `web`, which excludes
every container of a service with that name in any project. Enabling a Compose container does
not remove an entry equal to its own service name, even when it is also the container's name
(`container_name: web` on service `web`), unless the entry is also its stable identifier (see
below): the request returns `409`, names the entry, and changes
nothing for any of the requested containers. The conflict is checked after the whole request is
applied, so another container in the same request that removes the entry resolves it. If no
other container should stay excluded by the entry, read the configuration with `GET /api/config`,
remove the entry from `containers.excluded`, and send the whole configuration back with
`PUT /api/config`. `PUT` replaces the configuration, and any field left out of the request body
is reset to its default. The masked credentials in the `GET` response keep their stored values
when sent back unchanged. Disabling such a container likewise leaves a matching
`containers.selected` entry in place, where it keeps applying to the service's other containers.
An entry equal to the container's own stable identifier is always removed, so enabling a plain
container named `web`, or one labelled `monitoring.id: web`, also clears a `web` entry that other
projects' `web` services match.

If you edit these lists by hand, quote every name: `["db", "123"]`. When the service starts, it
keeps every valid entry and logs a warning for each mistake:

- An unquoted whole number, such as `123`, is read as the name `"123"`.
- A single name without the list brackets, such as `"excluded": "db"`, is read as `["db"]`.
- An entry that contains a space, comma or semicolon, such as `"db, web"`, is kept as one name.
  To list two containers, use two entries. If the entry is a `monitoring.id` label that contains
  one of these, it is correct and you can ignore the warning.
- Any other invalid entry is skipped, and is removed from the file by the next save.
- `null` in place of either list is treated as empty.
- A `containers.selected` value that cannot be read as a list of names is treated as empty.

If `containers.excluded` cannot be read as a list of names, for example `{"db": true}` or
`"db, web"`, or if `containers` is not an object (`null` included), **the service does not
start**. Otherwise it could restart containers you excluded. The container log (`docker logs`) says
what to correct, and `config.json` is left unchanged. With a Docker restart policy such as
`unless-stopped`, the container keeps restarting until you correct the file.

These checks apply only if the file is valid JSON. If it isn't, for example because a name such as
`web` has no quotes, the service logs a warning and starts with default settings, **without your
exclusions and filters**, and the next save overwrites the file. Check the file before you restart
the service.

### Restart state

Restart counts and history are stored in `/data/restart_state.json`, not in `config.json`, so
recording a restart never rewrites your configuration. `GET /api/config` doesn't return them
and `PUT /api/config` and Import can't change them; the per-container count is shown by
`GET /api/containers` and in the UI. To reset a container's count and history, un-quarantine it.

Older versions kept them in `config.json` as `containers.restart_counts` and
`containers.restart_history`. They are not carried over when you upgrade: restart counts and the
rolling restart window start from zero, and the old keys are ignored and drop out of `config.json`
the next time it is saved. If `restart_state.json` is missing, Docker Autoheal recreates it empty.
If it is unreadable, Docker Autoheal logs a warning and starts with no restart history.

## See also

- [Labels](labels.md)
- [Health checks](health-checks.md)
- [Notifications](notifications.md)
- [Monitoring & metrics](monitoring-and-metrics.md)
