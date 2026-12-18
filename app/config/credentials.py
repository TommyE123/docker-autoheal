"""Credential masking for API responses, and restoring masked values on write.

Read routes return a fixed placeholder instead of each stored credential. A client that
sends the placeholder back (for example the UI saving a form it loaded) keeps the stored
value, but only for the same service and destination: otherwise the stored credential
could be sent to a server the caller chose. Anywhere else the placeholder is rejected and
never saved. An empty value still clears a credential, and a new value replaces it.
``/api/config/export`` is the one route that returns the stored values.
"""

import re

lazy from app.config.config_models import AutoHealConfig, NotificationService, UptimeKumaConfig

PLACEHOLDER = "********"

# Service fields that hold a credential. Every header value is masked as well; header
# keys and ``topic`` stay visible, and ``server_url`` has only a password in its userinfo
# masked (see ``_mask_server_url``).
MASKED_SERVICE_FIELDS = (
    "url",
    "password",
    "bot_token",
    "access_token",
    "app_token",
    "user_key",
    "api_token",
)


class MaskedCredentialError(ValueError):
    """A masked placeholder was sent where no stored credential may replace it.

    The message names the field only, never a value.
    """

    def __init__(self, label: str) -> None:
        super().__init__(
            f"{label}: the masked value can only be kept for the same service and "
            "destination; enter the credential again"
        )


def _mask(value: str | None) -> str | None:
    """Return the placeholder for a set credential; leave ``None`` and ``""`` as they are."""
    return PLACEHOLDER if value else value


# ``scheme://userinfo@rest``: the userinfo ends at the last ``@`` before the first ``/``, ``?``
# or ``#``. Working on the text keeps the rest of the URL exactly as stored. The URL parser
# used for sending ignores tabs and line breaks, so they may appear around the slashes too.
# The scheme is optional so that a scheme-relative ``//user:password@host`` is masked as well,
# and leading spaces or control characters, which the parser also skips, are kept as they are.
# The prefix and scheme quantifiers are possessive so that a long run of spaces cannot make the
# match take quadratic time.
_USERINFO_URL = re.compile(
    r"^(?P<scheme>[\x00-\x20]*+(?:[^:/?#]++:)?[\t\r\n]*/[\t\r\n]*/)"
    r"(?P<userinfo>[^/?#]*)@(?P<rest>.*)$",
    re.DOTALL,
)


def _userinfo_password(value: str | None) -> str | None:
    """The password in a URL's userinfo, or ``None`` if there is none (or it is empty)."""
    match = _USERINFO_URL.match(value or "")
    if match is None:
        return None
    password = match["userinfo"].partition(":")[2]
    return password or None


def _mask_server_url(value: str | None) -> str | None:
    """Replace a password in the URL's userinfo with the placeholder; keep the rest as is.

    ``None``, ``""`` and a URL without a password (a bare username is not a secret, like the
    ``username`` field) are returned unchanged.
    """
    match = _USERINFO_URL.match(value or "")
    if match is None or _userinfo_password(value) is None:
        return value
    user = match["userinfo"].partition(":")[0]
    return f"{match['scheme']}{user}:{PLACEHOLDER}@{match['rest']}"


def _without_userinfo(value: str | None) -> str | None:
    """The URL without its userinfo: the credential is not part of the destination."""
    match = _USERINFO_URL.match(value or "")
    if match is None:
        return value or None
    return f"{match['scheme']}{match['rest']}"


def mask_service(service: NotificationService) -> NotificationService:
    """Return a copy of ``service`` with every credential replaced by the placeholder."""
    updates: dict[str, object] = {
        field: _mask(getattr(service, field)) for field in MASKED_SERVICE_FIELDS
    }
    if service.headers is not None:
        updates["headers"] = {key: _mask(value) for key, value in service.headers.items()}
    updates["server_url"] = _mask_server_url(service.server_url)
    return service.model_copy(update=updates)


def mask_config(config: AutoHealConfig) -> AutoHealConfig:
    """Return a copy of ``config`` with every credential replaced by the placeholder."""
    masked = config.model_copy(deep=True)
    masked.alerts.webhook = _mask(masked.alerts.webhook)
    masked.uptime_kuma.api_token = PLACEHOLDER if masked.uptime_kuma.api_token else ""
    masked.notifications.services = [mask_service(s) for s in masked.notifications.services]
    return masked


def _stored_secret(label: str, stored: str | None, *, same_destination: bool) -> str:
    """Resolve a placeholder to the stored value, or reject it."""
    if same_destination and stored:
        return stored
    raise MaskedCredentialError(label)


def _keep(
    label: str, value: str | None, stored: str | None, *, same_destination: bool
) -> str | None:
    """Apply the write rule to one credential.

    The placeholder keeps the stored value when the destination is unchanged and a value
    is stored, and is rejected otherwise. Any other value, including ``None`` and ``""``
    (which clear the credential), is kept as sent.
    """
    if value != PLACEHOLDER:
        return value
    return _stored_secret(label, stored, same_destination=same_destination)


def _host_headers(headers: dict[str, str] | None) -> tuple[str, ...]:
    """Every ``Host`` header value (names matched case-insensitively, whitespace aside).

    All of them are kept because the HTTP client lets the last one win.
    """
    return tuple(v for k, v in (headers or {}).items() if k.strip().lower() == "host")


def _destination(
    service: NotificationService,
) -> tuple[str, str | None, str | None, tuple[str, ...]]:
    """Where a service sends its notifications; ``""`` and ``None`` both mean unset.

    A ``Host`` header counts: a shared reverse proxy routes on it, so overriding it can
    send the request, with its credentials, to a different virtual host.
    """
    return (
        service.type,
        service.url or None,
        _without_userinfo(service.server_url),
        _host_headers(service.headers),
    )


def _restore_headers(
    incoming: dict[str, str] | None,
    stored: dict[str, str] | None,
    *,
    same_destination: bool,
) -> dict[str, str] | None:
    """Restore placeholder header values key by key; headers not sent are dropped."""
    if incoming is None:
        return None
    stored_headers = stored or {}
    restored = dict(incoming)
    for key, value in incoming.items():
        if value == PLACEHOLDER:
            restored[key] = _stored_secret(
                f"headers.{key}", stored_headers.get(key), same_destination=same_destination
            )
    return restored


def restore_service(
    incoming: NotificationService, stored: NotificationService | None
) -> NotificationService:
    """Return ``incoming`` with each placeholder replaced by the value in ``stored``.

    ``url`` is the destination for webhook, Discord and Slack services, so it is restored
    first, only when the type is unchanged. The destination is then compared using the
    effective URL. Raises ``MaskedCredentialError`` for a placeholder that cannot be kept.
    """
    stored_host = _host_headers(stored.headers) if stored else ()
    # A masked Host value stands for the stored value under the same key, the way
    # _restore_headers resolves it; a key that isn't stored never matches.
    stored_headers = (stored.headers if stored else None) or {}
    host = tuple(
        stored_headers.get(key) or PLACEHOLDER if value == PLACEHOLDER else value
        for key, value in (incoming.headers or {}).items()
        if key.strip().lower() == "host"
    )
    url = _keep(
        "url",
        incoming.url,
        stored.url if stored else None,
        same_destination=stored is not None
        and incoming.type == stored.type
        and host == stored_host,
    )
    updates: dict[str, object] = {"url": url}
    server_url = incoming.server_url
    if _userinfo_password(server_url) == PLACEHOLDER:
        # A masked password in the URL stands for the stored one, but only for the same URL
        # otherwise (scheme, user, host, port, path, query and fragment), type and Host header.
        if not (
            stored is not None
            and incoming.type == stored.type
            and host == stored_host
            and _mask_server_url(stored.server_url) == server_url
        ):
            raise MaskedCredentialError("server_url")
        server_url = stored.server_url
    updates["server_url"] = server_url
    effective = (incoming.type, url or None, _without_userinfo(server_url), host)
    same_destination = stored is not None and effective == _destination(stored)
    for field in MASKED_SERVICE_FIELDS:
        if field != "url":
            updates[field] = _keep(
                field,
                getattr(incoming, field),
                getattr(stored, field) if stored else None,
                same_destination=same_destination,
            )
    updates["headers"] = _restore_headers(
        incoming.headers, stored.headers if stored else None, same_destination=same_destination
    )
    return incoming.model_copy(update=updates)


def restore_services(
    incoming: list[NotificationService], stored: list[NotificationService]
) -> list[NotificationService]:
    """Restore each incoming service against the stored service with its name.

    A name shared by several stored services is ambiguous, so it has no stored match: a
    placeholder is rejected rather than restored from the wrong entry, and real values are kept.
    """
    by_name: dict[str, NotificationService | None] = {}
    for service in stored:
        by_name[service.name] = None if service.name in by_name else service
    return [restore_service(service, by_name.get(service.name)) for service in incoming]


def restore_uptime_kuma_token(server_url: str, api_token: str, stored: UptimeKumaConfig) -> str:
    """Return the token to use, resolving the placeholder to the stored token.

    The placeholder is only kept for the stored server URL (surrounding whitespace aside).
    A non-string URL from an unvalidated request body never matches it.
    """
    if api_token != PLACEHOLDER:
        return api_token
    return _stored_secret(
        "uptime_kuma.api_token",
        stored.api_token,
        same_destination=isinstance(server_url, str)
        and server_url.strip() == stored.server_url.strip(),
    )


def restore_config(incoming: AutoHealConfig, current: AutoHealConfig) -> AutoHealConfig:
    """Return a copy of ``incoming`` with placeholders replaced by values in ``current``."""
    restored = incoming.model_copy(deep=True)
    # The alert webhook URL is its own destination.
    restored.alerts.webhook = _keep(
        "alerts.webhook", incoming.alerts.webhook, current.alerts.webhook, same_destination=True
    )
    restored.uptime_kuma.api_token = restore_uptime_kuma_token(
        incoming.uptime_kuma.server_url, incoming.uptime_kuma.api_token, current.uptime_kuma
    )
    restored.notifications.services = restore_services(
        incoming.notifications.services, current.notifications.services
    )
    return restored
