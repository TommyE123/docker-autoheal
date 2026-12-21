"""Uptime-Kuma API client for fetching monitor statuses
Uses the /metrics endpoint with Basic Authentication
"""

import logging
import math
import re
from http import HTTPStatus
from typing import Any
lazy from types import TracebackType

import aiohttp
from prometheus_client.parser import text_string_to_metric_families
lazy from prometheus_client.samples import Sample

logger = logging.getLogger(__name__)

# Metric names that identify a genuine Uptime-Kuma response. app_version is present even
# when no monitors exist.
_KUMA_METRIC_NAMES = frozenset({"monitor_status", "app_version"})

# Uptime-Kuma turns tags into labels and keeps leading underscores, but the parser rejects
# the whole response over a reserved "__" label name. Tag values are limited to word
# characters (comma-joined), and tags are emitted before the monitor_* labels.
_RESERVED_LABEL_PATTERN = re.compile(r'(?<=[{,])__\w*="[\w,]*",')


def _parse_samples(metrics_text: str) -> list[Sample]:
    """Parse Prometheus text exposition into its samples.

    Labels with reserved "__" names are dropped first.

    Raises ValueError when the text is not valid exposition format (for example an
    HTML login page served by a proxy).
    """
    return [
        sample
        for family in text_string_to_metric_families(_RESERVED_LABEL_PATTERN.sub("", metrics_text))
        for sample in family.samples
    ]


def _is_kuma_metrics(samples: list[Sample]) -> bool:
    """True when the samples include a monitor_status or app_version metric."""
    return any(sample.name in _KUMA_METRIC_NAMES for sample in samples)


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
            has_metrics = _is_kuma_metrics(_parse_samples(text))
            logger.debug("Has metrics data: %s", has_metrics)
        except Exception as e:
            logger.warning("Failed to connect to Uptime-Kuma: %s", e)
            return False
        else:
            return has_metrics

    async def get_all_monitors(self) -> list[dict[str, Any]] | None:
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
            # a failed fetch, not an empty monitor list. A body that does not parse
            # as Prometheus metrics raises ValueError, which the handler below
            # reports as a failed fetch.
            samples = _parse_samples(text)
            if not _is_kuma_metrics(samples):
                logger.error("Failed to fetch monitors: response is not Uptime-Kuma metrics")
                return None

            monitors = self._monitors_from_samples(samples)
            logger.debug("Parsed %s monitors from metrics", len(monitors))
        except Exception as e:
            logger.error(  # noqa: TRY400 - expected fetch failure, may include server address
                "Failed to fetch monitors: %s", e
            )
            return None
        else:
            return monitors

    def _parse_monitors_from_metrics(self, metrics_text: str) -> list[dict[str, Any]]:
        """Parse monitor data from Prometheus metrics format.

        Raises ValueError when the text is not valid Prometheus exposition format.
        """
        return self._monitors_from_samples(_parse_samples(metrics_text))

    @staticmethod
    def _monitors_from_samples(samples: list[Sample]) -> list[dict[str, Any]]:
        """Build monitor dicts from the monitor_status samples."""
        # Uptime-Kuma allows two monitors to share a friendly name. Keeping both
        # lets the auto-mapper see the ambiguity and refuse to guess; collapsing
        # them here would silently bind a container to whichever one came last.
        monitors = []

        for sample in samples:
            if sample.name != "monitor_status" or "monitor_name" not in sample.labels:
                continue
            if not math.isfinite(sample.value):
                continue

            # Uptime-Kuma emits the real monitor_id label; None when it is absent.
            raw_id = sample.labels.get("monitor_id", "")
            monitors.append(
                {
                    "id": int(raw_id) if raw_id.isdecimal() else None,
                    "friendly_name": sample.labels["monitor_name"],
                    "status": int(sample.value),  # 0=down, 1=up, 2=pending, 3=maintenance
                }
            )

        return monitors

    async def get_monitor_status(self, monitor_id: int) -> int | None:
        """Get status of a specific monitor by ID"""
        # Metrics have no per-monitor lookup, so fetch all monitors and find the matching one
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
        except Exception as e:
            logger.error(  # noqa: TRY400 - expected fetch failure, may include server address
                "Failed to get monitor status for '%s': %s", monitor_name, e
            )
            return None
        else:
            return None
