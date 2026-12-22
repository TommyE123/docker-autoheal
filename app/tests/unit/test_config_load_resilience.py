"""
Unit tests for ConfigManager._load_config()'s section-level failure handling.

Before this fix, any failure anywhere in AutoHealConfig(**data) - a single bad
field, section, or an unrecognized value - was caught by a blanket
except Exception and silently replaced the *entire* configuration with factory
defaults. This mirrors the per-record recovery _load_events() already does
for the events log (see test_events_persistence.py) but at the level of
AutoHealConfig's top-level sections: monitor, containers, restart, filters,
ui, alerts, observability, uptime_kuma, uptime_kuma_mappings, notifications.
"""

import json
from typing import Any
from unittest.mock import patch

import pytest

from app.config.config_manager import AutoHealConfig, ConfigManager, UnreadableExclusionsError
from app.monitor.selection import should_monitor


def _valid_config_dict() -> dict[str, Any]:
    """A full, valid config.json payload with every section customized away
    from its default, so a test can prove a section survived unchanged."""
    return {
        "monitor": {
            "interval_seconds": 45,
            "label_key": "custom-label",
            "label_value": "yes",
            "include_all": True,
        },
        "containers": {
            "selected": ["web"],
            "excluded": ["db"],
        },
        "restart": {
            "mode": "health",
            "cooldown_seconds": 90,
            "max_restarts": 5,
            "max_restarts_window_seconds": 900,
            "backoff": {"enabled": False, "initial_seconds": 20, "multiplier": 3.0},
            "respect_manual_stop": False,
        },
        "filters": {
            "whitelist_names": ["web-*"],
            "blacklist_names": ["db-*"],
            "whitelist_labels": [{"tier": "frontend"}],
            "blacklist_labels": [{"tier": "backend"}],
        },
        "ui": {
            "enable": True,
            "listen_address": "127.0.0.1",
            "listen_port": 4141,
            "allow_export_json": False,
            "allow_import_json": False,
            "max_log_entries": 200,
        },
        "alerts": {
            "enabled": True,
            "webhook": "https://example.com/hook",
            "notify_on_quarantine": False,
        },
        "observability": {
            "prometheus_enabled": False,
            "metrics_port": 9191,
            "log_format": "text",
            "log_level": "DEBUG",
        },
        "uptime_kuma": {
            "enabled": True,
            "server_url": "http://kuma:3001",
            "username": "admin",
            "api_token": "token",
            "auto_restart_on_down": False,
        },
        "uptime_kuma_mappings": [
            {
                "container_id": "web",
                "monitor_friendly_name": "Web Monitor",
                "auto_mapped": True,
            }
        ],
        "notifications": {
            "enabled": True,
            "services": [{"name": "discord-alerts", "type": "discord", "enabled": True}],
            "event_filters": ["restart"],
        },
    }


def _write_config(manager, payload) -> None:
    manager.CONFIG_FILE.write_text(json.dumps(payload))


def test_fully_valid_config_loads_unchanged(isolated_config_manager):
    payload = _valid_config_dict()
    _write_config(isolated_config_manager, payload)

    config = isolated_config_manager._load_config()

    assert config.monitor.interval_seconds == 45
    assert config.containers.selected == ["web"]
    assert config.restart.mode == "health"
    assert config.restart.cooldown_seconds == 90
    assert config.filters.whitelist_names == ["web-*"]
    assert config.ui.listen_port == 4141
    assert config.alerts.webhook == "https://example.com/hook"
    assert config.observability.log_level == "DEBUG"
    assert config.uptime_kuma.server_url == "http://kuma:3001"
    assert len(config.uptime_kuma_mappings) == 1
    assert config.uptime_kuma_mappings[0].container_id == "web"
    assert config.notifications.services[0].name == "discord-alerts"


def test_single_invalid_section_only_resets_that_section(isolated_config_manager, caplog):
    payload = _valid_config_dict()
    # cooldown_seconds must be an int; this makes the whole 'restart' section fail.
    payload["restart"]["cooldown_seconds"] = "not-a-number"
    _write_config(isolated_config_manager, payload)

    config = isolated_config_manager._load_config()

    # The broken section falls back to its own defaults.
    default_restart = AutoHealConfig().restart
    assert config.restart == default_restart

    # Every other section is kept exactly as loaded from disk.
    assert config.monitor.interval_seconds == 45
    assert config.containers.selected == ["web"]
    assert config.filters.whitelist_names == ["web-*"]
    assert config.ui.listen_port == 4141
    assert config.alerts.webhook == "https://example.com/hook"
    assert config.observability.log_level == "DEBUG"
    assert config.uptime_kuma.server_url == "http://kuma:3001"
    assert len(config.uptime_kuma_mappings) == 1
    assert config.notifications.services[0].name == "discord-alerts"

    assert "Resetting config section 'restart' to defaults" in caplog.text


def test_invalid_restart_mode_resets_restart_section_without_logging_the_value(
    isolated_config_manager, caplog
):
    payload = _valid_config_dict()
    payload["restart"]["mode"] = "SECRET-MODE-123"
    _write_config(isolated_config_manager, payload)

    config = isolated_config_manager._load_config()

    assert config.restart == AutoHealConfig().restart
    assert config.restart.mode == "on-failure"
    assert config.monitor.interval_seconds == 45
    assert "Resetting config section 'restart' to defaults" in caplog.text
    assert "SECRET-MODE-123" not in caplog.text


def test_multiple_invalid_sections_are_each_reset_independently(isolated_config_manager, caplog):
    payload = _valid_config_dict()
    payload["restart"]["cooldown_seconds"] = "not-a-number"
    payload["ui"]["listen_port"] = "not-a-port"
    payload["uptime_kuma_mappings"] = "not-a-list-of-mappings"
    _write_config(isolated_config_manager, payload)

    config = isolated_config_manager._load_config()

    defaults = AutoHealConfig()
    assert config.restart == defaults.restart
    assert config.ui == defaults.ui
    assert config.uptime_kuma_mappings == defaults.uptime_kuma_mappings

    # Sections that were valid remain untouched.
    assert config.monitor.interval_seconds == 45
    assert config.containers.selected == ["web"]
    assert config.filters.whitelist_names == ["web-*"]
    assert config.alerts.webhook == "https://example.com/hook"
    assert config.observability.log_level == "DEBUG"
    assert config.uptime_kuma.server_url == "http://kuma:3001"
    assert config.notifications.services[0].name == "discord-alerts"

    assert "Resetting config section 'restart' to defaults" in caplog.text
    assert "Resetting config section 'ui' to defaults" in caplog.text
    assert "Resetting config section 'uptime_kuma_mappings' to defaults" in caplog.text


def test_missing_config_file_returns_defaults(isolated_config_manager):
    assert not isolated_config_manager.CONFIG_FILE.exists()

    config = isolated_config_manager._load_config()

    assert config == AutoHealConfig()


def test_non_object_json_root_falls_back_to_full_defaults(isolated_config_manager, caplog):
    isolated_config_manager.CONFIG_FILE.write_text(json.dumps(["not", "an", "object"]))

    config = isolated_config_manager._load_config()

    assert config == AutoHealConfig()
    assert "did not contain a JSON object" in caplog.text


def test_unparseable_json_falls_back_to_full_defaults_without_raising(
    isolated_config_manager, caplog
):
    isolated_config_manager.CONFIG_FILE.write_text("{not valid json at all")

    config = isolated_config_manager._load_config()

    assert config == AutoHealConfig()
    assert "not valid JSON" in caplog.text
    assert str(isolated_config_manager.CONFIG_FILE) in caplog.text


def test_config_file_open_failure_falls_back_to_full_defaults_without_raising(
    isolated_config_manager, caplog
):
    """_load_config() catches OSError as well as JSON/decode errors, so an
    I/O-level failure opening an otherwise-valid config.json (e.g. a
    permission error) must be handled the same way as malformed content:
    fall back to defaults rather than raising."""
    _write_config(isolated_config_manager, _valid_config_dict())

    with patch("pathlib.Path.open", side_effect=OSError("permission denied")):
        config = isolated_config_manager._load_config()

    assert config == AutoHealConfig()
    assert "is not valid JSON" in caplog.text
    assert "permission denied" in caplog.text


def test_invalid_utf8_config_file_falls_back_to_full_defaults_without_raising(
    isolated_config_manager, caplog
):
    """A config.json with bytes that can't even be decoded as text must not crash init."""
    isolated_config_manager.CONFIG_FILE.write_bytes(b"\xff\xfe\x00invalid-utf8")

    config = isolated_config_manager._load_config()

    assert config == AutoHealConfig()
    assert "not valid JSON" in caplog.text
    assert str(isolated_config_manager.CONFIG_FILE) in caplog.text


def test_broken_custom_health_check_does_not_reset_autoheal_config_sections(
    isolated_config_manager, caplog
):
    payload = _valid_config_dict()
    payload["custom_health_checks"] = {
        "web": {"container_id": "web"}  # missing required 'check_type'
    }
    _write_config(isolated_config_manager, payload)

    config = isolated_config_manager._load_config()

    assert isolated_config_manager._custom_health_checks == {}
    assert config.monitor.interval_seconds == 45
    assert config.restart.mode == "health"
    assert "Skipping invalid custom health check for web" in caplog.text


@pytest.mark.parametrize(
    "invalid",
    [
        {"container_id": "bad", "check_type": "tcp"},
        {"container_id": "bad", "check_type": "carrier-pigeon"},
        {"container_id": "bad", "check_type": "tcp", "tcp_port": 0},
        {"container_id": "bad", "check_type": "tcp", "tcp_port": 65536},
        {"container_id": "bad", "check_type": "exec", "exec_command": []},
        {"container_id": "bad", "check_type": "exec", "exec_command": [" "]},
        {"container_id": "bad", "check_type": "http", "http_endpoint": ""},
    ],
)
def test_invalid_custom_health_check_is_skipped_without_dropping_valid_ones(
    isolated_config_manager, caplog, invalid
):
    payload = _valid_config_dict()
    payload["custom_health_checks"] = {
        "bad": invalid,
        "web": {"container_id": "web", "check_type": "tcp", "tcp_port": 8080},
    }
    _write_config(isolated_config_manager, payload)

    isolated_config_manager._load_config()

    assert list(isolated_config_manager._custom_health_checks) == ["web"]
    assert "Skipping invalid custom health check for bad" in caplog.text


def test_invalid_autoheal_section_does_not_prevent_custom_health_checks_loading(
    isolated_config_manager,
):
    payload = _valid_config_dict()
    payload["restart"]["cooldown_seconds"] = "not-a-number"
    payload["custom_health_checks"] = {
        "web": {
            "container_id": "web",
            "check_type": "http",
            "http_endpoint": "/healthz",
        }
    }
    _write_config(isolated_config_manager, payload)

    config = isolated_config_manager._load_config()

    default_restart = AutoHealConfig().restart
    assert config.restart == default_restart
    assert "web" in isolated_config_manager._custom_health_checks
    assert isolated_config_manager._custom_health_checks["web"].check_type == "http"


def test_real_config_manager_init_retains_valid_sections_and_health_checks(monkeypatch, tmp_path):
    """Exercise the actual __init__ lifecycle, not just _load_config() in
    isolation: _load_custom_health_checks() only returns whatever
    _load_config() already set on self, so a real construction is the only
    way to prove that hand-off survives a partially invalid config.json."""
    payload = _valid_config_dict()
    payload["restart"]["cooldown_seconds"] = "not-a-number"
    payload["custom_health_checks"] = {
        "web": {
            "container_id": "web",
            "check_type": "http",
            "http_endpoint": "/healthz",
        }
    }
    (tmp_path / "config.json").write_text(json.dumps(payload))

    monkeypatch.setattr(ConfigManager, "DATA_DIR", tmp_path)
    monkeypatch.setattr(ConfigManager, "CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(ConfigManager, "EVENTS_FILE", tmp_path / "events.json")
    monkeypatch.setattr(ConfigManager, "RESTART_STATE_FILE", tmp_path / "restart_state.json")
    monkeypatch.setattr(ConfigManager, "QUARANTINE_FILE", tmp_path / "quarantine.json")
    monkeypatch.setattr(ConfigManager, "MAINTENANCE_FILE", tmp_path / "maintenance.json")

    manager = ConfigManager()

    default_restart = AutoHealConfig().restart
    assert manager._config.restart == default_restart
    assert manager._config.monitor.interval_seconds == 45
    assert manager._config.containers.selected == ["web"]
    assert manager._config.filters.whitelist_names == ["web-*"]
    assert "web" in manager._custom_health_checks
    assert manager._custom_health_checks["web"].check_type == "http"


def test_rejected_notification_credentials_are_not_logged_on_section_reset(
    isolated_config_manager, caplog
):
    payload = _valid_config_dict()
    # A non-string access_token fails validation of the whole 'notifications' section.
    payload["notifications"]["services"][0]["access_token"] = {"value": "tk_leak_check"}
    _write_config(isolated_config_manager, payload)

    config = isolated_config_manager._load_config()

    assert config.notifications.services == []
    assert "Resetting config section 'notifications' to defaults" in caplog.text
    assert "tk_leak_check" not in caplog.text


@pytest.mark.parametrize(
    ("section", "field"),
    [("uptime_kuma", "api_token"), ("alerts", "webhook")],
    ids=["uptime-kuma-token", "alert-webhook"],
)
def test_rejected_section_credentials_are_not_logged_on_section_reset(
    isolated_config_manager, caplog, section, field
):
    payload = _valid_config_dict()
    # A non-string credential fails validation of the whole section.
    payload[section][field] = {"value": "tk_leak_check"}
    _write_config(isolated_config_manager, payload)

    config = isolated_config_manager._load_config()

    assert getattr(config, section) == getattr(AutoHealConfig(), section)
    assert f"Resetting config section '{section}' to defaults" in caplog.text
    assert "tk_leak_check" not in caplog.text


def test_non_mapping_custom_health_checks_block_defaults_to_empty(isolated_config_manager, caplog):
    payload = _valid_config_dict()
    payload["custom_health_checks"] = ["not", "a", "mapping"]
    _write_config(isolated_config_manager, payload)

    config = isolated_config_manager._load_config()

    assert isolated_config_manager._custom_health_checks == {}
    assert config.monitor.interval_seconds == 45
    assert "Failed to load custom_health_checks from disk" in caplog.text


def _monitored(config: AutoHealConfig, name: str, labels: dict[str, str] | None = None) -> bool:
    """Whether a container is monitored; by default it carries the monitoring label."""
    labels = {"autoheal": "true"} if labels is None else labels
    info = {"id": "a" * 12, "full_id": "a" * 64, "name": name, "labels": labels}
    return should_monitor(config, info, name)


def _load_containers(manager, containers: Any) -> AutoHealConfig:
    _write_config(manager, {"containers": containers})
    return manager._load_config()


@pytest.mark.parametrize("invalid", [True, None, 1.5, ["cache"], {"name": "cache"}])
@pytest.mark.parametrize("bad_list", ["selected", "excluded"])
def test_invalid_container_entry_is_skipped_and_named(
    isolated_config_manager, caplog, bad_list, invalid
):
    containers = {"selected": ["web"], "excluded": ["db"]}
    containers[bad_list].append(invalid)

    config = _load_containers(isolated_config_manager, containers)

    assert config.containers.model_dump() == {"selected": ["web"], "excluded": ["db"]}
    assert not _monitored(config, "db")
    # Monitored only because it is selected: it has no label
    assert _monitored(config, "web", labels={})
    assert (
        caplog.messages.count(
            f"Skipping invalid containers.{bad_list} entry 1, not a name: {invalid!r}"
        )
        == 1
    )


@pytest.mark.parametrize("entry", ["db, web", "db;web", "my database"])
@pytest.mark.parametrize("list_name", ["selected", "excluded"])
def test_entry_with_a_separator_is_kept_as_one_name_with_a_warning(
    isolated_config_manager, caplog, list_name, entry
):
    config = _load_containers(isolated_config_manager, {list_name: ["cache", entry]})

    assert getattr(config.containers, list_name) == ["cache", entry]
    # The entry works as a monitoring.id, which is matched as the stable identifier
    if list_name == "selected":
        assert _monitored(config, entry, labels={})
    else:
        assert not _monitored(config, entry)
    # Only the entry with a separator is reported
    assert [record.message for record in caplog.records if record.levelname == "WARNING"] == [
        f"containers.{list_name} entry 1 contains a space, comma or semicolon and is read "
        "as one name: if it is meant as several names, give each its own entry"
    ]


def test_exclusion_with_a_separator_survives_a_load_and_save(isolated_config_manager):
    manager = isolated_config_manager
    manager._config = _load_containers(manager, {"excluded": ["db", "my database"]})

    with manager.mutate() as config:
        config.monitor.interval_seconds = 45

    reloaded = manager._load_config()
    assert not _monitored(reloaded, "db")
    assert not _monitored(reloaded, "my database")


def test_unquoted_number_is_read_as_a_container_name(isolated_config_manager, caplog):
    config = _load_containers(
        isolated_config_manager, {"selected": [456, "web"], "excluded": ["db", 123]}
    )

    assert not _monitored(config, "db")
    assert not _monitored(config, "123")
    assert _monitored(config, "456", labels={})
    assert _monitored(config, "web", labels={})
    assert (
        "Reading containers.excluded entry 1 as the name '123': names must be quoted"
        in caplog.messages
    )
    assert (
        "Reading containers.selected entry 0 as the name '456': names must be quoted"
        in caplog.messages
    )


def test_single_name_without_list_brackets_is_kept(isolated_config_manager, caplog):
    config = _load_containers(isolated_config_manager, {"selected": "web", "excluded": "db"})

    assert not _monitored(config, "db")
    assert _monitored(config, "web", labels={})
    assert "containers.excluded is not a list, reading it as a list of one name" in caplog.messages


@pytest.mark.parametrize("containers", [{"selected": None, "excluded": None}, {}])
def test_containers_naming_nothing_load_as_empty(isolated_config_manager, containers):
    config = _load_containers(isolated_config_manager, containers)

    assert config.containers.model_dump() == {"selected": [], "excluded": []}


def test_null_exclusions_are_logged(isolated_config_manager, caplog):
    _load_containers(isolated_config_manager, {"excluded": None})

    assert "containers.excluded is null, treating it as empty" in caplog.messages


def test_missing_container_lists_load_without_a_warning(isolated_config_manager, caplog):
    _load_containers(isolated_config_manager, {})

    assert [record for record in caplog.records if record.levelname == "WARNING"] == []


def test_missing_sections_do_not_stop_later_sections_loading(isolated_config_manager):
    _write_config(isolated_config_manager, {"notifications": {"enabled": True}})

    assert isolated_config_manager._load_config().notifications.enabled


@pytest.mark.parametrize("selected", [{"web": True}, "web, api", 5])
def test_unreadable_selected_list_keeps_exclusions(isolated_config_manager, caplog, selected):
    config = _load_containers(isolated_config_manager, {"selected": selected, "excluded": ["db"]})

    assert config.containers.selected == []
    assert not _monitored(config, "db")
    assert "Resetting containers.selected to empty: it is not a list of names" in caplog.messages


@pytest.mark.parametrize(
    "containers",
    [
        {"excluded": {"db": True}},
        {"excluded": "db, web"},
        {"excluded": "db web"},
        {"excluded": 5},
        {"excluded": False},
        ["db"],
        None,
    ],
)
def test_unreadable_exclusions_stop_startup_and_leave_the_file_alone(
    monkeypatch, tmp_path, containers
):
    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps({"containers": containers}))
    before = config_file.read_bytes()
    monkeypatch.setattr(ConfigManager, "DATA_DIR", tmp_path)
    monkeypatch.setattr(ConfigManager, "CONFIG_FILE", config_file)

    with pytest.raises(UnreadableExclusionsError) as error:
        ConfigManager()

    assert str(error.value) == (
        f"Autoheal will not start: containers.excluded in {config_file} cannot be read, so "
        "excluded containers could be restarted. Correct it to a list of names, such as "
        '"containers": {"excluded": ["db"]}, and start Autoheal again. '
        "The file has not been changed."
    )
    assert config_file.read_bytes() == before


def test_valid_container_entries_survive_a_load_and_save(isolated_config_manager):
    manager = isolated_config_manager
    manager._config = _load_containers(
        manager, {"selected": ["web", None], "excluded": ["db", 123, True]}
    )

    with manager.mutate() as config:
        config.monitor.interval_seconds = 45

    saved = json.loads(manager.CONFIG_FILE.read_text())
    assert saved["containers"] == {"selected": ["web"], "excluded": ["db", "123"]}
    assert not _monitored(manager._load_config(), "db")


def _load_filters(manager, filters: Any) -> AutoHealConfig:
    """Load filters with include_all on: discovery selects labelled containers regardless of them."""
    _write_config(manager, {"monitor": {"include_all": True}, "filters": filters})
    return manager._load_config()


def _warnings(caplog) -> list[str]:
    return [record.message for record in caplog.records if record.levelname == "WARNING"]


_VALID_FILTERS: dict[str, Any] = {
    "whitelist_names": ["web*", "db*"],
    "blacklist_names": ["db*"],
    "whitelist_labels": [{"env": "prod"}],
    "blacklist_labels": [{"tier": "cache"}],
}


@pytest.mark.parametrize(
    ("bad_list", "invalid", "reason"),
    [
        ("whitelist_names", True, ", not a name: True"),
        ("blacklist_names", None, ", not a name: None"),
        *(
            (name, invalid, ": a label filter needs a quoted value for every label")
            for name in ("whitelist_labels", "blacklist_labels")
            for invalid in ({"tier": None}, {"tier": 1.5}, {"tier": ["x"]}, "tier=x", None)
        ),
    ],
)
def test_invalid_filter_is_skipped_and_named_without_dropping_the_others(
    isolated_config_manager, caplog, bad_list, invalid, reason
):
    filters = {**_VALID_FILTERS, bad_list: [*_VALID_FILTERS[bad_list], invalid]}

    config = _load_filters(isolated_config_manager, filters)

    assert config.filters.model_dump() == _VALID_FILTERS
    assert _monitored(config, "web", {"env": "prod"})
    assert not _monitored(config, "db", {"env": "prod"})
    assert not _monitored(config, "web", {"env": "prod", "tier": "cache"})
    assert not _monitored(config, "web", {})
    assert not _monitored(config, "api", {"env": "prod"})
    index = len(_VALID_FILTERS[bad_list])
    assert _warnings(caplog) == [f"Skipping invalid filters.{bad_list} entry {index}{reason}"]


@pytest.mark.parametrize(("value", "text"), [(1, "1"), (True, "true"), (False, "false")])
def test_unquoted_label_value_is_read_as_text(isolated_config_manager, caplog, value, text):
    config = _load_filters(
        isolated_config_manager,
        {"blacklist_names": ["db*"], "blacklist_labels": [{"env": "a"}, {"tier": value}]},
    )

    assert not _monitored(config, "db", {})
    assert not _monitored(config, "web", {"tier": text})
    assert _monitored(config, "web", {"tier": "other"})
    assert _warnings(caplog) == [
        "Reading unquoted values in filters.blacklist_labels entry 1 as text: "
        "label values must be quoted"
    ]


def test_label_filter_with_one_invalid_value_is_skipped_whole(isolated_config_manager):
    config = _load_filters(
        isolated_config_manager, {"blacklist_labels": [{"tier": "prod", "team": None}]}
    )

    # Dropping only the team pair would blacklist every container with tier=prod
    assert _monitored(config, "web", {"tier": "prod"})
    assert config.filters.blacklist_labels == []


def test_single_filters_without_list_brackets_are_kept(isolated_config_manager, caplog):
    config = _load_filters(
        isolated_config_manager, {"blacklist_names": "db*", "whitelist_labels": {"tier": "1"}}
    )

    assert not _monitored(config, "db", {"tier": "1"})
    assert not _monitored(config, "web", {})
    assert _monitored(config, "web", {"tier": "1"})
    assert _warnings(caplog) == [
        "filters.blacklist_names is not a list, reading it as a list of one name",
        "filters.whitelist_labels is not a list, reading it as a list of one label filter",
    ]


@pytest.mark.parametrize("value", [None, []])
def test_null_and_empty_filter_lists_mean_no_restriction(isolated_config_manager, caplog, value):
    config = _load_filters(isolated_config_manager, dict.fromkeys(_VALID_FILTERS, value))

    assert config.filters == AutoHealConfig().filters
    assert _monitored(config, "web", {})
    expected = [f"filters.{name} is null, treating it as empty" for name in _VALID_FILTERS]
    assert sorted(_warnings(caplog)) == (sorted(expected) if value is None else [])


def test_missing_filter_lists_load_without_a_warning(isolated_config_manager, caplog):
    config = _load_filters(isolated_config_manager, {})

    assert config.filters == AutoHealConfig().filters
    assert _warnings(caplog) == []


_NAMES = 'a list of names, such as ["db*"]'
_LABELS = 'a list of label filters, such as [{"tier": "1"}]'


@pytest.mark.parametrize(
    ("filters", "name", "expected"),
    [
        (None, "filters", 'an object, such as {"blacklist_names": []}'),
        (["db*"], "filters", 'an object, such as {"blacklist_names": []}'),
        ({"blacklist_names": {"db": True}}, "filters.blacklist_names", _NAMES),
        ({"blacklist_names": "db*, web*"}, "filters.blacklist_names", _NAMES),
        ({"blacklist_labels": "tier=1"}, "filters.blacklist_labels", _LABELS),
        ({"blacklist_labels": {}}, "filters.blacklist_labels", _LABELS),
        ({"whitelist_names": 5}, "filters.whitelist_names", _NAMES),
        ({"whitelist_names": [None, True]}, "filters.whitelist_names", _NAMES),
        ({"whitelist_labels": True}, "filters.whitelist_labels", _LABELS),
        ({"whitelist_labels": [{"tier": None}]}, "filters.whitelist_labels", _LABELS),
    ],
)
def test_unreadable_filters_stop_startup_and_leave_the_file_alone(
    monkeypatch, tmp_path, filters, name, expected
):
    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps({"filters": filters}))
    before = config_file.read_bytes()
    monkeypatch.setattr(ConfigManager, "DATA_DIR", tmp_path)
    monkeypatch.setattr(ConfigManager, "CONFIG_FILE", config_file)

    with pytest.raises(UnreadableExclusionsError) as error:
        ConfigManager()

    assert str(error.value) == (
        f"Autoheal will not start: {name} in {config_file} cannot be read, so containers that "
        f"the filters keep out of monitoring could be restarted. Correct it to {expected}, and "
        "start Autoheal again. The file has not been changed."
    )
    assert config_file.read_bytes() == before


def test_blacklist_with_only_invalid_entries_loads_as_empty(isolated_config_manager):
    config = _load_filters(
        isolated_config_manager, {"blacklist_names": [True], "blacklist_labels": [None]}
    )

    assert config.filters == AutoHealConfig().filters


def test_valid_filters_survive_a_load_and_save(isolated_config_manager):
    manager = isolated_config_manager
    manager._config = _load_filters(
        manager,
        {"blacklist_names": ["db*", True], "blacklist_labels": [{"tier": 1}, {"tier": None}]},
    )

    with manager.mutate() as config:
        config.monitor.interval_seconds = 45

    saved = json.loads(manager.CONFIG_FILE.read_text())
    assert saved["filters"] == {
        "whitelist_names": [],
        "blacklist_names": ["db*"],
        "whitelist_labels": [],
        "blacklist_labels": [{"tier": "1"}],
    }
    assert not _monitored(manager._load_config(), "db", {})
