import io
import json
import logging
from logging.handlers import RotatingFileHandler

import pytest

from app.utils.log_format import TEXT_FORMAT, JsonFormatter, apply_log_format
from app.utils.log_level import apply_log_level

REQUIRED_KEYS = {"timestamp", "level", "logger", "message"}


@pytest.fixture
def root_stream():
    """Swap the root handlers for one in-memory handler, then restore them and their formatters."""
    root = logging.getLogger()
    saved_handlers = root.handlers[:]
    saved_level = root.level
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter(TEXT_FORMAT))
    root.handlers = [handler]
    root.setLevel(logging.DEBUG)
    yield stream
    root.handlers = saved_handlers
    root.setLevel(saved_level)


def _lines(stream: io.StringIO) -> list[str]:
    return stream.getvalue().splitlines()


def test_text_format_is_unchanged(root_stream):
    apply_log_format("text")
    logging.getLogger("some.logger").warning("hello %s", "world")

    (line,) = _lines(root_stream)
    assert line.endswith(" - some.logger - WARNING - hello world")


def test_json_format_has_required_fields(root_stream):
    apply_log_format("json")
    logging.getLogger("some.logger").warning("hello %s", "world")

    (line,) = _lines(root_stream)
    entry = json.loads(line)
    assert entry["level"] == "WARNING"
    assert entry["logger"] == "some.logger"
    assert entry["message"] == "hello world"
    assert entry["timestamp"].endswith("+00:00")
    assert set(entry) == REQUIRED_KEYS


def test_json_format_includes_traceback_and_stays_one_line(root_stream):
    apply_log_format("json")
    try:
        raise ValueError("boom")
    except ValueError:
        logging.getLogger("some.logger").exception("failed\nsecond line")

    (line,) = _lines(root_stream)
    entry = json.loads(line)
    assert entry["message"] == "failed\nsecond line"
    assert "Traceback" in entry["exc_info"]
    assert "ValueError: boom" in entry["exc_info"]


def test_format_switches_at_runtime_in_both_directions(root_stream):
    log = logging.getLogger("some.logger")

    apply_log_format("json")
    log.info("one")
    apply_log_format("text")
    log.info("two")
    apply_log_format("JSON")
    log.info("three")

    first, second, third = _lines(root_stream)
    assert json.loads(first)["message"] == "one"
    assert second.endswith(" - some.logger - INFO - two")
    assert json.loads(third)["message"] == "three"


@pytest.mark.parametrize("name", ["yaml", "", "jsonl"])
def test_unknown_format_falls_back_to_text(root_stream, name):
    apply_log_format("json")
    apply_log_format(name)
    logging.getLogger("some.logger").info("plain")

    (line,) = _lines(root_stream)
    assert line.endswith(" - some.logger - INFO - plain")


def test_uvicorn_records_use_the_root_handler_format(root_stream):
    uvicorn_logger = logging.getLogger("uvicorn.error")
    assert uvicorn_logger.handlers == []
    assert uvicorn_logger.propagate is True

    apply_log_format("json")
    uvicorn_logger.setLevel(logging.INFO)
    try:
        uvicorn_logger.info("Application startup complete.")
    finally:
        uvicorn_logger.setLevel(logging.NOTSET)

    (line,) = _lines(root_stream)
    entry = json.loads(line)
    assert entry["logger"] == "uvicorn.error"
    assert entry["message"] == "Application startup complete."


@pytest.mark.parametrize("format_name", ["text", "json"])
def test_urllib3_records_carrying_a_token_still_do_not_reach_logs(root_stream, format_name):
    previous = logging.getLogger("urllib3").level
    try:
        apply_log_level("DEBUG")
        apply_log_format(format_name)
        logging.getLogger("urllib3").debug('https://hooks.invalid:443 "POST /h/TOKEN"')
    finally:
        logging.getLogger("urllib3").setLevel(previous)

    assert "TOKEN" not in root_stream.getvalue()


def test_already_masked_message_is_not_altered_by_json_format():
    record = logging.LogRecord("n", logging.INFO, __file__, 1, "url=%s", ("***",), None)
    assert json.loads(JsonFormatter().format(record))["message"] == "url=***"


def test_rotating_handler_rotates_and_keeps_only_the_backup_count(tmp_path):
    log_file = tmp_path / "autoheal.log"
    handler = RotatingFileHandler(log_file, maxBytes=200, backupCount=3, encoding="utf-8")
    handler.setFormatter(JsonFormatter())
    log = logging.getLogger("rotation.test")
    log.addHandler(handler)
    log.propagate = False
    log.setLevel(logging.INFO)
    try:
        for i in range(60):
            log.info("message number %d", i)
    finally:
        log.removeHandler(handler)
        handler.close()

    names = sorted(p.name for p in tmp_path.iterdir())
    assert names == ["autoheal.log", "autoheal.log.1", "autoheal.log.2", "autoheal.log.3"]
    assert all(p.stat().st_size <= 400 for p in tmp_path.iterdir())
    assert json.loads(log_file.read_text().splitlines()[-1])["message"] == "message number 59"
