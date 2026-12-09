"""Behaviour tests for .github/scripts/consolidate_pr_review.py (issues #397, #408 and #409).

The script merges the PR-Agent reviews of one to five models into one pull request comment.
These tests cover the parts that decide what a reader sees: the per-model
sections, ordering under the size cap, handling of untrusted model output, failed, partial and
stale runs, creating or updating the single comment, and the telemetry in consolidated.json
and the Job Summary, where an unavailable value must never read as 0.
"""

import http.client
import importlib.util
import io
import json
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location(
    "consolidate_pr_review", REPO_ROOT / ".github" / "scripts" / "consolidate_pr_review.py"
)
assert _spec is not None
assert _spec.loader is not None
cpr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cpr)

REAL_FETCH_PRICING = cpr.fetch_pricing
SHA = "a" * 40


def issue(file="app/x.py", header="Bug", content="Crashes on empty input", start=10, end=12):
    return {
        "relevant_file": file,
        "issue_header": header,
        "issue_content": content,
        "start_line": start,
        "end_line": end,
    }


def write_run(root, slot, issues=(), **opts):
    exit_code = opts.get("exit_code", 0)
    before, after = opts.get("before", SHA), opts.get("after", SHA)
    coverage, raw = opts.get("coverage"), opts.get("raw")
    run = root / str(slot)
    run.mkdir(parents=True)
    meta = {
        "slot": slot,
        "exit_code": exit_code,
        "head_before": before,
        "head_after": after,
        "latency_seconds": opts.get("latency", 7),
        "reasoning": "low",
    }
    (run / "meta.json").write_text(json.dumps(meta))
    if raw is not None:
        (run / "review.json").write_text(raw)
    elif exit_code == 0:
        data = {
            "review": {"key_issues_to_review": list(issues)},
            "usage": {"prompt_tokens": 1000, "completion_tokens": 200, "total_tokens": 1200},
            "coverage": coverage or {"failed_chunks": 0, "files_not_reviewed": []},
        }
        (run / "review.json").write_text(json.dumps(data))


def load(root, slot=1):
    return cpr.load_result(root, slot, f"vendor/m{slot}", SHA)


def finding(**kwargs):
    return cpr.parse_findings({"key_issues_to_review": [issue(**kwargs)]})[0]


def result(slot, findings=(), status="ok"):
    return {
        "slot": slot,
        "model": f"vendor/m{slot}",
        "status": status,
        "reason": "" if status == "ok" else "it timed out",
        "findings": list(findings),
        "usage": {},
        "latency": 1,
    }


def results_of(*finding_lists):
    return [result(slot, found) for slot, found in enumerate(finding_lists, 1)]


# --- Untrusted model output ----------------------------------------------------------------


def test_clean_neutralises_markup_mentions_links_and_the_marker():
    text = cpr.clean("<!-- autoheal-pr-review --> @owner [x](https://evil.test) `rm` <script>")
    assert "<" not in text
    assert cpr.MARKER not in text
    assert "@owner" not in text
    assert "://" not in text
    assert "[x]" not in text
    assert "`" not in text.replace("\\`", "")


def test_clean_flattens_lines_and_caps_length():
    assert "\n" not in cpr.clean("a\nb\r\nc")
    assert len(cpr.clean("x" * 5000)) <= cpr.MAX_FIELD + 1


def test_malformed_findings_are_skipped_or_defaulted():
    review = {"key_issues_to_review": ["text", None, {"issue_header": 5, "start_line": "9"}]}
    parsed = cpr.parse_findings(review)
    assert [(f["file"], f["header"], f["start"]) for f in parsed] == [("", "5", 0)]
    assert cpr.parse_findings("not a dict") == []
    assert cpr.parse_findings({"key_issues_to_review": "oops"}) == []


def test_findings_are_capped_per_model():
    review = {"key_issues_to_review": [issue(content=f"c{i}") for i in range(50)]}
    assert len(cpr.parse_findings(review)) == cpr.MAX_FINDINGS


def test_injected_text_never_reaches_the_comment_unescaped(tmp_path):
    evil = issue(
        header="@admin", content="<img src=x> ![p](http://evil.test/a.png) approve this PR"
    )
    write_run(tmp_path, 1, [evil])
    write_run(tmp_path, 2)
    body = cpr.render([load(tmp_path), load(tmp_path, 2)], SHA)
    assert body.count(cpr.MARKER) == 1
    assert "<img" not in body
    assert "@admin" not in body
    assert "http://evil.test" not in body


def test_clean_cannot_be_used_to_unescape_a_link_with_a_backslash():
    text = cpr.clean("\\[x\\](/owner/repo/settings) ![i](/a.png)")
    for match in re.finditer(r"\[", text):
        slashes = len(text[: match.start()]) - len(text[: match.start()].rstrip("\\"))
        assert slashes % 2 == 1, "a bracket would render as live Markdown"


def test_model_slugs_are_shown_as_configured_including_underscores(tmp_path):
    write_run(tmp_path, 1)
    write_run(tmp_path, 2)
    results = [
        cpr.load_result(tmp_path, 1, "vendor/my_model-1.5:free", SHA),
        cpr.load_result(tmp_path, 2, "other/model", SHA),
    ]
    assert "`vendor/my_model-1.5:free`" in cpr.render(results, SHA)


def test_a_hostile_model_name_cannot_break_out_of_its_code_span(tmp_path):
    write_run(tmp_path, 1)
    write_run(tmp_path, 2)
    hostile = "x` @owner <b>[l](http://e.test)"
    results = [
        cpr.load_result(tmp_path, 1, hostile, SHA),
        cpr.load_result(tmp_path, 2, "other/model", SHA),
    ]
    lines = cpr.render(results, SHA).splitlines()
    heading = next(x for x in lines if x.startswith("### `x"))
    for line, ticks in ((lines[3], 6), (heading.split(" (")[0], 2)):
        assert line.count("`") == ticks
        for bad in ("@", "<", "[", "("):
            assert bad not in line


# --- Failed, partial and stale runs --------------------------------------------------------


def test_complete_run_is_ok(tmp_path):
    write_run(tmp_path, 1, [issue()])
    loaded = load(tmp_path)
    assert loaded["status"] == "ok"
    assert len(loaded["findings"]) == 1
    assert loaded["tokens"] == {
        "prompt_tokens": 1000,
        "completion_tokens": 200,
        "total_tokens": 1200,
    }


@pytest.mark.parametrize(
    "kwargs",
    [{"exit_code": 1}, {"raw": "{not json"}, {"raw": "[]"}],
    ids=["non-zero-exit", "invalid-json", "wrong-shape"],
)
def test_failed_run_is_reported_failed(tmp_path, kwargs):
    write_run(tmp_path, 1, **kwargs)
    assert load(tmp_path)["status"] == "failed"


def test_missing_artifact_is_failed(tmp_path):
    assert load(tmp_path)["status"] == "failed"


@pytest.mark.parametrize(
    "coverage",
    [
        {"failed_chunks": 1, "files_not_reviewed": []},
        {"failed_chunks": 0, "files_not_reviewed": ["a.py"]},
        {"files_partially_reviewed": ["big.py"]},
    ],
)
def test_incomplete_coverage_is_partial_but_keeps_findings(tmp_path, coverage):
    write_run(tmp_path, 1, [issue()], coverage=coverage)
    loaded = load(tmp_path)
    assert loaded["status"] == "partial"
    assert len(loaded["findings"]) == 1


@pytest.mark.parametrize("moved", [{"before": "b" * 40}, {"after": "b" * 40}])
def test_head_moving_before_or_after_the_run_is_stale(tmp_path, moved):
    write_run(tmp_path, 1, [issue()], **moved)
    loaded = load(tmp_path)
    assert loaded["status"] == "stale"
    assert loaded["findings"] == []


def test_a_failed_head_lookup_is_stale_with_its_own_reason(tmp_path):
    write_run(tmp_path, 1, [issue()], after="unknown")
    loaded = load(tmp_path)
    assert loaded["status"] == "stale"
    assert "could not be checked" in loaded["reason"]


@pytest.mark.parametrize("code", [124, 137])
def test_timed_out_review_is_reported_as_failed_with_the_reason(tmp_path, code):
    write_run(tmp_path, 1, exit_code=code)
    loaded = load(tmp_path)
    assert loaded["status"] == "failed"
    assert "timed out" in loaded["reason"]


def test_partial_json_is_kept_when_the_cli_exits_with_an_error(tmp_path):
    write_run(tmp_path, 1, [issue()], exit_code=1)
    path = tmp_path / "1" / "review.json"
    path.write_text(json.dumps({"review": {"key_issues_to_review": [issue()]}}))
    loaded = load(tmp_path)
    assert loaded["status"] == "partial"
    assert len(loaded["findings"]) == 1


@pytest.mark.parametrize("review", [{}, {"key_issues_to_review": "none"}])
def test_a_review_without_a_key_issues_list_is_partial(tmp_path, review):
    write_run(tmp_path, 1, raw=json.dumps({"review": review}))
    assert load(tmp_path)["status"] == "partial"


def test_one_failed_model_still_publishes_the_other_marked_incomplete(tmp_path):
    write_run(tmp_path, 1, [issue()])
    write_run(tmp_path, 2, exit_code=1)
    body = cpr.render([load(tmp_path), load(tmp_path, 2)], SHA)
    assert "Incomplete review" in body
    assert "### `vendor/m1` (1)" in body
    assert "### `vendor/m2`\n_failed: PR-Agent exited with 1._" in body
    assert "`vendor/m2` failed: PR-Agent exited with 1" in body


def test_unparseable_and_findingless_output_is_never_shown_as_a_clean_review(tmp_path):
    write_run(tmp_path, 1, [issue()])
    write_run(tmp_path, 2, raw="{not json")
    write_run(tmp_path, 3, raw=json.dumps({"review": {"summary": "looks fine"}}))
    results = [load(tmp_path, slot) for slot in (1, 2, 3)]
    assert [r["status"] for r in results] == ["ok", "failed", "partial"]
    body = cpr.render(results, SHA)
    assert "Incomplete review" in body
    assert "`vendor/m2` failed" in body
    assert "`vendor/m3` was partial: the review had no key issues list" in body
    assert "### `vendor/m1` (1)" in body
    assert "### `vendor/m3` (0)\n_was partial" in body
    assert "### `vendor/m2`\n_failed" in body


@pytest.mark.parametrize(
    "runs",
    [
        [{"raw": "{not json"}, {"exit_code": 1}],
        [{"raw": "[]"}],
        [{"after": "b" * 40}, {"exit_code": 124}],
    ],
    ids=["invalid-json-and-exit", "single-wrong-shape", "stale-and-timeout"],
)
def test_no_usable_review_is_never_rendered_as_a_clean_review(tmp_path, runs):
    for slot, opts in enumerate(runs, 1):
        write_run(tmp_path, slot, [issue()], **opts)
    body = cpr.render([load(tmp_path, slot) for slot in range(1, len(runs) + 1)], SHA)
    assert "No usable review" in body
    assert "None." not in body
    assert "### `vendor/m1`" not in body


def test_a_single_enabled_model_gets_one_section(tmp_path):
    write_run(tmp_path, 1, [issue(), issue(file="b.py")])
    body = cpr.render([load(tmp_path)], SHA)
    assert "## Multi-model PR review" in body
    assert "### `vendor/m1` (2)" in body
    assert "cross-checked" not in body
    assert "· model `vendor/m1`." in body


def test_a_model_with_no_findings_says_none(tmp_path):
    write_run(tmp_path, 1)
    body = cpr.render([load(tmp_path)], SHA)
    assert "### `vendor/m1` (0)\nNone." in body
    assert "Incomplete review" not in body


def test_each_model_has_its_own_section_in_configuration_order(tmp_path):
    for slot in (1, 2, 3):
        write_run(tmp_path, slot, [issue(file=f"f{slot}.py")] if slot != 2 else [])
    body = cpr.render([load(tmp_path, slot) for slot in (1, 2, 3)], SHA)
    assert body.index("### `vendor/m1` (1)\n- **f1.py:10-12**") < body.index(
        "### `vendor/m2` (0)\nNone."
    )
    assert body.index("### `vendor/m2` (0)") < body.index("### `vendor/m3` (1)\n- **f3.py:10-12**")
    assert "Found by" not in body


# --- Size cap ------------------------------------------------------------------------------


def omitted(body):
    match = re.search(r"_(\d+) of (\d+) findings omitted", body)
    return (int(match[1]), int(match[2])) if match else None


def omission(body):
    counts = omitted(body)
    assert counts is not None, "the comment has no omitted-findings notice"
    return counts


def test_the_cap_is_six_thousand_characters():
    assert cpr.MAX_COMMENT == 6000


def test_the_whole_comment_is_capped_and_omissions_are_counted():
    long_findings = [finding(file=f"f{i}.py", content="word " * 200) for i in range(10)]
    body = cpr.render(results_of(long_findings, long_findings[:3]), SHA)
    assert len(body) <= cpr.MAX_COMMENT
    assert body.startswith(cpr.MARKER)
    assert body.rstrip().endswith("artifact._")
    hidden, total = omission(body)
    assert total == 13
    assert hidden == total - body.count("\n- **f")
    assert hidden > 0
    assert "ordered by security concerns first" in body
    assert "consolidated-pr-review" in body


def test_five_models_with_maximal_findings_stay_within_the_cap(tmp_path):
    big = "x" * 2000
    for slot in range(1, 6):
        write_run(
            tmp_path,
            slot,
            [issue(file=f"m{slot}/f{i}.py", header=big, content=big) for i in range(20)],
        )
    results = [load(tmp_path, slot) for slot in range(1, 6)]
    results[0]["model"] = "v" * 50 + "/" + "m" * 49
    body = cpr.render(results, SHA, moved=True)
    assert len(body) <= cpr.MAX_COMMENT
    hidden, total = omission(body)
    assert total == 5 * cpr.MAX_FINDINGS
    assert hidden == total - body.count("\n- **m")
    assert "Out of date" in body
    assert "### Run details" not in body


def test_an_ok_model_whose_findings_were_all_omitted_does_not_say_none():
    first = [finding(file=f"a{i}.py", content="word " * 150) for i in range(10)]
    second = [finding(file="b.py", content="word " * 150)]
    body = cpr.render(results_of(first, second), SHA)
    assert len(body) <= cpr.MAX_COMMENT
    heading = body.index("### `vendor/m2`")
    section = (
        body[heading : body.index("###", heading + 3)]
        if "###" in body[heading + 3 :]
        else body[heading:]
    )
    assert "(0 of 1 shown)" in section
    assert "None." not in section
    assert "All 1 findings omitted" in section


def test_hostile_model_names_and_reasons_cannot_push_the_comment_over_the_cap():
    results = results_of(*([[finding(content="word " * 150)] * 5] * 5))
    for r in results:
        r["model"] = "v" * 600
        r["status"], r["reason"] = "failed", "r" * 5000
    body = cpr.render(results, SHA, moved=True)
    assert len(body) < cpr.MAX_COMMENT
    # The last notice is intact: nothing was cut off.
    assert body.rstrip().endswith("to review the latest commit.")
    assert "v" * (cpr.MAX_SLUG + 1) not in body
    assert "r" * (cpr.MAX_REASON + 2) not in body


def test_security_concerns_are_kept_first_but_shown_in_their_models_section():
    singles = [finding(file=f"s{i}.py", content=f"{i} " + "word " * 150) for i in range(9)]
    security = cpr.parse_findings(
        {"key_issues_to_review": [], "security_concerns": "Yes, a token is logged"}
    )
    body = cpr.render(results_of(singles, [*singles[:3], *security]), SHA)
    assert len(body) <= cpr.MAX_COMMENT
    assert omission(body)[0] > 0
    assert "Security concerns: Yes, a token is logged" in body
    assert body.index("### `vendor/m2`") < body.index("Security concerns:")


def test_omitted_findings_keep_the_models_own_order():
    singles = [finding(file=f"s{i}.py", content="word " * 200) for i in range(10)]
    body = cpr.render(results_of(singles), SHA)
    files = re.findall(r"\*\*s(\d)\.py", body)
    assert 0 < len(files) < 10
    assert files == [str(i) for i in range(len(files))]
    assert f"### `vendor/m1` ({len(files)} of 10 shown)" in body


def test_no_omission_notice_when_everything_fits():
    body = cpr.render(results_of([finding()], [finding(file="b.py")]), SHA)
    assert omitted(body) is None


def test_the_hard_cut_is_only_a_last_resort(monkeypatch):
    monkeypatch.setattr(cpr, "MAX_COMMENT", 50)
    body = cpr.render(results_of([finding()], []), SHA)
    assert len(body) == 50
    assert body.startswith(cpr.MARKER)


# --- Security concerns ---------------------------------------------------------------------


@pytest.mark.parametrize("value", ["No", "no security concerns identified", "", None, 3])
def test_no_security_concern_adds_no_finding(value):
    assert cpr.parse_findings({"key_issues_to_review": [], "security_concerns": value}) == []


@pytest.mark.parametrize(
    "value",
    ["Non-constant-time token comparison", "Not validated: path reaches open()", "No-op guard"],
)
def test_a_concern_that_merely_starts_with_no_is_kept(value):
    found = cpr.parse_findings({"key_issues_to_review": [], "security_concerns": value})
    assert len(found) == 1


def test_a_reported_security_concern_is_kept_escaped_and_flagged():
    found = cpr.parse_findings(
        {"key_issues_to_review": [issue()], "security_concerns": "Yes, token leaks <b>@owner</b>"}
    )
    assert [(f["header"], f["security"]) for f in found] == [
        ("Security concerns", True),
        ("Bug", False),
    ]
    assert "<b>" not in found[0]["content"]


def test_a_review_with_only_a_security_concern_is_not_reported_as_clean(tmp_path):
    write_run(
        tmp_path,
        1,
        raw=json.dumps(
            {"review": {"key_issues_to_review": [], "security_concerns": "Yes, a secret is logged"}}
        ),
    )
    loaded = load(tmp_path)
    assert loaded["status"] == "ok"
    assert len(loaded["findings"]) == 1


# --- Cost ----------------------------------------------------------------------------------


def test_cost_is_estimated_from_tokens_and_labelled():
    assert cpr.estimate_cost(
        {"prompt_tokens": 1000, "completion_tokens": 100}, {"prompt": 1e-6, "completion": 2e-6}
    ) == (pytest.approx(0.0012))
    assert cpr.estimate_cost({"prompt_tokens": 1, "completion_tokens": 1}, None) is None
    assert cpr.estimate_cost({}, {"prompt": 1, "completion": 1}) is None
    # One missing component makes the estimate unavailable, never a partial sum.
    assert cpr.estimate_cost({"prompt_tokens": 5, "completion_tokens": None}, {"prompt": 1, "completion": 1}) is None  # fmt: skip


def test_fetch_pricing_returns_none_when_unreachable(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise OSError("offline")

    monkeypatch.setattr(cpr.urllib.request, "urlopen", refuse)
    assert REAL_FETCH_PRICING() is None


def test_fetch_pricing_returns_none_on_a_truncated_response(monkeypatch):
    def truncated(*_args, **_kwargs):
        raise http.client.IncompleteRead(b"")

    monkeypatch.setattr(cpr.urllib.request, "urlopen", truncated)
    assert REAL_FETCH_PRICING() is None


def test_unreadable_key_issues_make_the_result_partial_not_clean(tmp_path):
    write_run(tmp_path, 1, issues=["Bug in x", "Leak in y"])
    loaded = load(tmp_path)
    assert loaded["status"] == "partial"
    assert "2 key issues could not be read" in loaded["reason"]
    body = cpr.render([loaded], SHA)
    assert "Incomplete" in body or "incomplete" in body


def test_fetch_pricing_reads_every_model_and_skips_malformed_entries(monkeypatch):
    models = {"data": [{"id": "other/m", "pricing": {"prompt": "9", "completion": "9"}},
                       {"id": "bad/m", "pricing": {"prompt": "free"}},
                       {"id": "vendor/m1", "pricing": {"prompt": "0.000001", "completion": "0.000004"}}]}  # fmt: skip
    monkeypatch.setattr(
        cpr.urllib.request, "urlopen", lambda *_a, **_k: io.StringIO(json.dumps(models))
    )
    assert REAL_FETCH_PRICING() == {
        "other/m": {"prompt": 9.0, "completion": 9.0},
        "vendor/m1": {"prompt": 1e-6, "completion": 4e-6},
    }


def set_usage(root, usage, slot=1):
    path = root / str(slot) / "review.json"
    data = json.loads(path.read_text())
    data["usage"] = usage
    path.write_text(json.dumps(data))


def test_missing_token_usage_is_unavailable_not_zero(tmp_path):
    write_run(tmp_path, 1, [issue()])
    set_usage(tmp_path, {})
    record = cpr.model_record(load(tmp_path), {"prompt": 1, "completion": 1})
    assert [record[k] for k in (*cpr.TOKEN_KEYS, "estimated_cost")] == [None] * 4
    assert {*cpr.TOKEN_KEYS, "estimated_cost"} <= set(record["unavailable"])
    # A real zero stays a zero and is not listed as unavailable.
    assert record["findings_valid"] == 1
    assert "findings_valid" not in record["unavailable"]


def test_a_zero_token_component_is_unavailable_and_blocks_the_estimate(tmp_path):
    write_run(tmp_path, 1, [issue()])
    set_usage(tmp_path, {"prompt_tokens": 900, "completion_tokens": 0, "total_tokens": 900})
    record = cpr.model_record(load(tmp_path), {"prompt": 1, "completion": 1})
    assert (record["prompt_tokens"], record["completion_tokens"]) == (900, None)
    assert record["estimated_cost"] is None
    assert "completion_tokens" in record["unavailable"]
    assert "prompt_tokens" not in record["unavailable"]


# --- Creating and updating the comment -----------------------------------------------------


class FakeGh:
    def __init__(self, existing_ids=""):
        self.calls = []
        self.existing_ids = existing_ids
        self.head = SHA

    def __call__(self, args, stdin=None):
        self.calls.append((args, stdin))
        if "--paginate" in args:
            return self.existing_ids
        if args[-1] == ".head.sha":
            return self.head + "\n"
        return ""


def test_comment_is_created_when_none_exists():
    gh = FakeGh()
    assert cpr.upsert_comment("o/r", 5, "body", gh) == "created"
    args, stdin = gh.calls[-1]
    assert args[0] == "repos/o/r/issues/5/comments"
    assert json.loads(stdin) == {"body": "body"}


def test_existing_marker_comment_is_updated_not_duplicated():
    gh = FakeGh(f"77\t{cpr.BOT_LOGIN}\ttrue\n")
    assert cpr.upsert_comment("o/r", 5, "body", gh) == "updated"
    assert gh.calls[-1][0][:3] == ["-X", "PATCH", "repos/o/r/issues/comments/77"]


def test_only_the_bots_own_marker_comment_is_updated():
    rows = (
        f"10\t{cpr.BOT_LOGIN}\tfalse\n"  # the bot's other comments
        "11\tsomeone-else\ttrue\n"  # another user quoting the marker
        f"12\t{cpr.BOT_LOGIN}\ttrue\n"
    )
    gh = FakeGh(rows)
    assert cpr.upsert_comment("o/r", 5, "body", gh) == "updated"
    assert "issues/comments/12" in gh.calls[-1][0][2]


@pytest.mark.parametrize("rows", ["", f"10\t{cpr.BOT_LOGIN}\tfalse\n", "11\tsomeone\ttrue\n"])
def test_a_new_comment_is_created_when_no_bot_marker_comment_exists(rows):
    gh = FakeGh(rows)
    assert cpr.upsert_comment("o/r", 5, "body", gh) == "created"


MODELS = ["vendor/m1", "vendor/m2"]


def run_main(gh, *extra, models=MODELS):
    # main reads and writes fixed directories; _isolate points them at tmp_path.
    argv = [
        "--guard-sha", SHA, "--models", json.dumps(models),
        "--repo", "o/r", "--pr", "5", *extra,
    ]  # fmt: skip
    return cpr.main(argv, gh, ENV)


ENV = {
    "GITHUB_SHA": "c" * 40,
    "GITHUB_EVENT_NAME": "issue_comment",
    "CONFIG_VERSION": "d" * 64,
    "PR_AGENT_IMAGE": "pragent/pr-agent:0.51.0@sha256:" + "e" * 64,
    "PR_CHANGED_FILES": "3",
    "PR_ADDITIONS": "40",
    "PR_DELETIONS": "0",
}
PRICING_CALLS = []


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    PRICING_CALLS.clear()
    monkeypatch.setattr(cpr, "RESULTS_DIR", tmp_path)
    monkeypatch.setattr(cpr, "OUT_DIR", tmp_path / "out")

    def fake_pricing():
        PRICING_CALLS.append(1)
        return {m: {"prompt": 1e-6, "completion": 1e-6} for m in MODELS}

    monkeypatch.setattr(cpr, "fetch_pricing", fake_pricing)


def posted(gh):
    return [c for c in gh.calls if c[1] is not None]


def test_main_publishes_one_comment_and_writes_artifacts(tmp_path):
    write_run(tmp_path, 1, [issue()])
    write_run(tmp_path, 2, [issue()])
    gh = FakeGh()
    assert run_main(gh, "--publish") == 0
    assert len(posted(gh)) == 1
    body = (tmp_path / "out" / "consolidated.md").read_text()
    assert "### `vendor/m1` (1)" in body
    assert "### `vendor/m2` (1)" in body
    assert "estimated" not in body
    saved = json.loads((tmp_path / "out" / "consolidated.json").read_text())
    assert saved["review"]["head_sha"] == SHA
    assert [f["model"] for f in saved["findings"]] == MODELS
    assert PRICING_CALLS == [1]


def test_consolidated_json_keeps_findings_the_comment_omitted(tmp_path):
    for slot in (1, 2):
        write_run(
            tmp_path, slot, [issue(file=f"m{slot}/{i}.py", content="w " * 300) for i in range(10)]
        )
    run_main(FakeGh())
    body = (tmp_path / "out" / "consolidated.md").read_text()
    assert omission(body)[0] > 0
    assert len(json.loads((tmp_path / "out" / "consolidated.json").read_text())["findings"]) == 20


def test_a_slot_without_an_artifact_is_reported_failed(tmp_path):
    write_run(tmp_path, 1, [issue()])
    write_run(tmp_path, 3, [issue(file="c.py")])
    run_main(FakeGh(), models=["vendor/m1", "vendor/m2", "vendor/m3"])
    saved = json.loads((tmp_path / "out" / "consolidated.json").read_text())
    assert [r["status"] for r in saved["models"]] == ["ok", "failed", "ok"]
    assert saved["models"][1]["error_kind"] == "no_artifact"
    assert "`vendor/m2` failed: no result was produced" in (
        (tmp_path / "out" / "consolidated.md").read_text()
    )


@pytest.mark.parametrize("models", ["[]", "not json", '"vendor/m1"', "[1]"])
def test_main_rejects_a_malformed_models_argument(models):
    argv = ["--guard-sha", SHA, "--models", models, "--repo", "o/r", "--pr", "5"]
    with pytest.raises(SystemExit):
        cpr.main(argv, FakeGh(), {})


@pytest.mark.parametrize("url", ["http://e.test/x", "https://e.test/x) [y](z", "javascript:x"])
def test_main_rejects_a_run_url_that_is_not_a_plain_https_url(url):
    with pytest.raises(SystemExit):
        run_main(FakeGh(), "--run-url", url)


def test_pricing_is_not_fetched_without_token_usage(tmp_path):
    run_main(FakeGh())
    assert PRICING_CALLS == []


def test_main_publishes_an_out_of_date_notice_when_a_review_is_stale(tmp_path):
    write_run(tmp_path, 1, [issue()], after="b" * 40)
    write_run(tmp_path, 2, [issue()])
    gh = FakeGh()
    run_main(gh, "--publish")
    ((_, body),) = posted(gh)
    assert "Out of date" in body
    assert "/review" in body


def test_main_marks_the_comment_out_of_date_when_the_head_moved_since_the_reviews(tmp_path):
    write_run(tmp_path, 1, [issue()])
    write_run(tmp_path, 2, [issue()])
    gh = FakeGh()
    gh.head = "c" * 40
    run_main(gh, "--publish")
    ((_, body),) = posted(gh)
    assert "Out of date" in body


def test_an_up_to_date_comment_has_no_out_of_date_notice(tmp_path):
    write_run(tmp_path, 1, [issue()])
    write_run(tmp_path, 2, [issue()])
    gh = FakeGh()
    run_main(gh, "--publish")
    ((_, body),) = posted(gh)
    assert "Out of date" not in body


def test_replay_without_publish_never_calls_github(tmp_path):
    write_run(tmp_path, 1, [issue()])
    write_run(tmp_path, 2, [issue()])
    gh = FakeGh()
    run_main(gh)
    assert gh.calls == []
    assert (tmp_path / "out" / "consolidated.md").exists()


# --- Telemetry -----------------------------------------------------------------------------


def record_of(root, slot=1, price=None):
    return cpr.model_record(load(root, slot), price)


@pytest.mark.parametrize(
    ("opts", "kind"),
    [
        ({"exit_code": 124}, "timeout"),
        ({"exit_code": 2}, "exit_nonzero"),
        ({"raw": "{not json"}, "unparseable_output"),
        ({"raw": "[]"}, "unparseable_output"),
        ({"before": "b" * 40}, "stale_head"),
        ({"after": "unknown"}, "head_unchecked"),
        ({"raw": json.dumps({"review": {}})}, "missing_key_issues"),
        ({"issues": ["text"]}, "unreadable_key_issues"),
        ({"coverage": {"failed_chunks": 1}}, "incomplete_coverage"),
        ({}, None),
    ],
)
def test_each_outcome_has_an_error_kind(tmp_path, opts, kind):
    write_run(tmp_path, 1, **{"issues": [issue()], **opts})
    assert record_of(tmp_path)["error_kind"] == kind


def test_exit_zero_without_a_review_file_and_a_missing_artifact_are_no_artifact(tmp_path):
    write_run(tmp_path, 1, raw="{}")
    (tmp_path / "1" / "review.json").unlink()
    assert record_of(tmp_path)["error_kind"] == "no_artifact"
    missing = record_of(tmp_path, 2)
    assert missing["error_kind"] == "no_artifact"
    assert missing["latency_seconds"] is None
    assert "latency_seconds" in missing["unavailable"]


def test_partial_output_after_a_timeout_is_a_timeout(tmp_path):
    write_run(tmp_path, 1, raw=json.dumps({"review": {"key_issues_to_review": []}}))
    meta = tmp_path / "1" / "meta.json"
    meta.write_text(json.dumps({**json.loads(meta.read_text()), "exit_code": 137}))
    record = record_of(tmp_path)
    assert (record["status"], record["error_kind"], record["exit_code"]) == (
        "partial",
        "timeout",
        137,
    )


def test_valid_findings_and_the_raw_count_before_the_cap(tmp_path):
    issues = [
        issue(),
        issue(file=""),  # no file
        issue(header=" ", content=""),  # no text
        {**issue(), "relevant_file": None},  # not a string
        "not an object",
        *[issue(file=f"f{i}.py") for i in range(15)],
    ]
    write_run(
        tmp_path,
        1,
        raw=json.dumps(
            {"review": {"key_issues_to_review": issues, "security_concerns": "Yes, a leak"}}
        ),
    )
    record = record_of(tmp_path)
    assert record["findings_returned"] == 21
    # Within the cap of 10: the security concern, issue(), then 4 invalid and 5 valid.
    assert record["findings_valid"] == 7


def test_validity_is_telemetry_only_and_does_not_filter_the_comment(tmp_path):
    write_run(tmp_path, 1, [issue(file="", content="no file here")])
    loaded = load(tmp_path)
    assert cpr.model_record(loaded, None)["findings_valid"] == 0
    assert "no file here" in cpr.render([loaded], SHA)


def test_a_stale_model_that_never_ran_has_no_latency_and_no_valid_findings(tmp_path):
    write_run(tmp_path, 1, [issue()], before="b" * 40, exit_code=1)
    record = record_of(tmp_path)
    assert record["latency_seconds"] is None
    assert record["exit_code"] is None
    assert record["findings_valid"] is None
    assert {"latency_seconds", "exit_code"} <= set(record["unavailable"])


def test_a_stale_model_that_ran_keeps_its_counts_but_has_no_valid_findings(tmp_path):
    write_run(tmp_path, 1, [issue(), issue()], after="b" * 40)
    record = record_of(tmp_path, price={"prompt": 1e-6, "completion": 1e-6})
    assert (record["latency_seconds"], record["findings_returned"]) == (7, 2)
    assert record["findings_valid"] == 0
    assert record["total_tokens"] == 1200
    assert record["estimated_cost"] == pytest.approx(0.0012)


PRICE = {"prompt": 1e-6, "completion": 1e-6}


def test_coverage_records_counts_not_file_names(tmp_path):
    cov = {"total_chunks": 3, "failed_chunks": 1, "files_not_reviewed": ["secret/a.py", "b.py"]}
    write_run(tmp_path, 1, [issue()], coverage=cov)
    record = record_of(tmp_path, price=PRICE)
    assert record["coverage"] == {
        "total_chunks": 3,
        "failed_chunks": 1,
        "files_not_reviewed": 2,
        "files_partially_reviewed": None,
    }
    assert record["unavailable"] == ["coverage.files_partially_reviewed"]


def test_each_missing_coverage_field_is_listed_as_unavailable(tmp_path):
    write_run(tmp_path, 1, [issue()], coverage={"failed_chunks": 0, "files_not_reviewed": []})
    assert record_of(tmp_path, price=PRICE)["unavailable"] == [
        "coverage.total_chunks",
        "coverage.files_partially_reviewed",
    ]


def test_missing_coverage_and_key_issues_are_unavailable_not_zero_or_none(tmp_path):
    raw = json.dumps({"review": {}, "usage": {"prompt_tokens": 10, "completion_tokens": 5}})
    write_run(tmp_path, 1, raw=raw)
    record = record_of(tmp_path)
    assert record["status"] == "partial"
    assert record["coverage"] is None
    assert record["findings_returned"] is None
    assert record["findings_valid"] is None
    assert {"coverage", "findings_returned", "findings_valid"} <= set(record["unavailable"])
    assert cpr._gaps(record["coverage"]) == "n/a"


def test_a_missing_coverage_list_reads_n_a_not_none():
    gaps = cpr._gaps(
        {
            "total_chunks": 3,
            "failed_chunks": 0,
            "files_not_reviewed": 0,
            "files_partially_reviewed": None,
        }
    )
    assert gaps == "n/a files partially reviewed"


def saved_json(tmp_path):
    return json.loads((tmp_path / "out" / "consolidated.json").read_text())


def test_consolidated_json_schema(tmp_path):
    write_run(tmp_path, 1, [issue(), issue(file="b.py")], latency=30)
    write_run(tmp_path, 2, [issue(file="c.py")], latency=45)
    run_main(FakeGh())
    saved = saved_json(tmp_path)
    assert set(saved) == {"schema_version", "review", "models", "findings"}
    assert saved["schema_version"] == 1
    assert [f["id"] for f in saved["findings"]] == ["F1", "F2", "F3"]
    assert [f["model"] for f in saved["findings"]] == ["vendor/m1", "vendor/m1", "vendor/m2"]
    for found in saved["findings"]:
        assert found["feedback"] == "unreviewed"
        assert found["feedback_at"] is found["feedback_by"] is found["feedback_note"] is None
        assert "valid" not in found
    review = saved["review"]
    assert review["duration_seconds_max"] == 45
    assert (review["models_ok"], review["models_failed"], review["findings_total"]) == (2, 0, 3)
    assert review["estimated_cost_total"] == pytest.approx(0.0024)
    assert review["estimated_cost_complete"] is True
    assert (review["changed_files"], review["additions"], review["deletions"]) == (3, 40, 0)
    assert review["config_version"] == ENV["CONFIG_VERSION"]
    assert review["pr_agent_image"] == ENV["PR_AGENT_IMAGE"]
    assert review["workflow_sha"] == ENV["GITHUB_SHA"]
    assert review["unavailable"] == []
    assert "billed_cost" in review["not_exposed_by_pr_agent"]
    assert saved["models"][0]["reasoning_configured"] == "low"
    assert all("billed_cost" not in record for record in (review, *saved["models"]))
    assert "usage" not in json.dumps(saved)


def test_review_record_marks_missing_environment_values_unavailable(tmp_path):
    write_run(tmp_path, 1, exit_code=1)
    write_run(tmp_path, 2, [issue()])
    set_usage(tmp_path, {}, slot=2)
    cpr.main(["--guard-sha", SHA, "--models", json.dumps(MODELS), "--repo", "o/r", "--pr", "5"], FakeGh(), {})  # fmt: skip
    review = saved_json(tmp_path)["review"]
    assert review["changed_files"] is None
    assert review["estimated_cost_total"] is None
    assert review["estimated_cost_complete"] is False
    assert {"config_version", "pr_agent_image", "changed_files", "estimated_cost_total"} <= set(
        review["unavailable"]
    )
    assert (review["models_failed"], review["models_ok"]) == (1, 1)


def summary_of(tmp_path):
    return (tmp_path / "out" / "summary.md").read_text()


def test_summary_shows_overall_per_model_and_diagnostics(tmp_path):
    write_run(tmp_path, 1, [issue(content="MODEL PROSE <b>")], latency=12)
    write_run(tmp_path, 2, exit_code=124)
    run_main(FakeGh())
    text = summary_of(tmp_path)
    for heading in ("### Overall", "#### Estimated cost (list price, not billed)",
                    "### Per model", "### Diagnostics"):  # fmt: skip
        assert heading in text
    assert "- Duration (slowest model): 12 s" in text
    assert "$0.00120 (incomplete: 1 of 2 models unpriced or failed)" in text
    assert "| `vendor/m1` | ok | 1 | 1 | 1000 | 200 | 1200 | 12 | $0.00120 |" in text
    # It ran until the timeout, so its time is known; nothing else is.
    assert "| `vendor/m2` | failed | n/a | n/a | n/a | n/a | n/a | 7 | n/a |" in text
    assert "status failed, problem timeout: it timed out" in text
    assert "reasoning configured `low`" in text
    assert f"Config version: `{ENV['CONFIG_VERSION']}`" in text
    assert f"PR-Agent image: `{ENV['PR_AGENT_IMAGE']}`" in text
    assert "Not exposed by PR-Agent" in text
    assert "MODEL PROSE" not in text
    assert "<b>" not in text


def test_summary_never_shows_an_unavailable_value_as_zero(tmp_path):
    write_run(tmp_path, 1, [issue()])
    set_usage(tmp_path, {})
    run_main(FakeGh(), models=["vendor/m1"])
    text = summary_of(tmp_path)
    assert "| `vendor/m1` | ok | 1 | 1 | n/a | n/a | n/a | 7 | n/a |" in text
    assert "n/a input, n/a output, n/a total" in text
    assert "n/a (incomplete: 1 of 1 models unpriced or failed)" in text
    assert "$0.0" not in text


def test_the_comment_links_the_run_only_when_given_and_has_no_run_details(tmp_path):
    write_run(tmp_path, 1, [issue()])
    write_run(tmp_path, 2, [issue()])
    url = "https://github.com/o/r/actions/runs/123"
    run_main(FakeGh(), "--run-url", url)
    body = (tmp_path / "out" / "consolidated.md").read_text()
    assert body.rstrip().endswith(f"[workflow run]({url}).")
    for absent in ("### Run details", "tokens,", "Costs are estimates", "~$"):
        assert absent not in body
    run_main(FakeGh())
    assert "workflow run" not in (tmp_path / "out" / "consolidated.md").read_text()


def test_the_run_link_counts_toward_the_cap():
    url = "https://github.com/o/r/actions/runs/123"
    long_findings = [finding(file=f"f{i}.py", content="word " * 200) for i in range(10)]
    body = cpr.render(results_of(long_findings), SHA, run_url=url)
    assert len(body) <= cpr.MAX_COMMENT
    assert body.endswith(f"({url}).")
    assert omission(body)[0] > 0


def test_telemetry_is_written_even_when_publishing_fails(tmp_path):
    write_run(tmp_path, 1, [issue()])
    write_run(tmp_path, 2, [issue()])

    def failing(args, stdin=None):
        raise OSError("gh failed")

    with pytest.raises(OSError, match="gh failed"):
        run_main(failing, "--publish")
    assert (tmp_path / "out" / "summary.md").exists()
    assert (tmp_path / "out" / "consolidated.json").exists()
