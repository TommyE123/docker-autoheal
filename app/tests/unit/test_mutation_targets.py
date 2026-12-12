"""Behaviour tests for .github/scripts/mutation_targets.py.

The script decides whether a pull request's mutation run is focused on a few modules, skipped,
or full. The invariant: whenever a focused run could miss a regression (shared test or tooling
files changed, a test removed, too many modules) the answer is ``full``. The script reads repo
files, so this file is excluded from the mutation run's test selection in pyproject.toml.
"""

import importlib.util
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / ".github" / "scripts" / "mutation_targets.py"
_spec = importlib.util.spec_from_file_location("mutation_targets", SCRIPT)
assert _spec is not None
assert _spec.loader is not None
mt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mt)


@pytest.fixture
def repo(tmp_path):
    """A tiny checkout with app/a.py, app/b/c.py and unit tests importing them."""
    for rel in ("app/a.py", "app/b/c.py", "app/b/__init__.py", "app/tests/unit/conftest.py"):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x = 1\n")
    tests = tmp_path / "app/tests/unit"
    (tests / "test_a.py").write_text("from app.a import x\nfrom app.b import c\n")
    (tests / "test_patch.py").write_text('def test():\n    patch("app.b.c.func.attr")\n')
    (tests / "test_helper.py").write_text("from app.a import x\n\n\ndef fake():\n    pass\n")
    (tests / "test_consumer.py").write_text("from app.tests.unit.test_helper import fake\n")
    (tests / "test_consumer2.py").write_text("from app.tests.unit import test_helper\n")
    return tmp_path


def _plan(repo, *changed):
    return mt.plan(list(changed), repo)


def test_production_module_is_focused(repo):
    result = _plan(repo, "app/a.py")
    assert (result.mode, result.modules) == ("focused", ("app.a",))


def test_unit_test_maps_to_modules_it_imports_or_patches(repo):
    assert _plan(repo, "app/tests/unit/test_a.py").modules == ("app.a", "app.b.c")
    assert _plan(repo, "app/tests/unit/test_patch.py").modules == ("app.b.c",)


def test_production_and_test_modules_are_merged_and_sorted(repo):
    assert _plan(repo, "app/b/c.py", "app/tests/unit/test_a.py").modules == ("app.a", "app.b.c")


@pytest.mark.parametrize("path", sorted(mt.FULL_RUN_FILES))
def test_tooling_files_force_a_full_run(repo, path):
    assert _plan(repo, "app/a.py", path).mode == "full"


@pytest.mark.parametrize(
    "path",
    ["app/tests/unit/conftest.py", "app/tests/helpers.py", "app/tests/unit/test_gone.py"],
)
def test_shared_deleted_or_renamed_tests_force_a_full_run(repo, path):
    assert _plan(repo, path).mode == "full"


def test_test_module_imported_by_another_test_forces_a_full_run(repo):
    assert _plan(repo, "app/tests/unit/test_helper.py").mode == "full"
    (repo / "app/tests/unit/test_consumer.py").unlink()
    assert _plan(repo, "app/tests/unit/test_helper.py").mode == "full"  # the other consumer
    (repo / "app/tests/unit/test_consumer2.py").unlink()
    assert _plan(repo, "app/tests/unit/test_helper.py").mode == "focused"


def test_unparseable_other_test_is_assumed_to_import_it(repo):
    (repo / "app/tests/unit/test_consumer.py").unlink()
    (repo / "app/tests/unit/test_consumer2.py").unlink()
    (repo / "app/tests/unit/test_bad.py").write_text("def (:\n")
    assert _plan(repo, "app/tests/unit/test_a.py").mode == "full"  # test_bad.py cannot be read


def test_production_initialiser_with_a_function_forces_a_full_run(repo):
    (repo / "app/b/__init__.py").write_text("def helper():\n    return 1\n")
    assert _plan(repo, "app/b/__init__.py").mode == "full"
    (repo / "app/b/__init__.py").write_text("class C:\n    async def m(self):\n        pass\n")
    assert _plan(repo, "app/b/__init__.py").mode == "full"
    (repo / "app/b/__init__.py").write_text("def (:\n")
    assert _plan(repo, "app/b/__init__.py").mode == "full"


def test_unparseable_test_forces_a_full_run(repo):
    (repo / "app/tests/unit/test_bad.py").write_text("def (:\n")
    assert _plan(repo, "app/tests/unit/test_bad.py").mode == "full"


@pytest.mark.parametrize(
    "paths",
    [
        ["docs/x.md", "frontend/src/a.ts"],
        ["app/tests/integration/test_x.py"],
        ["app/b/__init__.py"],
        ["app/deleted.py"],
        [],
    ],
)
def test_unaffected_changes_run_nothing(repo, paths):
    assert _plan(repo, *paths).mode == "none"


def test_limit_is_inclusive_and_beyond_it_runs_full(tmp_path):
    names = [f"m{i}" for i in range(mt.MAX_MODULES + 1)]
    (tmp_path / "app").mkdir()
    for name in names:
        (tmp_path / f"app/{name}.py").write_text("x = 1\n")
    at_limit = mt.plan([f"app/{n}.py" for n in names[:-1]], tmp_path)
    over = mt.plan([f"app/{n}.py" for n in names], tmp_path)
    assert at_limit.mode == "focused"
    assert over.mode == "full"


def test_main_prints_outputs_and_falls_back_to_full(repo, monkeypatch, capsys):
    monkeypatch.chdir(repo)
    monkeypatch.setattr(mt, "_changed_files", lambda base, root: ["app/a.py"])
    assert mt.main(["x", "origin/main"]) == 0
    assert capsys.readouterr().out == "mode=focused\nmodules=app.a\nreason=1 module(s) affected\n"

    def boom(base, root):
        raise subprocess.CalledProcessError(1, "git")

    monkeypatch.setattr(mt, "_changed_files", boom)
    mt.main(["x"])
    assert capsys.readouterr().out.startswith("mode=full\nmodules=\n")


def test_changed_files_lists_paths_from_git(tmp_path):
    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)  # noqa: S603, S607

    git("init", "-q")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    (tmp_path / "one.py").write_text("1\n")
    git("add", ".")
    git("commit", "-qm", "base")
    (tmp_path / "two file.py").write_text("2\n")
    git("add", ".")
    git("commit", "-qm", "change")
    assert mt._changed_files("HEAD^1", tmp_path) == ["two file.py"]


@pytest.mark.parametrize("base", ["--output=x", "-p", "a b", "", "a;b"])
def test_unsafe_revisions_are_rejected_and_run_full(tmp_path, base, monkeypatch, capsys):
    with pytest.raises(ValueError, match="unsafe revision"):
        mt._changed_files(base, tmp_path)
    monkeypatch.chdir(tmp_path)
    mt.main(["x", base])
    assert capsys.readouterr().out.startswith("mode=full\n")
