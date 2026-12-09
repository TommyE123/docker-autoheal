#!/usr/bin/env python3
"""Merge the PR-Agent reviews of up to five models into one PR comment (issues #397, #408, #409).

Used by .github/workflows/pr-agent.yml. Each model job leaves a directory named after its
matrix slot (1, 2, ...) holding review.json (PR-Agent's --json-output), review.md (its
unpublished Markdown) and meta.json (written by the workflow: exit code, latency, configured
reasoning and the PR head SHA seen before and after the run). This script reads those
directories, lists each model's findings in its own section, and writes consolidated.md (the
comment), consolidated.json (telemetry, schema in docs/developer/pr-review.md) and summary.md
(the Job Summary). With --publish it creates or
updates the single marker comment on the pull request.

Telemetry never invents a value: anything PR-Agent or the workflow did not report is null and its
field name is listed in "unavailable", so it cannot be mistaken for a real 0.

Everything the models wrote is untrusted: it is escaped before it reaches the comment.
"""

import argparse
import html
import http.client
import json
import os
import re
import subprocess
import sys
import urllib.request
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

MARKER = "<!-- autoheal-pr-review -->"
BOT_LOGIN = "github-actions[bot]"
# coreutils `timeout`: 124 after SIGTERM, 137 when --kill-after had to SIGKILL the run
TIMEOUT_EXIT_CODES = (124, 137)
MAX_FINDINGS = 10  # per model; PR-Agent is configured for 5
MAX_FIELD = 600
# A model slug is at most 100 characters (review_models.MAX_ID); this bounds a hostile value so the
# fixed parts of the comment stay far below MAX_COMMENT.
MAX_SLUG = 100
MAX_REASON = 200
# The whole comment, marker and notices included. Deliberately far below GitHub's 65536, so
# the comment stays readable; consolidated.json keeps every finding.
MAX_COMMENT = 6000
# Fixed locations, relative to the workflow's working directory: no path comes from an argument.
RESULTS_DIR = Path("results")
OUT_DIR = Path("consolidated")
PRICING_URL = "https://openrouter.ai/api/v1/models"
ORDER = (
    "security concerns first, then the model order in REVIEW_MODELS, then each model's own order"
)

# A tuple, not `except A, B`: the py315 formatter rewrites the latter into syntax that
# the runner's older Python rejects.
IO_ERRORS = (OSError, ValueError)
Gh = Callable[[list[str], str | None], str]
Env = Mapping[str, str]

SCHEMA_VERSION = 1
TOKEN_KEYS = ("prompt_tokens", "completion_tokens", "total_tokens")
COVERAGE_LISTS = ("files_not_reviewed", "files_partially_reviewed")
STATUSES = ("ok", "partial", "failed", "stale")
# Per-model fields that are null, and listed in "unavailable", when nothing reported them.
MODEL_OPTIONAL = (
    "reasoning_configured",
    "exit_code",
    "latency_seconds",
    "findings_returned",
    "findings_valid",
    *TOKEN_KEYS,
    "estimated_cost",
    "coverage",
)
# Not in PR-Agent's output files, so never recorded per model (see docs/developer/pr-review.md).
NOT_EXPOSED = (
    "provider",
    "retries",
    "finish_reason",
    "reasoning_tokens",
    "effective_reasoning",
    "billed_cost",
)
# Review-level fields read from the workflow's environment.
PR_SIZE_ENV = {
    "changed_files": "PR_CHANGED_FILES",
    "additions": "PR_ADDITIONS",
    "deletions": "PR_DELETIONS",
}
RUN_URL = re.compile(r"https://[A-Za-z0-9.-]+/[A-Za-z0-9._/-]+")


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
    return re.sub(r"[^A-Za-z0-9._:/-]", "?", str(value))[:MAX_SLUG]


def _int(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _count(value: object) -> int | None:
    """A non-negative integer as reported, or None (unavailable)."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _concern(review: object) -> str | None:
    """PR-Agent reports security concerns outside the key issues; "No" means none."""
    concern = review.get("security_concerns") if isinstance(review, dict) else None
    if (
        isinstance(concern, str)
        and concern.strip()
        and not re.match(r"no\b(?!-)", concern.strip(), re.IGNORECASE)
    ):
        return concern
    return None


def _has_text(issue: dict[str, Any], *keys: str) -> bool:
    return any(isinstance(issue.get(k), str) and clean(issue[k]) for k in keys)


def parse_findings(review: object) -> list[dict[str, Any]]:
    """Findings within MAX_FINDINGS. "valid" marks a structurally usable one (telemetry only)."""
    issues = review.get("key_issues_to_review") if isinstance(review, dict) else None
    findings = []
    concern = _concern(review)
    if concern is not None:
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
                "valid": True,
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
                "valid": _has_text(issue, "relevant_file")
                and _has_text(issue, "issue_header", "issue_content"),
            }
        )
    return findings


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except IO_ERRORS:
        return None


def _tokens(usage: object) -> dict[str, int | None]:
    # PR-Agent sums usage over its calls and writes 0 for a component nothing reported, so a 0
    # is ambiguous and recorded as unavailable.
    usage = usage if isinstance(usage, dict) else {}
    return {k: _int(usage.get(k)) or None for k in TOKEN_KEYS}


def _coverage(data: dict[str, Any]) -> dict[str, int | None] | None:
    """Chunk counts and the number (not the names) of files not or partially reviewed.

    None when PR-Agent reported no coverage block, so it reads as unavailable, not as no gaps.
    """
    raw = data.get("coverage")
    if not isinstance(raw, dict):
        return None
    out = {k: _count(raw.get(k)) for k in ("total_chunks", "failed_chunks")}
    out.update({k: len(raw[k]) if isinstance(raw.get(k), list) else None for k in COVERAGE_LISTS})
    return out


def _returned(review: dict[str, Any]) -> int | None:
    """Findings the model returned, before the MAX_FINDINGS cap and any validation.

    None when the key-issues list is missing: the count is then unknown, not zero.
    """
    issues = review.get("key_issues_to_review")
    if not isinstance(issues, list):
        return None
    return len(issues) + (_concern(review) is not None)


def _stale(meta: dict[str, Any]) -> dict[str, str]:
    if "unknown" in (meta.get("head_before"), meta.get("head_after")):
        return {
            "status": "stale",
            "reason": "the PR head could not be checked after the review",
            "error_kind": "head_unchecked",
        }
    return {
        "status": "stale",
        "reason": "the PR head moved during the review",
        "error_kind": "stale_head",
    }


def _failure(code: object, present: bool) -> dict[str, str]:
    if code in TIMEOUT_EXIT_CODES:
        return {"reason": "it timed out", "error_kind": "timeout"}
    if present:
        return {"reason": "its review.json could not be parsed", "error_kind": "unparseable_output"}
    kind = "no_artifact" if code == 0 else "exit_nonzero"
    return {"reason": f"PR-Agent exited with {code}", "error_kind": kind}


def _partial(code: object, data: dict[str, Any]) -> dict[str, str]:
    """Why a usable review is only partial, or {} when it is complete."""
    issues = data["review"].get("key_issues_to_review")
    coverage = data.get("coverage") if isinstance(data.get("coverage"), dict) else {}
    if code != 0:
        # PR-Agent can write review.json for a degraded review (some chunks failed) and still
        # exit non-zero, so a usable file wins over the exit code.
        kind = "timeout" if code in TIMEOUT_EXIT_CODES else "exit_nonzero"
        return {"reason": f"PR-Agent exited with {code} after partial output", "error_kind": kind}
    if not isinstance(issues, list):
        # Unusable output must not read as "no problems found".
        return {"reason": "the review had no key issues list", "error_kind": "missing_key_issues"}
    if unreadable := sum(not isinstance(i, dict) for i in issues):
        # Entries that are not objects are dropped by parse_findings; say so rather than
        # presenting a review whose findings were all unreadable as clean.
        return {
            "reason": f"{unreadable} key issues could not be read",
            "error_kind": "unreadable_key_issues",
        }
    if any(coverage.get(k) for k in ("failed_chunks", *COVERAGE_LISTS)):
        return {"reason": "some of the diff was not reviewed", "error_kind": "incomplete_coverage"}
    return {}


def load_result(results_dir: Path, slot: int, model: str, guard_sha: str) -> dict[str, Any]:
    """Status is ok, partial, failed or stale; only ok and partial carry findings."""
    run_dir = results_dir / str(slot)
    result: dict[str, Any] = {
        "slot": slot,
        "model": model,
        "status": "failed",
        "reason": "no result was produced",
        "error_kind": "no_artifact",
        "findings": [],
        "tokens": dict.fromkeys(TOKEN_KEYS),
        "returned": None,
        "coverage": None,
        "latency": None,
        "exit_code": None,
        "reasoning": None,
    }
    meta = _read_json(run_dir / "meta.json")
    if not isinstance(meta, dict):
        return result
    # The workflow skips PR-Agent when the head already moved before the run.
    ran = meta.get("head_before") == guard_sha
    code = meta.get("exit_code")
    reasoning = meta.get("reasoning")
    result.update(
        latency=_count(meta.get("latency_seconds")) if ran else None,
        exit_code=_count(code) if ran else None,
        reasoning=reasoning if isinstance(reasoning, str) else None,
    )
    data = _read_json(run_dir / "review.json")
    usable = isinstance(data, dict) and isinstance(data.get("review"), dict)
    if usable:
        result.update(
            tokens=_tokens(data.get("usage")),
            returned=_returned(data["review"]),
            coverage=_coverage(data),
        )
    if not ran or meta.get("head_after") != guard_sha:
        return {**result, **_stale(meta)}
    if not usable:
        return {**result, **_failure(code, (run_dir / "review.json").is_file())}
    result.update(status="ok", reason="", error_kind=None, findings=parse_findings(data["review"]))
    if partial := _partial(code, data):
        result.update(status="partial", **partial)
    return result


def _priceable(tokens: dict[str, int | None]) -> bool:
    return all(tokens.get(k) is not None for k in ("prompt_tokens", "completion_tokens"))


def estimate_cost(tokens: dict[str, int | None], pricing: dict[str, float] | None) -> float | None:
    """List price times tokens, unrounded; None unless both token counts and a price exist."""
    prompt, completion = tokens.get("prompt_tokens"), tokens.get("completion_tokens")
    if not pricing or prompt is None or completion is None:
        return None
    return prompt * pricing["prompt"] + completion * pricing["completion"]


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


def _line(finding: dict[str, Any]) -> str:
    where = finding["file"] or "(no file)"
    if finding["start"]:
        where += f":{finding['start']}" + (
            f"-{finding['end']}" if finding["end"] > finding["start"] else ""
        )
    return f"- **{where}** {finding['header']}: {finding['content']}"


_STATUS_TEXT = {"failed": "failed", "partial": "was partial", "stale": "is out of date"}


def _section(r: dict[str, Any], shown: set[tuple[int, int]], index: int) -> list[str]:
    total = len(r["findings"])
    chosen = [f for i, f in enumerate(r["findings"]) if (index, i) in shown]
    count = f"{total}" if len(chosen) == total else f"{len(chosen)} of {total} shown"
    out = [
        f"### `{code_span(r['model'])}` ({count})"
        if r["status"] in ("ok", "partial")
        else f"### `{code_span(r['model'])}`"
    ]
    if r["status"] != "ok":
        reason = clean(r["reason"], MAX_REASON)
        out.append(f"_{_STATUS_TEXT.get(r['status'], r['status'])}: {reason}._")
    if r["status"] in ("ok", "partial"):
        if chosen:
            out += [_line(f) for f in chosen]
        elif total:
            # Omitted, not absent: "None." here would read as a clean review.
            out.append(f"_All {total} findings omitted; see the note below._")
        elif r["status"] == "ok":
            out.append("None.")
    return [*out, ""]


def _build(
    results: list[dict[str, Any]], sha: str, moved: bool, shown: set[tuple[int, int]], total: int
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
                f"{clean(r['reason'], MAX_REASON)}."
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
        for index, r in enumerate(results):
            out += _section(r, shown, index)
        if len(shown) < total:
            out += [
                f"_{total - len(shown)} of {total} findings omitted to keep this comment "
                f"short (ordered by {ORDER}); the full list is in the `consolidated-pr-review` "
                "artifact._",
                "",
            ]
    return "\n".join(out)


def render(
    results: list[dict[str, Any]], sha: str, moved: bool = False, run_url: str | None = None
) -> str:
    """The comment body, at most MAX_COMMENT characters in total.

    Findings are chosen in priority order while the whole body, including the omitted-findings
    notice, still fits, but each is shown in its model's section in the model's own order.
    Omitted findings are counted in the comment, never dropped silently.
    """
    # Timing, tokens and estimated cost stay out of the comment, in the run's Job Summary.
    link = (
        f"\nPer-model timing, tokens and estimated cost: [workflow run]({run_url})."
        if run_url
        else ""
    )
    keys = [(m, i) for m, r in enumerate(results) for i in range(len(r["findings"]))]
    keys.sort(key=lambda k: (not results[k[0]]["findings"][k[1]]["security"], k))
    shown: set[tuple[int, int]] = set()
    for key in keys:
        if len(_build(results, sha, moved, shown | {key}, len(keys)) + link) > MAX_COMMENT:
            break
        shown.add(key)
    # Last resort only: the fixed parts alone are far below the cap.
    return (_build(results, sha, moved, shown, len(keys)) + link)[:MAX_COMMENT]


# --- Telemetry -----------------------------------------------------------------------------


def model_record(r: dict[str, Any], price: dict[str, float] | None) -> dict[str, Any]:
    """One model invocation. Stale runs keep their counts but contribute no valid findings."""
    record = {
        "slot": r["slot"],
        "model": r["model"],
        "reasoning_configured": r["reasoning"],
        "status": r["status"],
        "reason": r["reason"],
        "error_kind": r["error_kind"],
        "exit_code": r["exit_code"],
        "latency_seconds": r["latency"],
        "findings_returned": r["returned"],
        "findings_valid": None if r["returned"] is None else sum(f["valid"] for f in r["findings"]),
        **r["tokens"],
        "estimated_cost": estimate_cost(r["tokens"], price),
        "coverage": r["coverage"],
    }
    record["unavailable"] = [k for k in MODEL_OPTIONAL if record[k] is None]
    # A coverage block with some fields missing lists those fields, not the whole block.
    coverage = record["coverage"] or {}
    record["unavailable"] += [f"coverage.{k}" for k, v in coverage.items() if v is None]
    return record


def _env_count(env: Env, name: str) -> int | None:
    value = env.get(name, "")
    return int(value) if value.isdigit() else None


def review_record(
    args: argparse.Namespace, env: Env, models: list[dict[str, Any]], findings_total: int
) -> dict[str, Any]:
    latencies = [m["latency_seconds"] for m in models if m["latency_seconds"] is not None]
    costs = [m["estimated_cost"] for m in models if m["estimated_cost"] is not None]
    record = {
        "repo": args.repo,
        "pr": args.pr,
        "head_sha": args.guard_sha,
        "workflow_sha": env.get("GITHUB_SHA") or None,
        "trigger": env.get("GITHUB_EVENT_NAME") or None,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        **{key: _env_count(env, name) for key, name in PR_SIZE_ENV.items()},
        # Models run in parallel, so the slowest one is the review's duration.
        "duration_seconds_max": max(latencies, default=None),
        **{f"models_{s}": sum(m["status"] == s for m in models) for s in STATUSES},
        "findings_total": findings_total,
        "estimated_cost_total": sum(costs) if costs else None,
        "estimated_cost_complete": len(costs) == len(models),
        "config_version": env.get("CONFIG_VERSION") or None,
        "pr_agent_image": env.get("PR_AGENT_IMAGE") or None,
        "not_exposed_by_pr_agent": list(NOT_EXPOSED),
    }
    record["unavailable"] = [k for k, v in record.items() if v is None]
    return record


def flat_findings(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every finding with its model. IDs are unique in this record only, not across runs."""
    found = [(r["model"], f) for r in results for f in r["findings"]]
    return [
        {
            "id": f"F{n}",
            "model": model,
            **{k: f[k] for k in ("file", "start", "end", "header", "content", "security")},
            # Reserved for later human feedback; never set by this script.
            "feedback": "unreviewed",
            "feedback_at": None,
            "feedback_by": None,
            "feedback_note": None,
        }
        for n, (model, f) in enumerate(found, 1)
    ]


# --- Job Summary: only validated slugs (code_span) and text generated here, never model prose.


def _na(value: object, fmt: str = "{}") -> str:
    return "n/a" if value is None else fmt.format(value)


def _code(value: object) -> str:
    return "n/a" if value is None else f"`{re.sub(r'[^A-Za-z0-9._:/@+-]', '?', str(value))[:200]}`"


def _token_total(models: list[dict[str, Any]], key: str) -> int | None:
    values = [m[key] for m in models if m[key] is not None]
    return sum(values) if values else None


def _overall(review: dict[str, Any], models: list[dict[str, Any]]) -> list[str]:
    counts = ", ".join(f"{review[f'models_{s}']} {s}" for s in STATUSES)
    tokens = [_na(_token_total(models, k)) for k in TOKEN_KEYS]
    missing = sum(m["estimated_cost"] is None for m in models)
    cost = _na(review["estimated_cost_total"], "${:.5f}")
    if missing:
        cost += f" (incomplete: {missing} of {len(models)} models unpriced or failed)"
    return [
        "### Overall",
        "",
        f"- Duration (slowest model): {_na(review['duration_seconds_max'], '{} s')}",
        f"- Findings: {review['findings_total']}",
        f"- Models: {counts}",
        f"- Tokens, across models that reported them: {tokens[0]} input, {tokens[1]} output, "
        f"{tokens[2]} total",
        "",
        "#### Estimated cost (list price, not billed)",
        "",
        cost,
        "",
    ]


def _model_table(models: list[dict[str, Any]]) -> list[str]:
    out = [
        "### Per model",
        "",
        "| Model | Status | Findings returned | Valid | Input tokens | Output tokens "
        "| Total tokens | Time (s) | Estimated cost |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for m in models:
        cells = [
            code_span(m["model"]),
            m["status"],
            *(_na(m[k]) for k in ("findings_returned", "findings_valid", *TOKEN_KEYS)),
            _na(m["latency_seconds"]),
            _na(m["estimated_cost"], "${:.5f}"),
        ]
        out.append(f"| `{cells[0]}` | " + " | ".join(cells[1:]) + " |")
    return [*out, ""]


def _gaps(coverage: dict[str, int | None] | None) -> str:
    if coverage is None:
        return "n/a"
    gaps = [
        f"{'n/a' if v is None else v} {k.replace('_', ' ')}"
        for k, v in coverage.items()
        if k != "total_chunks" and v != 0
    ]
    return ", ".join(gaps) or "none"


def _diagnostics(review: dict[str, Any], models: list[dict[str, Any]]) -> list[str]:
    out = [
        "### Diagnostics",
        "",
        f"- Head SHA: {_code(review['head_sha'])}",
        f"- Workflow SHA: {_code(review['workflow_sha'])}",
        f"- Config version: {_code(review['config_version'])}",
        f"- PR-Agent image: {_code(review['pr_agent_image'])}",
    ]
    for m in models:
        problem = (
            f"{_na(m['error_kind'])}: {clean(m['reason'], MAX_REASON)}" if m["reason"] else "none"
        )
        out.append(
            f"- `{code_span(m['model'])}`: reasoning configured {_code(m['reasoning_configured'])}, "
            f"status {m['status']}, problem {problem}, coverage gaps {_gaps(m['coverage'])}, "
            f"unavailable: {', '.join(m['unavailable']) or 'none'}"
        )
    exposed = ", ".join(k.replace("_", " ") for k in NOT_EXPOSED)
    return [*out, f"- Not exposed by PR-Agent, so never recorded: {exposed}", ""]


def summary(review: dict[str, Any], models: list[dict[str, Any]]) -> str:
    return "\n".join(
        [
            "## Multi-model PR review telemetry",
            "",
            *_overall(review, models),
            *_model_table(models),
            *_diagnostics(review, models),
        ]
    )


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


def main(argv: list[str] | None = None, gh: Gh = run_gh, env: Env | None = None) -> int:
    env = os.environ if env is None else env
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--guard-sha", required=True)
    parser.add_argument(
        "--models", required=True, help="JSON array of the enabled model IDs, in slot order"
    )
    parser.add_argument("--repo", required=True)
    parser.add_argument("--pr", type=int, required=True)
    parser.add_argument("--publish", action="store_true")
    parser.add_argument("--run-url", help="Workflow run linked from the comment")
    args = parser.parse_args(argv)

    try:
        models = json.loads(args.models)
    except ValueError:
        models = None
    if not (isinstance(models, list) and models and all(isinstance(m, str) for m in models)):
        parser.error("--models must be a non-empty JSON array of model IDs")
    if args.run_url and not RUN_URL.fullmatch(args.run_url):
        parser.error("--run-url must be a plain https URL")
    # Slots are numbered from 1 in the order the guard job wrote them; a slot without an
    # artifact loads as failed.
    results = [
        load_result(RESULTS_DIR, slot, model, args.guard_sha)
        for slot, model in enumerate(models, 1)
    ]
    prices = fetch_pricing() if any(_priceable(r["tokens"]) for r in results) else None
    records = [model_record(r, (prices or {}).get(r["model"])) for r in results]
    findings = flat_findings(results)
    review = review_record(args, env, records, len(findings))
    # Telemetry is written before any GitHub call, so a failed publish still leaves it.
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "consolidated.json").write_text(
        json.dumps(
            {
                "schema_version": SCHEMA_VERSION,
                "review": review,
                "models": records,
                "findings": findings,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (OUT_DIR / "summary.md").write_text(summary(review, records), encoding="utf-8")
    head = (
        None
        if not args.publish
        else gh([f"repos/{args.repo}/pulls/{args.pr}", "--jq", ".head.sha"], None).strip()
    )
    body = render(
        results, args.guard_sha, moved=head not in (None, args.guard_sha), run_url=args.run_url
    )
    (OUT_DIR / "consolidated.md").write_text(body, encoding="utf-8")

    if not args.publish:
        print("Replay: nothing published.")
    else:
        print(f"Review comment {upsert_comment(args.repo, args.pr, body, gh)}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
