#!/usr/bin/env python3
"""Choose which mutants a pull request's mutation run should cover.

Prints ``key=value`` lines for ``$GITHUB_OUTPUT``:

    mode=full|focused|none
    modules=app.a.b app.c.d      (space separated, no globs; empty unless focused)
    reason=<one line>

``focused`` names the production modules the pull request changes, plus the ``app`` modules the
changed unit tests import or patch. ``full`` is chosen whenever a focused run cannot be trusted
(shared test or tooling files changed, a test was deleted or renamed, too many modules).
``none`` means nothing mutable is affected. Used by .github/workflows/mutation-testing.yml.
"""

import ast
import re
import subprocess
import sys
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
    """Longest prefix of ``dotted`` that is a module file under ``root``, else None."""
    parts = dotted.split(".")
    for end in range(len(parts), 0, -1):
        if root.joinpath(*parts[:end]).with_suffix(".py").is_file():
            return ".".join(parts[:end])
    return None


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


def _imported_by_other_tests(path: str, root: Path) -> bool:
    """True when another unit test imports this test module (it is shared helper code)."""
    dotted = _module_of(path)
    for other in sorted((root / "app/tests/unit").glob("test_*.py")):
        if other == root / path:
            continue
        try:
            names = _app_names(ast.parse(other.read_text(encoding="utf-8")))
        except OSError, SyntaxError, UnicodeDecodeError:
            return True  # cannot tell, so assume it is shared
        if dotted in names:
            return True
    return False


def _unit_test_modules(path: str, root: Path) -> set[str] | str:
    """Production modules a changed test file touches, or why a full run is needed (a str)."""
    if not (path.startswith("app/tests/unit/") and Path(path).name.startswith("test_")):
        return "shared test code changed"
    if not (root / path).is_file():
        return "a unit test was deleted or renamed"
    try:
        tree = ast.parse((root / path).read_text(encoding="utf-8"))
    except OSError, SyntaxError, UnicodeDecodeError:
        return "a changed unit test could not be parsed"
    if _imported_by_other_tests(path, root):
        return "a changed unit test is imported by other tests"
    resolved = {_resolve(name, root) for name in _app_names(tree)}
    return {m for m in resolved if m and not m.startswith("app.tests.")}


def _has_code(path: Path) -> bool:
    """True when a file defines functions (mutmut mutates only inside functions)."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except OSError, SyntaxError, UnicodeDecodeError:
        return True  # cannot tell, so assume it does
    return any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) for n in ast.walk(tree))


def plan(changed: list[str], root: Path) -> Plan:
    """Decide the run from the pull request's changed paths (``--no-renames`` form)."""
    modules: set[str] = set()
    for path in changed:
        if path in FULL_RUN_FILES:
            return Plan("full", (), f"{path} changed")
        if not (path.startswith("app/") and path.endswith(".py")):
            continue
        if path.startswith("app/tests/integration/"):
            continue  # the mutation run does not collect integration tests
        if path.startswith("app/tests/"):
            found = _unit_test_modules(path, root)
            if isinstance(found, str):
                return Plan("full", (), found)
            modules |= found
        elif not (root / path).is_file():
            continue  # deleted
        elif Path(path).name != "__init__.py":
            modules.add(_module_of(path))
        elif _has_code(root / path):
            return Plan("full", (), f"{path} defines functions")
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
        result = plan(_changed_files(base, Path.cwd()), Path.cwd())
    except OSError, ValueError, subprocess.CalledProcessError:
        result = Plan("full", (), "the changed files could not be listed")
    sys.stdout.write(
        f"mode={result.mode}\nmodules={' '.join(result.modules)}\nreason={result.reason}\n"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
