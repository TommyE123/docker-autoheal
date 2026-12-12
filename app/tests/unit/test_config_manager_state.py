"""Tests for ConfigManager state transitions and persisted round trips."""

import contextlib
import json
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from pydantic import ValidationError

import app.config.config_manager as config_manager_module
from app.config.config_manager import (
    AutoHealEvent,
    ConfigManager,
    HealthCheckConfig,
    MonitorConfig,
    NotificationService,
    PersistenceError,
    UptimeKumaMapping,
    config_manager,
)


def _redirect_manager_paths(monkeypatch, data_dir):
    paths = {
        "DATA_DIR": data_dir,
        "CONFIG_FILE": data_dir / "config.json",
        "EVENTS_FILE": data_dir / "events.json",
        "RESTART_STATE_FILE": data_dir / "restart_state.json",
        "QUARANTINE_FILE": data_dir / "quarantine.json",
        "MAINTENANCE_FILE": data_dir / "maintenance.json",
    }
    for attribute, path in paths.items():
        monkeypatch.setattr(ConfigManager, attribute, path)


def _make_event(container_id="web"):
    return AutoHealEvent(
        timestamp=datetime.now(UTC),
        container_id=container_id,
        container_name=container_id,
        event_type="restart",
        restart_count=1,
        status="success",
        message="container restarted",
    )


def test_configuration_changes_survive_a_fresh_manager(isolated_config_manager, monkeypatch):
    config = isolated_config_manager.get_config()
    config.monitor.interval_seconds = 45
    isolated_config_manager.update_config(config)

    _redirect_manager_paths(monkeypatch, isolated_config_manager.DATA_DIR)
    reloaded = ConfigManager()

    assert reloaded.get_config().monitor.interval_seconds == 45


def test_restart_counts_persist_and_can_be_cleared(isolated_config_manager, monkeypatch):
    isolated_config_manager.record_restart("web")
    isolated_config_manager.record_restart("web")

    _redirect_manager_paths(monkeypatch, isolated_config_manager.DATA_DIR)
    reloaded = ConfigManager()
    assert reloaded.get_restart_count("web", window_seconds=60) == 2

    reloaded.clear_restart_history("web")

    assert reloaded.get_total_restart_count("web") == 0


@pytest.fixture
def clock(monkeypatch):
    """Controllable replacement for the time source used for restart timestamps."""
    now = [1_000_000.0]
    monkeypatch.setattr("app.config.config_manager.time.time", lambda: now[0])
    return now


def test_restart_inside_the_window_counts(isolated_config_manager, clock):
    isolated_config_manager.record_restart("web")
    isolated_config_manager.record_restart("web")
    clock[0] += 59

    assert isolated_config_manager.get_restart_count("web", window_seconds=60) == 2


def test_restart_outside_the_window_does_not_count(isolated_config_manager, clock):
    isolated_config_manager.record_restart("web")
    clock[0] += 61

    assert isolated_config_manager.get_restart_count("web", window_seconds=60) == 0


def test_restart_exactly_window_seconds_old_has_expired(isolated_config_manager, clock):
    isolated_config_manager.record_restart("web")
    clock[0] += 60

    assert isolated_config_manager.get_restart_count("web", window_seconds=60) == 0


def test_window_counts_only_the_recent_restarts_among_old_ones(isolated_config_manager, clock):
    isolated_config_manager.record_restart("web")
    isolated_config_manager.record_restart("web")
    clock[0] += 500
    isolated_config_manager.record_restart("web")
    clock[0] += 100

    assert isolated_config_manager.get_restart_count("web", window_seconds=200) == 1
    # The lifetime total used for display is unaffected by the window
    assert isolated_config_manager.get_total_restart_count("web") == 3


def test_record_restart_prunes_history_older_than_the_window(isolated_config_manager, clock):
    isolated_config_manager.record_restart("web", window_seconds=60)
    clock[0] += 100
    isolated_config_manager.record_restart("web", window_seconds=60)

    history = isolated_config_manager._restart_state.restart_history["web"]
    assert history == [clock[0]]
    assert isolated_config_manager.get_total_restart_count("web") == 2


def test_counts_without_history_never_count_towards_the_window(
    isolated_config_manager, monkeypatch
):
    """Counts saved before timestamps were tracked (no restart_history) are treated
    as expired, so upgrading cannot quarantine a container for old restarts."""
    data_dir = isolated_config_manager.DATA_DIR
    (data_dir / "config.json").write_text(
        json.dumps({"containers": {"restart_counts": {"web": 5}}})
    )

    _redirect_manager_paths(monkeypatch, data_dir)
    upgraded = ConfigManager()

    assert upgraded.get_restart_count("web", window_seconds=10_000_000) == 0
    assert upgraded.get_total_restart_count("web") == 5


def test_restart_history_persists_and_is_cleared_with_the_count(
    isolated_config_manager, monkeypatch
):
    isolated_config_manager.record_restart("web")

    _redirect_manager_paths(monkeypatch, isolated_config_manager.DATA_DIR)
    reloaded = ConfigManager()
    assert reloaded.get_restart_count("web", window_seconds=60) == 1

    reloaded.clear_restart_history("web")
    assert reloaded.get_restart_count("web", window_seconds=60) == 0
    assert "web" not in reloaded._restart_state.restart_history


# Restart state as an older version stored it in config.json. The keys are in mixed
# forms (#241) and must be moved exactly as they are.
_LEGACY_COUNTS = {"web": 2, "compose:shop:db": 1, "a" * 64: 4}
_LEGACY_HISTORY = {"web": [1_000.0, 2_000.0], "compose:shop:db": [3_000.0]}
_FOREVER = 10**12  # a window wide enough to count the old timestamps above


def _write_legacy_config(data_dir):
    (data_dir / "config.json").write_text(
        json.dumps(
            {
                "monitor": {"interval_seconds": 42},
                "containers": {
                    "selected": ["web"],
                    "restart_counts": _LEGACY_COUNTS,
                    "restart_history": _LEGACY_HISTORY,
                },
                "custom_health_checks": {"web": _LEGACY_CHECK},
            }
        )
    )


def _saved(path):
    return json.loads(path.read_text())


def test_restart_state_in_config_json_moves_to_restart_state_json(
    isolated_config_manager, monkeypatch, caplog
):
    data_dir = isolated_config_manager.DATA_DIR
    _write_legacy_config(data_dir)

    upgraded = _reloaded(monkeypatch, isolated_config_manager)

    assert _saved(data_dir / "restart_state.json") == {
        "restart_counts": _LEGACY_COUNTS,
        "restart_history": _LEGACY_HISTORY,
        "moved_from_config": True,
    }
    config_json = _saved(data_dir / "config.json")
    assert config_json["containers"] == {"selected": ["web"]}
    assert config_json["monitor"] == {"interval_seconds": 42}
    assert config_json["custom_health_checks"] == {"web": _LEGACY_CHECK}
    assert upgraded.get_total_restart_count("a" * 64) == 4
    assert upgraded.get_restart_count("web", window_seconds=_FOREVER) == 2
    assert upgraded.get_config().containers.selected == ["web"]
    assert "Moved restart counts and history from config.json" in caplog.text


def test_restart_state_move_finishes_after_a_crash_between_the_two_writes(
    isolated_config_manager, monkeypatch
):
    """restart_state.json was written but config.json still has the keys: the next
    start keeps the rolling window and only removes the copy from config.json. Running
    it again changes nothing."""
    data_dir = isolated_config_manager.DATA_DIR
    _write_legacy_config(data_dir)
    expected = {"restart_counts": _LEGACY_COUNTS, "restart_history": _LEGACY_HISTORY}
    (data_dir / "restart_state.json").write_text(json.dumps(expected))

    for _ in range(2):
        manager = _reloaded(monkeypatch, isolated_config_manager)

        assert _saved(data_dir / "restart_state.json") == expected
        assert _saved(data_dir / "config.json")["containers"] == {"selected": ["web"]}
        assert manager.get_restart_count("web", window_seconds=_FOREVER) == 2
        assert manager.get_total_restart_count("compose:shop:db") == 1


def test_restart_state_json_wins_over_a_copy_left_in_config_json(
    isolated_config_manager, monkeypatch, caplog
):
    data_dir = isolated_config_manager.DATA_DIR
    _write_legacy_config(data_dir)
    current = {"restart_counts": {"web": 9}, "restart_history": {"web": [5_000.0]}}
    (data_dir / "restart_state.json").write_text(json.dumps(current))

    with caplog.at_level("INFO"):
        manager = _reloaded(monkeypatch, isolated_config_manager)

    assert manager.get_total_restart_count("web") == 9
    assert manager.get_total_restart_count("compose:shop:db") == 0
    assert "Ignoring the restart state left in config.json" in caplog.text
    assert _saved(data_dir / "restart_state.json") == current
    assert "restart_counts" not in _saved(data_dir / "config.json")["containers"]


def _fail_writes_to(filename):
    """Make ``_atomic_write_json`` fail for one file name and work for the others."""
    real_write = config_manager_module._atomic_write_json

    def write(path, data, **kwargs):
        if path.name == filename:
            raise OSError("disk full")
        real_write(path, data, **kwargs)

    return patch.object(config_manager_module, "_atomic_write_json", side_effect=write)


def test_failed_restart_state_write_during_the_move_keeps_config_json_as_it_was(
    isolated_config_manager, monkeypatch, caplog
):
    data_dir = isolated_config_manager.DATA_DIR
    _write_legacy_config(data_dir)
    config_before = (data_dir / "config.json").read_bytes()

    with _fail_writes_to("restart_state.json"):
        manager = _reloaded(monkeypatch, isolated_config_manager)

    assert (data_dir / "config.json").read_bytes() == config_before
    assert _saved(data_dir / "restart_state.json") == {"restart_counts": {}, "restart_history": {}}
    assert manager.get_total_restart_count("web") == 2
    assert manager.get_restart_count("web", window_seconds=_FOREVER) == 2
    assert "keeping restart state in config.json for now: disk full" in caplog.text

    # The next start completes the move
    _reloaded(monkeypatch, isolated_config_manager)
    assert _saved(data_dir / "restart_state.json")["restart_counts"] == _LEGACY_COUNTS
    assert "restart_counts" not in _saved(data_dir / "config.json")["containers"]


def test_failed_config_json_write_during_the_move_still_loads_the_state(
    isolated_config_manager, monkeypatch, caplog
):
    data_dir = isolated_config_manager.DATA_DIR
    _write_legacy_config(data_dir)

    with _fail_writes_to("config.json"):
        manager = _reloaded(monkeypatch, isolated_config_manager)

    assert _saved(data_dir / "config.json")["containers"]["restart_counts"] == _LEGACY_COUNTS
    assert _saved(data_dir / "restart_state.json")["restart_counts"] == _LEGACY_COUNTS
    assert manager.get_total_restart_count("web") == 2
    assert "Could not remove the old restart state from" in caplog.text
    assert "Moved restart counts" not in caplog.text


def test_unreadable_restart_state_in_config_json_is_dropped_without_resetting_containers(
    isolated_config_manager, monkeypatch, caplog
):
    data_dir = isolated_config_manager.DATA_DIR
    (data_dir / "config.json").write_text(
        json.dumps({"containers": {"selected": ["web"], "restart_counts": {"web": "many"}}})
    )

    manager = _reloaded(monkeypatch, isolated_config_manager)

    assert manager.get_config().containers.selected == ["web"]
    assert manager.get_total_restart_count("web") == 0
    (message,) = [m for m in caplog.messages if m.startswith("Discarding unreadable")]
    assert message.startswith("Discarding unreadable restart state in config.json: ")
    assert "validation error" in message
    assert "many" not in caplog.text
    assert _saved(data_dir / "config.json")["containers"] == {"selected": ["web"]}


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        json.dumps(["web"]),
        json.dumps({"restart_counts": {"web": "many"}}),
        b"\xff\xfe".decode("latin-1"),
    ],
    ids=["invalid-json", "not-an-object", "wrong-types", "undecodable"],
)
def test_corrupt_restart_state_file_starts_empty_without_stopping_startup(
    isolated_config_manager, monkeypatch, caplog, content
):
    isolated_config_manager.record_restart("db")
    isolated_config_manager.RESTART_STATE_FILE.write_text(content, encoding="latin-1")

    manager = _reloaded(monkeypatch, isolated_config_manager)

    assert manager.get_total_restart_count("web") == 0
    assert manager.get_total_restart_count("db") == 0
    assert "Could not load restart state from" in caplog.text
    manager.record_restart("web")
    assert _saved(manager.RESTART_STATE_FILE)["restart_counts"] == {"web": 1}


def test_missing_restart_state_file_starts_empty_with_a_warning(isolated_config_manager, caplog):
    assert not isolated_config_manager.RESTART_STATE_FILE.exists()

    state = isolated_config_manager._read_restart_state_file()

    assert state.is_empty()
    assert "not found, starting with no restart history" in caplog.text


def test_fresh_manager_reports_empty_state_for_every_tracked_area(
    isolated_config_manager, monkeypatch, tmp_path
):
    """A manager that has never persisted anything must report the documented
    empty/missing defaults for every stateful area this PR covers.

    Uses a genuinely fresh ConfigManager() pointed at an empty directory
    rather than the isolated_config_manager fixture's singleton directly:
    the fixture pre-empties that singleton's in-memory state itself, so
    asserting against it would pass even if a newly constructed
    ConfigManager loaded incorrect defaults.
    """
    _redirect_manager_paths(monkeypatch, tmp_path)
    fresh = ConfigManager()

    assert fresh.get_events() == []
    assert fresh.get_events(limit=10) == []
    assert fresh.get_restart_count("web", window_seconds=60) == 0
    assert fresh.get_total_restart_count("web") == 0
    assert not fresh.is_quarantined("web")
    assert fresh.get_quarantined_containers() == set()
    assert not fresh.is_maintenance_mode()
    assert fresh.get_maintenance_start_time() is None
    assert fresh.get_custom_health_check("web") is None
    assert fresh.get_all_custom_health_checks() == {}


def test_quarantine_state_persists_and_can_be_removed(isolated_config_manager, monkeypatch):
    isolated_config_manager.quarantine_container("web")

    _redirect_manager_paths(monkeypatch, isolated_config_manager.DATA_DIR)
    reloaded = ConfigManager()
    assert reloaded.is_quarantined("web")
    assert reloaded.get_quarantined_containers() == {"web"}

    reloaded.unquarantine_container("web")

    assert not reloaded.is_quarantined("web")
    assert reloaded.get_quarantined_containers() == set()


def test_maintenance_mode_persists_and_can_be_disabled(isolated_config_manager, monkeypatch):
    isolated_config_manager.enable_maintenance_mode()
    started_at = isolated_config_manager.get_maintenance_start_time()

    _redirect_manager_paths(monkeypatch, isolated_config_manager.DATA_DIR)
    reloaded = ConfigManager()
    assert reloaded.is_maintenance_mode()
    assert reloaded.get_maintenance_start_time() == started_at

    reloaded.disable_maintenance_mode()

    assert not reloaded.is_maintenance_mode()
    assert reloaded.get_maintenance_start_time() is None


def test_custom_health_checks_persist_and_can_be_removed(isolated_config_manager, monkeypatch):
    health_check = HealthCheckConfig(
        container_id="web",
        check_type="http",
        http_endpoint="/healthz",
    )
    isolated_config_manager.add_custom_health_check(health_check)

    _redirect_manager_paths(monkeypatch, isolated_config_manager.DATA_DIR)
    reloaded = ConfigManager()
    assert reloaded.get_custom_health_check("web") == health_check
    assert reloaded.get_all_custom_health_checks() == {"web": health_check}

    reloaded.remove_custom_health_check("web")

    assert reloaded.get_custom_health_check("web") is None
    assert reloaded.get_all_custom_health_checks() == {}


_LEGACY_CHECK = {
    "container_id": "web",
    "check_type": "http",
    "http_endpoint": "/healthz",
    "interval_seconds": 30,
    "timeout_seconds": 7,
    "retries": 3,
}


def test_saved_config_with_removed_health_check_fields_still_loads(
    isolated_config_manager, monkeypatch
):
    data_dir = isolated_config_manager.DATA_DIR
    (data_dir / "config.json").write_text(
        json.dumps({"custom_health_checks": {"web": _LEGACY_CHECK}})
    )

    _redirect_manager_paths(monkeypatch, data_dir)
    reloaded = ConfigManager()

    check = reloaded.get_custom_health_check("web")
    assert check == HealthCheckConfig(**_LEGACY_CHECK)
    assert check is not None
    assert "retries" not in check.model_dump()


def test_import_with_removed_health_check_fields_still_loads(isolated_config_manager):
    exported = json.loads(isolated_config_manager.export_config())
    exported["custom_health_checks"] = {"web": _LEGACY_CHECK}

    isolated_config_manager.import_config(json.dumps(exported))

    check = isolated_config_manager.get_custom_health_check("web")
    assert check is not None
    assert check.timeout_seconds == 7
    assert "interval_seconds" not in check.model_dump()


def test_event_log_respects_configured_maximum(isolated_config_manager, update_config):
    def set_max_entries(config):
        config.ui.max_log_entries = 2

    update_config(set_max_entries)
    isolated_config_manager.add_event(_make_event("first"))
    isolated_config_manager.add_event(_make_event("second"))
    isolated_config_manager.add_event(_make_event("third"))

    assert [event.container_id for event in isolated_config_manager.get_events()] == [
        "second",
        "third",
    ]


def test_event_log_persists_across_a_fresh_manager(isolated_config_manager, monkeypatch):
    isolated_config_manager.add_event(_make_event("first"))
    isolated_config_manager.add_event(_make_event("second"))

    _redirect_manager_paths(monkeypatch, isolated_config_manager.DATA_DIR)
    reloaded = ConfigManager()

    assert [event.container_id for event in reloaded.get_events()] == [
        "first",
        "second",
    ]

    reloaded.clear_events()

    assert reloaded.get_events() == []


def test_export_and_import_round_trip_reproduces_full_config_state(
    isolated_config_manager, monkeypatch, tmp_path
):
    """export_config() dumps the whole AutoHealConfig (every top-level
    section) plus custom_health_checks; this exercises a representative
    slice of every section it actually owns, not just one or two fields.
    Quarantine, maintenance mode and the event log are intentionally left
    unasserted here: export_config() does not include them (they live in
    their own files), so asserting their survival would invent behavior the
    implementation doesn't have. Restart state is not exported either, so the
    importing host keeps its own (here, none)."""
    config = isolated_config_manager.get_config()
    config.monitor.interval_seconds = 45
    config.containers.selected = ["web"]
    config.containers.excluded = ["db"]
    config.restart.max_restarts = 7
    config.filters.whitelist_names = ["web-*"]
    config.ui.max_log_entries = 200
    config.alerts.webhook = "https://example.com/hook"
    config.observability.log_level = "DEBUG"
    config.notifications.enabled = True
    config.notifications.services = [
        NotificationService(name="discord-alerts", type="discord", enabled=True)
    ]
    config.uptime_kuma.enabled = True
    config.uptime_kuma.server_url = "http://kuma:3001"
    config.uptime_kuma_mappings = [
        UptimeKumaMapping(container_id="web", monitor_friendly_name="Web Monitor")
    ]
    isolated_config_manager.update_config(config)
    isolated_config_manager.record_restart("web")
    isolated_config_manager.record_restart("web")
    http_check = HealthCheckConfig(
        container_id="web",
        check_type="http",
        http_endpoint="/healthz",
    )
    tcp_check = HealthCheckConfig(
        container_id="db",
        check_type="tcp",
        tcp_port=8080,
    )
    isolated_config_manager.add_custom_health_check(http_check)
    isolated_config_manager.add_custom_health_check(tcp_check)
    exported = isolated_config_manager.export_config()

    # A separate, empty data directory ensures the assertions below can only
    # pass if import_config() actually restored this state, not because
    # ConfigManager() loaded it from disk on init.
    _redirect_manager_paths(monkeypatch, tmp_path)
    imported = ConfigManager()
    imported.import_config(exported)

    imported_config = imported.get_config()
    assert imported_config.monitor.interval_seconds == 45
    assert imported_config.containers.selected == ["web"]
    assert imported_config.containers.excluded == ["db"]
    assert imported_config.restart.max_restarts == 7
    assert imported_config.filters.whitelist_names == ["web-*"]
    assert imported_config.ui.max_log_entries == 200
    assert imported_config.alerts.webhook == "https://example.com/hook"
    assert imported_config.observability.log_level == "DEBUG"
    assert imported_config.notifications.enabled is True
    assert imported_config.notifications.services[0].name == "discord-alerts"
    assert imported_config.uptime_kuma.server_url == "http://kuma:3001"
    assert imported_config.uptime_kuma_mappings[0].container_id == "web"
    assert imported.get_custom_health_check("web") == http_check
    assert imported.get_custom_health_check("db") == tcp_check
    assert imported.get_all_custom_health_checks() == {
        "web": http_check,
        "db": tcp_check,
    }
    assert "restart_counts" not in json.loads(exported)["containers"]
    assert "restart_history" not in json.loads(exported)["containers"]
    assert imported.get_total_restart_count("web") == 0


def test_import_config_with_invalid_custom_health_check_leaves_state_unchanged(
    isolated_config_manager,
):
    """A valid main config paired with an invalid custom_health_checks entry
    (missing the required container_id) must leave both the live config and
    the custom health checks completely untouched, and nothing persisted to
    disk - mirroring the already-covered invalid-main-config case."""
    isolated_config_manager.get_config().monitor.interval_seconds = 30
    original_interval = isolated_config_manager.get_config().monitor.interval_seconds
    http_check = HealthCheckConfig(container_id="web", check_type="http", http_endpoint="/healthz")
    isolated_config_manager.add_custom_health_check(http_check)
    original_custom_checks = isolated_config_manager.get_all_custom_health_checks()

    valid_config_dict = isolated_config_manager.get_config().model_dump()
    valid_config_dict["monitor"]["interval_seconds"] = 999
    payload = json.dumps(
        {
            **valid_config_dict,
            "custom_health_checks": {"bad": {"check_type": "http"}},
        },
        default=str,
    )

    with pytest.raises(ValidationError):
        isolated_config_manager.import_config(payload)

    assert isolated_config_manager.get_config().monitor.interval_seconds == original_interval
    assert isolated_config_manager.get_all_custom_health_checks() == original_custom_checks
    saved = json.loads(isolated_config_manager.CONFIG_FILE.read_text())
    assert saved["monitor"]["interval_seconds"] == original_interval


def _failing_writes():
    """Make every atomic write fail before anything reaches the data directory."""
    return patch("os.open", side_effect=OSError("disk full"))


def _set_interval(manager, interval):
    config = manager.get_config()
    config.monitor.interval_seconds = interval
    manager.update_config(config)


def _mutate_interval(manager, interval):
    with manager.mutate() as config:
        config.monitor.interval_seconds = interval


@pytest.mark.parametrize(
    ("save", "log_text", "message"),
    [
        (lambda m: _set_interval(m, 99), "Failed to save config to disk", "configuration"),
        (lambda m: m.add_event(_make_event("db")), "Failed to save events to disk", "events"),
        (
            lambda m: m.quarantine_container("db"),
            "Failed to save quarantine list to disk",
            "quarantine list",
        ),
        (
            lambda m: m.enable_maintenance_mode(),
            "Failed to save maintenance mode to disk",
            "maintenance mode",
        ),
        (
            lambda m: m.record_restart("db"),
            "Failed to save restart state to disk",
            "restart state",
        ),
    ],
    ids=["config", "events", "quarantine", "maintenance", "restart_state"],
)
def test_write_failure_is_logged_and_raised(
    isolated_config_manager, caplog, save, log_text, message
):
    with _failing_writes(), pytest.raises(PersistenceError) as raised:
        save(isolated_config_manager)

    assert f"{log_text}: disk full" in caplog.text
    assert str(raised.value) == f"Failed to save {message}"
    assert isinstance(raised.value, OSError)
    assert isinstance(raised.value.__cause__, OSError)
    assert str(raised.value.__cause__) == "disk full"


def test_config_write_failure_message_leaves_out_the_file_contents(isolated_config_manager):
    """config.json holds credentials, so the raised error must not echo the document."""
    config = isolated_config_manager.get_config()
    config.notifications.services.append(
        NotificationService(name="ntfy", type="ntfy", topic="t", password="hunter2-secret")
    )

    with _failing_writes(), pytest.raises(PersistenceError) as raised:
        isolated_config_manager.update_config(config)

    assert "hunter2-secret" not in str(raised.value)
    assert "hunter2-secret" not in repr(raised.value.args)


@pytest.mark.parametrize("write", [_set_interval, _mutate_interval], ids=["update", "mutate"])
def test_failed_config_save_restores_the_previous_config(isolated_config_manager, write):
    _set_interval(isolated_config_manager, 45)
    isolated_config_manager.record_restart("web")
    saved_before = isolated_config_manager.CONFIG_FILE.read_bytes()
    live = isolated_config_manager._config

    with _failing_writes(), pytest.raises(PersistenceError):
        write(isolated_config_manager, 99)

    assert isolated_config_manager._config is live
    assert isolated_config_manager.get_config().monitor.interval_seconds == 45
    assert isolated_config_manager.get_total_restart_count("web") == 1
    assert isolated_config_manager.CONFIG_FILE.read_bytes() == saved_before


def test_restart_recorded_while_a_failed_mutate_was_open_is_kept(isolated_config_manager):
    """Rolling back a failed mutate() must not undo a restart recorded inside the block."""

    def mutate_while_a_restart_is_recorded():
        with isolated_config_manager.mutate() as config:
            config.monitor.interval_seconds = 12
            with contextlib.suppress(PersistenceError):
                isolated_config_manager.record_restart("web")

    with _failing_writes(), pytest.raises(PersistenceError):
        mutate_while_a_restart_is_recorded()

    assert isolated_config_manager.get_total_restart_count("web") == 1
    assert isolated_config_manager.get_config().monitor.interval_seconds != 12


def test_failed_record_restart_keeps_the_restart_in_memory(isolated_config_manager):
    """The restart already happened, so the quarantine threshold must still count it."""
    isolated_config_manager.record_restart("web")
    saved_before = isolated_config_manager.RESTART_STATE_FILE.read_bytes()

    with _failing_writes(), pytest.raises(PersistenceError):
        isolated_config_manager.record_restart("web", window_seconds=600)

    assert isolated_config_manager.get_total_restart_count("web") == 2
    assert isolated_config_manager.get_restart_count("web", window_seconds=600) == 2
    assert isolated_config_manager.RESTART_STATE_FILE.read_bytes() == saved_before


def test_failed_clear_restart_history_keeps_the_clear_in_memory(isolated_config_manager):
    """The clear is not rolled back; the file keeps the old entries until a later save."""
    isolated_config_manager.record_restart("web")
    saved_before = isolated_config_manager.RESTART_STATE_FILE.read_bytes()

    with _failing_writes(), pytest.raises(PersistenceError, match="restart state"):
        isolated_config_manager.clear_restart_history("web")

    assert isolated_config_manager.get_total_restart_count("web") == 0
    assert isolated_config_manager.get_restart_count("web", window_seconds=600) == 0
    assert isolated_config_manager.RESTART_STATE_FILE.read_bytes() == saved_before


def test_failed_add_event_keeps_the_event_in_memory(isolated_config_manager):
    isolated_config_manager.add_event(_make_event("web"))
    saved_before = isolated_config_manager.EVENTS_FILE.read_bytes()

    with _failing_writes(), pytest.raises(PersistenceError):
        isolated_config_manager.add_event(_make_event("db"))

    assert [e.container_id for e in isolated_config_manager.get_events()] == ["web", "db"]
    assert isolated_config_manager.EVENTS_FILE.read_bytes() == saved_before


def test_failed_quarantine_save_keeps_the_new_quarantine_until_a_later_save(
    isolated_config_manager,
):
    """Rolling back would let a crash-looping container resume restarting."""
    isolated_config_manager.quarantine_container("web")
    saved_before = isolated_config_manager.QUARANTINE_FILE.read_bytes()

    with _failing_writes(), pytest.raises(PersistenceError):
        isolated_config_manager.quarantine_container("db")

    assert isolated_config_manager.get_quarantined_containers() == {"web", "db"}
    assert isolated_config_manager.QUARANTINE_FILE.read_bytes() == saved_before

    isolated_config_manager.quarantine_container("cache")

    saved = json.loads(isolated_config_manager.QUARANTINE_FILE.read_text())
    assert sorted(saved) == ["cache", "db", "web"]


@pytest.mark.parametrize("target", ["web", "db"], ids=["remove-existing", "remove-absent"])
def test_failed_unquarantine_save_leaves_the_quarantine_unchanged(isolated_config_manager, target):
    isolated_config_manager.quarantine_container("web")
    saved_before = isolated_config_manager.QUARANTINE_FILE.read_bytes()

    with _failing_writes(), pytest.raises(PersistenceError):
        isolated_config_manager.unquarantine_container(target)

    assert isolated_config_manager.get_quarantined_containers() == {"web"}
    assert isolated_config_manager.QUARANTINE_FILE.read_bytes() == saved_before


def test_failed_maintenance_enable_leaves_maintenance_off(isolated_config_manager):
    isolated_config_manager.disable_maintenance_mode()
    saved_before = isolated_config_manager.MAINTENANCE_FILE.read_bytes()

    with _failing_writes(), pytest.raises(PersistenceError):
        isolated_config_manager.enable_maintenance_mode()

    assert isolated_config_manager.is_maintenance_mode() is False
    assert isolated_config_manager.get_maintenance_start_time() is None
    assert isolated_config_manager.MAINTENANCE_FILE.read_bytes() == saved_before


def test_failed_maintenance_disable_keeps_maintenance_on(isolated_config_manager):
    """Healing must not resume while maintenance.json still says it is paused (#189)."""
    isolated_config_manager.enable_maintenance_mode()
    started = isolated_config_manager.get_maintenance_start_time()
    saved_before = isolated_config_manager.MAINTENANCE_FILE.read_bytes()

    with _failing_writes(), pytest.raises(PersistenceError):
        isolated_config_manager.disable_maintenance_mode()

    assert isolated_config_manager.is_maintenance_mode() is True
    assert isolated_config_manager.get_maintenance_start_time() == started
    assert isolated_config_manager.MAINTENANCE_FILE.read_bytes() == saved_before


def test_legacy_empty_monitoring_id_quarantine_key_is_dropped_on_load(
    isolated_config_manager, monkeypatch
):
    """The shared ``monitoring.id:`` key from empty labels no longer matches any container."""
    isolated_config_manager.QUARANTINE_FILE.write_text(
        json.dumps(["monitoring.id:", "monitoring.id:real", "web"])
    )

    reloaded = _reloaded(monkeypatch, isolated_config_manager)

    assert reloaded.get_quarantined_containers() == {"monitoring.id:real", "web"}


def test_corrupt_auxiliary_state_falls_back_to_safe_defaults(
    isolated_config_manager, monkeypatch, caplog
):
    isolated_config_manager.QUARANTINE_FILE.write_text("not json")
    isolated_config_manager.MAINTENANCE_FILE.write_text("not json")

    _redirect_manager_paths(monkeypatch, isolated_config_manager.DATA_DIR)
    reloaded = ConfigManager()

    assert reloaded.get_quarantined_containers() == set()
    assert not reloaded.is_maintenance_mode()
    assert reloaded.get_maintenance_start_time() is None
    assert "Failed to load quarantine list from disk" in caplog.text
    assert "Failed to load maintenance mode from disk" in caplog.text


def test_maintenance_mode_with_corrupt_start_time_falls_back_to_safe_defaults(
    isolated_config_manager, monkeypatch, caplog
):
    """Distinct from the syntactically-invalid-JSON case above: this content
    is valid JSON with enabled=True, but start_time is not a parseable ISO
    datetime, so datetime.fromisoformat() raises inside the same try/except.
    The whole load must fall back to the safe False/None defaults rather than
    leaving _maintenance_mode set to the partially-read enabled value."""
    isolated_config_manager.MAINTENANCE_FILE.write_text(
        json.dumps({"enabled": True, "start_time": "not-a-real-date"})
    )

    _redirect_manager_paths(monkeypatch, isolated_config_manager.DATA_DIR)
    reloaded = ConfigManager()

    assert not reloaded.is_maintenance_mode()
    assert reloaded.get_maintenance_start_time() is None
    assert "Failed to load maintenance mode from disk" in caplog.text


def test_quarantine_file_with_non_iterable_json_falls_back_to_empty_set(
    isolated_config_manager, monkeypatch, caplog
):
    """Distinct from the syntactically-invalid-JSON case above: this content
    parses as valid JSON but is not a list/iterable of container ids, so
    set(data) itself raises inside the same try/except and the manager falls
    back to the documented empty-set default."""
    isolated_config_manager.QUARANTINE_FILE.write_text(json.dumps(42))

    _redirect_manager_paths(monkeypatch, isolated_config_manager.DATA_DIR)
    reloaded = ConfigManager()

    assert reloaded.get_quarantined_containers() == set()
    assert "Failed to load quarantine list from disk" in caplog.text


def test_update_partial_config_applies_valid_values_and_ignores_unknown_keys(
    isolated_config_manager,
):
    isolated_config_manager.update_partial_config(monitor={"interval_seconds": 42}, not_a_section=1)

    assert isolated_config_manager.get_config().monitor.interval_seconds == 42


def test_update_partial_config_keeps_omitted_fields_of_a_partial_section(
    isolated_config_manager,
):
    isolated_config_manager.update_partial_config(monitor={"label_key": "custom.label"})
    isolated_config_manager.update_partial_config(monitor={"interval_seconds": 42})

    monitor = isolated_config_manager.get_config().monitor
    assert monitor.interval_seconds == 42
    assert monitor.label_key == "custom.label"


def test_update_partial_config_keeps_omitted_fields_of_nested_sections(isolated_config_manager):
    isolated_config_manager.update_partial_config(restart={"backoff": {"initial_seconds": 20}})

    isolated_config_manager.update_partial_config(restart={"backoff": {"multiplier": 3.0}})

    backoff = isolated_config_manager.get_config().restart.backoff
    assert backoff.initial_seconds == 20
    assert backoff.multiplier == 3.0


def test_update_partial_config_replaces_a_section_given_a_model(isolated_config_manager):
    isolated_config_manager.update_partial_config(monitor={"label_key": "custom.label"})

    isolated_config_manager.update_partial_config(monitor=MonitorConfig(interval_seconds=7))

    monitor = isolated_config_manager.get_config().monitor
    assert monitor.interval_seconds == 7
    assert monitor.label_key == "autoheal"


def test_update_partial_config_rejects_invalid_values_without_changing_config(
    isolated_config_manager,
):
    before = isolated_config_manager.get_config().model_dump()

    with pytest.raises(ValidationError):
        isolated_config_manager.update_partial_config(monitor={"interval_seconds": "bad"})

    assert isolated_config_manager.get_config().model_dump() == before


def test_record_restart_prune_keeps_only_restarts_strictly_inside_the_window(
    isolated_config_manager, clock
):
    isolated_config_manager.record_restart("web", window_seconds=60)
    clock[0] += 60
    isolated_config_manager.record_restart("web", window_seconds=60)

    history = isolated_config_manager._restart_state.restart_history["web"]
    assert history == [clock[0]]


@pytest.mark.parametrize(
    ("counts", "history", "saves"),
    [
        ({}, {}, False),
        ({"web": 2}, {}, True),
        ({}, {"web": [1.0]}, True),
        ({"web": 2}, {"web": [1.0]}, True),
    ],
)
def test_clear_restart_history_saves_only_when_something_was_removed(
    isolated_config_manager, counts, history, saves
):
    isolated_config_manager._restart_state.restart_counts.update(counts)
    isolated_config_manager._restart_state.restart_history.update(history)

    with patch.object(isolated_config_manager, "_save_restart_state") as save:
        isolated_config_manager.clear_restart_history("web")

    assert save.called is saves
    assert isolated_config_manager.get_total_restart_count("web") == 0
    assert isolated_config_manager.get_restart_count("web", window_seconds=60) == 0


def test_update_config_does_not_touch_restart_state(isolated_config_manager, monkeypatch):
    """Restart state lives in restart_state.json, so writing a config copy taken
    before a restart was recorded or cleared cannot undo that change (#436)."""
    stale = isolated_config_manager.get_config()
    isolated_config_manager.record_restart("web")
    isolated_config_manager.record_restart("web")
    isolated_config_manager.record_restart("db")
    isolated_config_manager.clear_restart_history("db")
    stale.monitor.interval_seconds = 45

    isolated_config_manager.update_config(stale)

    for manager in (isolated_config_manager, _reloaded(monkeypatch, isolated_config_manager)):
        assert manager.get_config().monitor.interval_seconds == 45
        assert manager.get_total_restart_count("web") == 2
        assert manager.get_restart_count("web", window_seconds=60) == 2
        assert manager.get_total_restart_count("db") == 0
    saved = json.loads(isolated_config_manager.CONFIG_FILE.read_text())
    assert "restart_counts" not in saved["containers"]
    assert "restart_history" not in saved["containers"]


def test_update_config_does_not_alias_the_callers_config(isolated_config_manager):
    config = isolated_config_manager.get_config()
    isolated_config_manager.update_config(config)

    config.monitor.interval_seconds = 99

    assert isolated_config_manager.get_config().monitor.interval_seconds != 99


def test_import_config_ignores_restart_keys_and_keeps_live_restart_state(
    isolated_config_manager, monkeypatch
):
    """An older export still carries restart state; importing it must not replace the
    live state of the host it is imported on (#241)."""
    isolated_config_manager.record_restart("web")
    payload = isolated_config_manager.get_config().model_dump()
    payload["monitor"]["interval_seconds"] = 33
    payload["containers"]["restart_counts"] = {"db": 3}
    payload["containers"]["restart_history"] = {"db": [1.0]}
    state_before = isolated_config_manager.RESTART_STATE_FILE.read_bytes()

    isolated_config_manager.import_config(json.dumps(payload))

    assert isolated_config_manager.RESTART_STATE_FILE.read_bytes() == state_before
    for manager in (isolated_config_manager, _reloaded(monkeypatch, isolated_config_manager)):
        assert manager.get_config().monitor.interval_seconds == 33
        assert manager.get_total_restart_count("web") == 1
        assert manager.get_total_restart_count("db") == 0


def test_export_config_has_no_restart_state(isolated_config_manager):
    isolated_config_manager.record_restart("web")

    exported = json.loads(isolated_config_manager.export_config())

    assert "restart_counts" not in exported["containers"]
    assert "restart_history" not in exported["containers"]


def test_mutate_applies_and_saves_the_change(isolated_config_manager, monkeypatch):
    with isolated_config_manager.mutate() as config:
        config.monitor.interval_seconds = 12
        config.containers.selected.append("web")

    reloaded = _reloaded(monkeypatch, isolated_config_manager)
    for manager in (isolated_config_manager, reloaded):
        assert manager.get_config().monitor.interval_seconds == 12
        assert manager.get_config().containers.selected == ["web"]


def test_mutate_rolls_back_when_the_block_raises(isolated_config_manager):
    isolated_config_manager.update_config(isolated_config_manager.get_config())
    live = isolated_config_manager._config
    before = live.model_dump()
    saved_before = isolated_config_manager.CONFIG_FILE.read_bytes()

    def fail_after_changing(config):
        config.monitor.interval_seconds = 12
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"), isolated_config_manager.mutate() as config:
        fail_after_changing(config)

    assert isolated_config_manager._config is live
    assert isolated_config_manager.get_config().model_dump() == before
    assert isolated_config_manager.CONFIG_FILE.read_bytes() == saved_before


@pytest.mark.filterwarnings("ignore:Pydantic serializer warnings:UserWarning")
def test_mutate_succeeds_after_update_config_stored_an_invalid_value(isolated_config_manager):
    stale = isolated_config_manager.get_config()
    stale.observability.prometheus_enabled = "maybe"
    isolated_config_manager.update_config(stale)

    with isolated_config_manager.mutate() as config:
        config.containers.selected.append("web")

    assert isolated_config_manager.get_config().containers.selected == ["web"]


def test_mutate_does_not_alias_the_yielded_config_to_the_live_one(isolated_config_manager):
    with isolated_config_manager.mutate() as config:
        config.containers.selected.append("web")

    config.containers.selected.append("leaked")

    assert isolated_config_manager.get_config().containers.selected == ["web"]


@pytest.mark.parametrize(("change", "saves"), [(False, False), (True, True)])
def test_mutate_saves_only_when_the_config_changed(isolated_config_manager, change, saves):
    with (
        patch.object(isolated_config_manager, "_save_config") as save,
        isolated_config_manager.mutate() as config,
    ):
        if change:
            config.monitor.interval_seconds = 12

    assert save.called is saves


def test_mutate_keeps_restart_state_recorded_before_and_during_the_block(
    isolated_config_manager, monkeypatch
):
    isolated_config_manager.record_restart("web")
    with isolated_config_manager.mutate() as config:
        isolated_config_manager.record_restart("db")
        config.monitor.interval_seconds = 12

    for manager in (isolated_config_manager, _reloaded(monkeypatch, isolated_config_manager)):
        assert manager.get_config().monitor.interval_seconds == 12
        assert manager.get_total_restart_count("web") == 1
        assert manager.get_total_restart_count("db") == 1


def _reloaded(monkeypatch, manager):
    """Return a fresh ConfigManager reading ``manager``'s data directory from disk."""
    _redirect_manager_paths(monkeypatch, manager.DATA_DIR)
    return ConfigManager()


def test_loaders_return_empty_state_when_their_files_are_missing():
    """With nothing on disk, events and quarantine are empty and maintenance stays off."""
    assert not config_manager.EVENTS_FILE.exists()
    assert not config_manager.QUARANTINE_FILE.exists()
    assert not config_manager.MAINTENANCE_FILE.exists()

    config_manager._load_maintenance_mode()

    assert config_manager._load_events() == []
    assert config_manager._load_quarantine() == set()
    assert config_manager._maintenance_mode is False
    assert config_manager._maintenance_start_time is None


def test_failed_import_config_restores_config_and_custom_health_checks(isolated_config_manager):
    manager = isolated_config_manager
    old_check = HealthCheckConfig(container_id="web", check_type="http", http_endpoint="/old")
    manager.add_custom_health_check(old_check)
    old_config = manager.get_config()
    exported = json.loads(manager.export_config())
    exported["monitor"]["interval_seconds"] = 99
    exported["custom_health_checks"] = {}
    saved_before = manager.CONFIG_FILE.read_bytes()

    with _failing_writes(), pytest.raises(PersistenceError):
        manager.import_config(json.dumps(exported))

    assert manager.get_config() == old_config
    assert manager.get_all_custom_health_checks() == {"web": old_check}
    assert manager.CONFIG_FILE.read_bytes() == saved_before


def test_failed_add_custom_health_check_restores_the_previous_value(isolated_config_manager):
    manager = isolated_config_manager
    old_check = HealthCheckConfig(container_id="web", check_type="http", http_endpoint="/old")
    manager.add_custom_health_check(old_check)

    new_check = HealthCheckConfig(container_id="web", check_type="http", http_endpoint="/new")
    added = HealthCheckConfig(container_id="db", check_type="http", http_endpoint="/db")
    with _failing_writes():
        with pytest.raises(PersistenceError):
            manager.add_custom_health_check(new_check)
        with pytest.raises(PersistenceError):
            manager.add_custom_health_check(added)

    assert manager.get_all_custom_health_checks() == {"web": old_check}


def test_failed_remove_custom_health_check_restores_it(isolated_config_manager):
    manager = isolated_config_manager
    check = HealthCheckConfig(container_id="web", check_type="http", http_endpoint="/old")
    manager.add_custom_health_check(check)

    with _failing_writes():
        with pytest.raises(PersistenceError):
            manager.remove_custom_health_check("web")
        # Removing something that was never there leaves nothing behind either.
        with pytest.raises(PersistenceError):
            manager.remove_custom_health_check("absent")

    assert manager.get_all_custom_health_checks() == {"web": check}


def test_failed_clear_events_restores_the_events(isolated_config_manager):
    manager = isolated_config_manager
    manager.add_event(_make_event("web"))
    manager.add_event(_make_event("db"))
    saved_before = manager.EVENTS_FILE.read_bytes()

    with _failing_writes(), pytest.raises(PersistenceError):
        manager.clear_events()

    assert [e.container_id for e in manager.get_events()] == ["web", "db"]
    assert manager.EVENTS_FILE.read_bytes() == saved_before


def test_failed_update_partial_config_restores_the_previous_config(isolated_config_manager):
    manager = isolated_config_manager
    manager.update_partial_config(monitor={"interval_seconds": 45})
    before = manager.get_config()
    saved_before = manager.CONFIG_FILE.read_bytes()

    with _failing_writes(), pytest.raises(PersistenceError):
        manager.update_partial_config(monitor={"interval_seconds": 99})

    assert manager.get_config().monitor.interval_seconds == 45
    assert manager.get_config() == before
    assert manager.CONFIG_FILE.read_bytes() == saved_before


@pytest.mark.parametrize(
    ("counts", "history", "expected"),
    [
        ({}, {}, True),
        ({"web": 1}, {}, False),
        ({}, {"web": [1.0]}, False),
        ({"web": 1}, {"web": [1.0]}, False),
    ],
)
def test_restart_state_is_empty_only_when_both_dicts_are_empty(counts, history, expected):
    state = config_manager_module.RestartState(restart_counts=counts, restart_history=history)

    assert state.is_empty() is expected


def test_the_move_writes_both_files_indented_and_logs_the_outcome(
    isolated_config_manager, monkeypatch, caplog
):
    data_dir = isolated_config_manager.DATA_DIR
    _write_legacy_config(data_dir)

    with caplog.at_level("INFO"):
        _reloaded(monkeypatch, isolated_config_manager)

    state_file = data_dir / "restart_state.json"
    config_file = data_dir / "config.json"
    expected_state = {
        "restart_counts": _LEGACY_COUNTS,
        "restart_history": _LEGACY_HISTORY,
        "moved_from_config": True,
    }
    assert state_file.read_text() == json.dumps(expected_state, indent=2)
    assert config_file.read_text() == json.dumps(_saved(config_file), indent=2)
    assert "Moved restart counts and history from config.json to restart_state.json" in (
        caplog.messages
    )


def test_move_failure_logs_name_the_file_and_the_error(
    isolated_config_manager, monkeypatch, caplog
):
    data_dir = isolated_config_manager.DATA_DIR
    _write_legacy_config(data_dir)

    with _fail_writes_to("restart_state.json"):
        _reloaded(monkeypatch, isolated_config_manager)

    state_path = data_dir / "restart_state.json"
    assert (
        f"Could not write {state_path}, keeping restart state in config.json for now: disk full"
        in caplog.messages
    )

    caplog.clear()
    _write_legacy_config(data_dir)
    with _fail_writes_to("config.json"):
        _reloaded(monkeypatch, isolated_config_manager)

    config_path = data_dir / "config.json"
    assert (
        f"Could not remove the old restart state from {config_path}: disk full" in caplog.messages
    )


def test_ignored_legacy_copy_is_logged_with_the_state_file_path(
    isolated_config_manager, monkeypatch, caplog
):
    data_dir = isolated_config_manager.DATA_DIR
    _write_legacy_config(data_dir)
    only_counts = {"restart_counts": {"web": 9}, "restart_history": {}}
    (data_dir / "restart_state.json").write_text(json.dumps(only_counts))

    with caplog.at_level("INFO"):
        manager = _reloaded(monkeypatch, isolated_config_manager)

    state_path = data_dir / "restart_state.json"
    assert (
        f"Ignoring the restart state left in config.json, {state_path} already holds the restart state"
        in caplog.messages
    )
    # Counts alone are enough for the file to win; the legacy history is not merged in
    assert manager.get_total_restart_count("web") == 9
    assert manager.get_restart_count("web", window_seconds=_FOREVER) == 0


def test_unreadable_restart_state_file_logs_its_path_and_the_error(
    isolated_config_manager, monkeypatch, caplog
):
    data_dir = isolated_config_manager.DATA_DIR
    state_path = data_dir / "restart_state.json"
    state_path.write_text("{")

    _reloaded(monkeypatch, isolated_config_manager)

    (message,) = [m for m in caplog.messages if m.startswith("Could not load restart state")]
    assert message.startswith(f"Could not load restart state from {state_path}: Expecting ")
    assert message.endswith(", starting with no restart history")


def test_missing_restart_state_file_logs_its_path(isolated_config_manager, caplog):
    # A new ConfigManager recreates a missing default file on startup, so call the reader
    state_path = isolated_config_manager.DATA_DIR / "restart_state.json"
    state_path.unlink(missing_ok=True)

    state = isolated_config_manager._read_restart_state_file()

    assert state.is_empty()
    assert (
        f"Restart state file {state_path} not found, starting with no restart history"
        in caplog.messages
    )


def test_saving_restart_state_writes_indented_json_and_logs_at_debug(
    isolated_config_manager, caplog
):
    with caplog.at_level("DEBUG"):
        isolated_config_manager.record_restart("web")

    state_file = isolated_config_manager.RESTART_STATE_FILE
    assert state_file.read_text() == json.dumps(_saved(state_file), indent=2)
    assert "Restart state saved to disk" in caplog.messages


def test_failed_restart_state_save_logs_the_error_and_raises(isolated_config_manager, caplog):
    with _fail_writes_to("restart_state.json"), pytest.raises(PersistenceError):
        isolated_config_manager.record_restart("web")

    assert "Failed to save restart state to disk: disk full" in caplog.messages


def test_cleared_history_does_not_come_back_when_the_config_cleanup_failed(
    isolated_config_manager, monkeypatch
):
    data_dir = isolated_config_manager.DATA_DIR
    _write_legacy_config(data_dir)
    with _fail_writes_to("config.json"):
        manager = _reloaded(monkeypatch, isolated_config_manager)
    # config.json still has the old copy, restart_state.json has the moved state
    assert _saved(data_dir / "config.json")["containers"]["restart_counts"] == _LEGACY_COUNTS

    for container_id in (*_LEGACY_COUNTS, *_LEGACY_HISTORY):
        manager.clear_restart_history(container_id)
    assert _saved(data_dir / "restart_state.json")["restart_counts"] == {}

    restarted = _reloaded(monkeypatch, isolated_config_manager)

    assert restarted.get_total_restart_count("web") == 0
    assert restarted.get_restart_count("web", window_seconds=_FOREVER) == 0
    assert "restart_counts" not in _saved(data_dir / "config.json")["containers"]


def test_config_saves_keep_the_old_restart_state_until_restart_state_json_is_written(
    isolated_config_manager, monkeypatch
):
    data_dir = isolated_config_manager.DATA_DIR
    _write_legacy_config(data_dir)
    with _fail_writes_to("restart_state.json"):
        manager = _reloaded(monkeypatch, isolated_config_manager)

        # A configuration save while restart_state.json cannot be written must not drop it
        manager.update_partial_config(monitor=MonitorConfig(interval_seconds=77))

    saved_containers = _saved(data_dir / "config.json")["containers"]
    assert saved_containers["restart_counts"] == _LEGACY_COUNTS
    assert saved_containers["restart_history"] == _LEGACY_HISTORY
    # Only the two old keys are written back, not the marker of restart_state.json
    assert "moved_from_config" not in saved_containers

    # Restarting Autoheal now completes the move
    restarted = _reloaded(monkeypatch, isolated_config_manager)

    assert restarted.get_total_restart_count("a" * 64) == 4
    assert _saved(data_dir / "restart_state.json")["restart_counts"] == _LEGACY_COUNTS
    assert "restart_counts" not in _saved(data_dir / "config.json")["containers"]


def test_config_saves_stop_writing_restart_state_once_restart_state_json_is_saved(
    isolated_config_manager, monkeypatch
):
    data_dir = isolated_config_manager.DATA_DIR
    _write_legacy_config(data_dir)
    with _fail_writes_to("restart_state.json"):
        manager = _reloaded(monkeypatch, isolated_config_manager)

    manager.record_restart("web")  # writes restart_state.json with the moved state
    manager.update_partial_config(monitor=MonitorConfig(interval_seconds=78))

    assert manager._legacy_restart_state_unsaved is False
    assert "restart_counts" not in _saved(data_dir / "config.json")["containers"]
    saved_state = _saved(data_dir / "restart_state.json")
    assert saved_state["restart_counts"]["web"] == 3
    assert saved_state["moved_from_config"] is True
