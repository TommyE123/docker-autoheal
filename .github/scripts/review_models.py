#!/usr/bin/env python3
"""Validate the REVIEW_MODELS repository variable and write the review matrix (issue #408).

Used by the guard job of .github/workflows/pr-agent.yml, before any model is called. The
variable is a JSON array; each entry has exactly the keys "id", "enabled" and "reasoning", so
configuration cannot set API keys, endpoints, hosts or environment-variable names. There are no
built-in models: an unset or empty variable (GitHub passes both as an empty string) fails the
run, as does anything else that is not a valid array.

Enabled IDs are checked against OpenRouter's public model catalogue (no key). If the catalogue
cannot be fetched the check is skipped with a warning, and its supported-parameters data is only
a hint: the provider's own response is authoritative.

Writes three step outputs: "matrix" ({"include": [{"slot", "model", "reasoning"}]}), "models"
(the enabled IDs in slot order) and "config_version" (issue #409): a SHA-256 over .pr_agent.toml,
REVIEW.md and the canonical REVIEW_MODELS, read from the default-branch checkout. It identifies the
review configuration, not a commit: a merge to main while the run is in progress is not captured.

Runs on the runner's python3, which can be older than the Python version the repository targets,
so it uses the standard library only.
"""

import hashlib
import http.client
import json
import os
import re
import sys
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

KEYS = frozenset({"id", "enabled", "reasoning"})
REASONING = ("none", "minimal", "low", "medium", "high", "xhigh")
SLUG = re.compile(r"[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._:-]*")
MAX_ID = 100
MIN_ENABLED = 1
MAX_ENABLED = 5
CATALOGUE_URL = "https://openrouter.ai/api/v1/models"
# Relative to the checkout root, the workflow's working directory.
CONFIG_FILES = (".pr_agent.toml", "REVIEW.md")

# A tuple, not `except A, B`: the py315 formatter rewrites the latter into syntax that
# the runner's older Python rejects.
FETCH_ERRORS = (OSError, http.client.HTTPException, ValueError, KeyError, TypeError)
Catalogue = dict[str, list[str]]
# Runtime aliases rather than TYPE_CHECKING imports: the runner's older Python evaluates
# annotations eagerly.
Env = Mapping[str, str]
Fetch = Callable[[], Catalogue | None]


class ConfigError(Exception):
    """REVIEW_MODELS is invalid. Holds every problem found, so one run reports them all."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


def _entry_errors(index: int, entry: object) -> list[str]:
    # Never echo a rejected value: it could be a pasted key, and a newline in it could inject
    # a workflow command. Only valid IDs, which match SLUG, are shown.
    where = f"REVIEW_MODELS entry {index}"
    if not isinstance(entry, dict):
        return [f"{where} must be an object"]
    errors = []
    unknown = sorted(str(k) for k in entry if k not in KEYS)
    if unknown:
        errors.append(
            f"{where} has {len(unknown)} unsupported key(s); only id, enabled and reasoning "
            "are allowed"
        )
    errors += [f"{where} is missing {key!r}" for key in sorted(KEYS - entry.keys())]
    model = entry.get("id")
    if "id" in entry and not (
        isinstance(model, str) and len(model) <= MAX_ID and SLUG.fullmatch(model)
    ):
        errors.append(
            f"{where}: id must be an OpenRouter slug (vendor/model), at most {MAX_ID} characters"
        )
    if "enabled" in entry and not isinstance(entry["enabled"], bool):
        errors.append(f"{where}: enabled must be true or false")
    if "reasoning" in entry and not (
        isinstance(entry["reasoning"], str) and entry["reasoning"] in REASONING
    ):
        errors.append(f"{where}: reasoning must be one of {', '.join(REASONING)}")
    return errors


def parse(raw: str | None) -> list[dict[str, Any]]:
    """Return every configured entry, validated; raise ConfigError otherwise."""
    if raw is None or not raw.strip():
        raise ConfigError(
            ["REVIEW_MODELS is not set or is blank; set the repository variable to a JSON array"]
        )
    try:
        data = json.loads(raw)
    except ValueError:
        raise ConfigError(["REVIEW_MODELS is not valid JSON"]) from None
    if not isinstance(data, list) or not data:
        raise ConfigError(["REVIEW_MODELS must be a non-empty JSON array of model entries"])
    errors = [error for i, entry in enumerate(data, 1) for error in _entry_errors(i, entry)]
    if errors:
        raise ConfigError(errors)
    ids = [entry["id"] for entry in data]
    duplicates = sorted({model for model in ids if ids.count(model) > 1})
    if duplicates:
        errors.append(f"REVIEW_MODELS lists {', '.join(duplicates)} more than once")
    enabled = sum(1 for entry in data if entry["enabled"])
    if not MIN_ENABLED <= enabled <= MAX_ENABLED:
        errors.append(
            f"REVIEW_MODELS enables {enabled} models; enable {MIN_ENABLED} to {MAX_ENABLED}"
        )
    if errors:
        raise ConfigError(errors)
    return data


def fetch_catalogue(url: str = CATALOGUE_URL) -> Catalogue | None:
    """Model ID to supported parameters from OpenRouter's public list; None if unavailable."""
    try:
        with urllib.request.urlopen(url, timeout=20) as response:  # noqa: S310 - fixed https URL
            models = json.load(response)["data"]
        return {
            m["id"]: [p for p in m.get("supported_parameters") or [] if isinstance(p, str)]
            for m in models
        }
    except FETCH_ERRORS:
        return None


def check_catalogue(
    enabled: list[dict[str, Any]], catalogue: Catalogue | None
) -> tuple[list[str], list[str]]:
    """Return (errors, warnings) for the enabled models against the catalogue."""
    if catalogue is None:
        return [], ["OpenRouter's model catalogue could not be fetched; model IDs were not checked"]
    errors, warnings = [], []
    for entry in enabled:
        if entry["id"] not in catalogue:
            errors.append(f"{entry['id']} is not in OpenRouter's model catalogue")
        elif entry["reasoning"] != "none" and "reasoning" not in catalogue[entry["id"]]:
            warnings.append(
                f"{entry['id']} does not list reasoning as a supported parameter; the provider "
                f"may ignore or reject reasoning {entry['reasoning']}"
            )
    return errors, warnings


def build_outputs(enabled: list[dict[str, Any]]) -> dict[str, str]:
    include = [
        {"slot": slot, "model": entry["id"], "reasoning": entry["reasoning"]}
        for slot, entry in enumerate(enabled, 1)
    ]
    return {
        "matrix": json.dumps({"include": include}, separators=(",", ":")),
        "models": json.dumps([entry["id"] for entry in enabled], separators=(",", ":")),
    }


def config_version(entries: list[dict[str, Any]], root: Path | None = None) -> str:
    """SHA-256 of the review configuration. Whitespace in REVIEW_MODELS does not change it."""
    root = Path() if root is None else root
    digest = hashlib.sha256()
    for name in CONFIG_FILES:
        try:
            part = hashlib.sha256((root / name).read_bytes()).hexdigest()
        except OSError:
            part = "missing"  # Hashed as missing rather than failing the review.
        digest.update(f"{name}={part}\n".encode())
    digest.update(json.dumps(entries, sort_keys=True, separators=(",", ":")).encode())
    return digest.hexdigest()


def main(
    env: Env | None = None,
    fetch: Fetch = fetch_catalogue,
) -> int:
    env = os.environ if env is None else env
    try:
        entries = parse(env.get("REVIEW_MODELS"))
    except ConfigError as exc:
        for error in exc.errors:
            print(f"::error::{error}")
        return 1
    enabled = [entry for entry in entries if entry["enabled"]]
    errors, warnings = check_catalogue(enabled, fetch())
    for warning in warnings:
        print(f"::warning::{warning}")
    if errors:
        for error in errors:
            print(f"::error::{error}")
        return 1
    outputs = {**build_outputs(enabled), "config_version": config_version(entries)}
    lines = "".join(f"{name}={value}\n" for name, value in outputs.items())
    output_file = env.get("GITHUB_OUTPUT")
    if output_file:
        with Path(output_file).open("a", encoding="utf-8") as handle:
            handle.write(lines)
    else:
        print(lines, end="")
    print(f"Reviewing with {', '.join(e['id'] for e in enabled)} from REVIEW_MODELS.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
