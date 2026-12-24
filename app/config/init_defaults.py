"""
Initialize default configuration and data files on first startup
This module creates all necessary files in /data directory if they don't exist
"""

import json
import logging
from pathlib import Path
from typing import Any

from app.config.config_models import AutoHealConfig
from app.utils.atomic_write import atomic_write_json

logger = logging.getLogger(__name__)


def get_default_config() -> dict[str, Any]:
    """Get the first-boot default configuration.

    Derived from the Pydantic models in ``app.config.config_manager`` so the
    defaults are declared once. ``custom_health_checks`` is stored outside the
    model and is therefore added here explicitly.

    """
    config: dict[str, Any] = AutoHealConfig().model_dump(mode="json")
    config["custom_health_checks"] = {}
    return config


def get_default_events() -> list[dict[str, Any]]:
    """Get default events list (empty)"""
    return []


def get_default_quarantine() -> list[str]:
    """Get default quarantine list (empty)"""
    return []


def get_default_maintenance() -> dict[str, Any]:
    """Get default maintenance mode settings"""
    return {"enabled": False, "start_time": None}


def get_default_restart_state() -> dict[str, Any]:
    """Get default restart state (no counts, no history)"""
    return {"restart_counts": {}, "restart_history": {}}


def init_data_file(file_path: Path, default_data: Any, description: str) -> bool:
    """
    Initialize a data file if it doesn't exist

    Args:
        file_path: Path to the file
        default_data: Default data to write
        description: Description of the file for logging

    Returns:
        True if file was created, False if it already existed
    """
    if file_path.exists():
        logger.debug("%s already exists at %s", description, file_path)
        return False

    try:
        file_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(file_path, default_data, indent=2)
        logger.info("Created default %s at %s", description, file_path)
    except Exception as e:
        logger.error(  # noqa: TRY400 - message names the OS error and path
            "Failed to create %s at %s: %s", description, file_path, e
        )
        return False
    else:
        return True


def initialize_defaults(data_dir: Path = Path("/data")) -> Path:
    """
    Initialize all default data files if they don't exist.

    Args:
        data_dir: Base data directory (default: /data).

    Returns:
        The effective data directory used for initialization, including the
        fallback directory if the requested directory could not be created.
    """
    logger.info("Initializing default data files...")

    # Ensure data directory exists
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        logger.info("Data directory ready at: %s", data_dir)
    except Exception as e:
        logger.error(  # noqa: TRY400 - message names the OS error and path
            "Failed to create data directory %s: %s", data_dir, e
        )
        # Fallback to local directory
        data_dir = Path("./data")
        data_dir.mkdir(parents=True, exist_ok=True)
        logger.warning("Using fallback data directory: %s", data_dir)

    # Ensure logs subdirectory exists
    logs_dir = data_dir / "logs"
    try:
        logs_dir.mkdir(parents=True, exist_ok=True)
        logger.debug("Logs directory ready at: %s", logs_dir)
    except Exception as e:
        logger.error(  # noqa: TRY400 - message names the OS error and path
            "Failed to create logs directory: %s", e
        )

    # Initialize each data file
    files_created = 0

    # 1. config.json
    config_file = data_dir / "config.json"
    if init_data_file(config_file, get_default_config(), "config.json"):
        files_created += 1

    # 2. events.json
    events_file = data_dir / "events.json"
    if init_data_file(events_file, get_default_events(), "events.json"):
        files_created += 1

    # 3. quarantine.json
    quarantine_file = data_dir / "quarantine.json"
    if init_data_file(quarantine_file, get_default_quarantine(), "quarantine.json"):
        files_created += 1

    # 4. maintenance.json
    maintenance_file = data_dir / "maintenance.json"
    if init_data_file(maintenance_file, get_default_maintenance(), "maintenance.json"):
        files_created += 1

    # 5. restart_state.json
    restart_state_file = data_dir / "restart_state.json"
    if init_data_file(restart_state_file, get_default_restart_state(), "restart_state.json"):
        files_created += 1

    if files_created > 0:
        logger.info("Initialization complete: %s default file(s) created", files_created)
    else:
        logger.info("All data files already exist, no initialization needed")

    return data_dir


def reset_to_defaults(data_dir: Path = Path("/data")) -> None:
    """
    Reset all data files to defaults (WARNING: This will delete existing data!)

    Args:
        data_dir: Base data directory (default: /data)
    """
    logger.warning("Resetting all data files to defaults...")

    files = {
        "config.json": get_default_config(),
        "events.json": get_default_events(),
        "quarantine.json": get_default_quarantine(),
        "maintenance.json": get_default_maintenance(),
        "restart_state.json": get_default_restart_state(),
    }

    for filename, default_data in files.items():
        file_path = data_dir / filename
        try:
            with file_path.open("w") as f:
                json.dump(default_data, f, indent=2)
            logger.info("Reset %s to defaults", filename)
        except Exception as e:
            logger.error(  # noqa: TRY400 - message names the OS error and path
                "Failed to reset %s: %s", filename, e
            )

    logger.info("Reset to defaults complete")


if __name__ == "__main__":
    # For testing and manual initialization
    import argparse

    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

    parser = argparse.ArgumentParser(description="Initialize or reset Docker Autoheal data files")
    parser.add_argument(
        "--reset",
        action="store_true",
        help="Reset all data files to defaults (WARNING: Deletes existing data!)",
    )
    parser.add_argument(
        "--data-dir",
        type=str,
        default="./data",
        help="Data directory path (default: ./data)",
    )

    args = parser.parse_args()
    data_dir = Path(args.data_dir)

    if args.reset:
        confirm = input(
            f"WARNING: This will reset all data files in {data_dir} to defaults. Continue? (yes/no): "
        )
        if confirm.lower() == "yes":
            reset_to_defaults(data_dir)
            print("Reset complete!")
        else:
            print("Reset cancelled.")
    else:
        initialize_defaults(data_dir)
        print("Initialization complete!")
