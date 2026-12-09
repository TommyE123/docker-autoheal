#!/usr/bin/env python3
"""Merge the PR-Agent reviews of up to five models into one PR comment (issues #397, #408).

Used by .github/workflows/pr-agent.yml. Each model job leaves a directory named after its
matrix slot (1, 2, ...) holding review.json (PR-Agent's --json-output), review.md (its
unpublished Markdown) and meta.json (written by the workflow: exit code, latency and the PR
head SHA seen before and after the run). This script reads those directories, de-duplicates
findings conservatively, and writes consolidated.md and consolidated.json. With --publish it
creates or updates the single marker comment on the pull request.

Everything the models wrote is untrusted: it is escaped before it reaches the comment.
"""

import argparse
import difflib
import html
import http.client
import json
import re
import subprocess
import sys
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

MARKER = "<!-- autoheal-pr-review -->"
BOT_LOGIN = "github-actions[bot]"
# coreutils `timeout`: 124 after SIGTERM, 137 when --kill-after had to SIGKILL the run
TIMEOUT_EXIT_CODES = (124, 137)
MAX_FINDINGS = 10  # per model; PR-Agent is configured for 5
MAX_FIELD = 600
# The whole comment, marker and notices included. Deliberately far below GitHub's 65536, so
# the comment stays readable; consolidated.json keeps every finding.
MAX_COMMENT = 6000
SIMILARITY = 0.75
# Fixed locations, relative to the workflow's working directory: no path comes from an argument.
RESULTS_DIR = Path("results")
OUT_DIR = Path("consolidated")
PRICING_URL = "https://openrouter.ai/api/v1/models"
ORDER = (
    "security concerns first, then the number of models that found them, then the model order "
    "in REVIEW_MODELS, then each model's own order"
)

# A tuple, not `except A, B`: the py315 formatter rewrites the latter into syntax that
# the runner's older Python rejects.
IO_ERRORS = (OSError, ValueError)
Gh = Callable[[list[str], str | None], str]


def clean(value: object, limit: int = MAX_FIELD) -> str:
    """Make untrusted model text safe to place in a Markdown comment."""
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", str(value)).strip()
    text = html.escape(text, quote=False)
    text = text.replace("@", "@\u200b").replace("://", ":\u200b//")
    text = re.sub(r"([\\\[\]`*_|~])", r"\\\1", text)
    return text if len(text) <= limit else text[:limit] + "…"


def code_span(value: object) -> str:
    """A model slug or SHA for a Markdown code span, which does not process backslash escapes.

    Keeps the characters an OpenRouter slug can contain, so `vendor/my_model` shows as written,
    and replaces anything else, which also rules out a backtick closing the span.
    """
    return re.sub(r"[^A-Za-z0-9._:/-]", "?", str(value))[:MAX_FIELD]


def _int(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def parse_findings(review: object) -> list[dict[str, Any]]:
    issues = review.get("key_issues_to_review") if isinstance(review, dict) else None
    findings = []
    # PR-Agent reports security concerns outside the key issues; "No" means none.
    concern = review.get("security_concerns") if isinstance(review, dict) else None
    if (
        isinstance(concern, str)
        and concern.strip()
        and not re.match(r"no\b(?!-)", concern.strip(), re.IGNORECASE)
    ):
        findings.append(
            {
                "file": "",
                "header": "Security concerns",
                "content": clean(concern),
                "start": 0,
                "end": 0,
                # From PR-Agent's own security_concerns field. Key issues carry no severity or
                # category, so this is the only structured priority signal.
                "security": True,
            }
        )
    for issue in issues if isinstance(issues, list) else []:
        if not isinstance(issue, dict) or len(findings) >= MAX_FINDINGS:
            continue
        start = _int(issue.get("start_line"))
        findings.append(
            {
                "file": clean(issue.get("relevant_file", ""), 200),
                "header": clean(issue.get("issue_header", ""), 80),
                "content": clean(issue.get("issue_content", "")),
                "start": start,
                "end": max(_int(issue.get("end_line")), start),
                "security": False,
            }
        )
    return findings


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except IO_ERRORS:
        return None


def load_result(results_dir: Path, slot: int, model: str, guard_sha: str) -> dict[str, Any]:
    """Status is ok, partial, failed or stale; only ok and partial carry findings."""
    run_dir = results_dir / str(slot)
    result: dict[str, Any] = {
        "slot": slot,
        "model": model,
        "status": "failed",
        "reason": "no result was produced",
        "findings": [],
        "usage": {},
        "latency": None,
    }
    meta = _read_json(run_dir / "meta.json")
    if not isinstance(meta, dict):
        return result
    result["latency"] = meta.get("latency_seconds")
    if meta.get("head_before") != guard_sha or meta.get("head_after") != guard_sha:
        unchecked = "unknown" in (meta.get("head_before"), meta.get("head_after"))
        reason = (
            "the PR head could not be checked after the review"
            if unchecked
            else "the PR head moved during the review"
        )
        return {**result, "status": "stale", "reason": reason}
    data = _read_json(run_dir / "review.json")
    code = meta.get("exit_code")
    # PR-Agent can write review.json for a degraded review (some chunks failed) and still
    # exit non-zero, so a usable file wins over the exit code.
    if not isinstance(data, dict) or not isinstance(data.get("review"), dict):
        reason = "it timed out" if code in TIMEOUT_EXIT_CODES else f"PR-Agent exited with {code}"
        return {**result, "reason": reason}
    coverage = data.get("coverage") if isinstance(data.get("coverage"), dict) else {}
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    tokens = {k: _int(usage.get(k)) for k in ("prompt_tokens", "completion_tokens")}
    result.update(
        status="ok",
        reason="",
        findings=parse_findings(data.get("review")),
        usage=tokens if any(tokens.values()) else {},
    )
    if code != 0:
        result.update(status="partial", reason=f"PR-Agent exited with {code} after partial output")
    elif not isinstance(data["review"].get("key_issues_to_review"), list):
        # Unusable output must not read as "no problems found".
        result.update(status="partial", reason="the review had no key issues list")
    elif unreadable := sum(not isinstance(i, dict) for i in data["review"]["key_issues_to_review"]):
        # Entries that are not objects are dropped by parse_findings; say so rather than
        # presenting a review whose findings were all unreadable as clean.
        result.update(status="partial", reason=f"{unreadable} key issues could not be read")
    elif any(
        coverage.get(k) for k in ("failed_chunks", "files_not_reviewed", "files_partially_reviewed")
    ):
        result.update(status="partial", reason="some of the diff was not reviewed")
    return result


def _words(finding: dict[str, Any]) -> str:
    # Unicode-aware: an ASCII-only pattern would erase non-English text entirely.
    return re.sub(r"[\W_]+", " ", f"{finding['header']} {finding['content']}".lower()).strip()


def _same(a: dict[str, Any], b: dict[str, Any]) -> bool:
    if not a["file"] or a["file"] != b["file"]:
        return False
    # Both locations must be known and overlap; an unknown location is an uncertain match.
    if not (a["start"] and b["start"]) or a["start"] > b["end"] or b["start"] > a["end"]:
        return False
    words_a, words_b = _words(a), _words(b)
    if not words_a or not words_b:
        return False
    return difflib.SequenceMatcher(None, words_a, words_b, autojunk=False).ratio() >= SIMILARITY


def _pairs(first: list[dict], second: list[dict]) -> list[tuple[int, int]]:
    """Index pairs that are each other's single candidate, so an ambiguous match is not merged."""
    matches = {i: [j for j, b in enumerate(second) if _same(a, b)] for i, a in enumerate(first)}
    return [
        (i, candidates[0])
        for i, candidates in matches.items()
        if len(candidates) == 1 and sum(1 for c in matches.values() if candidates[0] in c) == 1
    ]


def dedupe(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group the findings of every model, in priority order.

    Each pair of models is matched as above, and the matches are joined transitively. A group
    is kept only if it holds one finding per model and every pair in it matches directly; a
    chain such as lines 10-12, 12-14 and 14-16 is uncertain, so it is split back into single
    findings. Each group keeps every model that reported it.
    """
    keys = [(m, i) for m, r in enumerate(results) for i in range(len(r["findings"]))]
    parent = {key: key for key in keys}

    def root(key: tuple[int, int]) -> tuple[int, int]:
        while parent[key] != key:
            key = parent[key]
        return key

    for a, first in enumerate(results):
        for b in range(a + 1, len(results)):
            for i, j in _pairs(first["findings"], results[b]["findings"]):
                parent[root((b, j))] = root((a, i))
    members: dict[tuple[int, int], list[tuple[int, int]]] = {}
    for key in keys:
        members.setdefault(root(key), []).append(key)
    groups = []
    for group in members.values():
        models = [m for m, _ in group]
        certain = len(set(models)) == len(models) and all(
            _same(results[m1]["findings"][i1], results[m2]["findings"][i2])
            for n, (m1, i1) in enumerate(group)
            for m2, i2 in group[n + 1 :]
        )
        for part in [group] if certain else [[k] for k in group]:
            first_m, first_i = min(part)
            finding = results[first_m]["findings"][first_i]
            groups.append(
                {
                    **finding,
                    "models": [results[m]["model"] for m, _ in sorted(part)],
                    "security": any(results[m]["findings"][i].get("security") for m, i in part),
                    "_order": (first_m, first_i),
                }
            )
    groups.sort(key=lambda g: (not g["security"], -len(g["models"]), g["_order"]))
    for group in groups:
        del group["_order"]
    return groups


def estimate_cost(usage: dict[str, int], pricing: dict[str, float] | None) -> float | None:
    if not pricing or not usage:
        return None
    return (
        usage.get("prompt_tokens", 0) * pricing["prompt"]
        + usage.get("completion_tokens", 0) * pricing["completion"]
    )


def fetch_pricing() -> dict[str, dict[str, float]] | None:
    """USD per token for each model in OpenRouter's public list (no key); None if unavailable.

    Fetched once per run, not once per model.
    """
    try:
        with urllib.request.urlopen(PRICING_URL, timeout=20) as response:
            models = json.load(response)["data"]
        prices = {}
        for m in models:
            try:
                price = m["pricing"]
                prices[m["id"]] = {
                    "prompt": float(price["prompt"]),
                    "completion": float(price["completion"]),
                }
            except (*IO_ERRORS, KeyError, TypeError):
                continue
    except (*IO_ERRORS, http.client.HTTPException, KeyError, TypeError):
        return None
    return prices


def _line(finding: dict[str, Any], attribute: bool) -> str:
    where = finding["file"] or "(no file)"
    if finding["start"]:
        where += f":{finding['start']}" + (
            f"-{finding['end']}" if finding["end"] > finding["start"] else ""
        )
    found_by = (
        " · " + ", ".join(f"`{code_span(m)}`" for m in finding["models"]) if attribute else ""
    )
    return f"- **{where}** {finding['header']}: {finding['content']}{found_by}"


_STATUS_TEXT = {"failed": "failed", "partial": "was partial", "stale": "is out of date"}


def _section(title: str, items: list[dict[str, Any]], shown: int, attribute: bool) -> list[str]:
    count = f"{len(items)}" if shown == len(items) else f"{shown} of {len(items)} shown"
    lines = [_line(f, attribute) for f in items[:shown]] if items else ["None."]
    return [f"### {title} ({count})", *lines, ""]


def _build(
    results: list[dict[str, Any]],
    sha: str,
    moved: bool,
    groups: list[dict[str, Any]],
    shown: int,
) -> str:
    models = ", ".join(f"`{code_span(r['model'])}`" for r in results)
    out = [
        MARKER,
        "## Multi-model PR review",
        "",
        f"Commit `{code_span(sha[:12])}` · {'models' if len(results) > 1 else 'model'} {models}. "
        "Advisory only.",
        "",
    ]
    usable = any(r["status"] in ("ok", "partial") for r in results)
    if not usable:
        out += [
            "> **No usable review.** No model produced a usable review, so this comment lists "
            "no findings. It is not a clean review. Comment `/review` to try again.",
            "",
        ]
    if any(r["status"] != "ok" for r in results):
        out += [
            "> **Incomplete review.** "
            + " ".join(
                f"`{code_span(r['model'])}` {_STATUS_TEXT.get(r['status'], r['status'])}: "
                f"{r['reason']}."
                for r in results
                if r["status"] != "ok"
            ),
            "",
        ]
    if moved or any(r["status"] == "stale" for r in results):
        out += [
            "> **Out of date.** The PR head moved, or could not be checked, while this review ran. "
            "Comment `/review` to review the latest commit.",
            "",
        ]
    if usable:
        chosen = groups[:shown]
        if len(results) == 1:
            out += [
                "Only one model is enabled, so its findings were not cross-checked.",
                "",
                *_section("Findings", groups, shown, attribute=False),
            ]
        else:
            # Sorted by priority, so the shown findings are a prefix of each section too.
            for title, many in (
                ("Found by more than one model", True),
                ("Found by one model", False),
            ):
                items = [g for g in groups if (len(g["models"]) > 1) == many]
                count = sum(1 for g in chosen if (len(g["models"]) > 1) == many)
                out += _section(title, items, count, attribute=True)
        if shown < len(groups):
            out += [
                f"_{len(groups) - shown} of {len(groups)} findings omitted to keep this comment "
                f"short (ordered by {ORDER}); the full list is in the `consolidated-pr-review` "
                "artifact._",
                "",
            ]
    out += ["### Run details", ""]
    for r in results:
        cost = r.get("estimated_cost")
        tokens = r["usage"]
        out.append(
            f"- `{code_span(r['model'])}`: {r['status']}, {len(r['findings'])} findings, "
            + (
                f"{tokens['prompt_tokens']} in / {tokens['completion_tokens']} out tokens, "
                if tokens
                else ""
            )
            + (f"~${cost:.4f} estimated, " if cost is not None else "cost unavailable, ")
            + (f"{r['latency']}s" if r["latency"] is not None else "latency unknown")
        )
    out += ["", "_Costs are estimates: reported tokens times OpenRouter list prices._"]
    return "\n".join(out)


def render(results: list[dict[str, Any]], sha: str, moved: bool = False) -> str:
    """The comment body, at most MAX_COMMENT characters in total.

    Findings are added in priority order while the whole body, including the omitted-findings
    notice, still fits. Omitted findings are counted in the comment, never dropped silently.
    """
    groups = dedupe(results)
    shown = 0
    while shown < len(groups) and len(_build(results, sha, moved, groups, shown + 1)) <= (
        MAX_COMMENT
    ):
        shown += 1
    # Last resort only: the fixed parts alone are far below the cap.
    return _build(results, sha, moved, groups, shown)[:MAX_COMMENT]


def run_gh(args: list[str], stdin: str | None = None) -> str:
    return subprocess.run(  # noqa: S603
        ["gh", "api", *args],  # noqa: S607
        input=stdin,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def upsert_comment(repo: str, pr: int, body: str, gh: Gh = run_gh) -> str:
    """Update the bot's marker comment, or create it. Returns "updated" or "created"."""
    # One tab-separated line per comment: id, author, whether it starts with the marker.
    rows = gh(
        [
            "--paginate",
            f"repos/{repo}/issues/{pr}/comments",
            "--jq",
            f'.[] | [.id, .user.login, (.body | startswith("{MARKER}"))] | @tsv',
        ],
        None,
    ).splitlines()
    ids = [row.split("\t")[0] for row in rows if row.split("\t")[1:] == [BOT_LOGIN, "true"]]
    payload = json.dumps({"body": body})
    if ids:
        gh(["-X", "PATCH", f"repos/{repo}/issues/comments/{ids[0]}", "--input", "-"], payload)
        return "updated"
    gh([f"repos/{repo}/issues/{pr}/comments", "--input", "-"], payload)
    return "created"


def main(argv: list[str] | None = None, gh: Gh = run_gh) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--guard-sha", required=True)
    parser.add_argument(
        "--models", required=True, help="JSON array of the enabled model IDs, in slot order"
    )
    parser.add_argument("--repo", required=True)
    parser.add_argument("--pr", type=int, required=True)
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args(argv)

    try:
        models = json.loads(args.models)
    except ValueError:
        models = None
    if not (isinstance(models, list) and models and all(isinstance(m, str) for m in models)):
        parser.error("--models must be a non-empty JSON array of model IDs")
    # Slots are numbered from 1 in the order the guard job wrote them; a slot without an
    # artifact loads as failed.
    results = [
        load_result(RESULTS_DIR, slot, model, args.guard_sha)
        for slot, model in enumerate(models, 1)
    ]
    prices = fetch_pricing() if any(r["usage"] for r in results) else None
    for r in results:
        r["estimated_cost"] = estimate_cost(r["usage"], (prices or {}).get(r["model"]))
    head = (
        None
        if not args.publish
        else gh([f"repos/{args.repo}/pulls/{args.pr}", "--jq", ".head.sha"], None).strip()
    )
    body = render(results, args.guard_sha, moved=head not in (None, args.guard_sha))
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "consolidated.md").write_text(body, encoding="utf-8")
    (OUT_DIR / "consolidated.json").write_text(
        json.dumps(
            {"sha": args.guard_sha, "results": results, "findings": dedupe(results)}, indent=2
        ),
        encoding="utf-8",
    )

    if not args.publish:
        print("Replay: nothing published.")
    else:
        print(f"Review comment {upsert_comment(args.repo, args.pr, body, gh)}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
