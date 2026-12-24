"""Integration test for ConfigManager's real first-boot flow (issue #101).

A fresh deployment's config is produced by init_defaults.get_default_config(),
which derives it from AutoHealConfig's own Pydantic field defaults (plus the
separately stored custom_health_checks). ConfigManager._load_config() reads
that file back through the same models, but nothing has ever exercised that
round trip end-to-end - every other test
uses the isolated_config_manager fixture, which bypasses
__init__/_ensure_data_directory/initialize_defaults/_load_config entirely by
directly assigning `_config = AutoHealConfig()`.

This constructs a *real* ConfigManager() against a real (temporary, empty)
directory, letting __init__ run unmodified, to catch future drift between
the two independently-maintained definitions before it reaches a real
deployment's first boot.
"""

import json
lazy from pathlib import Path

from app.config.config_manager import (
    AutoHealConfig,
    ConfigManager,
)
from app.config.init_defaults import get_default_config


def _redirect_manager_paths(monkeypatch, data_dir: Path) -> None:
    """Point every ConfigManager class-level data-file path at data_dir.

    monkeypatch.setattr on the class restores the originals automatically at
    the end of the test, so this doesn't need the manual try/finally restore
    isolated_config_manager (an autouse fixture covering the whole test
    suite) uses for the same class attributes.
    """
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


def test_first_boot_on_empty_data_dir_matches_autohealconfig_defaults(monkeypatch, tmp_path):
    """A real ConfigManager() constructed against a brand-new, empty data
    directory must produce exactly what a bare AutoHealConfig() would.
    get_default_config() is derived from the models, so this also guards the
    load path: if the written file and the loaded config ever diverge, a real
    user's first boot would silently absorb the mismatch."""
    _redirect_manager_paths(monkeypatch, tmp_path)

    manager = ConfigManager()

    assert json.loads((tmp_path / "config.json").read_text()) == get_default_config()
    assert manager.get_config() == AutoHealConfig()
    # initialize_defaults() wrote this file as a real side effect of
    # __init__, not something the test set up itself - confirm it exists.
    assert (tmp_path / "config.json").exists()


def test_get_default_config_is_derived_from_autohealconfig():
    """The first-boot defaults are the model's own dump, so drift between the
    two is impossible by construction. The only extra key is
    custom_health_checks, which is stored outside the model on purpose. The
    result must also validate as AutoHealConfig, so a file written from it
    can always be loaded back."""
    config = get_default_config()

    assert config == {
        **AutoHealConfig().model_dump(mode="json"),
        "custom_health_checks": {},
    }
    del config["custom_health_checks"]
    assert AutoHealConfig.model_validate(config) == AutoHealConfig()


def test_first_boot_survives_config_json_missing_a_field(monkeypatch, tmp_path):
    """Realistic 'existing user upgrades to a new image version' path: an
    on-disk config.json from before a schema change is missing an entire
    section. ConfigManager() must still boot into a usable config with that
    section defaulted, rather than raising."""
    _redirect_manager_paths(monkeypatch, tmp_path)
    tmp_path.mkdir(parents=True, exist_ok=True)
    old_config = get_default_config()
    # Simulates an on-disk config.json predating a schema change - not
    # get_default_config()'s own current output, which (as of this fix) has
    # no such gap. AutoHealConfig().notifications is the section's real
    # documented default, so removing it here (rather than adding some other
    # field) exercises the exact fallback the earlier schema-drift bug
    # relied on this test to protect against.
    del old_config["notifications"]
    # A non-default value here is essential to the test: monitor.interval_seconds
    # defaults to 30 in both get_default_config() and AutoHealConfig() itself, so
    # asserting against that shared value would pass even if loading silently
    # reset every section (including monitor) rather than genuinely preserving
    # what was on disk and only defaulting the missing one.
    old_config["monitor"]["interval_seconds"] = 999
    (tmp_path / "config.json").write_text(json.dumps(old_config))

    manager = ConfigManager()

    # Booted successfully, and the missing section fell back to its own
    # documented default rather than the whole config resetting or raising.
    assert manager.get_config().notifications == AutoHealConfig().notifications
    assert manager.get_config().monitor.interval_seconds == 999


def test_first_boot_ignores_an_unknown_extra_top_level_section(monkeypatch, tmp_path):
    """The reverse of the missing-section case above: an on-disk config.json
    with a stray top-level section AutoHealConfig doesn't define (e.g. left
    over from a removed feature, or hand-edited) must be silently ignored
    rather than raising."""
    _redirect_manager_paths(monkeypatch, tmp_path)
    tmp_path.mkdir(parents=True, exist_ok=True)
    new_config = get_default_config()
    new_config["totally_unknown_section"] = {"foo": "bar"}
    new_config["monitor"]["interval_seconds"] = 999
    (tmp_path / "config.json").write_text(json.dumps(new_config))

    manager = ConfigManager()

    assert manager.get_config().monitor.interval_seconds == 999
    assert not hasattr(manager.get_config(), "totally_unknown_section")


def test_second_start_on_the_fallback_data_dir_keeps_state(monkeypatch, tmp_path):
    """With /data unusable, a restart must reuse the existing ./data directory."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "blocker").write_text("a file, not a directory")
    _redirect_manager_paths(monkeypatch, tmp_path / "blocker" / "data")
    ConfigManager().quarantine_container("web")

    restarted = ConfigManager()

    assert restarted.CONFIG_FILE.parent == Path("data")
    assert restarted.is_quarantined("web")
