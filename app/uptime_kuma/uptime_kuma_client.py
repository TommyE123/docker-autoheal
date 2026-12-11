"""Uptime-Kuma API client for fetching monitor statuses
Uses the /metrics endpoint with Basic Authentication
"""

import logging
import re
from http import HTTPStatus
from typing import TYPE_CHECKING

import aiohttp

if TYPE_CHECKING:
    from types import TracebackType

logger = logging.getLogger(__name__)

# A genuine Uptime-Kuma sample: monitor_status or app_version at the start of a line,
# followed by its label set. app_version is present even when no monitors exist.
_METRICS_SAMPLE_PATTERN = re.compile(r"^(?:monitor_status|app_version)\{", re.MULTILINE)


class UptimeKumaClient:
    """Client for interacting with Uptime-Kuma API using /metrics endpoint"""

    def __init__(self, server_url: str, password: str, username: str = "") -> None:
        """Configure the metrics endpoint and its Basic authentication header."""
        self.server_url = server_url.rstrip("/")
        self.password = password
        self.username = username
        # Use Basic Auth with username (empty for API key) and password/API key
        # For API key: username="", password=api_key
        # For user auth: username=username, password=password
        # Keep BasicAuth's Latin-1 default for compatibility with existing credentials.
        self.auth_header = aiohttp.encode_basic_auth(
            username if username else "", password, encoding="latin1"
        )
        self.session: aiohttp.ClientSession | None = None

    async def __aenter__(self) -> UptimeKumaClient:
        """Return the client so it can be used as ``async with UptimeKumaClient(...)``."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Close the shared session when the ``async with`` block ends."""
        await self.close()

    async def close(self) -> None:
        """Close the shared session, if one was opened. Safe to call more than once."""
        session, self.session = self.session, None
        if session is not None:
            await session.close()

    def _get_session(self) -> aiohttp.ClientSession:
        """Return the shared session, creating it on first use so connections are pooled."""
        if self.session is None or self.session.closed:
            # No DNS cache: aiohttp runs a cached lookup in a task that close() cancels, which
            # raises CancelledError in the waiting caller and ends the engine's monitor loop.
            self.session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(use_dns_cache=False)
            )
        return self.session

    async def _fetch_metrics(self) -> str | None:
        """GET ``/metrics`` and return the body text, or None on a non-200 response.

        Network errors propagate so each caller can log them in its own words.
        """
        async with self._get_session().get(
            f"{self.server_url}/metrics",
            headers={"Authorization": self.auth_header},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as response:
            logger.debug("Response status: %s", response.status)
            if response.status != HTTPStatus.OK:
                logger.warning("Unexpected response status: %s", response.status)
                return None
            return await response.text()

    async def connect(self) -> bool:
        """Test connection to Uptime-Kuma server"""
        try:
            logger.debug("Attempting to connect to %s/metrics", self.server_url)
            text = await self._fetch_metrics()
            if text is None:
                return False
            # Check if we got valid metrics data
            has_metrics = bool(_METRICS_SAMPLE_PATTERN.search(text))
            logger.debug("Has metrics data: %s", has_metrics)
            return has_metrics
        except Exception as e:
            logger.warning("Failed to connect to Uptime-Kuma: %s", e)
            return False

    async def get_all_monitors(self) -> list[dict] | None:
        """Fetch all monitors from /metrics endpoint.

        Returns None if the request fails or the response is not Uptime-Kuma metrics,
        so callers can tell a failed fetch apart from a successful response that
        contains no monitors (an empty list).
        """
        try:
            text = await self._fetch_metrics()
            if text is None:
                logger.error("Failed to fetch metrics")
                return None
            # A 200 that is not Uptime-Kuma metrics (e.g. a proxy login page) is
            # a failed fetch, not an empty monitor list. Require a real metrics
            # sample at the start of a line, not just the marker text, so a page
            # that merely mentions "app_version" is rejected.
            if not _METRICS_SAMPLE_PATTERN.search(text):
                logger.error("Failed to fetch monitors: response is not Uptime-Kuma metrics")
                return None

            monitors = self._parse_monitors_from_metrics(text)
            logger.debug("Parsed %s monitors from metrics", len(monitors))
            return monitors
        except Exception as e:
            logger.error("Failed to fetch monitors: %s", e)
            return None

    def _parse_monitors_from_metrics(self, metrics_text: str) -> list[dict]:
        """Parse monitor data from Prometheus metrics format"""
        # Uptime-Kuma allows two monitors to share a friendly name. Keeping both
        # lets the auto-mapper see the ambiguity and refuse to guess; collapsing
        # them here would silently bind a container to whichever one came last.
        monitors = []

        # Parse monitor_status lines
        # Uptime-Kuma emits monitor_id (and any custom tags) before monitor_name, e.g.:
        # monitor_status{monitor_id="5",monitor_name="My Monitor",monitor_url="https://example.com",monitor_hostname="",monitor_port=""} 1
        # so monitor_name must be matched anywhere within the label set, not just as the first
        # label. The optional "preceded by { or ," group anchors monitor_name to a full label
        # key so a custom tag like custom_monitor_name isn't matched as a substring.
        status_pattern = (
            r'monitor_status\{(?:[^}]*,)?monitor_name="((?:\\.|[^"\\])*)"[^}]*\}\s+(\d+)'
        )

        for match in re.finditer(status_pattern, metrics_text):
            monitor_name = re.sub(
                r'\\([\\n"])',
                lambda escape: {"\\": "\\", "n": "\n", '"': '"'}[escape.group(1)],
                match.group(1),
            )
            status = int(match.group(2))

            # Generate a simple ID based on the name (since metrics don't provide IDs)
            monitor_id = abs(hash(monitor_name)) % (10**8)

            monitors.append(
                {
                    "id": monitor_id,
                    "friendly_name": monitor_name,
                    "status": status,  # 0=down, 1=up, 2=pending, 3=maintenance
                }
            )

        return monitors

    async def get_monitor_status(self, monitor_id: int) -> int | None:
        """Get status of a specific monitor by ID"""
        # Since we use hashed IDs, we need to fetch all monitors and find the matching one
        monitors = await self.get_all_monitors() or []
        for monitor in monitors:
            if monitor["id"] == monitor_id:
                return monitor["status"]
        return None

    async def get_monitor_status_by_name(self, monitor_name: str) -> int | None:
        """Get status of a specific monitor by friendly name"""
        try:
            text = await self._fetch_metrics()
            if text is None:
                return None
            for monitor in self._parse_monitors_from_metrics(text):
                if monitor["friendly_name"] == monitor_name:
                    return monitor["status"]
            return None
        except Exception as e:
            logger.error("Failed to get monitor status for '%s': %s", monitor_name, e)
            return None
