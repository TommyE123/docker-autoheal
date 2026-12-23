"""
Notification Manager - Handles sending notifications to various services
Supports: Webhook, Discord, Slack, Telegram, Ntfy, Gotify, Pushover
"""

import asyncio
import html
import logging
import re
from collections import deque
from contextlib import AbstractAsyncContextManager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol
from urllib.parse import urlsplit

import aiohttp

from app.config.config_manager import AutoHealEvent, NotificationService, config_manager

logger = logging.getLogger(__name__)

# Only 2xx responses confirm delivery; redirects are not followed, so a 3xx is not success.
_HTTP_SUCCESS = range(200, 300)

# Field labels produced by ``_format_notification`` (``**Label:** value`` at line start).
_BOLD_LABEL = re.compile(r"^\*\*([^*\n]+:)\*\*", re.MULTILINE)


@dataclass(frozen=True)
class _Failure:
    """Why a send failed: ``reason`` is safe for the UI, ``detail`` is masked for the log."""

    reason: str
    detail: str


# Set by the sender that just failed. A ContextVar keeps concurrent tests from sharing it.
_last_failure: ContextVar[_Failure | None] = ContextVar("notification_last_failure", default=None)

_NTFY_TOPIC = re.compile(r"[-_A-Za-z0-9]{1,64}")

_URL_IN_TEXT = re.compile(r"""[a-z][a-z0-9+.-]*://[^\s'"<>]+""", re.IGNORECASE)

# Fields that can hold credentials or a credential-bearing URL.
_SECRET_FIELDS = (
    "url",
    "server_url",
    "topic",
    "bot_token",
    "access_token",
    "password",
    "app_token",
    "api_token",
    "user_key",
)


def _mask_secrets(text: str, service: Any) -> str:
    """Replace every secret value of ``service`` found in ``text`` with ``***``."""
    secrets = [getattr(service, field, None) for field in _SECRET_FIELDS]
    secrets.extend((getattr(service, "headers", None) or {}).values())
    # A bare host can carry a credential too (for example a per-endpoint subdomain), and
    # connection errors print it without a scheme, so the URL replacement alone misses it.
    for field in ("url", "server_url"):
        with suppress(ValueError):  # a malformed URL must not hide the failure reason
            secrets.append(urlsplit(getattr(service, field, None) or "").hostname)
    # Case-insensitive: a hostname is lowercased when parsed, but an error may print it as typed.
    for secret in sorted({v for v in secrets if isinstance(v, str) and v}, key=len, reverse=True):
        text = re.sub(re.escape(secret), "***", text, flags=re.IGNORECASE)
    # Any other URL in an error can carry a token in its path or query.
    return _URL_IN_TEXT.sub("***", text)


def _origin(url: str | None) -> str:
    """Scheme and host of ``url`` only; the path and query can hold a token."""
    parts = urlsplit(url or "")
    return f"{parts.scheme}://{parts.hostname}" if parts.scheme and parts.hostname else ""


def _refuse_unsafe_redirects() -> aiohttp.ClientMiddlewareType:
    """
    Return aiohttp middleware, for one send, that stops an unsafe redirect before it is sent.

    A redirect must stay a POST (307/308) and keep the same origin, or upgrade http to https on
    the same hostname. aiohttp runs the middleware for the first request and every redirect.
    """
    previous: aiohttp.ClientRequest | None = None

    async def check(
        request: aiohttp.ClientRequest, handler: aiohttp.ClientHandlerType
    ) -> aiohttp.ClientResponse:
        nonlocal previous
        if previous is not None:
            old, new = previous.url, request.url
            upgraded = (old.scheme, new.scheme, new.host) == ("http", "https", old.host)
            # Not origin(): it treats an explicit default port as a different origin.
            same = (old.scheme, old.host, old.port) == (new.scheme, new.host, new.port)
            if request.method != "POST" or not (upgraded or same):
                raise aiohttp.RedirectClientError
        previous = request
        return await handler(request)

    return check


class _HttpResponse(Protocol):
    """The slice of ``aiohttp.ClientResponse`` that delivery relies on."""

    @property
    def status(self) -> int: ...

    @property
    def method(self) -> str:
        """Method of the final request, which a redirect can change from POST to GET."""
        ...

    async def text(self) -> str: ...

    async def json(self, *, content_type: str | None = ...) -> Any: ...


class _HttpSession(Protocol):
    """
    The slice of ``aiohttp.ClientSession`` that delivery relies on.

    Typing ``_session`` structurally lets tests substitute a fake session
    without it having to claim to be an ``aiohttp.ClientSession``.
    """

    def post(  # noqa: PLR0913 - keyword-only options mirror aiohttp's
        self,
        url: str,
        *,
        json: Any = ...,
        data: Any = ...,
        headers: Any = ...,
        allow_redirects: bool = ...,
        middlewares: Any = ...,
    ) -> AbstractAsyncContextManager[_HttpResponse]: ...

    async def close(self) -> None: ...


class NotificationType(StrEnum):
    """Types of notification services"""

    WEBHOOK = "webhook"
    DISCORD = "discord"
    SLACK = "slack"
    TELEGRAM = "telegram"
    NTFY = "ntfy"
    GOTIFY = "gotify"
    PUSHOVER = "pushover"


class NotificationPriority(StrEnum):
    """Notification priority levels"""

    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"
    CRITICAL = "critical"


class NotificationManager:
    """
    Manages notification delivery to various services
    """

    # Upper bound on how long stop() waits for queued notifications to be
    # delivered before dropping the rest, so an unreachable provider cannot
    # delay process exit.
    SHUTDOWN_DRAIN_TIMEOUT_SECONDS = 5.0

    # Most events held for one service, including the one being sent. When a service is down
    # for longer than this covers, its oldest waiting event is dropped to make room.
    MAX_PENDING_PER_SERVICE = 100

    def __init__(self) -> None:
        """Initialize notification manager"""
        self._session: _HttpSession | None = None
        self._notification_queue: asyncio.Queue[AutoHealEvent] = asyncio.Queue()
        self._worker_task: asyncio.Task[None] | None = None
        self._running = False
        # True once stop() has shut the queue down; start() then needs a new one.
        self._queue_shutdown = False
        # Undelivered events per service name, oldest first; the first one is being sent.
        # A lane exists only while it has events, so a removed service leaves nothing behind.
        self._lanes: dict[str, deque[AutoHealEvent]] = {}
        self._lane_tasks: set[asyncio.Task[None]] = set()

    async def start(self) -> None:
        """Start the notification manager"""
        if self._running:
            logger.warning("Notification manager already running")
            return

        self._running = True
        if self._queue_shutdown:
            # A queue that has been shut down cannot be reopened. Starting again
            # after stop() uses a new one, so nothing queued before the restart is
            # sent after it. (Events queued before the very first start are kept.)
            self._notification_queue = asyncio.Queue()
            self._queue_shutdown = False
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
        self._worker_task = asyncio.create_task(
            self._notification_worker(self._notification_queue), name="notification-worker"
        )
        logger.info("Notification manager started")

    async def stop(self) -> None:
        """Stop the notification manager"""
        if not self._running:
            return

        # Refuse new events (put() now raises QueueShutDown), then give the
        # lanes a bounded time to deliver what is already queued, including
        # notifications mid-send. This is stop()'s first step before any await.
        queue = self._notification_queue
        queue.shutdown()
        self._queue_shutdown = True

        try:
            with suppress(TimeoutError):
                async with asyncio.timeout(self.SHUTDOWN_DRAIN_TIMEOUT_SECONDS):
                    await queue.join()
                    # The queue is shut down and empty, so no new lane can start now
                    if self._lane_tasks:
                        await asyncio.wait(self._lane_tasks)
        finally:
            self._running = False
            # Anything still queued or mid-send now (drain timed out, or stop()
            # was cancelled) will not be delivered. Count it before discarding.
            # An event waiting for several services counts once for each of them.
            dropped = queue.qsize() + sum(len(lane) for lane in self._lanes.values())
            self._lanes = {}

            # Discard what is left so it is not sent after a later start(); the
            # items are marked done so the unfinished-task count stays consistent.
            queue.shutdown(immediate=True)

            try:
                tasks = set(self._lane_tasks)
                if self._worker_task:
                    tasks.add(self._worker_task)
                if tasks:
                    for task in tasks:
                        task.cancel()
                    # Not suppress(CancelledError) around the task: that would also
                    # swallow a cancellation of stop() itself (#286). wait() returns
                    # when the tasks end, however they ended, and still raises if
                    # the caller is cancelled.
                    await asyncio.wait(tasks)
            finally:
                # Runs even when stop() is cancelled while the worker unwinds
                if dropped:
                    logger.warning(
                        "Notification manager stopped with %d undelivered notification(s) dropped",
                        dropped,
                    )

                if self._session:
                    await self._session.close()
                    self._session = None

        logger.info("Notification manager stopped")

    def _fail(
        self,
        service: Any,
        kind: str,
        *,
        status: int | None = None,
        url: str | None = None,
        exc: Exception | None = None,
    ) -> bool:
        """
        Record why a send failed, for ``send_test`` to report, and return False.

        The UI reason names the provider, a category and an HTTP status only. The log
        detail adds the underlying error text with the service's secrets masked.
        """
        provider = str(service.type).capitalize()
        if kind == "status":
            reason = f"{provider} rejected the request (HTTP {status})"
            # Only senders with a fixed provider URL pass ``url``: a host the user typed in can
            # carry a credential, so it is never printed.
            origin = _origin(url)
            detail = f"HTTP {status} from {origin}/***" if origin else f"HTTP {status} from ***"
        elif kind == "error":
            error_name = type(exc).__name__
            if isinstance(exc, TimeoutError):
                reason = "the request timed out"
            elif isinstance(exc, aiohttp.ClientConnectionError):
                reason = "could not connect to the server"
            else:
                reason = f"unexpected error ({error_name})"
            detail = _mask_secrets(f"{error_name}: {exc}", service)
        else:
            reason = {
                "unconfigured": f"{provider} settings are incomplete",
                "invalid_topic": "the ntfy topic may only use letters, digits, - and _ (up to 64)",
                "no_session": "the notification manager is not running",
                "redirected": f"{provider} redirected the request instead of accepting it",
                "unconfirmed": f"{provider} did not confirm delivery",
            }[kind]
            detail = reason
        _last_failure.set(_Failure(reason, detail))
        return False

    def _get_session(self, service_label: str) -> _HttpSession | None:
        """
        Return the HTTP session, or log and return None when it is unavailable.

        The session only exists between start() and stop(), so callers should
        skip the send when this returns None rather than retry.
        """
        if self._session is None:
            logger.error(
                "Failed to send %s notification: notification manager has no active session",
                service_label,
            )
        return self._session

    async def send_event_notification(self, event: AutoHealEvent) -> None:
        """
        Send notification for an auto-heal event

        Args:
            event: The event to send notification for
        """

        logger.info("Preparing to send notification for event: %s", event.event_type)

        config = config_manager.get_config()

        # Check if notifications are enabled
        if not config.notifications.enabled:
            logger.debug("Notifications disabled, skipping")
            return

        # Check event filters
        if not self._should_notify_for_event(event):
            logger.debug("Event type '%s' filtered out, skipping notification", event.event_type)
            return

        # Queue the notification
        try:
            await self._notification_queue.put(event)
        except asyncio.QueueShutDown:
            logger.warning(
                "Notification manager is stopped; dropping notification for event: %s",
                event.event_type,
            )
            return
        logger.debug("Queued notification for event: %s", event.event_type)

    def _should_notify_for_event(self, event: AutoHealEvent) -> bool:
        """
        Check if we should send notification for this event type

        Args:
            event: The event to check

        Returns:
            True if notification should be sent
        """
        config = config_manager.get_config()
        event_filters = config.notifications.event_filters

        # If no filters specified, notify for all events
        if not event_filters:
            return True

        # Check if event type matches any filter
        return event.event_type in event_filters

    async def _notification_worker(self, queue: asyncio.Queue[AutoHealEvent]) -> None:
        """Background worker that hands each queued event to the services' lanes.

        It never waits for a send, so one slow service cannot hold up the others.

        Runs until the queue is shut down and empty. ``queue`` is the queue
        this worker serves; start() replaces the manager's queue on a restart.
        """
        while True:
            try:
                event = await queue.get()
            except asyncio.QueueShutDown:
                return

            try:
                try:
                    self._dispatch(event)
                    # Let a new lane start sending this event before a burst adds more to it
                    await asyncio.sleep(0)
                finally:
                    # Marked done before any back-off below, so a drain never waits on it
                    queue.task_done()
            except Exception:
                logger.exception("Error in notification worker")
                await asyncio.sleep(1)

    def _dispatch(self, event: AutoHealEvent) -> None:
        """Add ``event`` to the lane of every enabled service, starting idle lanes."""
        services = config_manager.get_config().notifications.services
        # Services that share a name share a lane
        for name in dict.fromkeys(service.name for service in services if service.enabled):
            lane = self._lanes.get(name)
            if lane is None:
                lane = self._lanes[name] = deque()
                task = asyncio.create_task(self._run_lane(name, lane), name="notification-lane")
                self._lane_tasks.add(task)
                task.add_done_callback(self._lane_tasks.discard)
            elif len(lane) >= self.MAX_PENDING_PER_SERVICE:
                del lane[1]  # the first one is already being sent
                logger.warning(
                    "Too many notifications waiting for '%s'; dropped the oldest one", name
                )
            lane.append(event)

    async def _run_lane(self, name: str, lane: deque[AutoHealEvent]) -> None:
        """Send one service's events in order, then end once none are left."""
        while lane:
            try:
                await self._process_notification(lane[0], name)
            except Exception:
                logger.exception("Error sending notification")
            lane.popleft()
        # No await since the check above, so no event can be added to a lane that is ending
        self._lanes.pop(name, None)

    def _senders(self) -> dict[str, Any]:
        """Map each notification type to its send method"""
        return {
            NotificationType.WEBHOOK: self._send_webhook,
            NotificationType.DISCORD: self._send_discord,
            NotificationType.SLACK: self._send_slack,
            NotificationType.TELEGRAM: self._send_telegram,
            NotificationType.NTFY: self._send_ntfy,
            NotificationType.GOTIFY: self._send_gotify,
            NotificationType.PUSHOVER: self._send_pushover,
        }

    async def _process_notification(
        self, event: AutoHealEvent, service_name: str | None = None
    ) -> None:
        """
        Process and send notification for an event

        Args:
            event: The event to send notification for
            service_name: Send only to services with this name; None sends to all. Settings are
                read here, so a waiting event uses the service's latest ones and is discarded
                if the service was removed or disabled.
        """
        config = config_manager.get_config()
        notifications_config = config.notifications

        # Prepare notification content
        title, message, priority = self._format_notification(event)

        # Send to all enabled services
        tasks = []

        for service in notifications_config.services:
            if not service.enabled or service_name not in (None, service.name):
                continue

            try:
                sender = self._senders().get(service.type)
                if sender is None:
                    logger.warning("Unsupported notification type: %s", service.type)
                else:
                    tasks.append(sender(service, title, message, event, priority))

            except Exception:
                logger.exception("Error preparing notification for %s", service.type)

        # Send all notifications concurrently
        if tasks:
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for result in results:
                if isinstance(result, Exception):
                    logger.error("Notification failed: %s", result)

    def _format_notification(self, event: AutoHealEvent) -> tuple[str, str, NotificationPriority]:
        """
        Format notification content based on event

        Args:
            event: The event to format

        Returns:
            Tuple of (title, message, priority)
        """
        # Determine priority based on event type
        priority = NotificationPriority.NORMAL
        if event.event_type == "quarantine":
            priority = NotificationPriority.HIGH
        elif event.event_type in ("unquarantine", "restart"):
            priority = NotificationPriority.NORMAL
        elif event.event_type == "auto_monitor":
            priority = NotificationPriority.LOW

        # Format title
        title_map = {
            "restart": "Container Restarted",
            "quarantine": "Container Quarantined",
            "auto_monitor": "Container Auto-Monitored",
            "unquarantine": "Container Unquarantined",
            "auto_unquarantine": "Container Auto-Unquarantined",
        }
        title = title_map.get(event.event_type, f"{event.event_type.replace('_', ' ').title()}")

        # Format message
        timestamp = event.timestamp.strftime("%Y-%m-%d %H:%M:%S UTC")
        message = (
            f"**Container:** {event.container_name}\n"
            f"**Event:** {event.event_type}\n"
            f"**Status:** {event.status}\n"
            f"**Restart Count:** {event.restart_count}\n"
            f"**Time:** {timestamp}\n"
            f"**Message:** {event.message}"
        )

        return title, message, priority

    async def _send_webhook(
        self,
        service: Any,
        title: str,
        message: str,
        event: AutoHealEvent,
        priority: NotificationPriority,
    ) -> bool:
        """Send generic webhook notification"""
        if not service.url:
            logger.warning("Webhook URL not configured")
            return self._fail(service, "unconfigured")

        payload = {
            "title": title,
            "message": message,
            "priority": priority.value,
            "event": {
                "type": event.event_type,
                "container_id": event.container_id,
                "container_name": event.container_name,
                "status": event.status,
                "restart_count": event.restart_count,
                "timestamp": event.timestamp.isoformat(),
            },
        }

        # Add custom headers if configured
        headers = {"Content-Type": "application/json"}
        if service.headers:
            headers.update(service.headers)

        session = self._get_session("webhook")
        if session is None:
            return self._fail(service, "no_session")

        try:
            # Redirects are not followed: aiohttp would turn a redirected POST into a GET
            # and could report a 200 for a request that never delivered the notification.
            async with session.post(
                service.url, json=payload, headers=headers, allow_redirects=False
            ) as response:
                if response.status not in _HTTP_SUCCESS:
                    # Status only: a server can reflect the request path (which may hold a
                    # token) in its error body, so the body is not logged.
                    logger.error("Webhook failed with status %s", response.status)
                    return self._fail(service, "status", status=response.status)
                logger.info("Webhook notification sent successfully to %s", service.name)
                return True
        except Exception as e:
            # Name the exception type only: its message can embed the request URL or token.
            logger.error(  # noqa: TRY400 - a traceback can carry the URL or token
                "Failed to send webhook notification: %s", type(e).__name__, exc_info=False
            )
            return self._fail(service, "error", exc=e)

    async def _send_discord(
        self,
        service: Any,
        title: str,
        message: str,
        event: AutoHealEvent,
        priority: NotificationPriority,
    ) -> bool:
        """Send Discord webhook notification"""
        if not service.url:
            logger.warning("Discord webhook URL not configured")
            return self._fail(service, "unconfigured")

        # Color based on priority
        color_map = {
            NotificationPriority.LOW: 0x95A5A6,  # Gray
            NotificationPriority.NORMAL: 0x3498DB,  # Blue
            NotificationPriority.HIGH: 0xF39C12,  # Orange
            NotificationPriority.CRITICAL: 0xE74C3C,  # Red
        }

        embed = {
            "title": title,
            "description": message.replace("**", ""),
            "color": color_map.get(priority, 0x3498DB),
            "timestamp": event.timestamp.isoformat(),
            "footer": {"text": "Docker Autoheal"},
        }

        payload = {
            "embeds": [embed],
            "username": service.username or "Docker Autoheal",
        }

        session = self._get_session("Discord")
        if session is None:
            return self._fail(service, "no_session")

        try:
            async with session.post(service.url, json=payload, allow_redirects=False) as response:
                if response.status not in _HTTP_SUCCESS:
                    logger.error("Discord webhook failed with status %s", response.status)
                    return self._fail(service, "status", status=response.status)
                logger.info("Discord notification sent successfully to %s", service.name)
                return True
        except Exception as e:
            logger.error(  # noqa: TRY400 - a traceback can carry the URL or token
                "Failed to send Discord notification: %s", type(e).__name__, exc_info=False
            )
            return self._fail(service, "error", exc=e)

    async def _send_slack(
        self,
        service: Any,
        title: str,
        message: str,
        event: AutoHealEvent,  # noqa: ARG002 - senders share one signature
        priority: NotificationPriority,  # noqa: ARG002 - senders share one signature
    ) -> bool:
        """Send Slack webhook notification"""
        if not service.url:
            logger.warning("Slack webhook URL not configured")
            return self._fail(service, "unconfigured")

        # Slack reads &, < and > in mrkdwn as control characters (mentions and links).
        # "verbatim" below also stops it auto-parsing bare @here, channel names and URLs.
        slack_message = _BOLD_LABEL.sub(r"*\1*", html.escape(message, quote=False))

        payload = {
            "text": title,
            "blocks": [
                {"type": "header", "text": {"type": "plain_text", "text": title}},
                {
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": slack_message, "verbatim": True},
                },
            ],
        }

        session = self._get_session("Slack")
        if session is None:
            return self._fail(service, "no_session")

        try:
            async with session.post(service.url, json=payload, allow_redirects=False) as response:
                if response.status not in _HTTP_SUCCESS:
                    logger.error("Slack webhook failed with status %s", response.status)
                    return self._fail(service, "status", status=response.status)
                logger.info("Slack notification sent successfully to %s", service.name)
                return True
        except Exception as e:
            logger.error(  # noqa: TRY400 - a traceback can carry the URL or token
                "Failed to send Slack notification: %s", type(e).__name__, exc_info=False
            )
            return self._fail(service, "error", exc=e)

    async def _send_telegram(
        self,
        service: Any,
        title: str,
        message: str,
        event: AutoHealEvent,  # noqa: ARG002 - senders share one signature
        priority: NotificationPriority,  # noqa: ARG002 - senders share one signature
    ) -> bool:
        """Send Telegram notification"""
        if not service.bot_token or not service.chat_id:
            logger.warning("Telegram bot token or chat ID not configured")
            return self._fail(service, "unconfigured")

        # Telegram HTML mode only needs &, < and > escaped, unlike legacy Markdown,
        # which rejects unbalanced "_" or "*" in container names and event text.
        escaped_message = _BOLD_LABEL.sub(r"<b>\1</b>", html.escape(message, quote=False))
        telegram_message = f"<b>{html.escape(title, quote=False)}</b>\n\n{escaped_message}"

        url = f"https://api.telegram.org/bot{service.bot_token}/sendMessage"
        payload = {
            "chat_id": service.chat_id,
            "text": telegram_message,
            "parse_mode": "HTML",
        }

        session = self._get_session("Telegram")
        if session is None:
            return self._fail(service, "no_session")

        try:
            async with session.post(url, json=payload, allow_redirects=False) as response:
                if response.status not in _HTTP_SUCCESS:
                    logger.error("Telegram API failed with status %s", response.status)
                    return self._fail(service, "status", status=response.status, url=url)
                try:
                    body = await response.json(content_type=None)
                except ValueError:
                    body = None
                if not isinstance(body, dict) or body.get("ok") is not True:
                    # The response body is not logged: it is provider-controlled text.
                    logger.error("Telegram API did not confirm notification (ok=true missing)")
                    return self._fail(service, "unconfirmed")
                logger.info("Telegram notification sent successfully to %s", service.name)
                return True
        except Exception as e:
            logger.error(  # noqa: TRY400 - a traceback can carry the URL or token
                "Failed to send Telegram notification: %s", type(e).__name__, exc_info=False
            )
            return self._fail(service, "error", exc=e)

    async def _send_ntfy(
        self,
        service: Any,
        title: str,
        message: str,
        event: AutoHealEvent,  # noqa: ARG002 - senders share one signature
        priority: NotificationPriority,
    ) -> bool:
        """Send ntfy.sh notification"""
        # ntfy's own topic rule. Anything else (``/``, ``..``, ``?``) would send the request, and
        # the stored token with it, to another endpoint on the server: the server decodes ``%2F``
        # and the client normalises ``..``, so quoting alone is not enough.
        if not service.topic:
            logger.warning("Ntfy topic not configured")
            failure = "unconfigured"
        elif not _NTFY_TOPIC.fullmatch(service.topic):
            logger.warning("Ntfy topic is not valid")
            failure = "invalid_topic"
        else:
            failure = None
        if failure:
            return self._fail(service, failure)

        # Ntfy priority mapping (1-5)
        priority_map = {
            NotificationPriority.LOW: "1",
            NotificationPriority.NORMAL: "3",
            NotificationPriority.HIGH: "4",
            NotificationPriority.CRITICAL: "5",
        }

        server_url = service.server_url or "https://ntfy.sh"
        url = f"{server_url}/{service.topic}"

        headers = {
            "Title": title,
            "Priority": priority_map.get(priority, "3"),
            "Tags": "whale,docker",
        }

        # Add authentication if configured (access token takes precedence)
        if service.access_token:
            headers["Authorization"] = f"Bearer {service.access_token}"
        elif service.username and service.password:
            import base64

            credentials = f"{service.username}:{service.password}"
            encoded = base64.b64encode(credentials.encode()).decode()
            headers["Authorization"] = f"Basic {encoded}"

        session = self._get_session("Ntfy")
        if session is None:
            return self._fail(service, "no_session")

        try:
            async with session.post(
                url, data=message.replace("**", ""), headers=headers
            ) as response:
                # aiohttp turns a redirected 301/302/303 POST into a GET; 307/308 stay a POST.
                if response.method != "POST":
                    logger.error(
                        "Ntfy request was redirected and is no longer a POST (final method %s)",
                        response.method,
                    )
                    return self._fail(service, "redirected")
                if response.status not in _HTTP_SUCCESS:
                    logger.error("Ntfy failed with status %s", response.status)
                    return self._fail(service, "status", status=response.status)
                logger.info("Ntfy notification sent successfully to %s", service.name)
                return True
        except Exception as e:
            logger.error(  # noqa: TRY400 - a traceback can carry the URL or token
                "Failed to send Ntfy notification: %s", type(e).__name__, exc_info=False
            )
            return self._fail(service, "error", exc=e)

    async def _send_gotify(
        self,
        service: Any,
        title: str,
        message: str,
        event: AutoHealEvent,  # noqa: ARG002 - senders share one signature
        priority: NotificationPriority,
    ) -> bool:
        """Send Gotify notification"""
        if not service.server_url or not service.app_token:
            logger.warning("Gotify server URL or app token not configured")
            return self._fail(service, "unconfigured")

        # Gotify priority mapping (0-10)
        priority_map = {
            NotificationPriority.LOW: 2,
            NotificationPriority.NORMAL: 5,
            NotificationPriority.HIGH: 8,
            NotificationPriority.CRITICAL: 10,
        }

        url = f"{service.server_url}/message"
        payload = {
            "title": title,
            "message": message.replace("**", ""),
            "priority": priority_map.get(priority, 5),
        }

        headers = {"X-Gotify-Key": service.app_token}

        session = self._get_session("Gotify")
        if session is None:
            return self._fail(service, "no_session")

        try:
            # aiohttp doesn't know X-Gotify-Key is a credential and forwards it to any host.
            async with session.post(
                url, json=payload, headers=headers, middlewares=(_refuse_unsafe_redirects(),)
            ) as response:
                if response.status not in _HTTP_SUCCESS:
                    logger.error("Gotify failed with status %s", response.status)
                    return self._fail(service, "status", status=response.status)
                logger.info("Gotify notification sent successfully to %s", service.name)
                return True
        except aiohttp.RedirectClientError:
            logger.error(  # noqa: TRY400 - a traceback can carry the redirect target
                "Gotify request was redirected to a destination that is not allowed", exc_info=False
            )
            return self._fail(service, "redirected")
        except Exception as e:
            logger.error(  # noqa: TRY400 - a traceback can carry the URL or token
                "Failed to send Gotify notification: %s", type(e).__name__, exc_info=False
            )
            return self._fail(service, "error", exc=e)

    async def _send_pushover(
        self,
        service: Any,
        title: str,
        message: str,
        event: AutoHealEvent,  # noqa: ARG002 - senders share one signature
        priority: NotificationPriority,
    ) -> bool:
        """Send Pushover notification"""
        if not service.user_key or not service.api_token:
            logger.warning("Pushover user key or API token not configured")
            return self._fail(service, "unconfigured")

        # Pushover priority mapping. Priority 2 (emergency) is avoided because
        # the API rejects it unless `retry` and `expire` are also sent.
        priority_map = {
            NotificationPriority.LOW: -1,
            NotificationPriority.NORMAL: 0,
            NotificationPriority.HIGH: 1,
            NotificationPriority.CRITICAL: 1,
        }

        url = "https://api.pushover.net/1/messages.json"
        payload = {
            "token": service.api_token,
            "user": service.user_key,
            "title": title,
            "message": message.replace("**", ""),
            "priority": priority_map.get(priority, 0),
        }

        session = self._get_session("Pushover")
        if session is None:
            return self._fail(service, "no_session")

        try:
            async with session.post(url, data=payload, allow_redirects=False) as response:
                if response.status not in _HTTP_SUCCESS:
                    logger.error("Pushover failed with status %s", response.status)
                    return self._fail(service, "status", status=response.status, url=url)
                try:
                    body = await response.json(content_type=None)
                except ValueError:
                    body = None
                if not isinstance(body, dict) or body.get("status") != 1:
                    # The response body is not logged: it is provider-controlled text.
                    logger.error("Pushover did not accept notification (status 1 missing)")
                    return self._fail(service, "unconfirmed")
                logger.info("Pushover notification sent successfully to %s", service.name)
                return True
        except Exception as e:
            logger.error(  # noqa: TRY400 - a traceback can carry the URL or token
                "Failed to send Pushover notification: %s", type(e).__name__, exc_info=False
            )
            return self._fail(service, "error", exc=e)

    async def test_notification(self, service_name: str) -> dict[str, Any]:
        """
        Send a test notification to verify configuration

        Args:
            service_name: Name of the service to test

        Returns:
            Dict with success status and message
        """
        config = config_manager.get_config()

        # Find the service
        service = None
        for s in config.notifications.services:
            if s.name == service_name:
                service = s
                break

        if not service:
            return {"success": False, "message": f"Service '{service_name}' not found"}

        if not service.enabled:
            return {
                "success": False,
                "message": f"Service '{service_name}' is disabled",
            }

        return await self.send_test(service)

    async def send_test(self, service: NotificationService) -> dict[str, Any]:
        """
        Send a test notification using the given service, saved or not

        Nothing is persisted, and the result message never includes the service values.

        Args:
            service: Service configuration to test

        Returns:
            Dict with success status and message
        """
        # Create a test event
        test_event = AutoHealEvent(
            timestamp=datetime.now(UTC),
            container_id="test-container-id",
            container_name="test-container",
            event_type="test",
            restart_count=0,
            status="success",
            message="This is a test notification from Docker Autoheal",
        )

        title = "🧪 Test Notification"
        message = "This is a test notification from Docker Autoheal. If you received this, your notification service is configured correctly!"
        priority = NotificationPriority.NORMAL

        _last_failure.set(None)
        try:
            if service.type == NotificationType.WEBHOOK:
                delivered = await self._send_webhook(service, title, message, test_event, priority)
            elif service.type == NotificationType.DISCORD:
                delivered = await self._send_discord(service, title, message, test_event, priority)
            elif service.type == NotificationType.SLACK:
                delivered = await self._send_slack(service, title, message, test_event, priority)
            elif service.type == NotificationType.TELEGRAM:
                delivered = await self._send_telegram(service, title, message, test_event, priority)
            elif service.type == NotificationType.NTFY:
                delivered = await self._send_ntfy(service, title, message, test_event, priority)
            elif service.type == NotificationType.GOTIFY:
                delivered = await self._send_gotify(service, title, message, test_event, priority)
            elif service.type == NotificationType.PUSHOVER:
                delivered = await self._send_pushover(service, title, message, test_event, priority)
            else:
                return {
                    "success": False,
                    "message": f"Unsupported notification type: {service.type}",
                }

            if not delivered:
                failure = _last_failure.get()
                if failure is None:
                    return {
                        "success": False,
                        "message": f"Test notification to '{service.name}' was not delivered, see logs",
                    }
                logger.error(
                    "Test notification failed for '%s' (%s): %s",
                    service.name,
                    service.type,
                    failure.detail,
                )
                return {
                    "success": False,
                    "message": f"Test notification to '{service.name}' failed: {failure.reason}",
                }

        except Exception as e:
            # Name the exception type only: the message can embed the request URL or token.
            logger.error(  # noqa: TRY400 - a traceback can carry the URL or token
                "Failed to send test notification: %s", type(e).__name__, exc_info=False
            )
            return {
                "success": False,
                "message": "Failed to send test notification, see logs",
            }
        else:
            return {"success": True, "message": "Test notification sent successfully"}


# Global notification manager instance
notification_manager = NotificationManager()

__all__ = ["NotificationManager"]
