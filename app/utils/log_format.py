"""
Shared logging format handling for the observability configuration

``observability.log_format`` selects between the plain text format and one JSON object per
line. Uvicorn runs with ``log_config=None``, so its loggers have no handlers of their own and
propagate to the root handlers, which means setting the formatter on those covers them too.
"""

import json
import logging
from datetime import UTC, datetime
from typing import override

TEXT_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"


class JsonFormatter(logging.Formatter):
    """Format a record as one JSON object per line"""

    @override
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(
                timespec="milliseconds"
            ),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            entry["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


def apply_log_format(format_name: str) -> None:
    """Set the configured format on the root handlers. Any name other than ``json`` gives text."""
    formatter: logging.Formatter = (
        JsonFormatter() if format_name.lower() == "json" else logging.Formatter(TEXT_FORMAT)
    )
    for handler in logging.getLogger().handlers:
        handler.setFormatter(formatter)
