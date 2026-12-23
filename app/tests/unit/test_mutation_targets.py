"""Behaviour tests for .github/scripts/mutation_targets.py.

The script decides whether a pull request's mutation run is focused on a few modules, skipped,
or full. A change to production code selects only its modules. Otherwise, whenever a focused run
could miss a regression (shared test code changed, a test removed) the answer is ``full``, as it
always is for tooling files and too many modules. The script reads repo files, so this file is excluded from the mutation run's test selection in pyproject.toml.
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


CODE = "x = 1\n\n\ndef f():\n    return x\n"


@pytest.fixture
def repo(tmp_path):
    """A tiny checkout with app/a.py, app/b/c.py and unit tests importing them."""
    for rel in ("app/a.py", "app/b/c.py", "app/b/__init__.py"):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x = 1\n" if path.name == "__init__.py" else CODE)
    tests = tmp_path / "app/tests/unit"
    tests.mkdir(parents=True, exist_ok=True)
    (tests / "conftest.py").write_text(
        "import pytest\n\nfrom app.b.c import x\n\n\n@pytest.fixture\ndef engine():\n    return x\n"
    )
    (tests / "test_a.py").write_text("from app.a import x\nfrom app.b import c\n")
    (tests / "test_patch.py").write_text('def test():\n    patch("app.b.c.func.attr")\n')
    for rel in ("app/pkg/sub.py", "app/pkg/nested/deep.py"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("def func():\n    return 1\n")
    (tmp_path / "app/pkg/__init__.py").write_text("from app.pkg.sub import func\n")
    (tmp_path / "app/pkg/nested/__init__.py").write_text("")
    (tests / "test_pkg_from.py").write_text("from app.pkg import func\n")
    (tests / "test_pkg_import.py").write_text("import app.pkg\n")
    (tests / "test_pkg_sub.py").write_text("from app.pkg import sub\n")
    (tests / "test_pkg_nested.py").write_text("from app.pkg.nested import deep\n")
    (tests / "test_pkg_dotted.py").write_text("import app.pkg.nested.deep\n")
    (tests / "test_conftest_only.py").write_text(
        "from app.tests.unit.conftest import make_container\n"
    )
    (tests / "test_bare_app.py").write_text("import app\n")
    (tests / "test_no_refs.py").write_text("def test_x():\n    assert True\n")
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


@pytest.mark.parametrize(
    "test_path",
    [
        "app/tests/unit/test_a.py",  # reaches app.a too
        "app/tests/unit/conftest.py",
        "app/tests/unit/test_gone.py",  # deleted or renamed
    ],
)
def test_changed_tests_add_nothing_to_a_production_change(repo, test_path):
    result = _plan(repo, test_path, "app/b/c.py")
    assert (result.mode, result.modules) == ("focused", ("app.b.c",))


@pytest.mark.parametrize("path", ["app/b/__init__.py", "app/models.py", "app/deleted.py"])
def test_production_change_with_nothing_to_mutate_leaves_the_tests_selecting(repo, path):
    (repo / "app/models.py").write_text("class Model:\n    x: int = 1\n")
    assert _plan(repo, path, "app/tests/unit/test_a.py").modules == ("app.a", "app.b.c")


@pytest.mark.parametrize("path", sorted(mt.FULL_RUN_FILES))
def test_tooling_files_force_a_full_run(repo, path):
    assert _plan(repo, "app/a.py", "app/tests/unit/test_a.py", path).mode == "full"


@pytest.mark.parametrize(
    "path",
    ["app/tests/unit/conftest.py", "app/tests/helpers.py", "app/tests/unit/test_gone.py"],
)
def test_shared_deleted_or_renamed_tests_force_a_full_run(repo, path):
    assert _plan(repo, path).mode == "full"


@pytest.mark.parametrize(
    ("test_file", "modules"),
    [
        ("test_pkg_from.py", ("app.pkg",)),  # a name re-exported by the package
        ("test_pkg_import.py", ("app.pkg",)),
        ("test_pkg_sub.py", ("app.pkg.sub",)),  # the submodule, not the whole package
        ("test_pkg_nested.py", ("app.pkg.nested.deep",)),
        ("test_pkg_dotted.py", ("app.pkg.nested.deep",)),
    ],
)
def test_package_imports_resolve_to_production_modules(repo, test_file, modules):
    result = _plan(repo, f"app/tests/unit/{test_file}")
    assert (result.mode, result.modules) == ("focused", modules)


def test_package_with_functions_in_its_initialiser_stays_selected(repo):
    (repo / "app/pkg/__init__.py").write_text("def helper():\n    return 1\n")
    result = _plan(repo, "app/tests/unit/test_pkg_sub.py")
    assert result.modules == ("app.pkg", "app.pkg.sub")


def test_test_using_a_conftest_fixture_selects_what_conftest_builds(repo):
    (repo / "app/tests/unit/test_fix.py").write_text(
        "from app.a import x\n\n\ndef test_x(engine):\n    pass\n"
    )
    assert _plan(repo, "app/tests/unit/test_fix.py").modules == ("app.a", "app.b.c")
    # Importing from conftest counts too, and so does a fixture with no other app import.
    assert _plan(repo, "app/tests/unit/test_conftest_only.py").modules == ("app.b.c",)
    (repo / "app/tests/unit/test_fix_only.py").write_text("def test_x(engine):\n    pass\n")
    assert _plan(repo, "app/tests/unit/test_fix_only.py").modules == (
        "app.b.c",
    )  # no import at all


def test_usefixtures_marker_counts_as_asking_for_a_conftest_fixture(repo):
    (repo / "app/tests/unit/test_marked.py").write_text(
        'import pytest\n\n\n@pytest.mark.usefixtures("engine")\ndef test_x():\n    pass\n'
    )
    assert _plan(repo, "app/tests/unit/test_marked.py").modules == ("app.b.c",)


@pytest.mark.parametrize("test_file", ["test_conftest_only.py", "test_bare_app.py"])
def test_test_reaching_production_only_indirectly_forces_a_full_run(repo, test_file):
    # It names app code (conftest, the bare package) but nothing a mutant glob can target, so a
    # focused run would silently check nothing for it.
    (repo / "app/tests/unit/conftest.py").write_text("x = 1\n")  # builds no production module
    assert _plan(repo, f"app/tests/unit/{test_file}").mode == "full"


@pytest.mark.parametrize(
    "source",
    ["from app.pkg import sub, func\n", "from app.pkg import func\nimport app.pkg.sub\n"],
)
def test_reexported_name_keeps_the_package_next_to_a_submodule(repo, source):
    (repo / "app/tests/unit/test_reexport.py").write_text(source)
    assert _plan(repo, "app/tests/unit/test_reexport.py").modules == ("app.pkg", "app.pkg.sub")


def test_test_without_app_references_selects_nothing(repo):
    assert _plan(repo, "app/tests/unit/test_no_refs.py").mode == "none"


def test_tests_that_mutmut_ignores_cannot_change_a_verdict(repo):
    # Even with app references and a broken import, an ignored test selects nothing.
    ignored = "app/tests/unit/test_bare_app.py"
    assert _plan(repo, ignored).mode == "full"
    (repo / "pyproject.toml").write_text(
        f'[tool.mutmut]\npytest_add_cli_args_test_selection = ["--ignore={ignored}"]\n'
    )
    assert _plan(repo, ignored).mode == "none"
    (repo / "pyproject.toml").write_text("not [valid toml")
    assert _plan(repo, ignored).mode == "full"  # unreadable config: ignore nothing
    (repo / "pyproject.toml").write_text(
        "[tool.mutmut]\npytest_add_cli_args_test_selection = [1]\n"
    )
    assert _plan(repo, ignored).mode == "full"  # wrong-typed config: ignore nothing, no crash


def test_ignored_test_that_another_test_imports_is_still_shared_code(repo):
    ignored = "app/tests/unit/test_helper.py"  # imported by test_consumer.py
    (repo / "pyproject.toml").write_text(
        f'[tool.mutmut]\npytest_add_cli_args_test_selection = ["--ignore={ignored}"]\n'
    )
    assert _plan(repo, ignored).modules == ("app.a",)  # selected, not skipped as unrun


def test_ignored_test_that_only_conftest_imports_is_still_shared_code(repo):
    ignored = "app/tests/unit/test_helper.py"
    (repo / "app/tests/unit/test_consumer.py").unlink()
    (repo / "app/tests/unit/test_consumer2.py").unlink()
    (repo / "pyproject.toml").write_text(
        f'[tool.mutmut]\npytest_add_cli_args_test_selection = ["--ignore={ignored}"]\n'
    )
    assert _plan(repo, ignored).mode == "none"  # nothing imports it: skipped as unrun
    (repo / "app/tests/unit/conftest.py").write_text("from app.tests.unit import test_helper\n")
    result = _plan(repo, ignored)
    assert result.mode == "full"
    assert "conftest.py imports a changed test" in result.reason


def test_both_requirements_files_force_a_full_run():
    assert {"requirements.txt", "requirements-dev.txt"} <= mt.FULL_RUN_FILES


def test_test_module_imported_by_other_tests_selects_their_modules_too(repo):
    helper = "app/tests/unit/test_helper.py"
    (repo / "app/tests/unit/test_consumer.py").write_text(
        "from app.tests.unit.test_helper import fake\nfrom app.pkg import sub\n"
    )
    assert _plan(repo, helper).modules == ("app.a", "app.pkg.sub")
    (repo / "app/tests/unit/test_consumer2.py").write_text(
        "from app.tests.unit import test_helper\nimport app.b.c\n"
    )
    assert _plan(repo, helper).modules == ("app.a", "app.b.c", "app.pkg.sub")


def test_importers_are_followed_transitively(repo):
    tests = repo / "app/tests/unit"
    (tests / "test_consumer.py").write_text("from app.tests.unit.test_helper import fake\n")
    (tests / "test_consumer2.py").write_text("from app.tests.unit import test_helper\n")
    (tests / "test_outer.py").write_text(
        "from app.tests.unit.test_consumer import fake\n"
        "from app.tests.unit import test_cycle\nimport app.b.c\n"
    )
    (tests / "test_cycle.py").write_text(  # imports test_outer, which imports it back
        "from app.tests.unit import test_helper\nfrom app.tests.unit import test_outer\n"
    )
    assert _plan(repo, "app/tests/unit/test_helper.py").modules == ("app.a", "app.b.c")


def test_helper_importers_still_obey_the_module_limit(tmp_path):
    tests = tmp_path / "app/tests/unit"
    tests.mkdir(parents=True)
    (tests / "test_helper.py").write_text("def fake():\n    pass\n")
    for i in range(mt.MAX_MODULES + 1):
        (tmp_path / f"app/m{i}.py").write_text(CODE)
        (tests / f"test_use{i}.py").write_text(
            f"from app.tests.unit.test_helper import fake\nimport app.m{i}\n"
        )
    result = _plan(tmp_path, "app/tests/unit/test_helper.py")
    assert result.mode == "full"
    assert "limit" in result.reason


def test_helper_with_no_app_references_still_selects_its_importers_modules(repo):
    (repo / "app/tests/unit/test_helper.py").write_text("def fake():\n    pass\n")
    assert _plan(repo, "app/tests/unit/test_helper.py").modules == ()
    (repo / "app/tests/unit/test_consumer.py").write_text(
        "from app.tests.unit.test_helper import fake\nimport app.b.c\n"
    )
    assert _plan(repo, "app/tests/unit/test_helper.py").modules == ("app.b.c",)


def test_importer_reaching_production_code_only_indirectly_forces_a_full_run(repo):
    (repo / "app/tests/unit/test_helper.py").write_text("def fake():\n    pass\n")
    (repo / "app/tests/unit/test_consumer.py").write_text(
        "import app\nfrom app.tests.unit.test_helper import fake\n"
    )
    result = _plan(repo, "app/tests/unit/test_helper.py")
    assert result.mode == "full"
    assert "only indirectly" in result.reason


def test_importer_result_does_not_depend_on_file_order(repo):
    tests = repo / "app/tests/unit"
    (tests / "test_consumer.py").unlink()
    (tests / "test_consumer2.py").unlink()
    (tests / "test_c.py").write_text(  # sorts first, imports the helper and another importer
        "from app.tests.unit import test_helper\nfrom app.tests.unit import test_d\n"
    )
    (tests / "test_d.py").write_text("from app.tests.unit import test_helper\nimport app.b.c\n")
    assert _plan(repo, "app/tests/unit/test_helper.py").modules == ("app.a", "app.b.c")


def test_conftest_importing_a_followed_helper_forces_a_full_run(repo):
    helper = "app/tests/unit/test_helper.py"
    (repo / "app/tests/unit/conftest.py").write_text(
        "import pytest\n\nfrom app.tests.unit.test_helper import fake\n\n\n"
        "@pytest.fixture\ndef engine():\n    return fake\n"
    )
    result = _plan(repo, helper)
    assert result.mode == "full"
    assert "conftest.py imports a changed test" in result.reason
    (repo / "app/tests/unit/conftest.py").write_text("def (:\n")
    assert _plan(repo, helper).mode == "full"  # unreadable conftest: cannot tell


def test_importer_using_a_relative_import_forces_a_full_run(repo):
    (repo / "app/tests/unit/test_relative.py").write_text("from .test_helper import fake\n")
    result = _plan(repo, "app/tests/unit/test_helper.py")
    assert result.mode == "full"
    assert "could not be analysed" in result.reason


def test_changed_test_using_a_relative_import_forces_a_full_run(repo):
    tests = repo / "app/tests/unit"
    (tests / "test_helper.py").write_text("from .helper2 import fake\n")  # helper2 reaches app.a
    result = _plan(repo, "app/tests/unit/test_helper.py")
    assert result.mode == "full"  # not "none", which would skip the modules behind helper2
    assert "uses a relative import" in result.reason
    (tests / "test_consumer.py").write_text("from app.tests.unit.test_helper import fake\n")
    assert _plan(repo, "app/tests/unit/test_helper.py").mode == "full"  # also when imported


def test_conftest_using_a_relative_import_forces_a_full_run(repo):
    (repo / "app/tests/unit/conftest.py").write_text("from . import test_helper\n")
    result = _plan(repo, "app/tests/unit/test_helper.py")
    assert result.mode == "full"
    assert "conftest.py imports a changed test" in result.reason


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
        (tmp_path / f"app/{name}.py").write_text(CODE)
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


def _commit_test_change(repo, name, before, after):
    """Commit ``before`` as the base version of a test, then ``after`` as the change."""

    def git(*args):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)  # noqa: S603, S607

    path = repo / "app/tests/unit" / name
    git("init", "-q")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    path.write_text(before)
    git("add", ".")
    git("commit", "-qm", "base")
    path.write_text(after)
    return f"app/tests/unit/{name}"


def test_references_removed_from_a_test_still_select_their_module(repo):
    rel = _commit_test_change(
        repo, "test_drop.py", "from app.a import x\nfrom app.b import c\n", "from app.a import x\n"
    )
    assert mt.plan([rel], repo, "HEAD").modules == ("app.a", "app.b.c")
    assert mt.plan([rel], repo).modules == ("app.a",)  # no base: only the final references


def test_relative_import_removed_since_base_forces_a_full_run(repo):
    rel = _commit_test_change(
        repo,
        "test_drop_rel.py",
        "from .helper2 import fake\n",  # reached production code through helper2
        "def fake():\n    pass\n",
    )
    (repo / "app/tests/unit/test_consumer.py").write_text(
        "from app.tests.unit.test_drop_rel import fake\nfrom app.a import x\n"
    )
    result = mt.plan([rel], repo, "HEAD")
    assert result.mode == "full"
    assert "relative import at the base commit" in result.reason
    assert mt.plan([rel], repo).mode == "focused"  # no base: nothing to compare with


def test_test_emptied_of_references_does_not_skip_its_modules(repo):
    rel = _commit_test_change(
        repo, "test_empty.py", "from app.a import x\n", "def test_x():\n    pass\n"
    )
    result = mt.plan([rel], repo, "HEAD")
    assert (result.mode, result.modules) == ("focused", ("app.a",))


@pytest.mark.parametrize("base", ["--output=x", "no-such-rev"])
def test_base_tree_ignores_unsafe_or_unknown_revisions(repo, base):
    assert mt._base_tree("app/tests/unit/test_a.py", repo, base) is None


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("def test_x(engine):\n    pass\n", "def test_x():\n    pass\n"),
        (
            '@pytest.mark.usefixtures("engine")\ndef test_x():\n    pass\n',
            "def test_x():\n    pass\n",
        ),
        (
            "from app.tests.unit.conftest import make_container\n",
            "def test_x():\n    pass\n",
        ),
        (
            "from app.a import x\n\n\ndef test_x(engine):\n    pass\n",
            "from app.a import x\n",
        ),
    ],
)
def test_conftest_use_removed_from_a_test_still_selects_conftest_modules(repo, before, after):
    rel = _commit_test_change(repo, "test_unfix.py", before, after)
    result = mt.plan([rel], repo, "HEAD")
    assert result.mode == "focused"
    assert "app.b.c" in result.modules  # the module conftest builds


def test_test_still_not_using_conftest_selects_nothing_extra(repo):
    rel = _commit_test_change(
        repo, "test_plain.py", "from app.a import x\n", "from app.a import x\n"
    )
    assert mt.plan([rel], repo, "HEAD").modules == ("app.a",)
