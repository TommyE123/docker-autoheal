#!/usr/bin/env python3
"""Choose which mutants a pull request's mutation run should cover.

Prints ``key=value`` lines for ``$GITHUB_OUTPUT``:

    mode=full|focused|none
    modules=app.a.b app.c.d      (space separated, no globs; empty unless focused)
    reason=<one line>

``focused`` names the changed production modules that define functions; only when there are none,
the ``app`` modules the changed unit tests import or patch. ``full`` is chosen whenever a focused run
cannot be trusted (for example tooling files changed or too many modules and, when the tests are
selecting, shared test code changed or a test deleted or renamed).
``none`` means nothing mutable is affected. Used by .github/workflows/mutation-testing.yml.
"""

import ast
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

# More modules than this and the saving is small, so run the whole suite.
MAX_MODULES = 8

# A change to any of these can alter every mutant's verdict.
FULL_RUN_FILES = frozenset(
    {
        "pyproject.toml",
        "pytest.ini",
        ".coveragerc",
        "mutation.sh",
        "requirements.txt",
        "requirements-dev.txt",
        "Dockerfile",
        ".github/workflows/mutation-testing.yml",
        ".github/scripts/mutation_targets.py",
    }
)

_DOTTED_APP = re.compile(r"app(\.[A-Za-z_]\w*)+")
# A git revision: no leading dash, so it can never be read as an option.
_SAFE_REV = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./^~@-]*")


@dataclass(frozen=True)
class Plan:
    """The decision: a mode, the modules to mutate (focused only) and a one-line reason."""

    mode: str
    modules: tuple[str, ...]
    reason: str


def _module_of(path: str) -> str:
    return path.removesuffix(".py").replace("/", ".")


def _resolve(dotted: str, root: Path) -> str | None:
    """Longest prefix of ``dotted`` that is a module file or a package under ``root``.

    A package (a directory with ``__init__.py``) counts, so ``from app.pkg import name`` maps to
    ``app.pkg`` even when ``name`` is only re-exported there. The bare ``app`` package is not a
    useful target (``app.*`` is every mutant), so it never resolves.
    """
    parts = dotted.split(".")
    for end in range(len(parts), 1, -1):
        base = root.joinpath(*parts[:end])
        if base.with_suffix(".py").is_file() or (base / "__init__.py").is_file():
            return ".".join(parts[:end])
    return None


def _mutmut_ignored_tests(root: Path) -> set[str]:
    """Tests that pyproject.toml tells mutmut not to run, so they cannot change a verdict."""
    try:
        config = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
        args = config["tool"]["mutmut"]["pytest_add_cli_args_test_selection"]
        return {a.removeprefix("--ignore=") for a in args if str(a).startswith("--ignore=")}
    except OSError, ValueError, KeyError, TypeError:
        return set()


CONFTEST = "app/tests/unit/conftest.py"


def _conftest_modules(root: Path) -> tuple[set[str], set[str]]:
    """Fixture names and production modules of ``conftest.py`` (what a fixture can reach)."""
    try:
        tree = ast.parse((root / CONFTEST).read_text(encoding="utf-8"))
    except OSError, SyntaxError, UnicodeDecodeError:
        return set(), set()
    fixtures = {
        n.name
        for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        and any("fixture" in ast.unparse(d) for d in n.decorator_list)
    }
    resolved = {_resolve(name, root) for name in _app_names(tree)}
    return fixtures, {m for m in resolved if m and not _is_test_module(m)}


def _uses_conftest(tree: ast.AST, names: set[str], fixtures: set[str]) -> bool:
    """True when a test imports from conftest or asks for one of its fixtures by name."""
    if any(
        n == "app.tests.unit.conftest" or n.startswith("app.tests.unit.conftest.") for n in names
    ):
        return True
    args = {
        a.arg
        for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        for a in (*n.args.posonlyargs, *n.args.args, *n.args.kwonlyargs)
    }
    marked = {
        a.value
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and "usefixtures" in ast.unparse(n.func)
        for a in n.args
        if isinstance(a, ast.Constant) and isinstance(a.value, str)
    }
    return bool((args | marked) & fixtures)


def _is_test_module(module: str) -> bool:
    return module == "app.tests" or module.startswith("app.tests.")


def _is_package(module: str, root: Path) -> bool:
    return (root.joinpath(*module.split(".")) / "__init__.py").is_file()


def _app_names(tree: ast.AST) -> set[str]:
    """Dotted ``app...`` names a test imports, or refers to in a string (patch targets)."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names if a.name.split(".")[0] == "app")
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module.split(".")[0] == "app":
                names.add(node.module)
                names.update(f"{node.module}.{a.name}" for a in node.names)
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and _DOTTED_APP.fullmatch(node.value)
        ):
            names.add(node.value)
    return names


def _has_relative_import(tree: ast.AST) -> bool:
    return any(isinstance(n, ast.ImportFrom) and n.level > 0 for n in ast.walk(tree))


def _importers(path: str, root: Path) -> list[str] | None:
    """Other unit tests that import this test module (it is shared helper code).

    None when a test cannot be read or uses a relative import: it might import this one, so the
    caller must assume so.
    """
    dotted = _module_of(path)
    found: list[str] = []
    for other in sorted((root / "app/tests/unit").glob("test_*.py")):
        if other == root / path:
            continue
        try:
            tree = ast.parse(other.read_text(encoding="utf-8"))
        except OSError, SyntaxError, UnicodeDecodeError:
            return None
        if _has_relative_import(tree):
            return None  # ``_app_names`` does not resolve it, so it might import this module
        names = _app_names(tree)
        if dotted in names:
            found.append(other.relative_to(root).as_posix())
    return found


def _imported_by_other_tests(path: str, root: Path) -> bool:
    """True when another unit test or ``conftest.py`` imports this test module, or one cannot be read."""
    return _importers(path, root) != [] or _conftest_imports({_module_of(path)}, root)


def _base_tree(path: str, root: Path, base: str | None) -> ast.AST | None:
    """The test file parsed at ``base``; None when it was new, unreadable or ``base`` is unsafe."""
    if base is None or not _SAFE_REV.fullmatch(base):
        return None
    try:
        old = subprocess.run(  # noqa: S603 - fixed git command, ``base`` is validated above
            ["git", "show", f"{base}:{path}"],  # noqa: S607
            cwd=root,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        return ast.parse(old)
    except OSError, SyntaxError, ValueError, subprocess.CalledProcessError:
        return None


def _changed_test_tree(path: str, root: Path) -> ast.AST | str:
    """The changed unit test parsed, or why a full run is needed (a str)."""
    if not (path.startswith("app/tests/unit/") and Path(path).name.startswith("test_")):
        return "shared test code changed"
    if not (root / path).is_file():
        return "a unit test was deleted or renamed"
    try:
        tree = ast.parse((root / path).read_text(encoding="utf-8"))
    except OSError, SyntaxError, UnicodeDecodeError:
        return "a changed unit test could not be parsed"
    if _has_relative_import(tree):
        return "a changed unit test uses a relative import, which is not resolved"
    return tree


def _unit_test_modules(path: str, root: Path, base: str | None = None) -> set[str] | str:
    """Production modules a changed test file touches, or why a full run is needed (a str).

    Includes the modules of the tests that import it, transitively.
    """
    tree = _changed_test_tree(path, root)
    if isinstance(tree, str):
        return tree
    old_tree = _base_tree(path, root, base)
    if old_tree and _has_relative_import(old_tree):
        return "a changed unit test used a relative import at the base commit"
    modules, named = _reached(tree, old_tree, root)
    if named and not modules:
        return "a changed unit test reaches production code only indirectly (for example conftest)"
    # A helper's change can alter every test that imports it, so those tests' modules count too.
    importer_modules = _importer_modules(path, root)
    if isinstance(importer_modules, str):
        return importer_modules
    return modules | importer_modules


def _conftest_imports(helpers: set[str], root: Path) -> bool:
    """True when ``conftest.py`` imports one of the test modules, or cannot be read."""
    if not (root / CONFTEST).is_file():
        return False  # no conftest, no fixtures
    try:
        tree = ast.parse((root / CONFTEST).read_text(encoding="utf-8"))
    except OSError, SyntaxError, UnicodeDecodeError:
        return True
    if _has_relative_import(tree):
        return True  # ``_app_names`` does not resolve it, so it might import a helper
    names = _app_names(tree)
    return any(n == h or n.startswith(f"{h}.") for n in names for h in helpers)


def _importer_modules(path: str, root: Path) -> set[str] | str:
    """Modules reached by the tests that import ``path``, transitively, or why to run in full."""
    pending, seen = [path], {path}
    while pending:
        importers = _importers(pending.pop(), root)
        if importers is None:
            return "a unit test that might import a changed test could not be analysed"
        for other in importers:
            if other not in seen:
                seen.add(other)
                pending.append(other)
    # Only now are all the helpers known, so the result does not depend on file order.
    helpers = {_module_of(p) for p in seen}
    if _conftest_imports(helpers, root):
        return "conftest.py imports a changed test, so every fixture may be affected"
    modules: set[str] = set()
    for other in sorted(seen - {path}):
        found, named = _reached(
            ast.parse((root / other).read_text(encoding="utf-8")), None, root, ignore=helpers
        )
        if named and not found:
            return "a unit test importing a changed test reaches production code only indirectly"
        modules |= found
    return modules


def _reached(
    tree: ast.AST, old_tree: ast.AST | None, root: Path, ignore: set[str] = frozenset()
) -> tuple[set[str], bool]:
    """Production modules a test file reaches, and whether it names any ``app`` code at all.

    Names inside the ``ignore`` test modules (the helpers being followed) do not count as naming.

    References the test dropped (``old_tree``, the file at the base commit) count too: a module
    that loses a covering test can gain survivors, and the full run used to check it.
    """
    current = _app_names(tree)
    old = _app_names(old_tree) if old_tree else set()
    names = current | old
    resolved = {_resolve(name, root) for name in names}
    modules = {m for m in resolved if m and not _is_test_module(m)}
    # ``from app.pkg import mod`` resolves to the package and to ``app.pkg.mod``: keep only the
    # module, unless the package's ``__init__.py`` defines functions that could be mutated or
    # another name (a re-export such as ``from app.pkg import func``) resolves to the package.
    modules -= {
        m
        for m in modules
        if _is_package(m, root)
        and any(o.startswith(f"{m}.") for o in modules)
        and not _has_code(root.joinpath(*m.split("."), "__init__.py"))
        and not any(n != m and _resolve(n, root) == m for n in names)
    }
    fixtures, conftest_modules = _conftest_modules(root)
    # Fixtures inject the modules conftest builds; a fixture request dropped since ``old_tree``
    # counts.
    if _uses_conftest(tree, current, fixtures) or (
        old_tree and _uses_conftest(old_tree, old, fixtures)
    ):
        modules |= conftest_modules

    # ``from app.tests.unit import helper`` names the helper, its attribute and the package, but
    # the bare ``app`` package is never one of those: it is the unselectable case being detected.
    def _is_helper_name(n: str) -> bool:
        return any(
            n == i or n.startswith(f"{i}.") or (n != "app" and i.startswith(f"{n}."))
            for i in ignore
        )

    named = any(not _is_helper_name(n) for n in names)
    return modules, named


def _has_code(path: Path) -> bool:
    """True when a file defines functions (mutmut mutates only inside functions)."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except OSError, SyntaxError, UnicodeDecodeError:
        return True  # cannot tell, so assume it does
    return any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) for n in ast.walk(tree))


def plan(changed: list[str], root: Path, base: str | None = None) -> Plan:
    """Decide the run from the pull request's changed paths (``--no-renames`` form)."""
    modules: set[str] = set()
    tests: list[str] = []
    ignored = _mutmut_ignored_tests(root)
    for path in changed:
        if path in FULL_RUN_FILES:
            return Plan("full", (), f"{path} changed")
        if not (path.startswith("app/") and path.endswith(".py")):
            continue
        if path.startswith("app/tests/"):
            tests.append(path)
        elif not (root / path).is_file() or not _has_code(root / path):
            continue  # deleted, or nothing to mutate
        elif Path(path).name == "__init__.py":
            return Plan("full", (), f"{path} defines functions")
        else:
            modules.add(_module_of(path))
    # Changed tests select modules only when no changed module has code to mutate (issue #561).
    for path in [] if modules else tests:
        if path.startswith("app/tests/integration/") or (
            path in ignored and not _imported_by_other_tests(path, root)
        ):
            continue  # the mutation run does not collect these tests
        found = _unit_test_modules(path, root, base)
        if isinstance(found, str):
            return Plan("full", (), found)
        modules |= found
    if not modules:
        return Plan("none", (), "no production module or unit test is affected")
    if len(modules) > MAX_MODULES:
        return Plan("full", (), f"{len(modules)} modules are affected (limit {MAX_MODULES})")
    return Plan("focused", tuple(sorted(modules)), f"{len(modules)} module(s) affected")


def _changed_files(base: str, root: Path) -> list[str]:
    if not _SAFE_REV.fullmatch(base):
        raise ValueError(f"unsafe revision: {base!r}")
    out = subprocess.run(  # noqa: S603 - fixed git command, ``base`` is a ref from the workflow
        ["git", "diff", "--name-only", "--no-renames", "-z", base, "HEAD", "--"],  # noqa: S607
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [p for p in out.split("\0") if p]


def main(argv: list[str]) -> int:
    """Print the plan for the checkout in the current directory."""
    base = argv[1] if len(argv) > 1 else "HEAD^1"
    try:
        result = plan(_changed_files(base, Path.cwd()), Path.cwd(), base)
    except OSError, ValueError, subprocess.CalledProcessError:
        result = Plan("full", (), "the changed files could not be listed")
    sys.stdout.write(
        f"mode={result.mode}\nmodules={' '.join(result.modules)}\nreason={result.reason}\n"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
