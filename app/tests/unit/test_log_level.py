import logging

import pytest

from app.utils.log_level import apply_log_level, resolve_log_level


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("DEBUG", logging.DEBUG),
        ("info", logging.INFO),
        ("Warning", logging.WARNING),
        ("ERROR", logging.ERROR),
        ("critical", logging.CRITICAL),
        ("WARN", logging.WARNING),
        ("FATAL", logging.CRITICAL),
    ],
)
def test_resolve_log_level_maps_known_names(name, expected):
    assert resolve_log_level(name) == expected


@pytest.mark.parametrize("name", ["NOT_A_LEVEL", "NOTSET", ""])
def test_resolve_log_level_falls_back_to_info(name):
    assert resolve_log_level(name) == logging.INFO


UVICORN_LOGGERS = ("uvicorn", "uvicorn.access", "uvicorn.error")
LOGGER_NAMES = ("", *UVICORN_LOGGERS, "urllib3")


@pytest.fixture
def restore_logger_levels():
    previous = {name: logging.getLogger(name).level for name in LOGGER_NAMES}
    yield
    for name, level in previous.items():
        logging.getLogger(name).setLevel(level)


@pytest.mark.usefixtures("restore_logger_levels")
def test_apply_log_level_sets_root_and_quiets_library_loggers():
    assert apply_log_level("debug") == logging.DEBUG
    assert logging.getLogger().level == logging.DEBUG
    for name in UVICORN_LOGGERS:
        assert logging.getLogger(name).level == logging.WARNING
    assert logging.getLogger("urllib3").level == logging.ERROR


@pytest.mark.usefixtures("restore_logger_levels")
def test_urllib3_is_never_more_verbose_than_the_configured_level():
    apply_log_level("CRITICAL")
    assert logging.getLogger("urllib3").level == logging.CRITICAL


@pytest.mark.usefixtures("restore_logger_levels")
@pytest.mark.parametrize("configured", ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"])
@pytest.mark.parametrize(
    ("log_method", "message"),
    [
        ("debug", 'https://hooks.invalid:443 "POST /h/TOKEN"'),
        ("warning", "Failed to parse headers (url=https://hooks.invalid/h/TOKEN): bad header"),
    ],
)
def test_urllib3_records_carrying_a_webhook_url_do_not_reach_logs(
    caplog, configured, log_method, message
):
    """urllib3 puts the webhook path and query in its DEBUG and WARNING records"""
    apply_log_level(configured)
    caplog.set_level(logging.NOTSET)  # capture whatever the loggers themselves let through

    getattr(logging.getLogger("urllib3.connectionpool"), log_method)(message)

    assert "TOKEN" not in caplog.text
