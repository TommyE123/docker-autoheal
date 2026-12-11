"""
Main entry point for Docker Autoheal
"""

import asyncio
import contextlib
import logging
import os
import signal
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn

import uvicorn
from prometheus_client import start_http_server

from app.api.api import app, init_api
from app.config.config_manager import AutoHealConfig, config_manager
from app.docker_client.docker_client_wrapper import DockerClientWrapper
from app.monitor.monitoring_engine import MonitoringEngine
from app.monitor.uptime_kuma_monitor import UptimeKumaMonitor
from app.notifications.notification_manager import notification_manager
from app.utils.log_format import TEXT_FORMAT, apply_log_format
from app.utils.log_level import apply_log_level

if TYPE_CHECKING:
    from types import FrameType
    from wsgiref.simple_server import WSGIServer

# Ensure /data/logs directory exists
LOG_DIR = Path("/data/logs")
try:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
except Exception:
    # Fallback to ./data/logs if /data is not writable
    LOG_DIR = Path("./data/logs")
    LOG_DIR.mkdir(parents=True, exist_ok=True)

LOG_FILE = LOG_DIR / "autoheal.log"
LOG_FILE_MAX_BYTES = 10 * 1024 * 1024
LOG_FILE_BACKUP_COUNT = 3

# Configure logging (will be updated with config)
logging.basicConfig(
    level=logging.INFO,  # Default, will be updated
    format=TEXT_FORMAT,
    handlers=[
        logging.StreamHandler(sys.stdout),
        RotatingFileHandler(
            str(LOG_FILE), maxBytes=LOG_FILE_MAX_BYTES, backupCount=LOG_FILE_BACKUP_COUNT
        ),
    ],
)

logger = logging.getLogger(__name__)
logger.info("Logging to: %s", LOG_FILE)

# How long a stop waits for a startup in progress before cancelling it. It is short because
# the cancelled startup cleans up after itself (up to ~5s more) and the stop only begins after
# uvicorn's graceful shutdown below, so a longer wait pushes the total past Docker's default
# 10 second stop timeout. Cancelling is safe: `start()` tears down whatever it created.
STARTUP_STOP_GRACE_SECONDS = 1.0

# How long uvicorn waits for in-flight API requests on shutdown before cancelling them. On
# SIGTERM uvicorn closes its listeners, sleeps 0.1s, waits up to this long for in-flight
# requests, then re-raises SIGTERM, so `AutoHealService.stop()` runs strictly afterwards and
# the durations add up: 0.1s + this + the service stop (the event-reader thread wait and the
# notification drain overlap, each with its own 5s timeout, and a busy worker pool can delay the
# thread wait) has to fit inside Docker's default 10 second stop timeout. That is an estimate,
# not a guarantee. A stop that arrives during startup adds up to STARTUP_STOP_GRACE_SECONDS
# more (about 9s in total). Stuck worker threads add EXECUTOR_SHUTDOWN_TIMEOUT_SECONDS and
# EXIT_THREAD_GRACE_SECONDS at the very end, after which `_exit_bounded` abandons them (about
# 9.7s in total, or 9.8s if its diagnostics use all of EXIT_DIAGNOSTICS_TIMEOUT_SECONDS).
UVICORN_GRACEFUL_SHUTDOWN_SECONDS = 3  # uvicorn types this setting as an int


# How long the event loop waits for its default executor (`asyncio.to_thread` workers) at exit.
# `asyncio.run()` otherwise waits up to 300s, and the interpreter joins non-daemon executor
# threads at exit anyway, so a worker stuck in a Docker call would keep the process alive past
# Docker's stop timeout. Whatever is still running after this is abandoned by `_exit_bounded`,
# which adds this bound to the worst-case shutdown estimate above.
EXECUTOR_SHUTDOWN_TIMEOUT_SECONDS = 0.5

# Threads that were told to stop (idle AnyIO workers started by Starlette) may not have ended yet
# when `asyncio.run()` returns. `_exit_bounded` gives them this long, shared, before it treats
# them as stuck.
EXIT_THREAD_GRACE_SECONDS = 0.1

# How long the forced exit gives its own diagnostics (the warning, `logging.shutdown()` and the
# stream flushes). Those take log-handler locks that a stuck thread may hold, so they must not be
# able to keep the process from reaching `os._exit`: a timer exits without them after this long.
EXIT_DIAGNOSTICS_TIMEOUT_SECONDS = 0.1


class BoundedExecutorShutdownLoop(asyncio.SelectorEventLoop):
    """Event loop whose default executor shutdown waits at most the bound above.

    `asyncio.Runner.close()` calls `shutdown_default_executor()` with a 300s timeout, so the
    cap has to be applied on the loop itself.
    """

    # The signature must match the stdlib method that `asyncio.Runner` calls.
    async def shutdown_default_executor(self, timeout: float | None = None) -> None:  # noqa: ASYNC109
        bound = EXECUTOR_SHUTDOWN_TIMEOUT_SECONDS
        await super().shutdown_default_executor(bound if timeout is None else min(timeout, bound))


def _exit_bounded(exit_code: int) -> NoReturn:
    """Exit with `exit_code`, without waiting for non-daemon threads that are still running.

    A normal `sys.exit` is used unless threads outlived the loop's bounded executor shutdown.
    Those would block interpreter exit, so log them, flush, and exit immediately; if the
    diagnostics themselves block, a timer exits without them. Docker's restart is not cancelled
    by us dropping the connection, but its outcome is no longer recorded here.
    """
    candidates = [
        thread
        for thread in threading.enumerate()
        if thread is not threading.main_thread() and not thread.daemon and thread.is_alive()
    ]
    deadline = time.monotonic() + EXIT_THREAD_GRACE_SECONDS
    for thread in candidates:
        thread.join(max(0.0, deadline - time.monotonic()))
    stuck = sorted(thread.name for thread in candidates if thread.is_alive())
    if stuck:
        watchdog = threading.Timer(EXIT_DIAGNOSTICS_TIMEOUT_SECONDS, os._exit, (exit_code,))
        watchdog.daemon = True
        watchdog.start()
        # Nothing the diagnostics raise (a handler error, a second Ctrl-C) may stop the exit.
        with contextlib.suppress(BaseException):
            logger.warning(
                "Forcing exit with code %s; threads still running at exit: %s",
                exit_code,
                ", ".join(stuck),
            )
            logging.shutdown()
            for stream in (sys.stdout, sys.stderr):
                with contextlib.suppress(Exception):  # a broken stream must not stop the exit
                    stream.flush()
        watchdog.cancel()
        os._exit(exit_code)
    sys.exit(exit_code)


class CancelledErrorFilter(logging.Filter):
    """Filter to suppress CancelledError from uvicorn.error logs during shutdown"""

    def filter(self, record: logging.LogRecord) -> bool:
        # Suppress CancelledError tracebacks from uvicorn (these are expected during shutdown)
        return not (record.name == "uvicorn.error" and "CancelledError" in record.getMessage())


def update_log_level(level_name: str) -> None:
    """Update logging level for all loggers"""
    apply_log_level(level_name)

    # Add filter to suppress CancelledError tracebacks
    logging.getLogger("uvicorn.error").addFilter(CancelledErrorFilter())

    logger.info("Log level set to: %s", level_name)


class AutoHealService:
    """Main service orchestrator"""

    def __init__(self) -> None:
        self.docker_client: DockerClientWrapper | None = None
        self.monitoring_engine: MonitoringEngine | None = None
        self.notification_manager = notification_manager
        self.uptime_kuma_monitor: UptimeKumaMonitor | None = None
        self.metrics_server: WSGIServer | None = None
        self.running = False
        self._stop_event = asyncio.Event()
        self._stop_lock = asyncio.Lock()
        self._stopped = False
        self._start_task: asyncio.Task[None] | None = None
        self._startup_cancelled = False

    async def start(self) -> None:
        """Start Docker Autoheal"""
        try:
            logger.info("Starting Docker Autoheal v%s", app.version)

            # Load configuration
            config = config_manager.get_config()

            # Set log level from config
            update_log_level(config.observability.log_level)
            apply_log_format(config.observability.log_format)

            logger.info(
                "Configuration loaded: monitoring interval=%ss",
                config.monitor.interval_seconds,
            )

            # Initialize Docker client
            logger.info("Connecting to Docker daemon...")
            self.docker_client = DockerClientWrapper()
            logger.info("Docker client connected successfully")

            # Initialize Uptime-Kuma monitor (independent service that provides status).
            # Built before the engine, which takes it as a dependency; started further down.
            logger.info("Initializing Uptime-Kuma monitor...")
            self.uptime_kuma_monitor = UptimeKumaMonitor()

            # Initialize monitoring engine
            logger.info("Initializing monitoring engine...")
            self.monitoring_engine = MonitoringEngine(
                self.docker_client, uptime_kuma_monitor=self.uptime_kuma_monitor
            )

            # Initialize API
            init_api(self.docker_client, self.monitoring_engine)

            # Start Prometheus metrics server if enabled
            if config.observability.prometheus_enabled:
                logger.info(
                    "Starting Prometheus metrics server on port %s",
                    config.observability.metrics_port,
                )
                # start_http_server returns (server, thread); keep the server so stop() can close it
                self.metrics_server = start_http_server(config.observability.metrics_port)[0]

            # Start notification manager
            logger.info("Starting notification manager...")
            await self.notification_manager.start()
            if config.notifications.enabled:
                logger.info(
                    "Notifications enabled with %s service(s)",
                    len(config.notifications.services),
                )

            # Start monitoring engine
            logger.info("Starting monitoring engine...")
            await self.monitoring_engine.start()

            # Start Uptime-Kuma monitor
            logger.info("Uptime-Kuma enabled status: %s", config.uptime_kuma.enabled)
            if config.uptime_kuma.enabled:
                logger.info("Starting Uptime-Kuma monitor...")
                try:
                    await self.uptime_kuma_monitor.start()
                except Exception as e:
                    logger.warning("Uptime-Kuma failed to start: %s", e)

            self.running = True
            logger.info("Docker Autoheal started successfully")
            ui_url = get_ui_url(config)
            public_port = get_public_port()
            if ui_url:
                logger.info("Web UI available at %s", ui_url)
                logger.info("API documentation available at %s/api/swagger", ui_url)
            elif public_port:
                container_port = config.ui.listen_port
                logger.info(
                    "Web UI published on host port %s (container port %s)",
                    public_port,
                    container_port,
                )
                logger.info(
                    "API documentation published on host port %s at /api/swagger (container port %s)",
                    public_port,
                    container_port,
                )
            else:
                listen = f"{config.ui.listen_address}:{config.ui.listen_port}"
                logger.info("Web UI listening on %s", listen)
                logger.info("API documentation listening on %s/api/swagger", listen)

        except (Exception, asyncio.CancelledError) as e:
            # CancelledError is a BaseException; clean up on cancellation too, then re-raise.
            logger.exception("Failed to start service: %s", e)
            await self._abort_startup()
            raise

    def _close_metrics_server(self) -> None:
        """Shut down the metrics server, closing the socket even if shutdown() fails"""
        if not self.metrics_server:
            return
        # Separate attempts so a failed shutdown() still closes the socket.
        for close_step in (
            self.metrics_server.shutdown,
            self.metrics_server.server_close,
        ):
            try:
                close_step()
            except Exception as e:
                logger.warning("Error stopping metrics server: %s", e, exc_info=True)
        self.metrics_server = None

    async def stop(self) -> None:
        """
        Stop Docker Autoheal

        Safe to call concurrently (the signal handler and ``run()`` both do): later callers
        wait for the first shutdown to finish, then return without repeating it.
        """
        # Set before taking the lock so `run()` wakes even while another stop is in progress
        self._request_stop()
        await self._cancel_slow_startup()

        async with self._stop_lock:
            if self._stopped:
                return
            await self._shutdown()

    async def _cancel_slow_startup(self) -> None:
        """Give a startup in progress a short grace period, then cancel it"""
        startup = self._start_task
        # Cancel once only: a second signal must not interrupt the cleanup the first one started
        if startup is None or startup.done():
            return
        done, _ = await asyncio.wait({startup}, timeout=STARTUP_STOP_GRACE_SECONDS)
        # Checked after the wait: another stop may have cancelled the startup in the meantime
        if not done and not self._startup_cancelled:
            logger.warning(
                "Startup still running %ss after a stop request, cancelling it",
                STARTUP_STOP_GRACE_SECONDS,
            )
            self._startup_cancelled = True
            startup.cancel()

    async def _abort_startup(self) -> None:
        """Clean up after a failed start; the caller of `run()` already holds the stop lock"""
        self._request_stop()
        if not self._stopped:
            await self._shutdown()

    def _request_stop(self) -> None:
        """Mark the service as stopping and wake `run()`"""
        self.running = False
        self._stop_event.set()

    async def _shutdown(self) -> None:
        """Stop the components and release the Docker client and metrics server"""
        logger.info("Stopping Docker Autoheal...")

        # Stop components gracefully with error handling. The Docker client is
        # closed in `finally` so a cancellation (not an Exception) during an
        # earlier step cannot skip it.
        try:
            # The other components are stopped even if this one is cancelled; the
            # cancellation then propagates
            try:
                if self.uptime_kuma_monitor:
                    try:
                        await self.uptime_kuma_monitor.stop()
                    except Exception as e:
                        logger.warning("Error stopping Uptime-Kuma monitor: %s", e, exc_info=True)
            finally:
                await self._stop_engine_and_notifications()
        finally:
            self._stopped = True
            self._close_metrics_server()
            if self.docker_client:
                try:
                    self.docker_client.close()
                except Exception as e:
                    logger.warning("Error closing Docker client: %s", e, exc_info=True)

        logger.info("Docker Autoheal stopped")

    async def _stop_engine_and_notifications(self) -> None:
        """Stop the monitoring engine and the notification manager together"""
        interrupted: BaseException | None = None
        # The engine and the notification manager stop concurrently, so the engine's
        # event-reader join (up to 5s) and the notification drain (up to 5s) overlap rather
        # than add up. The drain therefore starts with the engine's stop instead of after it,
        # so a send already in flight can be cut off earlier than if the stops ran in
        # sequence. What stopping the producers guarantees is that no new notification is
        # queued once the drain starts: they are the engine's monitor-loop and event-listener
        # tasks (on SIGTERM, uvicorn has already finished or cancelled the API requests that
        # also send one). Each stop starts eagerly, so it runs up to its first await before
        # anything else can run: `MonitoringEngine.stop()` cancels both producer tasks there,
        # before the notification manager's stop shuts its queue down, and a cancellation of
        # this coroutine cannot skip either stop before it begins. Keep the engine first. The
        # event-reader thread joined afterwards only hands events to the cancelled listener.
        steps: list[tuple[str, asyncio.Task[None]]] = []
        if self.monitoring_engine:
            engine_stop = asyncio.create_task(self.monitoring_engine.stop(), eager_start=True)
            steps.append(("monitoring engine", engine_stop))
        notification_stop = asyncio.create_task(self.notification_manager.stop(), eager_start=True)
        steps.append(("notification manager", notification_stop))
        results = await asyncio.gather(*(task for _, task in steps), return_exceptions=True)

        # Log every failed step, then re-raise a cancellation (a BaseException) so it still
        # propagates
        for (name, _), result in zip(steps, results, strict=True):
            if isinstance(result, Exception):
                logger.warning("Error stopping %s: %s", name, result, exc_info=result)
            elif isinstance(result, BaseException) and interrupted is None:
                interrupted = result
        if interrupted is not None:
            raise interrupted

    async def run(self) -> None:
        """Run the service (blocking)"""
        # Startup holds the stop lock so a stop requested meanwhile (e.g. SIGTERM) waits for it
        # to finish and then tears down everything it started; one requested before this point
        # skips startup. A startup that outlasts the grace period is cancelled by `stop()`;
        # `start()` cleans up after itself on cancellation.
        async with self._stop_lock:
            if not self._stop_event.is_set():
                self._start_task = asyncio.create_task(self.start(), name="autoheal-startup")
                try:
                    await self._start_task
                except asyncio.CancelledError:
                    # Re-raise unless only the startup task was cancelled, by `stop()`
                    current = asyncio.current_task()
                    if not self._startup_cancelled or (current and current.cancelling()):
                        raise
                finally:
                    self._start_task = None

        # Keep running until stopped
        try:
            await self._stop_event.wait()
        finally:
            await self.stop()


# Global service instance
service: AutoHealService | None = None

# Strong references to in-flight shutdown tasks, so the event loop can't garbage collect them
_shutdown_tasks: set[asyncio.Task] = set()


def get_public_port() -> str | None:
    """Return the host port the UI is published on (``AUTOHEAL_PUBLIC_PORT``), if supplied."""
    return os.environ.get("AUTOHEAL_PUBLIC_PORT", "").strip() or None


def get_ui_url(config: AutoHealConfig) -> str | None:
    """
    Build the user-facing URL for the startup messages, or None if no host was supplied.

    Display only: the server still binds to ``config.ui.listen_address`` and
    ``config.ui.listen_port``. A bind address such as 0.0.0.0 is not a URL a user can open,
    and the application cannot know which address other machines reach the host at, so a
    URL is only built when ``AUTOHEAL_PUBLIC_HOST`` is set. The port is the published one
    (``AUTOHEAL_PUBLIC_PORT``), falling back to the listen port when unset or empty.
    """
    host = os.environ.get("AUTOHEAL_PUBLIC_HOST", "").strip()
    if not host:
        return None
    return f"http://{host}:{get_public_port() or config.ui.listen_port}"


def signal_handler(signum: int, _frame: FrameType | None) -> None:
    """Handle shutdown signals"""
    logger.info("Received signal %s, initiating shutdown...", signum)
    if service:
        task = asyncio.create_task(service.stop(), name="autoheal-shutdown")
        _shutdown_tasks.add(task)
        task.add_done_callback(_shutdown_tasks.discard)


async def run_api_server() -> None:
    """Run FastAPI server"""
    config = config_manager.get_config()

    # Disable all uvicorn access logs completely
    uvicorn_config = uvicorn.Config(
        app,
        host=config.ui.listen_address,
        port=config.ui.listen_port,
        log_level="warning",  # Set to warning to suppress info logs
        access_log=False,  # Completely disable access logs
        log_config=None,  # Use default logging config
        timeout_graceful_shutdown=UVICORN_GRACEFUL_SHUTDOWN_SECONDS,
    )

    server = uvicorn.Server(uvicorn_config)
    try:
        await server.serve()
    except SystemExit as e:
        # uvicorn calls sys.exit() on bind or startup failure. Surface it as an ordinary
        # error so the supervising TaskGroup cancels the service and logs it once.
        msg = f"API server exited during startup (code {e.code})"
        raise RuntimeError(msg) from e


async def main() -> int:
    """
    Main entry point; returns the process exit code.

    The service and the API server are supervised together: if either fails, the other is
    cancelled and the failure is reported as a non-zero exit code, so a crashed monitoring
    service can't leave the API running while nothing is being healed, and Docker's restart
    policy gets a chance to act.
    """
    # Deliberate: the module-level signal handler reads ``service`` to stop it.
    global service  # noqa: PLW0603

    # Register signal handlers
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    # Create service instance
    service = AutoHealService()
    exit_code = 0

    # Start service and API server concurrently
    try:
        async with asyncio.TaskGroup() as group:
            group.create_task(service.run(), name="autoheal-service")
            group.create_task(run_api_server(), name="api-server")
    except KeyboardInterrupt:
        logger.info("Received keyboard interrupt")
    except asyncio.CancelledError:
        logger.info("Application cancelled, shutting down gracefully")
    except ExceptionGroup as group_error:
        # TaskGroup wraps task failures; log each one so the real cause is in the message
        for error in group_error.exceptions:
            logger.error("Service error: %s", error, exc_info=error)
        exit_code = 1
    finally:
        if service and service.running:
            await service.stop()
    return exit_code


if __name__ == "__main__":
    # Run the service
    _exit_bounded(asyncio.run(main(), loop_factory=BoundedExecutorShutdownLoop))
