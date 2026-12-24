# Notifications

Docker Autoheal can send a notification whenever it restarts, quarantines, or
auto-unquarantines a container. A failed health check has no notification of its own: you are
notified of the restart or quarantine that follows it. Notifications are **disabled by
default** and delivered asynchronously (via a background queue), so a slow or unreachable
notification endpoint never blocks monitoring.

## Supported services

| Service         | Notes                                                         |
|-----------------|---------------------------------------------------------------|
| Generic webhook | JSON POST to any URL, with optional custom headers            |
| Discord         | Rich embeds                                                   |
| Slack           | Formatted blocks                                              |
| Telegram        | Via a bot token + chat ID                                     |
| ntfy            | Push notifications, self-hosted or [ntfy.sh](https://ntfy.sh) |
| Gotify          | Self-hosted push server                                       |
| Pushover        | Cross-platform push                                           |

## Setting up a notification service

From the **Notifications** tab in the web UI:

1. Toggle notifications on.
2. Add a service, choose its type, and fill in the type-specific fields (webhook URL,
   bot token, API key, etc.).
3. Use **Test** to send a sample notification from the values currently in the form,
   before saving. Nothing is saved by testing. The button is enabled once the required
   fields are filled. If the test fails, the message names the provider, the kind of
   failure and the HTTP status where there is one, for example `Discord rejected the
   request (HTTP 404)` or `could not connect to the server`. It never includes URLs,
   tokens or response bodies. The log (`docker logs docker-autoheal`) adds the service
   name and the underlying error with URLs and credentials masked as `***`.
4. Choose which event types should trigger notifications.

Or via the API:

```bash
curl -X POST http://localhost:3131/api/notifications/services \
  -H "Content-Type: application/json" \
  -d '{
    "name": "team-discord",
    "type": "discord",
    "enabled": true,
    "url": "https://discord.com/api/webhooks/..."
  }'
```

| Endpoint                                    | Purpose                                                 |
|---------------------------------------------|---------------------------------------------------------|
| `GET /api/notifications/config`             | Current notification configuration                      |
| `PUT /api/notifications/config`             | Update enabled state / event filters / services in bulk |
| `POST /api/notifications/services`          | Add a service                                           |
| `PUT /api/notifications/services/{name}`    | Update a service                                        |
| `DELETE /api/notifications/services/{name}` | Remove a service                                        |
| `POST /api/notifications/test/{name}`       | Send a test notification to a saved service             |
| `POST /api/notifications/test`              | Send a test notification from an unsaved service body   |

### ntfy authentication

ntfy services can authenticate with either a username and password (HTTP Basic) or an
optional **access token** (`access_token`, sent as `Authorization: Bearer <token>`). If
both are set, the access token is used. With neither, requests are sent unauthenticated.
Like the other service credentials, the token is stored in the config file and is never
written to the application logs. The API returns it masked (see below).

The ntfy topic may only use letters, digits, `-` and `_`, up to 64 characters (ntfy's own
rule). A topic with any other character, such as `/` or `..`, is not sent, because it could
point the request, and the credentials in it, at another path on the server.

Credentials are sent exactly as configured, so use an `https://` server URL whenever the
token (or password) crosses an untrusted network. Over plain `http://` they are sent
unencrypted.

A Gotify redirect is followed only when it is a 307 or 308 that keeps the same scheme, host, and
port, or goes from `http` to `https` on the same hostname. Any other redirect is reported as a
failure and the app token is not sent to its target, so set `server_url` to the final address.

### Masked credentials

The notification endpoints return each set credential as `********`: `url`, `password`,
`bot_token`, `access_token`, `app_token`, `user_key`, `api_token`, and every `headers` value
(header names stay visible). A password inside a `server_url`, as in
`https://user:password@host/path`, is returned as `https://user:********@host/path`, with the
rest of the URL as stored. `topic`, `username`, and `chat_id` are returned as stored. Only the
configuration export returns the stored values.

When you save or test a service, `********` keeps the stored value, so the UI can send a form
back without the real credential:

- It only does so for the saved service with the same name (for `PUT
  /api/notifications/services/{name}`, the service in the path, so a rename keeps its
  credentials), and only while the destination is unchanged: the same `type`, `url`,
  `server_url` (ignoring any user and password in it), and `Host` header (a `Host` header can
  route the request to another site behind a shared proxy). For webhook, Discord, and Slack,
  `url` is the destination, so a masked `url` is kept when the `type` and `Host` header are
  unchanged.
- Anywhere else, such as a new service, a changed destination, or a header name the stored
  service doesn't have, the request is rejected with HTTP 422 naming the field. Enter the
  credential again.
- An empty or omitted field still clears the credential, and a new value replaces it.
  `PUT /api/notifications/services/{name}` replaces the whole service, so leaving out a field
  clears it.

A real credential that is literally `********` can't be saved.

A masked password in a `server_url` is kept only if the rest of the URL is exactly as stored:
the scheme, user, host, port, path, query, and fragment. Change any of them and you must type
the password again. Typing a new password in the URL replaces it, and the service's other
masked credentials are still kept as long as the destination is unchanged.

On a public ntfy server the `topic` works like a shared secret, because anyone who knows it can
read and publish to it. It is shown as stored so you can subscribe to it. Use a reserved topic
with an access token, or your own server. A password in an ntfy `server_url` can't be combined
with an `access_token` or a username and password, so use those fields instead.

In the web UI, each stored webhook header appears as a password field showing the mask. Leave
it to keep the header, or type a new value. If you change the webhook URL or a `Host` header,
you must type the URL and every header value again, because a stored credential is never sent
to a different destination.

Services that share a name can't be updated from the UI, because masked values can't be
restored for them. Give them distinct names in the configuration file first.

## Event filtering

By default, notifications are sent for these event types:
`restart`, `quarantine`, `auto_unquarantine`, `auto_monitor`. `unquarantine` (a manual
action) is not notified by default.

`auto_monitor` is sent when a container is automatically added to monitoring because it
started with the `autoheal=true` label. An empty event filter list means "notify on every
event type", including `unquarantine`. Adjust the filter from the Notifications tab or
via `PUT /api/notifications/config`.

A saved filter list can hold a value that is never sent, such as `health_check_failed`, which
older versions offered. The Notifications tab shows it as **(never sent)**; click it to remove
it. While only such values are selected, no notifications are sent. Removing them all without
selecting another event leaves the list empty, which notifies on every event type.

## Multiple services

You can configure any number of services at once — a notification firing sends to every
enabled, non-filtered-out service.

Each service has its own queue and receives its events in order, one at a time, so a slow or
unreachable service delays only its own notifications. Services that share a name share a queue.

- A send that gets no answer times out after 30 seconds and is not retried.
- Up to 100 events are held for each service. When a service falls further behind, the oldest
  waiting event is dropped, with a warning in the log.
- Waiting events use the service's current settings. If you remove, disable or rename a service,
  its waiting events are discarded.

## See also

- [Health checks](health-checks.md) — what triggers a restart or quarantine
- [Configuration](configuration.md#alerts) — the separate, simpler webhook-only
  `alerts.webhook` setting (fires only on quarantine)
