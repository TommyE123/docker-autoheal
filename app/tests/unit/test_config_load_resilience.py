"""
Unit tests for how ConfigManager loads config.json.

A file that exists but cannot be read or is not valid stops startup and is left
unchanged: carrying on without part of it could restart containers the user excluded,
and the next save would overwrite the file. Only invalid custom health checks are
skipped, and unknown keys are ignored (see test_config_manager_first_boot.py).
"""

import json
from typing import Any
from unittest.mock import patch

import pytest

from app.config.config_manager import AutoHealConfig, ConfigManager, InvalidConfigError

SECRET = "tk_leak_check"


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


def test_valid_config_survives_a_load_save_and_reload(isolated_config_manager, caplog):
    payload = _valid_config_dict()
    # A monitoring.id label, which Autoheal stores here, can contain a separator
    payload["containers"]["excluded"].append("my database")
    _write_config(isolated_config_manager, payload)

    with caplog.at_level("INFO"):
        config = isolated_config_manager._load_config()

    # In particular, no warning about the missing custom_health_checks
    assert caplog.messages == ["Configuration loaded from disk"]
    # max_seconds is left out of the payload and takes its default
    payload["restart"]["backoff"]["max_seconds"] = 300
    service = payload["notifications"]["services"][0]
    loaded = config.model_dump()
    assert loaded["notifications"]["services"][0].items() >= service.items()
    loaded["notifications"]["services"] = [service]
    assert loaded == payload

    isolated_config_manager.update_config(config)
    assert isolated_config_manager._load_config() == config


def test_missing_config_file_returns_defaults(isolated_config_manager):
    assert not isolated_config_manager.CONFIG_FILE.exists()

    assert isolated_config_manager._load_config() == AutoHealConfig()


def _assert_startup_refused(monkeypatch, tmp_path, content: bytes, problem: str) -> None:
    config_file = tmp_path / "config.json"
    config_file.write_bytes(content)
    monkeypatch.setattr(ConfigManager, "DATA_DIR", tmp_path)
    monkeypatch.setattr(ConfigManager, "CONFIG_FILE", config_file)

    with pytest.raises(InvalidConfigError) as error:
        ConfigManager()

    message = str(error.value)
    assert message.startswith(f"Autoheal will not start: {config_file} cannot be used: {problem}")
    assert message.endswith(
        ". Correct the file or restore a backup of it, then start Autoheal again. "
        "The file has not been changed."
    )
    assert SECRET not in message
    # The rejected value must not reach the log through a chained traceback either
    assert error.value.__suppress_context__
    assert config_file.read_bytes() == content


@pytest.mark.parametrize(
    ("content", "problem"),
    [
        (b"", "Expecting value: line 1 column 1"),
        (b'{\n  "containers": {"excluded": [db]}\n}', "Expecting value: line 2 column 31"),
        (b'{"monitor": {}', "Expecting ',' delimiter: line 1 column 15"),
        (b"\xff\xfe\x00", "'utf-8' codec can't decode byte 0xff in position 0"),
        (b'["not", "an", "object"]', "Input should be a valid dictionary"),
    ],
    ids=["empty", "unquoted-name", "truncated", "not-utf8", "not-an-object"],
)
def test_unreadable_file_stops_startup(monkeypatch, tmp_path, content, problem):
    _assert_startup_refused(monkeypatch, tmp_path, content, problem)


@pytest.mark.parametrize(
    ("section", "value", "problem"),
    [
        ("containers", None, "containers: "),
        ("containers", {"excluded": None}, "containers.excluded: "),
        ("containers", {"excluded": "db"}, "containers.excluded: "),
        ("containers", {"excluded": {"db": True}}, "containers.excluded: "),
        ("containers", {"excluded": ["db", 123]}, "containers.excluded.1: "),
        ("containers", {"selected": "web"}, "containers.selected: "),
        ("monitor", {"interval_seconds": SECRET}, "monitor.interval_seconds: "),
        ("restart", {"mode": SECRET}, "restart.mode: "),
        ("filters", {"blacklist_names": SECRET}, "filters.blacklist_names: "),
        ("alerts", {"webhook": [SECRET]}, "alerts.webhook: "),
        ("uptime_kuma", {"api_token": [SECRET]}, "uptime_kuma.api_token: "),
        ("uptime_kuma_mappings", [{"container_id": SECRET}], "uptime_kuma_mappings.0.monitor"),
        (
            "notifications",
            {"services": [{"name": "ntfy", "type": "ntfy", "access_token": [SECRET]}]},
            "notifications.services.0.access_token: ",
        ),
    ],
)
def test_invalid_value_stops_startup_and_names_the_field(
    monkeypatch, tmp_path, section, value, problem
):
    content = json.dumps({**_valid_config_dict(), section: value}).encode()

    _assert_startup_refused(monkeypatch, tmp_path, content, problem)


def test_every_invalid_field_is_named(isolated_config_manager):
    _write_config(isolated_config_manager, {"ui": {"listen_port": 0}, "monitor": None})

    with pytest.raises(InvalidConfigError, match=r"monitor: .*; ui\.listen_port: "):
        isolated_config_manager._load_config()


def test_file_that_cannot_be_opened_is_refused(isolated_config_manager):
    _write_config(isolated_config_manager, _valid_config_dict())

    with (
        patch("pathlib.Path.open", side_effect=PermissionError("permission denied")),
        pytest.raises(InvalidConfigError, match="permission denied"),
    ):
        isolated_config_manager._load_config()


@pytest.mark.parametrize(
    "invalid",
    [
        {"container_id": "bad"},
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

    config = isolated_config_manager._load_config()

    assert config.restart.mode == "health"
    assert list(isolated_config_manager._custom_health_checks) == ["web"]
    assert "Skipping invalid custom health check for bad" in caplog.text


@pytest.mark.parametrize(
    ("invalid", "problem"),
    [
        ({"check_type": "exec", "exec_command": f"curl -u admin:{SECRET}"}, "exec_command"),
        ({"check_type": "tcp", "http_endpoint": f"http://u:{SECRET}@web/"}, "requires: tcp_port"),
        (SECRET, "must be a mapping"),
    ],
)
def test_skipped_custom_health_check_warning_leaves_out_the_value(
    isolated_config_manager, caplog, invalid, problem
):
    if isinstance(invalid, dict):
        invalid = {"container_id": "bad", **invalid}
    _write_config(isolated_config_manager, {"custom_health_checks": {"bad": invalid}})

    isolated_config_manager._load_config()

    message = caplog.messages[0]
    assert message.startswith("Skipping invalid custom health check for bad: ")
    assert problem in message
    assert SECRET not in caplog.text


def test_non_mapping_custom_health_checks_block_defaults_to_empty(isolated_config_manager, caplog):
    payload = _valid_config_dict()
    payload["custom_health_checks"] = ["not", "a", "mapping"]
    _write_config(isolated_config_manager, payload)

    config = isolated_config_manager._load_config()

    assert isolated_config_manager._custom_health_checks == {}
    assert config.monitor.interval_seconds == 45
    assert (
        "Failed to load custom_health_checks from disk: 'list' object has no attribute 'items', "
        "using defaults"
    ) in caplog.messages
