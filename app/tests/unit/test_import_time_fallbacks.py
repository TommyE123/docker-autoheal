"""
Unit tests for module-level code that only runs when a module is imported.

``app/main.py`` falls back to ``./data/logs`` when ``/data/logs`` can't be
created, and ``app/api/api.py`` tolerates a missing UI build in ``static/``.
Both modules are executed with ``runpy`` under a throwaway module name, so the
real ``app.main`` and ``app.api.api`` in ``sys.modules`` are never replaced.
The working directory is a temporary directory and logging set-up is faked, so
nothing is written outside ``tmp_path``.
"""

import asyncio
import logging
import runpy
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.tests.unit.test_api_routing import _request

# runpy warns that the module is already imported; running a copy is the point here.
pytestmark = pytest.mark.filterwarnings("ignore:.*found in sys.modules:RuntimeWarning")


@pytest.fixture
def sandboxed_import(tmp_path, monkeypatch):
    """Run from ``tmp_path`` with logging set-up faked and ``/data/logs`` unwritable."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(logging, "basicConfig", MagicMock())
    # The handler is built for real, as the test below inspects it; keep it from opening a file.
    monkeypatch.setattr(RotatingFileHandler, "_open", lambda self: None)

    real_mkdir = Path.mkdir

    def mkdir(self, *args, **kwargs):
        if self == Path("/data/logs"):
            raise PermissionError("read-only file system")
        return real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", mkdir)
    return tmp_path


def test_main_falls_back_to_local_log_dir_when_data_is_not_writable(sandboxed_import):
    namespace = runpy.run_module("app.main", run_name="app_main_fallback")

    assert namespace["LOG_DIR"] == Path("./data/logs")
    assert namespace["LOG_FILE"] == Path("./data/logs/autoheal.log")
    assert (sandboxed_import / "data" / "logs").is_dir()


def test_main_logs_to_a_size_bounded_rotating_file(sandboxed_import, monkeypatch):
    basic_config = MagicMock()
    monkeypatch.setattr(logging, "basicConfig", basic_config)
    namespace = runpy.run_module("app.main", run_name="app_main_rotation")

    handlers = basic_config.call_args.kwargs["handlers"]
    (file_handler,) = [h for h in handlers if isinstance(h, RotatingFileHandler)]
    assert file_handler.maxBytes == 10 * 1024 * 1024
    assert file_handler.backupCount == 3
    assert file_handler.baseFilename == str(namespace["LOG_FILE"].resolve())
    assert file_handler.baseFilename.endswith("autoheal.log")


def test_main_entry_point_runs_the_service(sandboxed_import, monkeypatch):
    started = []

    loop_factories = []

    def fake_run(coroutine, *, loop_factory=None):
        started.append(coroutine.cr_code.co_name)
        loop_factories.append(loop_factory)
        coroutine.close()
        return 3

    monkeypatch.setattr(asyncio, "run", fake_run)
    # No leftover test threads: a live non-daemon one would turn the exit into os._exit().
    monkeypatch.setattr(threading, "enumerate", list)

    # The exit code from main() becomes the process exit code, so a failure reaches Docker.
    with pytest.raises(SystemExit) as exc_info:
        runpy.run_module("app.main", run_name="__main__")

    assert exc_info.value.code == 3
    # mutmut wraps functions in a trampoline, so the name differs in mutation runs.
    assert started in (["main"], ["_trampoline_wrapper"])
    # The runner bounds the executor shutdown, so a stuck worker can't hold process exit.
    assert [factory.__name__ for factory in loop_factories] == ["BoundedExecutorShutdownLoop"]


def test_api_survives_a_missing_ui_build(sandboxed_import, caplog):
    with caplog.at_level(logging.WARNING, logger="app.api.routes.ui"):
        namespace = runpy.run_module("app.api.api", run_name="app_api_no_ui_build")

    assert "UI build not found" in caplog.text
    assert any(
        getattr(route, "path", None) == "/{full_path:path}" for route in namespace["app"].routes
    )


@pytest.mark.asyncio
async def test_api_serves_the_ui_build_when_present(sandboxed_import, caplog):
    (sandboxed_import / "static").mkdir()
    (sandboxed_import / "static" / "index.html").write_text("<title>built</title>")

    with caplog.at_level(logging.WARNING, logger="app.api.routes.ui"):
        namespace = runpy.run_module("app.api.api", run_name="app_api_with_ui_build")

    assert "UI build not found" not in caplog.text
    status, body, _ = await _request(
        "GET", "/events", {"Accept": "text/html"}, target_app=namespace["app"]
    )
    assert status == 200
    assert body == b"<title>built</title>"
