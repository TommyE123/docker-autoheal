# Installation

## Requirements

- Docker Engine 20.10+ to run the published image. Engine 25.0+ runs the image's 5-second start
  probe; older engines use the 30-second interval.
- Building from source needs BuildKit, the default in current Docker releases. The legacy builder
  (`DOCKER_BUILDKIT=0`) does not accept the Dockerfile's `RUN --mount`.
- Access to `/var/run/docker.sock` (or your platform's equivalent), or a daemon reachable through
  `DOCKER_HOST` (see [Docker socket proxy](#docker-socket-proxy-or-remote-daemon))
- Ports `3131` (web UI + API) and `9090` (Prometheus metrics) available on the host, or
  remapped to ports of your choosing

## Option A: Docker Compose (recommended)

```yaml
services:
  autoheal:
    image: tommye123/docker-autoheal:latest  # or ghcr.io/tommye123/docker-autoheal:latest
    container_name: docker-autoheal
    restart: unless-stopped
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock:ro
      - ./data:/data              # persists config, events, and quarantine state
    ports:
      - "3131:3131"                # Web UI + API
      - "9090:9090"                # Prometheus metrics
    labels:
      - "autoheal=false"           # keeps the monitor unselected under the default label-based
                                    # selection; see docs/user/labels.md if you enable include_all
```

The image defines its own health check, so the Compose file does not need one.

```bash
docker compose up -d
```

## Option B: `docker run`

```bash
docker run -d \
  --name docker-autoheal \
  --restart unless-stopped \
  -v /var/run/docker.sock:/var/run/docker.sock:ro \
  -v ./data:/data \
  -p 3131:3131 \
  -p 9090:9090 \
  tommye123/docker-autoheal:latest
```

Images are also published to GitHub Container Registry as
`ghcr.io/tommye123/docker-autoheal:latest`.

## Docker socket proxy or remote daemon

Mounting the socket gives Autoheal full control of the host's Docker daemon; `:ro` does not limit
API calls. Autoheal reads the standard Docker client variables, so it can talk to a
[socket proxy](https://github.com/Tecnativa/docker-socket-proxy) or a remote daemon instead:

| Variable            | Purpose                                                                        |
|---------------------|--------------------------------------------------------------------------------|
| `DOCKER_HOST`       | Daemon address, for example `tcp://socket-proxy:2375`. Unset: the local socket |
| `DOCKER_TLS_VERIFY` | Set to `1` to verify the daemon's TLS certificate                              |
| `DOCKER_CERT_PATH`  | Directory with `ca.pem`, `cert.pem` and `key.pem`                              |

A Docker CLI context is not read; only these variables are. A `DOCKER_HOST` the Docker SDK cannot
read is refused at startup, for example one with a password, and the error never repeats the
value. Use `DOCKER_TLS_VERIFY` and `DOCKER_CERT_PATH` to secure the connection instead. A user name
without a password, as in `tcp://user@host:2375`, is masked in the startup log.

A proxy must allow these API sections: container list and inspect, image inspect (`IMAGES` on
Tecnativa's proxy), events, restart and stop, and ping and version. Exec health checks also need
exec create, start and inspect. The flag names below are Tecnativa's; check your proxy's README.

A proxy narrows the API, but it is not a sandbox. Restart and stop are `POST` requests, and
Tecnativa's proxy refuses every `POST` unless `POST` is set, even with `ALLOW_RESTARTS` on, so the
example sets it. With `CONTAINERS`, `POST` also lets whoever reaches the proxy create containers,
including privileged ones, so treat this setup as root on the host. Add `EXEC: 1` only if you use
`exec` health checks, and keep the proxy on a network that nothing else shares.

This Compose file runs the proxy and Autoheal together. Autoheal reaches the proxy by its service
name on a private network, so the proxy publishes no port:

```yaml
services:
  socket-proxy:
    image: tecnativa/docker-socket-proxy:latest
    restart: unless-stopped
    environment:
      CONTAINERS: 1
      IMAGES: 1
      POST: 1
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock:ro
    networks:
      - docker-api

  autoheal:
    image: tommye123/docker-autoheal:latest
    restart: unless-stopped
    environment:
      DOCKER_HOST: tcp://socket-proxy:2375
    volumes:
      - ./data:/data
    ports:
      - "3131:3131"
      - "9090:9090"
    labels:
      - "autoheal=false"
    depends_on:
      - socket-proxy
    networks:
      - docker-api
      - default

networks:
  docker-api:
    internal: true
```

`depends_on` only orders the start. If Autoheal starts before the proxy accepts connections it
stops with a startup error, and `restart: unless-stopped` starts it again.

## Verify it's running

```bash
# Health check
curl http://localhost:3131/health

# Logs
docker logs -f docker-autoheal
```

Open `http://localhost:3131` — you should see the dashboard with a total container count
and service status.

## Persistent data

Mounting `./data:/data` persists:

- `config.json` — your monitoring, restart, alerting, and notification configuration
- `events.json` — the auto-heal event log
- `quarantine.json` — currently quarantined containers
- `maintenance.json` — maintenance mode state
- `restart_state.json` — restart counts and the restart timestamps used for quarantine
- `logs/autoheal.log` — application logs

If `/data` isn't writable, the service falls back to `./data` relative to its working
directory inside the container — but without a volume mount, that state is lost when the
container is removed.

## Shutdown

`docker stop` sends `SIGTERM`, then `SIGKILL` once the stop timeout runs out (10 seconds by
default). Docker Autoheal shuts down in two steps, one after the other:

1. The web server stops accepting connections and gives requests already in progress up to
   3 seconds to finish, then cancels the rest.
2. The service stops the Uptime Kuma monitor, then stops the monitoring and delivers queued
   notifications side by side. Two operations have a 5 second timeout of their own: waiting for
   the Docker event-reader thread to exit, and delivering the queued notifications. The delivery
   window starts as soon as the stop begins, so a notification already being sent can be cut off
   earlier than if the two ran one after the other. The thread wait is queued on the same worker
   pool as other Docker calls, so when that pool is busy it can take longer than its timeout.

That adds up to about 8 seconds, as an estimate, which normally fits in Docker's default once
startup has finished. If the stop arrives while the service is still starting, for example while
it waits on an unreachable Uptime Kuma server, the service gives startup up to 1 more second
and then cancels it, so the total can reach about 9 seconds, still an estimate and close to the
default. The log line
`Docker Autoheal stopped` marks the end of the service's cleanup, not proof that it was clean:
check the warnings logged before it for any step that failed. Notifications still queued when
the 5 seconds run out are dropped, with a warning in the log. The warning counts a notification
once for each service that had not received it; services that share a name count as one.

Some work runs in background worker threads, for example a manual container restart from the
web UI or a Docker call made by a monitoring check. Cancelling the request or the monitoring does
not stop such a thread. So that a stuck thread cannot hold the process past the stop timeout,
Docker Autoheal waits at most 0.5 seconds for those threads once the service has stopped, then
gives any thread still running 0.1 seconds more. If one is still running after that, the process
logs a warning naming it (`Forcing exit with code N; threads still running at exit: ...`),
flushes its logs and exits at once with its normal exit code, without waiting for the thread.
This adds at most 0.7 seconds to the estimates above, and only when a thread is stuck, so the
stop still fits in Docker's default: about 8.8 seconds, or about 9.8 seconds when the stop
arrives during startup. If logging the warning and flushing the logs take longer than 0.1
seconds, for example because a stuck thread holds the log lock, the process exits without
finishing them.

A thread abandoned this way is not finished. The Docker daemon carries on with a request it has
already received (checked with Docker Engine 29.9.3: a restart still completed after the client
disconnected), but Docker Autoheal no longer records the outcome, such as the restart count, the
event and the notification.

If you set a stop timeout shorter than the estimates above, for example with
`docker stop --time <seconds>` or a smaller `stop_grace_period` in Compose, the process can still
be killed before the steps finish. A larger `stop_grace_period` does not give worker threads more
time, because they are abandoned about 0.6 seconds after the service stops.

## Try it with a sample container

```bash
docker run -d \
  --name test-nginx \
  --label autoheal=true \
  -p 8081:80 \
  nginx:alpine

# Kill it and watch Docker Autoheal restart it
docker kill test-nginx
```

Check the **Events** tab in the web UI, or:

```bash
curl http://localhost:3131/api/events | jq
```

You should see a `restart` event for `test-nginx`.

## Building the image yourself

The published image (`tommye123/docker-autoheal`, also mirrored to
`ghcr.io/tommye123/docker-autoheal`) is a multi-stage build: it builds the React frontend
with Node in the first stage, then copies the build output into a Python image (the
version is whatever the `Dockerfile`'s `FROM python:X.Y-slim` line currently pins). To
build it locally:

```bash
git clone https://github.com/TommyE123/docker-autoheal.git
cd docker-autoheal
docker compose up --build -d
```

This builds the image from your checkout (the `build:` key in `docker-compose.yml`) and
starts it. To build the image without starting it, run `docker build -t docker-autoheal .`.

See [Development Setup](../developer/development-setup.md) if you want to run the
backend and frontend outside Docker.

## Next steps

- [Configuration](configuration.md) — tune monitoring interval, restart policy, and
  filters
- [Labels](labels.md) — how to enable auto-healing on your own containers
- [Usage](usage.md) — a tour of the web UI
