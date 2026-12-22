"""
Configuration management for Docker Autoheal
Handles in-memory configuration state with JSON export/import support
"""

import contextlib
import json
import logging
import os
import re
import stat
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
lazy from collections.abc import Generator

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

# The configuration models live in config_models so that importing them does not
# create the global ConfigManager. They are re-exported here for existing callers.
from app.config.config_models import (  # noqa: F401
    AlertsConfig,
    AutoHealConfig,
    BackoffConfig,
    ContainersConfig,
    FiltersConfig,
    MonitorConfig,
    NotificationsConfig,
    NotificationService,
    ObservabilityConfig,
    RestartConfig,
    UIConfig,
    UptimeKumaConfig,
    UptimeKumaMapping,
)
from app.config.credentials import restore_config
from app.config.init_defaults import initialize_defaults

logger = logging.getLogger(__name__)


_MAX_TCP_PORT = 65535


class HealthCheckConfig(BaseModel):
    """Custom health check configuration for a container"""

    container_id: str
    check_type: str = Field(description="Type: http, tcp, exec, or docker")
    timeout_seconds: int = Field(default=10, ge=1)
    # For HTTP checks
    http_endpoint: str | None = None
    http_expected_status: int | None = 200
    # For TCP checks
    tcp_port: int | None = None
    # For exec checks
    exec_command: list[str] | None = None

    @model_validator(mode="after")
    def _require_fields_for_check_type(self) -> HealthCheckConfig:
        """Reject checks that can never pass, or that name an unsupported type.

        A check missing the field its type needs, or carrying an unusable value
        for it (port outside 1-65535, blank endpoint, empty or blank exec command),
        fails on every cycle and restarts the container each time, so refuse it up front.
        """
        required: dict[str, tuple[str, ...]] = {
            "http": ("http_endpoint", "http_expected_status"),
            "tcp": ("tcp_port",),
            "exec": ("exec_command",),
            "docker": (),
        }
        if self.check_type not in required:
            # The submitted value is deliberately left out of the message: it reaches API clients.
            raise ValueError(f"Unknown check_type; expected one of: {', '.join(required)}")
        missing = [name for name in required[self.check_type] if getattr(self, name) is None]
        if missing:
            raise ValueError(f"check_type {self.check_type!r} requires: {', '.join(missing)}")
        problem = self._unusable_value()
        if problem:
            raise ValueError(problem)
        return self

    def _unusable_value(self) -> str | None:
        """Describe an unusable value for the check's own field, or None if it is usable."""
        command = self.exec_command or []
        if self.check_type == "http" and not (self.http_endpoint or "").strip():
            return "http_endpoint must not be empty"
        if self.check_type == "tcp" and not 1 <= (self.tcp_port or 0) <= _MAX_TCP_PORT:
            return f"tcp_port must be between 1 and {_MAX_TCP_PORT}"
        if self.check_type == "exec" and not (command and command[0].strip()):
            return "exec_command must be a non-empty list starting with a non-blank command"
        return None


class AutoHealEvent(BaseModel):
    """Current auto-heal event log entry with a UTC-aware timestamp."""

    timestamp: datetime
    container_id: str
    container_name: str
    event_type: str  # restart, quarantine, auto_unquarantine, etc.
    restart_count: int
    status: str  # success, failure, quarantined
    message: str

    @field_validator("timestamp")
    @classmethod
    def timestamp_must_be_utc(cls, value: datetime) -> datetime:
        """Reject timestamps that are not timezone-aware UTC datetimes."""
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timestamp must be timezone-aware UTC")
        if value.utcoffset() != timedelta(0):
            raise ValueError("timestamp must be UTC")
        return value


class LegacyAutoHealEvent(BaseModel):
    """Persisted event that predates the UTC-aware event model contract.

    The timestamp remains its original JSON text because a naive timestamp
    cannot be safely assigned a timezone after the fact.
    """

    timestamp: str
    container_id: str
    container_name: str
    event_type: str
    restart_count: int
    status: str
    message: str

    @field_validator("timestamp")
    @classmethod
    def timestamp_must_be_non_utc_legacy_value(cls, value: str) -> str:
        """Only retain values that cannot satisfy the current UTC contract."""
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as error:
            raise ValueError("legacy timestamp must be ISO 8601") from error

        if parsed.tzinfo is not None and parsed.utcoffset() == timedelta(0):
            raise ValueError("UTC timestamps must use AutoHealEvent")
        return value


StoredAutoHealEvent = AutoHealEvent | LegacyAutoHealEvent


# Top-level AutoHealConfig sections that are themselves a single model and can
# be validated independently of one another. uptime_kuma_mappings is handled
# separately below since it is a list rather than a single model, and containers
# and filters since losing their entries would make Autoheal act on more containers.
_CONFIG_SECTION_MODELS: dict[str, type] = {
    "monitor": MonitorConfig,
    "restart": RestartConfig,
    "ui": UIConfig,
    "alerts": AlertsConfig,
    "observability": ObservabilityConfig,
    "uptime_kuma": UptimeKumaConfig,
    "notifications": NotificationsConfig,
}


def _merge_dicts(current: Any, update: Any) -> Any:
    """Recursively merge ``update`` into ``current`` when both are dicts.

    Omitted keys keep their current values at every level. Any other
    ``update`` value replaces ``current`` outright.
    """
    if not (isinstance(current, dict) and isinstance(update, dict)):
        return update
    return {**current, **{k: _merge_dicts(current.get(k), v) for k, v in update.items()}}


def _atomic_write_json(path: Path, data: Any, **dump_kwargs: Any) -> None:
    """Write ``data`` as JSON to ``path`` without ever exposing a partial file.

    The document is written to a uniquely named temporary file in the same
    directory (so the final rename stays on one filesystem), flushed to disk,
    then moved over ``path`` with ``os.replace``. If anything fails, the
    previous ``path`` is left untouched and the temporary file is removed.
    An existing file keeps its permission bits and, where the process is
    allowed to restore it, its owner and group; a symlinked ``path`` is written
    through to its target. This matches the previous truncate-in-place
    behaviour. Restoring ownership is best effort: it needs privilege (or a
    group the process belongs to), so without it the save still succeeds and
    the file is simply owned by the process that wrote it. ACLs and extended
    attributes are not carried over.
    """
    path = Path(os.path.realpath(path))
    temp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    existing: os.stat_result | None = None
    with contextlib.suppress(FileNotFoundError):
        existing = path.stat()
    try:
        # Exclusive create. A new file keeps the umask default, like "w" did. An
        # existing file may be stricter than that default (for example 0600,
        # since it holds credentials), so its replacement starts owner-only and
        # is widened to the existing mode before any data is written; it is
        # never readable by anyone the original was not.
        fd = os.open(
            temp_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o666 if existing is None else 0o600,
        )
        with os.fdopen(fd, "w") as f:
            if existing is not None:
                # Ownership first: chown can clear setuid/setgid bits, so the
                # mode is applied after it. The file stays 0600 until then, so
                # handing it to the original owner never makes it readable by
                # anyone the original was not. Failing to chown (no privilege,
                # or a filesystem that cannot) must not fail the save.
                mode = stat.S_IMODE(existing.st_mode)
                try:
                    os.fchown(fd, existing.st_uid, existing.st_gid)
                except OSError as error:
                    logger.debug("Could not preserve ownership of %s: %s", path, error)
                    # The file may now be in a different group (the process's, or
                    # one inherited from a setgid directory). Giving that group
                    # the original group's permissions would grant it access the
                    # original never did, so drop them unless the groups match.
                    if os.fstat(fd).st_gid != existing.st_gid:
                        mode &= ~0o070
                os.fchmod(fd, mode)
            json.dump(data, f, **dump_kwargs)
            f.flush()
            os.fsync(f.fileno())
        temp_path.replace(path)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise


_CONFIG_FILENAME = "config.json"
_EVENTS_FILENAME = "events.json"
_QUARANTINE_FILENAME = "quarantine.json"
_LEGACY_EMPTY_MONITORING_ID_KEY = "monitoring.id:"
_MAINTENANCE_FILENAME = "maintenance.json"
_RESTART_STATE_FILENAME = "restart_state.json"
_ATOMIC_WRITE_TARGETS = (
    _CONFIG_FILENAME,
    _EVENTS_FILENAME,
    _QUARANTINE_FILENAME,
    _MAINTENANCE_FILENAME,
    _RESTART_STATE_FILENAME,
)
_ATOMIC_TEMP_PATTERN = re.compile(
    r"\.(?:" + "|".join(re.escape(name) for name in _ATOMIC_WRITE_TARGETS) + r")\.[0-9a-f]{32}\.tmp"
)


class RestartState(BaseModel):
    """Runtime restart state, persisted in restart_state.json.

    Both dicts are keyed by recovery id. ``restart_counts`` is the lifetime total
    shown in the UI; ``restart_history`` holds restart timestamps (epoch seconds)
    for the ``max_restarts_window_seconds`` rolling window.
    """

    model_config = ConfigDict(hide_input_in_errors=True)

    restart_counts: dict[str, int] = Field(default_factory=dict)
    restart_history: dict[str, list[float]] = Field(default_factory=dict)


def _remove_orphaned_temp_files(data_dir: Path) -> None:
    """Delete temp files ``_atomic_write_json`` left behind after a hard kill.

    A SIGKILL, OOM kill or power loss between creating the temp file and the
    rename skips the cleanup in ``_atomic_write_json``, leaving a full copy of
    the document (config.json holds credentials) in the data directory. Only
    names matching the helper's exact pattern for the known files are touched,
    and only regular files. Every match is removed: the service is the only
    writer, and this runs before anything is loaded or saved.
    """
    try:
        candidates = sorted(data_dir.iterdir())
    except OSError as error:
        logger.warning("Could not scan %s for orphaned temp files: %s", data_dir, error)
        return

    for candidate in candidates:
        if not _ATOMIC_TEMP_PATTERN.fullmatch(candidate.name):
            continue
        try:
            if candidate.is_symlink() or not candidate.is_file():
                continue
            candidate.unlink()
        except OSError as error:
            logger.warning("Could not remove orphaned temp file %s: %s", candidate, error)
        else:
            logger.warning("Removed orphaned temp file left by an interrupted save: %s", candidate)


class ConfigImportError(ValueError):
    """An imported configuration is not shaped like an AutoHeal configuration.

    The message is fixed text, safe to return to the client.
    """


class UnreadableExclusionsError(RuntimeError):
    """The exclusions or filters in config.json cannot be read, so Autoheal must not start.

    Carrying on without them would let Autoheal restart containers the user kept out of
    monitoring, and the next save would erase them from the file.
    """


class PersistenceError(OSError):
    """A state file under the data directory could not be written.

    Raised by the ``_save_*`` methods after the failure is logged. The message names
    only the file that failed, never its contents (config.json holds credentials); the
    underlying error is chained as ``__cause__``. The file on disk is left as it was.
    """


class ConfigManager:
    """
    Thread-safe configuration manager with file-based persistence
    All data is automatically saved to /data directory
    """

    # Data directory paths
    DATA_DIR = Path("/data")
    CONFIG_FILE = DATA_DIR / _CONFIG_FILENAME
    EVENTS_FILE = DATA_DIR / _EVENTS_FILENAME
    RESTART_STATE_FILE = DATA_DIR / _RESTART_STATE_FILENAME
    QUARANTINE_FILE = DATA_DIR / _QUARANTINE_FILENAME
    MAINTENANCE_FILE = DATA_DIR / _MAINTENANCE_FILENAME

    def __init__(self) -> None:
        self._lock = threading.RLock()

        # Create data directory if it doesn't exist
        self._ensure_data_directory()

        # Drop temp files orphaned by a hard kill mid-save, before loading anything
        _remove_orphaned_temp_files(self.DATA_DIR)

        # Initialize default files if they don't exist
        initialize_defaults(self.DATA_DIR)

        # Load persisted data or initialize with defaults
        self._config = self._load_config()
        self._event_log: list[StoredAutoHealEvent] = self._load_events()
        # Populated by _load_config() from the custom_health_checks section.
        self._custom_health_checks: dict[str, HealthCheckConfig] = getattr(
            self, "_custom_health_checks", {}
        )
        self._restart_state: RestartState = self._load_restart_state()
        self._quarantined_containers: set[str] = self._load_quarantine()
        self._maintenance_mode: bool = False
        self._maintenance_start_time: datetime | None = None
        self._load_maintenance_mode()

        logger.info("ConfigManager initialized with persistent storage at /data")

    def _ensure_data_directory(self) -> None:
        """Create data directory and subdirectories if they don't exist"""
        try:
            self.DATA_DIR.mkdir(parents=True, exist_ok=True)
            logger.info("Data directory ensured at: %s", self.DATA_DIR)
        except Exception as e:
            logger.error(  # noqa: TRY400 - message names the OS error and path
                "Failed to create data directory: %s", e
            )
            # Fallback to current directory if /data is not writable
            self.DATA_DIR = Path("./data")
            self.DATA_DIR.mkdir(parents=True, exist_ok=True)
            self._update_file_paths()
            logger.warning("Using fallback data directory: %s", self.DATA_DIR)

    def _update_file_paths(self) -> None:
        """Update all file paths when data directory changes"""
        self.CONFIG_FILE = self.DATA_DIR / _CONFIG_FILENAME
        self.EVENTS_FILE = self.DATA_DIR / _EVENTS_FILENAME
        self.RESTART_STATE_FILE = self.DATA_DIR / _RESTART_STATE_FILENAME
        self.QUARANTINE_FILE = self.DATA_DIR / _QUARANTINE_FILENAME
        self.MAINTENANCE_FILE = self.DATA_DIR / _MAINTENANCE_FILENAME

    def _load_config(self) -> AutoHealConfig:
        """Load configuration from file, containing failures to the section that caused them.

        Malformed JSON has nothing to selectively recover, so it falls back to
        full defaults, same as before. Once the JSON parses, each top-level
        AutoHealConfig section is validated independently: a section that
        fails validation is reset to its own default and logged by name,
        while every other section is kept exactly as loaded from disk. This
        mirrors the per-record recovery _load_events() already does for the
        events log. The exceptions are ``containers`` and ``filters``: see
        _parse_containers() and _parse_filters().
        """
        if not self.CONFIG_FILE.exists():
            return AutoHealConfig()

        try:
            with self.CONFIG_FILE.open("r") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
            logger.warning(
                "Config file %s is not valid JSON: %s, using defaults",
                self.CONFIG_FILE,
                e,
            )
            return AutoHealConfig()

        if not isinstance(data, dict):
            logger.warning(
                "Config file %s did not contain a JSON object, using defaults",
                self.CONFIG_FILE,
            )
            return AutoHealConfig()

        # Extracting and parsing custom health checks is kept separate from
        # AutoHealConfig section loading below, so a failure in one can never
        # cascade into resetting the other.
        self._custom_health_checks = self._parse_custom_health_checks(
            data.pop("custom_health_checks", {})
        )

        config = self._build_config_from_sections(data)
        logger.info("Configuration loaded from disk")
        return config

    def _load_restart_state(self) -> RestartState:
        """Read restart_state.json; a missing or unreadable file gives empty state."""
        try:
            with self.RESTART_STATE_FILE.open("r") as f:
                return RestartState(**json.load(f))
        except FileNotFoundError:
            logger.warning(
                "Restart state file %s not found, starting with no restart history",
                self.RESTART_STATE_FILE,
            )
        except (OSError, ValueError, TypeError) as error:
            # ValueError covers invalid JSON, undecodable bytes and ValidationError
            logger.warning(
                "Could not load restart state from %s: %s, starting with no restart history",
                self.RESTART_STATE_FILE,
                error,
            )
        return RestartState()

    def _save_restart_state(self) -> None:
        """Save restart state to file; raise ``PersistenceError`` if it cannot be written."""
        try:
            _atomic_write_json(self.RESTART_STATE_FILE, self._restart_state.model_dump(), indent=2)
            logger.debug("Restart state saved to disk")
        except Exception as e:
            logger.exception("Failed to save restart state to disk")
            raise PersistenceError("Failed to save restart state") from e

    def _parse_custom_health_checks(self, raw: Any) -> dict[str, HealthCheckConfig]:
        """Parse the custom_health_checks block, skipping invalid entries.

        An entry that is invalid (for example a tcp check with no ``tcp_port``,
        or an unknown ``check_type``) is skipped with a warning so it cannot
        discard the other checks. Such an entry never passed, so skipping it
        stops the restart loop it caused; the skipped entry is dropped from
        config.json on the next save. A malformed block defaults to empty.
        """
        try:
            items = list(raw.items())
        except AttributeError as error:
            logger.warning(
                "Failed to load custom_health_checks from disk: %s, using defaults",
                error,
            )
            return {}
        checks: dict[str, HealthCheckConfig] = {}
        for cid, hc in items:
            try:
                checks[cid] = HealthCheckConfig(**hc)
            except (ValidationError, TypeError) as error:
                logger.warning(
                    "Skipping invalid custom health check for %s: %s",
                    cid,
                    error,
                )
        return checks

    def _parse_containers(self, raw: Any) -> ContainersConfig:
        """Parse the containers section, keeping every entry that can be read.

        The two lists are read separately, so a mistake in one cannot empty the other.
        An unreadable ``selected`` list defaults to empty, which only makes Autoheal act
        on fewer containers. An unreadable ``excluded`` list, or a section that is not an
        object, raises ``UnreadableExclusionsError`` and leaves config.json untouched.
        """
        excluded = (
            self._parse_name_list("containers.excluded", raw.get("excluded", []))
            if isinstance(raw, dict)
            else None
        )
        if excluded is None:
            raise UnreadableExclusionsError(
                f"Autoheal will not start: containers.excluded in {self.CONFIG_FILE} cannot be "
                "read, so excluded containers could be restarted. Correct it to a list of names, "
                'such as "containers": {"excluded": ["db"]}, and start Autoheal again. '
                "The file has not been changed."
            )
        selected = self._parse_name_list("containers.selected", raw.get("selected", []))
        if selected is None:
            logger.warning("Resetting containers.selected to empty: it is not a list of names")
        return ContainersConfig(selected=selected or [], excluded=excluded)

    def _parse_filters(self, raw: Any) -> FiltersConfig:
        """Parse the filters section, keeping every entry that can be read.

        The four lists are read separately, so a mistake in one cannot empty the others.
        Raises ``UnreadableExclusionsError``, leaving config.json untouched, if the section
        is not an object, a list cannot be read, or every entry of a whitelist is invalid:
        an empty whitelist means "no restriction", so Autoheal would act on more containers.
        """
        if not isinstance(raw, dict):
            raise self._unreadable_filters("filters", 'an object, such as {"blacklist_names": []}')
        lists: dict[str, Any] = {}
        for field in FiltersConfig.model_fields:
            name, value = f"filters.{field}", raw.get(field, [])
            entries: list[Any] | None
            if field.endswith("_labels"):
                entries = self._parse_label_filter_list(name, value)
                expected = 'a list of label filters, such as [{"tier": "1"}]'
            else:
                entries = self._parse_name_list(name, value)
                expected = 'a list of names, such as ["db*"]'
            if entries is None or (value and not entries and field.startswith("whitelist_")):
                raise self._unreadable_filters(name, expected)
            lists[field] = entries
        return FiltersConfig(**lists)

    def _unreadable_filters(self, name: str, expected: str) -> UnreadableExclusionsError:
        """Build the error that stops startup when ``name`` cannot be read."""
        return UnreadableExclusionsError(
            f"Autoheal will not start: {name} in {self.CONFIG_FILE} cannot be read, so containers "
            f"that the filters keep out of monitoring could be restarted. Correct it to {expected}, "
            "and start Autoheal again. The file has not been changed."
        )

    @staticmethod
    def _parse_label_filter_list(name: str, raw: Any) -> list[dict[str, str]] | None:
        """Read one list of label filters, skipping invalid ones; None if it cannot be read.

        Whole numbers and true/false are read as the text they spell. A filter with any
        other value is skipped whole, since dropping one pair would change what it matches.
        A single filter without the list brackets is read as a list of one.
        """
        if raw is None:
            logger.warning("%s is null, treating it as empty", name)
            return []
        if isinstance(raw, dict) and raw:
            logger.warning("%s is not a list, reading it as a list of one label filter", name)
            raw = [raw]
        if not isinstance(raw, list):
            return None
        entries: list[dict[str, str]] = []
        for index, entry in enumerate(raw):
            # bool is a subclass of int
            if not isinstance(entry, dict) or not all(
                isinstance(value, str | int) for value in entry.values()
            ):
                logger.warning(
                    "Skipping invalid %s entry %d: a label filter needs a quoted value for "
                    "every label",
                    name,
                    index,
                )
                continue
            text = {
                key: value if isinstance(value, str) else json.dumps(value)
                for key, value in entry.items()
            }
            if text != entry:
                logger.warning(
                    "Reading unquoted values in %s entry %d as text: label values must be quoted",
                    name,
                    index,
                )
            entries.append(text)
        return entries

    @staticmethod
    def _parse_name_list(name: str, raw: Any) -> list[str] | None:
        """Read one list of names, skipping invalid entries; None if it cannot be read.

        ``name`` is the list's place in config.json, such as ``containers.excluded``. A whole number
        is read as the name it spells, since a container can be named "123". A single name
        without the list brackets is read as a list of one, unless it contains a separator:
        "db, web" was probably meant as two names, so it cannot be read. Several names must
        be given as a list.
        """
        if raw is None:
            logger.warning("%s is null, treating it as empty", name)
            return []
        if isinstance(raw, str) and re.fullmatch(r"[^\s,;]+", raw):
            logger.warning("%s is not a list, reading it as a list of one name", name)
            raw = [raw]
        if not isinstance(raw, list):
            return None
        entries: list[str] = []
        for index, entry in enumerate(raw):
            if isinstance(entry, str):
                if re.search(r"[\s,;]", entry):
                    # Kept: a monitoring.id label, which Autoheal stores here, can contain these
                    logger.warning(
                        "%s entry %d contains a space, comma or semicolon and is read "
                        "as one name: if it is meant as several names, give each its own entry",
                        name,
                        index,
                    )
                entries.append(entry)
            elif isinstance(entry, int) and not isinstance(entry, bool):
                logger.warning(
                    "Reading %s entry %d as the name '%d': names must be quoted",
                    name,
                    index,
                    entry,
                )
                entries.append(str(entry))
            else:
                logger.warning("Skipping invalid %s entry %d, not a name: %r", name, index, entry)
        return entries

    def _build_config_from_sections(self, data: dict[str, Any]) -> AutoHealConfig:
        """Build AutoHealConfig one top-level section at a time.

        Each section is validated independently so a single bad section (a
        wrong type, an unrecognized shape, a future field an older version
        can't read) can't discard the rest of a working configuration.
        """
        sections: dict[str, Any] = {}

        if "containers" in data:
            sections["containers"] = self._parse_containers(data["containers"])

        if "filters" in data:
            sections["filters"] = self._parse_filters(data["filters"])

        for name, model in _CONFIG_SECTION_MODELS.items():
            if name not in data:
                continue
            try:
                sections[name] = model(**data[name])
            except (ValidationError, TypeError) as error:
                logger.warning("Resetting config section '%s' to defaults: %s", name, error)

        if "uptime_kuma_mappings" in data:
            try:
                sections["uptime_kuma_mappings"] = [
                    UptimeKumaMapping(**item) for item in data["uptime_kuma_mappings"]
                ]
            except (ValidationError, TypeError) as error:
                logger.warning(
                    "Resetting config section 'uptime_kuma_mappings' to defaults: %s",
                    error,
                )

        return AutoHealConfig(**sections)

    def _save_config(self) -> None:
        """Save configuration to file; raise ``PersistenceError`` if it cannot be written."""
        try:
            config_dict = self._config.model_dump()
            config_dict["custom_health_checks"] = {
                cid: hc.model_dump() for cid, hc in self._custom_health_checks.items()
            }
            _atomic_write_json(self.CONFIG_FILE, config_dict, indent=2, default=str)
            logger.debug("Configuration saved to disk")
        except Exception as e:
            logger.exception("Failed to save config to disk")
            raise PersistenceError("Failed to save configuration") from e

    def _load_events(self) -> list[StoredAutoHealEvent]:
        """Load current and legacy events without losing valid history."""
        try:
            if self.EVENTS_FILE.exists():
                with self.EVENTS_FILE.open("r") as f:
                    data = json.load(f)
                    events: list[StoredAutoHealEvent] = []
                    for index, event in enumerate(data):
                        try:
                            events.append(AutoHealEvent(**event))
                        except ValidationError, TypeError:
                            try:
                                events.append(LegacyAutoHealEvent(**event))
                                logger.warning(
                                    "Loaded legacy event %d with a timestamp outside "
                                    "the current contract; "
                                    "preserving its original timestamp text",
                                    index,
                                )
                            except (ValidationError, TypeError) as error:
                                logger.warning(
                                    "Skipping invalid event %d from disk: %s",
                                    index,
                                    error,
                                )
                    logger.info("Loaded %s events from disk", len(events))
                    return events
        except Exception as e:
            logger.warning("Failed to load events from disk: %s", e)
        return []

    def _save_events(self) -> None:
        """Save events to file; raise ``PersistenceError`` if it cannot be written."""
        try:
            events_data = [event.model_dump(mode="json") for event in self._event_log]
            _atomic_write_json(self.EVENTS_FILE, events_data, indent=2, default=str)
            logger.debug("Saved %s events to disk", len(self._event_log))
        except Exception as e:
            logger.exception("Failed to save events to disk")
            raise PersistenceError("Failed to save events") from e

    def _load_quarantine(self) -> set[str]:
        """Load quarantine list from file or return empty set"""
        try:
            if self.QUARANTINE_FILE.exists():
                with self.QUARANTINE_FILE.open("r") as f:
                    data = json.load(f)
                    # Skip entries that are not strings, such as a hand-edited 42
                    quarantine = {entry for entry in data if isinstance(entry, str)}
                    # An empty monitoring.id label is now treated as missing, so no
                    # container maps to the old shared key any more; drop it.
                    quarantine.discard(_LEGACY_EMPTY_MONITORING_ID_KEY)
                    logger.info("Loaded %s quarantined containers from disk", len(quarantine))
                    return quarantine
        except Exception as e:
            logger.warning("Failed to load quarantine list from disk: %s", e)
        return set()

    def _save_quarantine(self) -> None:
        """Save quarantine list to file; raise ``PersistenceError`` if it cannot be written."""
        try:
            _atomic_write_json(self.QUARANTINE_FILE, list(self._quarantined_containers), indent=2)
            logger.debug(
                "Saved %s quarantined containers to disk",
                len(self._quarantined_containers),
            )
        except Exception as e:
            logger.exception("Failed to save quarantine list to disk")
            raise PersistenceError("Failed to save quarantine list") from e

    def _load_maintenance_mode(self) -> None:
        """Load maintenance mode state from file"""
        try:
            if self.MAINTENANCE_FILE.exists():
                with self.MAINTENANCE_FILE.open("r") as f:
                    data = json.load(f)
                    enabled = data.get("enabled", False)
                    start_time = data.get("start_time")
                    parsed_start_time = datetime.fromisoformat(start_time) if start_time else None

                    self._maintenance_mode = enabled
                    self._maintenance_start_time = parsed_start_time
                    logger.info("Loaded maintenance mode state: %s", self._maintenance_mode)
        except Exception as e:
            logger.warning("Failed to load maintenance mode from disk: %s", e)

    def _save_maintenance_mode(self) -> None:
        """Save maintenance mode to file; raise ``PersistenceError`` if it cannot be written."""
        try:
            data = {
                "enabled": self._maintenance_mode,
                "start_time": self._maintenance_start_time.isoformat()
                if self._maintenance_start_time
                else None,
            }
            _atomic_write_json(self.MAINTENANCE_FILE, data, indent=2)
            logger.debug("Saved maintenance mode state: %s", self._maintenance_mode)
        except Exception as e:
            logger.exception("Failed to save maintenance mode to disk")
            raise PersistenceError("Failed to save maintenance mode") from e

    def get_config(self) -> AutoHealConfig:
        """Get current configuration (thread-safe)"""
        with self._lock:
            return self._config.model_copy(deep=True)

    def update_config(self, config: AutoHealConfig) -> None:
        """Replace the configuration (thread-safe).

        ``config`` replaces the live values, so a caller that reads, awaits and then
        writes can still overwrite another writer's change. Use ``mutate()`` for a
        read-modify-write. Restart state is kept separately and is not affected.

        If the file cannot be written, the previous configuration is restored in memory
        and ``PersistenceError`` is raised.
        """
        with self._lock:
            self._replace_config_and_save(config.model_copy(deep=True))

    def _replace_config_and_save(self, new_config: AutoHealConfig) -> None:
        """Make ``new_config`` live and save it, restoring the previous one if the save fails.

        Callers must hold ``self._lock``.
        """
        previous = self._config
        self._config = new_config
        try:
            self._save_config()
        except PersistenceError:
            self._config = previous
            raise

    @contextlib.contextmanager
    def mutate(self) -> Generator[AutoHealConfig]:
        """Read-modify-write the configuration atomically (thread-safe).

        Holds the lock for the whole block and yields a deep copy of the live
        configuration. When the block exits normally a copy of it replaces the live
        configuration and is saved; if it is unchanged nothing is written. Like
        ``update_config`` it does not validate the copy, so one earlier invalid value
        cannot block every later write. If the block raises, the copy is discarded and
        the live configuration and file are left as they were. If the save fails, the
        live configuration is restored and ``PersistenceError`` is raised.

        The block must not ``await``: the lock is a ``threading.RLock``, which cannot
        keep out other coroutines on the event loop's thread, so an ``await`` inside
        reopens the lost-update window this method exists to close. Do the awaited
        work first, then enter ``mutate()`` and re-check against the fresh copy.
        """
        with self._lock:
            working = self._config.model_copy(deep=True)
            yield working
            if working == self._config:
                return
            self._replace_config_and_save(working.model_copy(deep=True))

    def update_partial_config(self, **kwargs: Any) -> None:
        """Update specific top-level configuration fields.

        Unknown keys are ignored. A dict value is merged into the existing
        section recursively, so omitted fields keep their current values at every
        level; any other value replaces the section. The merged result is validated before it
        replaces the current config, so an invalid value raises
        ``ValidationError`` and leaves the config and file untouched. If the file cannot
        be written, the previous configuration is restored in memory and
        ``PersistenceError`` is raised.
        """
        with self._lock:
            config_dict = self._config.model_dump()
            for key, value in kwargs.items():
                if key not in config_dict:
                    continue
                config_dict[key] = _merge_dicts(config_dict[key], value)
            self._replace_config_and_save(AutoHealConfig.model_validate(config_dict))

    def export_config(self) -> str:
        """Export configuration as JSON string"""
        with self._lock:
            config_dict = self._config.model_dump()
            config_dict["custom_health_checks"] = {
                cid: hc.model_dump() for cid, hc in self._custom_health_checks.items()
            }
            return json.dumps(config_dict, indent=2, default=str)

    def import_config(self, json_str: str) -> None:
        """Import configuration from JSON string.

        A credential sent as the masked placeholder keeps the stored value only for the
        same service name and destination; otherwise ``MaskedCredentialError`` is raised
        and nothing changes.

        Restart state is not part of the configuration: ``restart_counts`` and
        ``restart_history`` in an older export are ignored and the live restart state
        is left as it is.

        If the file cannot be written the previous configuration and custom health
        checks are restored in memory and ``PersistenceError`` is raised.
        """
        with self._lock:
            config_dict = json.loads(json_str)
            if not isinstance(config_dict, dict):
                raise ConfigImportError("Configuration must be a JSON object")

            # Extract and store custom health checks separately
            custom_hc = config_dict.pop("custom_health_checks", {})
            if not isinstance(custom_hc, dict) or not all(
                isinstance(hc, dict) for hc in custom_hc.values()
            ):
                raise ConfigImportError(
                    "custom_health_checks must be an object whose values are health check objects"
                )

            # Validate the full payload before assigning anything, so a
            # failure anywhere leaves the live config and custom health
            # checks completely untouched. Masked credentials (from a GET response, say)
            # only import for a matching stored service and destination; anything else
            # raises MaskedCredentialError.
            new_config = restore_config(AutoHealConfig(**config_dict), self._config)
            new_custom_health_checks = {
                cid: HealthCheckConfig(**hc) for cid, hc in custom_hc.items()
            }

            previous = (self._config, self._custom_health_checks)
            self._config = new_config
            self._custom_health_checks = new_custom_health_checks

            # Persist to disk; if that fails, put the previous configuration back
            try:
                self._save_config()
            except PersistenceError:
                self._config, self._custom_health_checks = previous
                raise

    def add_event(self, event: AutoHealEvent) -> None:
        """Add event to log (thread-safe, with size limit).

        If events.json cannot be written the event is still kept in memory, so the
        audit trail shown in the UI is not lost, and ``PersistenceError`` is raised.
        """
        with self._lock:
            self._event_log.append(event)
            max_entries = self._config.ui.max_log_entries
            if len(self._event_log) > max_entries:
                self._event_log = self._event_log[-max_entries:]
            self._save_events()

    def get_events(self, limit: int | None = None) -> list[StoredAutoHealEvent]:
        """Get event log (thread-safe)"""
        with self._lock:
            if limit:
                return self._event_log[-limit:]
            return self._event_log.copy()

    def clear_events(self) -> None:
        """Clear all events from log (thread-safe).

        If events.json cannot be written the events are restored in memory and
        ``PersistenceError`` is raised.
        """
        with self._lock:
            previous = self._event_log
            self._event_log = []
            try:
                self._save_events()
            except PersistenceError:
                self._event_log = previous
                raise
            logger.info("All events cleared")

    def add_custom_health_check(self, health_check: HealthCheckConfig) -> None:
        """Add custom health check for a container.

        If the file cannot be written the previous value is restored in memory and
        ``PersistenceError`` is raised.
        """
        with self._lock:
            container_id = health_check.container_id
            previous = self._custom_health_checks.get(container_id)
            self._custom_health_checks[container_id] = health_check
            try:
                self._save_config()
            except PersistenceError:
                self._restore_custom_health_check(container_id, previous)
                raise

    def get_custom_health_check(self, container_id: str) -> HealthCheckConfig | None:
        """Get custom health check for a container"""
        with self._lock:
            return self._custom_health_checks.get(container_id)

    def remove_custom_health_check(self, container_id: str) -> None:
        """Remove custom health check for a container.

        If the file cannot be written the check is restored in memory and
        ``PersistenceError`` is raised.
        """
        with self._lock:
            previous = self._custom_health_checks.pop(container_id, None)
            try:
                self._save_config()
            except PersistenceError:
                self._restore_custom_health_check(container_id, previous)
                raise

    def _restore_custom_health_check(
        self, container_id: str, previous: HealthCheckConfig | None
    ) -> None:
        """Put back (or drop, if ``previous`` is None) a custom health check. Hold the lock."""
        if previous is None:
            self._custom_health_checks.pop(container_id, None)
        else:
            self._custom_health_checks[container_id] = previous

    def get_all_custom_health_checks(self) -> dict[str, HealthCheckConfig]:
        """Get all custom health checks"""
        with self._lock:
            return self._custom_health_checks.copy()

    def record_restart(self, container_id: str, window_seconds: int | None = None) -> None:
        """Record a container restart: bump the lifetime count and timestamp the restart.

        When ``window_seconds`` is given, timestamps that can no longer fall inside that
        window are pruned so the history stays bounded.

        The restart has already happened, so if restart_state.json cannot be written the
        new count and timestamp are still kept in memory, where the quarantine threshold
        reads them, and ``PersistenceError`` is raised. Rolling them back would let a
        crash-looping container escape quarantine.
        """
        with self._lock:
            counts = self._restart_state.restart_counts
            counts[container_id] = counts.get(container_id, 0) + 1
            now = time.time()
            history = self._restart_state.restart_history.setdefault(container_id, [])
            if window_seconds is not None:
                history[:] = [t for t in history if now - t < window_seconds]
            history.append(now)
            self._save_restart_state()

    def get_restart_count(self, container_id: str, window_seconds: int) -> int:
        """Count restarts in the trailing ``window_seconds``.

        A restart exactly ``window_seconds`` old has expired. A count with no timestamps
        has no history, so it never counts towards the window.
        """
        with self._lock:
            now = time.time()
            history = self._restart_state.restart_history.get(container_id, [])
            return sum(1 for t in history if now - t < window_seconds)

    def get_total_restart_count(self, container_id: str) -> int:
        """Get total restart count (all time) - from restart_state.json"""
        with self._lock:
            return self._restart_state.restart_counts.get(container_id, 0)

    def quarantine_container(self, container_id: str) -> None:
        """Mark container as quarantined.

        If quarantine.json cannot be written the container is still quarantined in memory
        and ``PersistenceError`` is raised. Rolling it back would let a crash-looping
        container be restarted again once its old restarts leave the window.
        """
        with self._lock:
            self._quarantined_containers.add(container_id)
            self._save_quarantine()

    def unquarantine_container(self, container_id: str) -> None:
        """Remove container from quarantine.

        If quarantine.json cannot be written the change is undone in memory and
        ``PersistenceError`` is raised.
        """
        with self._lock:
            removed = container_id in self._quarantined_containers
            self._quarantined_containers.discard(container_id)
            try:
                self._save_quarantine()
            except PersistenceError:
                if removed:
                    self._quarantined_containers.add(container_id)
                raise

    def is_quarantined(self, container_id: str) -> bool:
        """Check if container is quarantined"""
        with self._lock:
            return container_id in self._quarantined_containers

    def get_quarantined_containers(self) -> set[str]:
        """Get all quarantined containers"""
        with self._lock:
            return self._quarantined_containers.copy()

    def clear_restart_history(self, container_id: str) -> None:
        """Clear the restart count and history for a container.

        If restart_state.json cannot be written the entries stay cleared in memory and
        ``PersistenceError`` is raised.
        """
        with self._lock:
            counts_had = self._restart_state.restart_counts.pop(container_id, None)
            history_had = self._restart_state.restart_history.pop(container_id, None)
            if counts_had is not None or history_had is not None:
                self._save_restart_state()

    def enable_maintenance_mode(self) -> None:
        """Enable maintenance mode.

        If maintenance.json cannot be written the previous state is restored in memory
        and ``PersistenceError`` is raised.
        """
        self._set_maintenance_mode(enabled=True, start_time=datetime.now(UTC))

    def disable_maintenance_mode(self) -> None:
        """Disable maintenance mode.

        If maintenance.json cannot be written the previous state is restored in memory
        and ``PersistenceError`` is raised. Healing therefore never resumes while the
        file still says maintenance is on, which a restart would reload.
        """
        self._set_maintenance_mode(enabled=False, start_time=None)

    def _set_maintenance_mode(self, *, enabled: bool, start_time: datetime | None) -> None:
        """Set and save the maintenance state, restoring the previous one if the save fails."""
        with self._lock:
            previous = (self._maintenance_mode, self._maintenance_start_time)
            self._maintenance_mode = enabled
            self._maintenance_start_time = start_time
            try:
                self._save_maintenance_mode()
            except PersistenceError:
                self._maintenance_mode, self._maintenance_start_time = previous
                raise

    def is_maintenance_mode(self) -> bool:
        """Check if maintenance mode is enabled"""
        with self._lock:
            return self._maintenance_mode

    def get_maintenance_start_time(self) -> datetime | None:
        """Get maintenance mode start time"""
        with self._lock:
            return self._maintenance_start_time


# Global configuration manager instance
config_manager = ConfigManager()
