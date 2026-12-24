"""
Credential masking in API responses, and restoring masked values on write (issue #421).

The helper tests pin each rule in ``app/config/credentials.py``. The route tests go
through the ASGI app and check that no stored credential appears in any read or write
response, and that a masked credential can never be sent to a destination other than the
one it was stored for.
"""

import json
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

from app.config.config_manager import (
    AlertsConfig,
    AutoHealConfig,
    NotificationService,
    UptimeKumaConfig,
    config_manager,
)
from app.config.credentials import (
    MASKED_SERVICE_FIELDS,
    PLACEHOLDER,
    MaskedCredentialError,
    _destination,
    _keep,
    _restore_headers,
    mask_config,
    mask_service,
    restore_config,
    restore_service,
    restore_services,
    restore_uptime_kuma_token,
)
from app.tests.unit.test_api_routing import _request

SECRETS = {field: f"secret-{field}-value" for field in MASKED_SERVICE_FIELDS}
HEADER_SECRET = "secret-header-value"
ALERT_SECRET = "https://alerts.invalid/secret-alert-webhook"
KUMA_SECRET = "secret-kuma-token"
KUMA_URL = "http://kuma.example"


def _message(label: str) -> str:
    return (
        f"{label}: the masked value can only be kept for the same service and destination; "
        "enter the credential again"
    )


def _full_service(**fields: Any) -> NotificationService:
    """A webhook service with every credential field and a header set."""
    values: dict[str, Any] = {
        "name": "all",
        "type": "webhook",
        **SECRETS,
        "headers": {"Authorization": HEADER_SECRET},
        "server_url": "https://server.invalid",
        "topic": "alerts",
        "username": "user",
        "chat_id": "42",
    }
    return NotificationService(**{**values, **fields})


# ---------------------------------------------------------------------------
# Masking
# ---------------------------------------------------------------------------


def test_placeholder_and_masked_fields():
    assert PLACEHOLDER == "********"
    assert MASKED_SERVICE_FIELDS == (
        "url",
        "password",
        "bot_token",
        "access_token",
        "app_token",
        "user_key",
        "api_token",
    )


@pytest.mark.parametrize("value", ["real-value", "x"])
@pytest.mark.parametrize("field", MASKED_SERVICE_FIELDS)
def test_mask_service_masks_each_credential_field(field, value):
    service = NotificationService.model_validate({"name": "s", "type": "webhook", field: value})

    masked = mask_service(service)

    assert getattr(masked, field) == PLACEHOLDER
    assert getattr(service, field) == value


@pytest.mark.parametrize("empty", [None, ""])
@pytest.mark.parametrize("field", MASKED_SERVICE_FIELDS)
def test_mask_service_leaves_unset_credentials_as_they_are(field, empty):
    masked = mask_service(NotificationService(name="s", type="webhook", **{field: empty}))

    assert getattr(masked, field) == empty


def test_mask_service_leaves_non_credential_fields_alone():
    service = _full_service(enabled=False)

    masked = mask_service(service)

    for field in ("name", "type", "enabled", "username", "chat_id", "topic", "server_url"):
        assert getattr(masked, field) == getattr(service, field)


def test_mask_service_masks_header_values_and_keeps_keys():
    service = NotificationService(
        name="s", type="webhook", headers={"Authorization": HEADER_SECRET, "X-Empty": ""}
    )

    masked = mask_service(service)

    assert masked.headers == {"Authorization": PLACEHOLDER, "X-Empty": ""}
    assert service.headers == {"Authorization": HEADER_SECRET, "X-Empty": ""}


def test_mask_service_keeps_missing_headers_missing():
    assert mask_service(NotificationService(name="s", type="webhook")).headers is None


def _config_with_credentials() -> AutoHealConfig:
    config = AutoHealConfig()
    config.alerts.webhook = ALERT_SECRET
    config.uptime_kuma.server_url = KUMA_URL
    config.uptime_kuma.username = "kuma-user"
    config.uptime_kuma.api_token = KUMA_SECRET
    config.notifications.services = [_full_service()]
    return config


def test_mask_config_masks_every_credential_without_changing_the_original():
    config = _config_with_credentials()
    original = config.model_dump()

    masked = mask_config(config)

    assert masked.alerts.webhook == PLACEHOLDER
    assert masked.uptime_kuma.api_token == PLACEHOLDER
    assert masked.uptime_kuma.server_url == KUMA_URL
    assert masked.uptime_kuma.username == "kuma-user"
    assert masked.notifications.services == [mask_service(_full_service())]
    assert config.model_dump() == original


def test_mask_config_leaves_unset_credentials_as_they_are():
    masked = mask_config(AutoHealConfig())

    assert masked.alerts.webhook is None
    assert masked.uptime_kuma.api_token == ""
    assert masked == AutoHealConfig()


def _marked(model: type[BaseModel]) -> Any:
    """``model`` with a marker in every string field and header value."""
    values: dict[str, Any] = {}
    for name, field in model.model_fields.items():
        if field.annotation in (str, str | None):
            values[name] = f"marker-{name}"
        elif field.annotation == dict[str, str] | None:
            values[name] = {"X-Marker": f"marker-{name}"}
        else:
            # A field of another type could hold a credential: teach this helper about it
            assert field.annotation in (bool, int), f"{model.__name__}.{name}"
    return model(**values)


@pytest.mark.parametrize(
    ("model", "visible"),
    [
        (NotificationService, {"name", "type", "username", "chat_id", "topic", "server_url"}),
        (AlertsConfig, set()),
        (UptimeKumaConfig, {"server_url", "username"}),
    ],
    ids=["service", "alerts", "uptime-kuma"],
)
def test_only_allowlisted_string_fields_are_returned_unmasked(model, visible):
    """A new field holding a credential fails here until it is masked."""
    marked = _marked(model)
    config = AutoHealConfig()
    if model is NotificationService:
        config.notifications.services = [marked]
        masked = mask_config(config).notifications.services[0]
    else:
        attribute = "alerts" if model is AlertsConfig else "uptime_kuma"
        setattr(config, attribute, marked)
        masked = getattr(mask_config(config), attribute)

    assert {name for name, value in masked if "marker-" in str(value)} == visible


# ---------------------------------------------------------------------------
# The write rule for one credential
# ---------------------------------------------------------------------------


def test_placeholder_keeps_the_stored_value_for_the_same_destination():
    assert _keep("f", PLACEHOLDER, "stored", same_destination=True) == "stored"


@pytest.mark.parametrize(
    ("stored", "same_destination"),
    [("stored", False), (None, True), ("", True), (None, False)],
    ids=["changed-destination", "nothing-stored", "empty-stored", "neither"],
)
def test_placeholder_is_rejected_otherwise(stored, same_destination):
    with pytest.raises(MaskedCredentialError) as exc_info:
        _keep("field", PLACEHOLDER, stored, same_destination=same_destination)

    assert str(exc_info.value) == _message("field")


@pytest.mark.parametrize("same_destination", [True, False])
@pytest.mark.parametrize("value", [None, "", "new-value"])
def test_any_other_value_is_kept_as_sent(value, same_destination):
    # An empty value clears the credential, even for a changed destination.
    assert _keep("f", value, "stored", same_destination=same_destination) == value


def test_error_is_a_value_error_naming_the_field_only():
    error = MaskedCredentialError("headers.Authorization")

    assert isinstance(error, ValueError)
    assert str(error) == _message("headers.Authorization")


# ---------------------------------------------------------------------------
# Destination
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("field", "value", "changes"),
    [
        ("type", "discord", True),
        ("url", "https://other.invalid", True),
        ("server_url", "https://other.invalid", True),
        ("name", "renamed", False),
        ("topic", "other", False),
        ("username", "other", False),
        ("chat_id", "7", False),
        ("enabled", False, False),
        ("password", "other", False),
        ("headers", {"Host": "x"}, True),
        ("headers", {"X-Other": "x"}, False),
    ],
)
def test_destination_is_type_url_server_url_and_host_header(field, value, changes):
    base = _full_service()

    assert _destination(base) == ("webhook", SECRETS["url"], "https://server.invalid", ())
    assert (_destination(_full_service(**{field: value})) != _destination(base)) is changes


# ---------------------------------------------------------------------------
# Restoring a service
# ---------------------------------------------------------------------------


def test_masked_service_restores_to_the_stored_service():
    stored = _full_service()

    assert restore_service(mask_service(stored), stored) == stored


def test_restore_service_does_not_change_its_arguments():
    stored = _full_service()
    incoming = mask_service(stored)
    before = (stored.model_dump(), incoming.model_dump())

    restore_service(incoming, stored)

    assert (stored.model_dump(), incoming.model_dump()) == before


@pytest.mark.parametrize("field", MASKED_SERVICE_FIELDS)
def test_placeholder_for_a_new_service_is_rejected(field):
    incoming = NotificationService.model_validate(
        {"name": "new", "type": "webhook", field: PLACEHOLDER}
    )

    with pytest.raises(MaskedCredentialError) as exc_info:
        restore_service(incoming, None)

    assert str(exc_info.value) == _message(field)


def test_new_service_with_real_values_is_kept_as_sent():
    incoming = _full_service()

    assert restore_service(incoming, None) == incoming


def test_masked_url_is_rejected_when_the_type_changes():
    incoming = mask_service(_full_service(type="discord"))

    with pytest.raises(MaskedCredentialError) as exc_info:
        restore_service(incoming, _full_service())

    assert str(exc_info.value) == _message("url")


@pytest.mark.parametrize("field", [f for f in MASKED_SERVICE_FIELDS if f != "url"])
@pytest.mark.parametrize(
    "change",
    [
        {"url": "https://attacker.invalid"},
        {"server_url": "https://attacker.invalid"},
        {"type": "discord"},
    ],
    ids=["url", "server-url", "type"],
)
def test_masked_secret_is_rejected_when_the_destination_changes(field, change):
    incoming = _full_service(**change).model_copy(update={field: PLACEHOLDER})

    with pytest.raises(MaskedCredentialError) as exc_info:
        restore_service(incoming, _full_service())

    assert str(exc_info.value) == _message(field)


def test_new_values_are_kept_when_the_destination_changes():
    incoming = _full_service(
        url="https://new.invalid", password="new-password", headers={"Authorization": "new"}
    )

    assert restore_service(incoming, _full_service()) == incoming


@pytest.mark.parametrize("empty", [None, ""])
def test_empty_values_clear_even_when_the_destination_changes(empty):
    incoming = NotificationService(
        name="all",
        type="webhook",
        url="https://new.invalid",
        password=empty,
        api_token=empty,
        headers=None,
    )

    restored = restore_service(incoming, _full_service())

    assert (restored.password, restored.api_token, restored.headers) == (empty, empty, None)


def test_omitted_fields_are_cleared_because_the_body_replaces_the_service():
    incoming = NotificationService(name="all", type="webhook", url=PLACEHOLDER)

    restored = restore_service(incoming, _full_service())

    assert restored.url == SECRETS["url"]
    assert restored.password is None
    assert restored.headers is None
    assert restored.topic is None


def test_restored_service_keeps_the_sent_name():
    incoming = mask_service(_full_service(name="renamed"))

    restored = restore_service(incoming, _full_service())

    assert restored == _full_service(name="renamed")


# ---------------------------------------------------------------------------
# Passwords in a server_url
# ---------------------------------------------------------------------------

URL_PASSWORD = "url-password-secret"
SERVER_URL = f"https://proxy-user:{URL_PASSWORD}@gotify.invalid:8443/base?x=1#frag"
MASKED_SERVER_URL = f"https://proxy-user:{PLACEHOLDER}@gotify.invalid:8443/base?x=1#frag"


def _gotify(server_url: str | None = SERVER_URL, **fields: Any) -> NotificationService:
    return NotificationService(
        name="g", type="gotify", server_url=server_url, app_token="app-token-secret", **fields
    )


@pytest.mark.parametrize(
    ("server_url", "masked"),
    [
        (SERVER_URL, MASKED_SERVER_URL),
        ("http://:pw@host", f"http://:{PLACEHOLDER}@host"),
        ("http://user:p:w@host/a@b", f"http://user:{PLACEHOLDER}@host/a@b"),
        ("https:\t//u:p@gotify.invalid", f"https:\t//u:{PLACEHOLDER}@gotify.invalid"),
        ("https:/\n/u:p@gotify.invalid", f"https:/\n/u:{PLACEHOLDER}@gotify.invalid"),
        ("//u:p@gotify.invalid:8080", f"//u:{PLACEHOLDER}@gotify.invalid:8080"),
        ("/\t/u:p@gotify.invalid", f"/\t/u:{PLACEHOLDER}@gotify.invalid"),
        (" //u:p@gotify.invalid", f" //u:{PLACEHOLDER}@gotify.invalid"),
        (" http://u:p@gotify.invalid", f" http://u:{PLACEHOLDER}@gotify.invalid"),
        ("\x01//u:p@gotify.invalid", f"\x01//u:{PLACEHOLDER}@gotify.invalid"),
        (" \x01 /\t/u:p@gotify.invalid", f" \x01 /\t/u:{PLACEHOLDER}@gotify.invalid"),
        ("http://user@host", "http://user@host"),
        ("http://user:@host", "http://user:@host"),
        ("https://host:8080/a@b?c=d@e", "https://host:8080/a@b?c=d@e"),
        ("not a url", "not a url"),
        ("", ""),
        (None, None),
    ],
)
def test_mask_service_masks_only_a_password_in_the_server_url(server_url, masked):
    service = _gotify(server_url)

    assert mask_service(service).server_url == masked
    assert service.server_url == server_url


def test_mask_config_masks_a_server_url_password():
    config = AutoHealConfig()
    config.notifications.services = [_gotify()]

    assert mask_config(config).notifications.services[0].server_url == MASKED_SERVER_URL


@pytest.mark.parametrize("prefix", ["//", " //"])
def test_a_masked_scheme_relative_server_url_is_restored_like_any_other(prefix):
    stored = _gotify(f"{prefix}u:secret@gotify.invalid:8080/base")
    incoming = _gotify(f"{prefix}u:********@gotify.invalid:8080/base")

    assert restore_service(incoming, stored).server_url == stored.server_url
    with pytest.raises(MaskedCredentialError):
        restore_service(_gotify(f"{prefix}u:********@attacker.invalid:8080/base"), stored)


def test_a_long_run_of_spaces_is_not_a_url_with_a_password():
    # Linear-time guard: with backtracking quantifiers this input took tens of seconds.
    value = " " * 100_000

    assert mask_service(_gotify(value)).server_url == value


def test_masked_server_url_keeps_the_stored_password_and_the_other_credentials():
    stored = _gotify()
    incoming = _gotify(MASKED_SERVER_URL)
    incoming.app_token = PLACEHOLDER

    restored = restore_service(incoming, stored)

    assert restored.server_url == SERVER_URL
    assert restored.app_token == "app-token-secret"


@pytest.mark.parametrize(
    "changed",
    [
        "http://proxy-user:********@gotify.invalid:8443/base?x=1#frag",
        "https://other-user:********@gotify.invalid:8443/base?x=1#frag",
        "https://proxy-user:********@attacker.invalid:8443/base?x=1#frag",
        "https://proxy-user:********@gotify.invalid:9443/base?x=1#frag",
        "https://proxy-user:********@gotify.invalid:8443/other?x=1#frag",
        "https://proxy-user:********@gotify.invalid:8443/base?x=2#frag",
        "https://proxy-user:********@gotify.invalid:8443/base?x=1#other",
        "https://proxy-user:********@gotify.invalid:8443/base",
        "https://proxy-user:********@gotify.invalid:8443/base?x=1#frag/",
    ],
    ids=[
        "scheme",
        "username",
        "host",
        "port",
        "path",
        "query",
        "fragment",
        "no-query-or-fragment",
        "fragment-suffix",
    ],
)
def test_masked_server_url_is_rejected_when_any_part_of_the_url_changes(changed):
    with pytest.raises(MaskedCredentialError) as exc_info:
        restore_service(_gotify(changed), _gotify())

    assert str(exc_info.value) == _message("server_url")


@pytest.mark.parametrize(
    ("stored", "incoming_type", "headers"),
    [
        (None, "gotify", None),
        (_gotify(), "ntfy", None),
        (_gotify(), "gotify", {"Host": "evil.invalid"}),
        (_gotify("https://gotify.invalid:8443/base?x=1#frag"), "gotify", None),
    ],
    ids=["new-service", "type-changed", "host-header-added", "stored-without-password"],
)
def test_masked_server_url_is_rejected_without_a_matching_stored_service(
    stored, incoming_type, headers
):
    incoming = NotificationService(
        name="g", type=incoming_type, server_url=MASKED_SERVER_URL, headers=headers
    )

    with pytest.raises(MaskedCredentialError) as exc_info:
        restore_service(incoming, stored)

    assert str(exc_info.value) == _message("server_url")


def test_a_new_server_url_password_is_kept_and_other_credentials_still_restore():
    new_url = "https://proxy-user:new-password@gotify.invalid:8443/base?x=1#frag"
    incoming = _gotify(new_url)
    incoming.app_token = PLACEHOLDER

    restored = restore_service(incoming, _gotify())

    assert restored.server_url == new_url
    assert restored.app_token == "app-token-secret"


def test_a_new_server_url_host_still_rejects_other_masked_credentials():
    incoming = _gotify("https://proxy-user:new-password@attacker.invalid:8443/base")
    incoming.app_token = PLACEHOLDER

    with pytest.raises(MaskedCredentialError) as exc_info:
        restore_service(incoming, _gotify())

    assert str(exc_info.value) == _message("app_token")


def test_removing_the_server_url_password_clears_it():
    incoming = _gotify("https://proxy-user@gotify.invalid:8443/base?x=1#frag")

    assert restore_service(incoming, _gotify()).server_url == incoming.server_url


def test_userinfo_is_not_part_of_the_destination():
    assert _destination(_gotify()) == _destination(_gotify(MASKED_SERVER_URL))
    assert _destination(_gotify()) != _destination(_gotify("https://gotify.invalid:8443/base"))


# ---------------------------------------------------------------------------
# Headers
# ---------------------------------------------------------------------------


def test_header_placeholders_restore_key_by_key_and_unsent_keys_are_dropped():
    stored = {"Authorization": HEADER_SECRET, "X-Other": "other-secret"}
    incoming = {"Authorization": PLACEHOLDER, "X-New": "plain"}

    restored = _restore_headers(incoming, stored, same_destination=True)

    assert restored == {"Authorization": HEADER_SECRET, "X-New": "plain"}
    assert incoming == {"Authorization": PLACEHOLDER, "X-New": "plain"}


@pytest.mark.parametrize(
    ("incoming_key", "stored", "same_destination"),
    [
        ("X-Missing", {"Authorization": HEADER_SECRET}, True),
        ("authorization", {"Authorization": HEADER_SECRET}, True),
        ("Authorization", {"Authorization": HEADER_SECRET}, False),
        ("Authorization", None, True),
        ("Authorization", {"Authorization": ""}, True),
    ],
    ids=["missing-key", "different-case", "changed-destination", "no-stored-headers", "empty"],
)
def test_header_placeholder_is_rejected_without_a_matching_stored_value(
    incoming_key, stored, same_destination
):
    with pytest.raises(MaskedCredentialError) as exc_info:
        _restore_headers({incoming_key: PLACEHOLDER}, stored, same_destination=same_destination)

    assert str(exc_info.value) == _message(f"headers.{incoming_key}")


@pytest.mark.parametrize("stored", [None, {"Authorization": HEADER_SECRET}])
def test_missing_headers_stay_missing(stored):
    assert _restore_headers(None, stored, same_destination=True) is None


def test_header_placeholder_is_rejected_when_the_url_changes():
    incoming = NotificationService(
        name="all",
        type="webhook",
        url="https://attacker.invalid",
        headers={"Authorization": PLACEHOLDER},
    )

    with pytest.raises(MaskedCredentialError) as exc_info:
        restore_service(incoming, _full_service())

    assert str(exc_info.value) == _message("headers.Authorization")


@pytest.mark.parametrize(
    ("stored_headers", "incoming_headers"),
    [
        ({"Authorization": HEADER_SECRET}, {"Authorization": PLACEHOLDER, "Host": "evil.invalid"}),
        (
            {"Authorization": HEADER_SECRET, "Host": "good.invalid"},
            {"Authorization": PLACEHOLDER, "host": "evil.invalid"},
        ),
        (
            {"Authorization": HEADER_SECRET, "Host": "good.invalid"},
            {"Authorization": PLACEHOLDER},
        ),
    ],
    ids=["host-added", "host-changed-case-insensitive", "host-removed"],
)
def test_host_header_override_counts_as_a_destination_change(stored_headers, incoming_headers):
    stored = NotificationService(
        name="all", type="webhook", url="https://hook.example/s", headers=stored_headers
    )
    incoming = NotificationService(
        name="all", type="webhook", url=PLACEHOLDER, headers=incoming_headers
    )

    with pytest.raises(MaskedCredentialError):
        restore_service(incoming, stored)


def test_masked_header_is_rejected_when_a_host_header_is_added_to_the_same_url():
    stored = NotificationService(
        name="all",
        type="webhook",
        url="https://hook.example/s",
        headers={"Authorization": HEADER_SECRET},
    )
    incoming = stored.model_copy(
        update={"headers": {"Authorization": PLACEHOLDER, "Host": "evil.invalid"}}
    )

    with pytest.raises(MaskedCredentialError) as exc_info:
        restore_service(incoming, stored)

    assert str(exc_info.value) == _message("headers.Authorization")


@pytest.mark.parametrize(
    "incoming_headers",
    [
        {"Host": "evil.invalid"},
        {"Host": PLACEHOLDER, "host": "evil.invalid"},
        {" host ": "evil.invalid"},
    ],
    ids=["url-only", "duplicate-case-last-wins", "padded-name"],
)
def test_masked_url_is_rejected_when_only_the_host_header_differs(incoming_headers):
    stored = NotificationService(
        name="all",
        type="webhook",
        url="https://hook.example/s",
        headers={"Host": "good.invalid"},
    )
    incoming = NotificationService(
        name="all", type="webhook", url=PLACEHOLDER, headers=incoming_headers
    )

    with pytest.raises(MaskedCredentialError):
        restore_service(incoming, stored)


@pytest.mark.parametrize(
    ("stored_headers", "incoming_headers"),
    [
        ({"Host": "a.invalid", "host": "b.invalid"}, {"host": PLACEHOLDER, "Host": PLACEHOLDER}),
        ({"Host": "good.invalid"}, {"host": PLACEHOLDER}),
    ],
    ids=["reordered-duplicates", "masked-under-another-case"],
)
def test_masked_host_header_is_resolved_by_key(stored_headers, incoming_headers):
    stored = NotificationService(
        name="all", type="webhook", url="https://hook.example/s", headers=stored_headers
    )
    incoming = NotificationService(
        name="all", type="webhook", url=PLACEHOLDER, headers=incoming_headers
    )

    with pytest.raises(MaskedCredentialError):
        restore_service(incoming, stored)


def test_masked_host_header_and_unchanged_destination_still_restore():
    headers = {"Authorization": HEADER_SECRET, "Host": "good.invalid"}
    stored = NotificationService(
        name="all", type="webhook", url="https://hook.example/s", headers=headers
    )
    incoming = NotificationService(
        name="all",
        type="webhook",
        url=PLACEHOLDER,
        headers={"Authorization": PLACEHOLDER, "Host": PLACEHOLDER},
    )

    assert restore_service(incoming, stored).headers == headers


# ---------------------------------------------------------------------------
# Restoring a list of services, the Uptime Kuma token and the whole configuration
# ---------------------------------------------------------------------------


def test_restore_services_matches_by_name_and_keeps_order():
    first = _full_service(name="a", password="password-a")
    second = _full_service(name="b", password="password-b")
    incoming = [mask_service(second), mask_service(first)]

    assert restore_services(incoming, [first, second]) == [second, first]


def test_restore_services_rejects_a_placeholder_for_an_unknown_name():
    incoming = [mask_service(_full_service(name="renamed"))]

    with pytest.raises(MaskedCredentialError):
        restore_services(incoming, [_full_service()])


def test_restore_services_keeps_new_services_with_real_values():
    new = _full_service(name="new")

    assert restore_services([new], [_full_service()]) == [new]


def _kuma(server_url: str = KUMA_URL, api_token: str = KUMA_SECRET) -> UptimeKumaConfig:
    return UptimeKumaConfig(server_url=server_url, api_token=api_token)


@pytest.mark.parametrize("server_url", [KUMA_URL, f"  {KUMA_URL}\n"])
def test_kuma_placeholder_keeps_the_stored_token_for_the_stored_url(server_url):
    assert restore_uptime_kuma_token(server_url, PLACEHOLDER, _kuma()) == KUMA_SECRET
    assert restore_uptime_kuma_token(KUMA_URL, PLACEHOLDER, _kuma(server_url)) == KUMA_SECRET


@pytest.mark.parametrize(
    ("server_url", "stored"),
    [("http://attacker.invalid", _kuma()), (KUMA_URL, _kuma(api_token="")), ("", _kuma("", ""))],
    ids=["changed-url", "no-stored-token", "nothing-configured"],
)
def test_kuma_placeholder_is_rejected_otherwise(server_url, stored):
    with pytest.raises(MaskedCredentialError) as exc_info:
        restore_uptime_kuma_token(server_url, PLACEHOLDER, stored)

    assert str(exc_info.value) == _message("uptime_kuma.api_token")


@pytest.mark.parametrize("token", ["", "new-token"])
def test_kuma_token_other_than_the_placeholder_is_kept(token):
    assert restore_uptime_kuma_token("http://other.invalid", token, _kuma()) == token


def test_masked_config_restores_to_the_current_config():
    current = _config_with_credentials()
    incoming = mask_config(current)
    before = incoming.model_dump()

    assert restore_config(incoming, current) == current
    assert incoming.model_dump() == before


def test_restore_config_keeps_other_changes():
    current = _config_with_credentials()
    incoming = mask_config(current)
    incoming.monitor.interval_seconds = 77
    incoming.alerts.webhook = "https://alerts.invalid/new"

    restored = restore_config(incoming, current)

    assert restored.monitor.interval_seconds == 77
    assert restored.alerts.webhook == "https://alerts.invalid/new"
    assert restored.uptime_kuma.api_token == KUMA_SECRET


def test_restore_config_rejects_a_masked_alert_webhook_with_none_stored():
    current = _config_with_credentials()
    incoming = mask_config(current)
    current.alerts.webhook = None

    with pytest.raises(MaskedCredentialError) as exc_info:
        restore_config(incoming, current)

    assert str(exc_info.value) == _message("alerts.webhook")


def test_restore_config_rejects_a_masked_kuma_token_for_another_server():
    current = _config_with_credentials()
    incoming = mask_config(current)
    incoming.uptime_kuma.server_url = "http://attacker.invalid"

    with pytest.raises(MaskedCredentialError) as exc_info:
        restore_config(incoming, current)

    assert str(exc_info.value) == _message("uptime_kuma.api_token")


def test_restore_config_rejects_masked_values_for_an_unknown_service():
    current = _config_with_credentials()
    incoming = mask_config(current)
    incoming.notifications.services[0].name = "renamed"

    with pytest.raises(MaskedCredentialError) as exc_info:
        restore_config(incoming, current)

    assert str(exc_info.value) == _message("url")


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

ALL_SECRETS = [*SECRETS.values(), HEADER_SECRET, ALERT_SECRET, KUMA_SECRET]


async def _call(method: str, path: str, payload: object = None) -> tuple[int, str]:
    status, body, _headers = await _request(
        method,
        path,
        request_headers={"content-type": "application/json"},
        body=b"" if payload is None else json.dumps(payload).encode(),
    )
    return status, body.decode()


def _assert_no_secret(text: str) -> None:
    leaked = [secret for secret in ALL_SECRETS if secret in text]
    assert leaked == []


@pytest.fixture
def stored_credentials(monkeypatch):
    """Store every kind of credential, with no Docker client or engine."""
    monkeypatch.setattr("app.api.state.docker_client", None)
    monkeypatch.setattr("app.api.state.monitoring_engine", None)
    config_manager.update_config(_config_with_credentials())
    return config_manager.get_config()


@pytest.fixture
def sent_tests(monkeypatch) -> AsyncMock:
    sent = AsyncMock(return_value={"success": True, "message": "Test sent"})
    monkeypatch.setattr("app.api.state.notification_manager.send_test", sent)
    return sent


@pytest.mark.asyncio
async def test_no_route_returns_a_stored_credential(stored_credentials, sent_tests):
    responses: list[tuple[int, str]] = []

    responses.append(await _call("GET", "/api/status"))
    responses.append(await _call("GET", "/api/notifications/config"))
    status, config_text = await _call("GET", "/api/config")
    responses.append((status, config_text))
    config_body = json.loads(config_text)
    masked_service = config_body["notifications"]["services"][0]
    assert masked_service == mask_service(_full_service()).model_dump()

    responses.append(await _call("PUT", "/api/config", config_body))
    responses.append(
        await _call("PUT", "/api/notifications/config", {"services": [masked_service]})
    )
    responses.append(await _call("PUT", "/api/notifications/services/all", masked_service))
    responses.append(await _call("POST", "/api/notifications/test", masked_service))
    responses.append(
        await _call(
            "POST",
            "/api/notifications/services",
            {"name": "added", "type": "webhook", "url": SECRETS["url"], "password": "p"},
        )
    )
    # Rejected bodies: neither FastAPI nor the model echoes the submitted values.
    rejected = (
        {"alerts": {"webhook": [ALERT_SECRET]}},
        {"uptime_kuma": {"api_token": {"value": KUMA_SECRET}}},
        {"notifications": {"services": [{"name": "x", "url": SECRETS["url"]}]}},
    )
    responses.extend([await _call("PUT", "/api/config", body) for body in rejected])

    assert [status for status, _ in responses] == [200] * 8 + [422] * 3
    for _status, text in responses:
        _assert_no_secret(text)
    # The masked round trips kept every stored value.
    saved = config_manager.get_config()
    assert (saved.alerts, saved.uptime_kuma) == (
        stored_credentials.alerts,
        stored_credentials.uptime_kuma,
    )
    assert saved.notifications.services[0] == _full_service()
    assert sent_tests.await_args.args[0] == _full_service()


@pytest.mark.asyncio
async def test_a_server_url_password_is_masked_in_responses_and_restored_on_write(
    stored_credentials, sent_tests
):
    config = config_manager.get_config()
    config.notifications.services = [_gotify()]
    config_manager.update_config(config)

    for path in ("/api/config", "/api/status", "/api/notifications/config"):
        status, text = await _call("GET", path)
        assert status == 200
        assert URL_PASSWORD not in text
        assert MASKED_SERVER_URL in text
    status, text = await _call("GET", "/api/config/export")
    assert status == 200
    assert SERVER_URL in text

    masked = mask_service(_gotify()).model_dump()
    status, text = await _call("PUT", "/api/notifications/services/g", masked)
    assert (status, URL_PASSWORD in text) == (200, False)
    status, _text = await _call("POST", "/api/notifications/test", masked)
    assert status == 200
    assert sent_tests.await_args.args[0].server_url == SERVER_URL
    assert config_manager.get_config().notifications.services == [_gotify()]

    attack = {**masked, "server_url": "https://x:********@attacker.invalid"}
    status, text = await _call("PUT", "/api/notifications/services/g", attack)
    assert status == 422
    assert URL_PASSWORD not in text
    assert config_manager.get_config().notifications.services == [_gotify()]


@pytest.mark.asyncio
async def test_status_masks_the_config_it_returns(stored_credentials):
    status, text = await _call("GET", "/api/status")

    config = json.loads(text)["config"]
    assert status == 200
    assert config == mask_config(stored_credentials).model_dump()


@pytest.mark.asyncio
async def test_export_still_returns_every_stored_credential(stored_credentials):
    status, text = await _call("GET", "/api/config/export")

    assert status == 200
    exported = json.loads(text)
    exported.pop("custom_health_checks")
    assert exported == stored_credentials.model_dump(mode="json")


def _attack_bodies() -> list[tuple[str, str, dict[str, Any]]]:
    """Requests that point a saved service's masked credential at another destination."""
    masked = mask_service(_full_service()).model_dump()
    at_url = {**masked, "url": "https://attacker.invalid"}
    at_server = {**masked, "server_url": "https://attacker.invalid"}
    return [
        ("PUT", "/api/notifications/services/all", at_url),
        ("PUT", "/api/notifications/services/all", at_server),
        ("PUT", "/api/notifications/config", {"services": [at_url]}),
        ("PUT", "/api/notifications/config", {"services": [at_server]}),
        ("POST", "/api/notifications/test", at_url),
        ("POST", "/api/notifications/test", at_server),
        ("POST", "/api/notifications/services", {**masked, "name": "copy"}),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "path", "body"), _attack_bodies())
async def test_masked_credential_cannot_be_sent_to_another_destination(
    stored_credentials, sent_tests, method, path, body
):
    status, text = await _call(method, path, body)

    assert status == 422
    assert json.loads(text)["detail"].endswith(
        "the masked value can only be kept for the same service and destination; "
        "enter the credential again"
    )
    _assert_no_secret(text)
    sent_tests.assert_not_awaited()
    assert config_manager.get_config() == stored_credentials


@pytest.mark.asyncio
async def test_unsaved_test_resolves_placeholders_against_the_service_with_its_name(
    stored_credentials, sent_tests
):
    body = {
        "name": "all",
        "type": "webhook",
        "url": PLACEHOLDER,
        "server_url": "https://server.invalid",
        "password": PLACEHOLDER,
    }

    status, _text = await _call("POST", "/api/notifications/test", body)

    assert status == 200
    sent = sent_tests.await_args.args[0]
    assert (sent.url, sent.password, sent.api_token) == (SECRETS["url"], SECRETS["password"], None)
    assert config_manager.get_config() == stored_credentials


@pytest.mark.asyncio
async def test_unsaved_test_rejects_placeholders_for_a_duplicated_name(
    stored_credentials, sent_tests
):
    config = config_manager.get_config()
    config.notifications.services = [
        _full_service(),
        _full_service(url="https://other.invalid/hook", password="other-password"),
    ]
    config_manager.update_config(config)
    body = {"name": "all", "type": "webhook", "url": PLACEHOLDER, "password": PLACEHOLDER}

    status, text = await _call("POST", "/api/notifications/test", body)

    assert status == 422
    assert json.loads(text) == {"detail": _message("url")}
    sent_tests.assert_not_awaited()
    # Real values for the same name are still sent as given.
    real = {"name": "all", "type": "webhook", "url": "https://new.invalid/hook"}
    status, _text = await _call("POST", "/api/notifications/test", real)
    assert status == 200
    assert sent_tests.await_args.args[0].url == "https://new.invalid/hook"


@pytest.mark.asyncio
async def test_unsaved_test_rejects_placeholders_for_an_unknown_service(
    stored_credentials, sent_tests
):
    body = {"name": "unknown", "type": "webhook", "url": PLACEHOLDER}

    status, text = await _call("POST", "/api/notifications/test", body)

    assert status == 422
    assert json.loads(text) == {"detail": _message("url")}
    sent_tests.assert_not_awaited()


@pytest.mark.asyncio
async def test_renamed_service_keeps_its_masked_credentials(stored_credentials):
    body = {**mask_service(_full_service()).model_dump(), "name": "renamed"}

    status, text = await _call("PUT", "/api/notifications/services/all", body)

    assert status == 200
    assert json.loads(text)["service"] == mask_service(_full_service(name="renamed")).model_dump()
    assert config_manager.get_config().notifications.services == [_full_service(name="renamed")]


@pytest.mark.asyncio
async def test_notifications_config_put_without_services_keeps_them(stored_credentials):
    status, text = await _call("PUT", "/api/notifications/config", {"enabled": True})

    assert status == 200
    assert json.loads(text)["config"]["services"] == [mask_service(_full_service()).model_dump()]
    assert config_manager.get_config().notifications.services == [_full_service()]


@pytest.mark.asyncio
async def test_kuma_masked_token_cannot_be_sent_to_another_server(
    stored_credentials, monkeypatch, docker_client
):
    monkeypatch.setattr("app.api.state.docker_client", docker_client)
    built: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        "app.uptime_kuma.uptime_kuma_client.UptimeKumaClient", lambda *a: built.append(a)
    )
    body = {"server_url": "http://attacker.invalid", "api_token": PLACEHOLDER}

    test_status, test_text = await _call("POST", "/api/uptime-kuma/test-connection", body)
    enable_status, enable_text = await _call("POST", "/api/uptime-kuma/enable", body)

    assert (test_status, enable_status) == (422, 422)
    assert json.loads(test_text) == {"detail": _message("uptime_kuma.api_token")}
    assert json.loads(enable_text) == {"detail": _message("uptime_kuma.api_token")}
    assert built == []
    assert config_manager.get_config() == stored_credentials


def test_empty_and_unset_destination_fields_are_the_same_destination():
    stored = NotificationService(
        name="tg", type="telegram", bot_token="real", chat_id="1", url="", server_url=""
    )
    incoming = NotificationService(
        name="tg", type="telegram", bot_token=PLACEHOLDER, chat_id="1", url=None, server_url=None
    )

    assert _destination(stored) == ("telegram", None, None, ())
    assert restore_service(incoming, stored).bot_token == "real"


def test_kuma_token_placeholder_is_rejected_for_a_non_string_url():
    stored = UptimeKumaConfig(server_url=KUMA_URL, api_token=KUMA_SECRET)

    with pytest.raises(MaskedCredentialError):
        restore_uptime_kuma_token(123, PLACEHOLDER, stored)


def test_placeholders_are_rejected_for_an_ambiguous_stored_name():
    first = NotificationService(name="dup", type="webhook", url="https://a.invalid/x")
    second = NotificationService(name="dup", type="webhook", url="https://b.invalid/y")
    unique = NotificationService(name="solo", type="webhook", url="https://c.invalid/z")
    stored = [first, second, unique]

    with pytest.raises(MaskedCredentialError):
        restore_services([mask_service(first)], stored)
    with pytest.raises(MaskedCredentialError):
        restore_services([mask_service(second)], stored)
    # Real values for a duplicated name, and placeholders for a unique name, still work.
    real = restore_services([first, second, mask_service(unique)], stored)
    assert [s.url for s in real] == [first.url, second.url, unique.url]


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [["x"], "a-string", 7], ids=["list", "str", "int"])
async def test_put_config_rejects_a_non_object_body_without_echoing_it(body):
    status, text = await _call("PUT", "/api/config", body)

    assert status == 422
    assert json.loads(text) == {"detail": "Request body must be a JSON object"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "route",
    [
        ("PUT", "/api/notifications/config"),
        ("POST", "/api/notifications/services"),
        ("PUT", "/api/notifications/services/all"),
        ("POST", "/api/uptime-kuma/test-connection"),
        ("POST", "/api/uptime-kuma/enable"),
    ],
)
@pytest.mark.parametrize("body", [[SECRETS["password"]], SECRETS["bot_token"], 7])
async def test_credential_routes_reject_a_non_object_body_without_echoing_it(
    stored_credentials, monkeypatch, docker_client, route, body
):
    monkeypatch.setattr("app.api.state.docker_client", docker_client)

    status, text = await _call(route[0], route[1], body)

    assert status == 422
    assert json.loads(text) == {"detail": "Request body must be a JSON object"}


@pytest.mark.asyncio
async def test_masked_edit_of_a_duplicated_name_changes_nothing(stored_credentials):
    first = _full_service(url="https://a.invalid/x", password="first")
    second = _full_service(url="https://b.invalid/y", password="second")
    config = config_manager.get_config()
    config.notifications.services = [first, second]
    config_manager.update_config(config)
    body = {**mask_service(second).model_dump(), "topic": "edited"}

    status, text = await _call("PUT", "/api/notifications/services/all", body)

    assert status == 422
    _assert_no_secret(text)
    assert config_manager.get_config().notifications.services == [first, second]


@pytest.mark.asyncio
async def test_rename_onto_an_existing_name_is_rejected(stored_credentials):
    other = _full_service(name="other")
    config = config_manager.get_config()
    config.notifications.services = [_full_service(), other]
    config_manager.update_config(config)
    body = {**mask_service(_full_service()).model_dump(), "name": "other"}

    status, text = await _call("PUT", "/api/notifications/services/all", body)

    assert status == 400
    assert json.loads(text) == {"detail": "Service with name 'other' already exists"}
    assert config_manager.get_config().notifications.services == [_full_service(), other]
