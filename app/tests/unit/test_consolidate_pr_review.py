"""Behaviour tests for .github/scripts/consolidate_pr_review.py (issue #397).

The script merges two PR-Agent reviews into one pull request comment. These tests cover the
parts that decide what a reader sees: de-duplication, handling of untrusted model output,
failed, partial and stale runs, and creating or updating the single comment.
"""

import importlib.util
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


def write_run(root, role, issues=(), **opts):
    exit_code = opts.get("exit_code", 0)
    before, after = opts.get("before", SHA), opts.get("after", SHA)
    coverage, raw = opts.get("coverage"), opts.get("raw")
    run = root / f"pr-review-{role}"
    run.mkdir(parents=True)
    meta = {
        "exit_code": exit_code,
        "head_before": before,
        "head_after": after,
        "latency_seconds": 7,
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


def load(root, role="primary"):
    return cpr.load_result(root, role, f"vendor/{role}", SHA)


def finding(**kwargs):
    return cpr.parse_findings({"key_issues_to_review": [issue(**kwargs)]})[0]


# --- Deduplication -------------------------------------------------------------------------


def test_same_file_overlapping_lines_and_similar_text_are_shared():
    primary = [finding(content="Crashes on empty input", start=10, end=12)]
    secondary = [finding(content="Crashes on empty input!", start=11, end=14)]
    shared, only_p, only_s = cpr.dedupe(primary, secondary)
    assert (len(shared), only_p, only_s) == (1, [], [])


@pytest.mark.parametrize(
    "other",
    [
        {"file": "app/y.py"},
        {"start": 40, "end": 42},
        {"content": "Leaks the database connection when the request times out"},
    ],
    ids=["other-file", "other-lines", "other-text"],
)
def test_findings_that_differ_stay_unique_with_attribution(other):
    shared, only_p, only_s = cpr.dedupe([finding()], [finding(**other)])
    assert (shared, len(only_p), len(only_s)) == ([], 1, 1)


def test_ambiguous_match_is_not_merged():
    primary = [finding(start=10, end=20)]
    secondary = [finding(start=10, end=11), finding(start=15, end=16)]
    shared, only_p, only_s = cpr.dedupe(primary, secondary)
    assert (shared, len(only_p), len(only_s)) == ([], 1, 2)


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
    write_run(tmp_path, "primary", [evil])
    write_run(tmp_path, "secondary")
    body = cpr.render([load(tmp_path), load(tmp_path, "secondary")], SHA)
    assert body.count(cpr.MARKER) == 1
    assert "<img" not in body
    assert "@admin" not in body
    assert "http://evil.test" not in body


# --- Failed, partial and stale runs --------------------------------------------------------


def test_complete_run_is_ok(tmp_path):
    write_run(tmp_path, "primary", [issue()])
    result = load(tmp_path)
    assert result["status"] == "ok"
    assert len(result["findings"]) == 1
    assert result["usage"] == {"prompt_tokens": 1000, "completion_tokens": 200}


@pytest.mark.parametrize(
    "kwargs",
    [{"exit_code": 1}, {"raw": "{not json"}, {"raw": "[]"}],
    ids=["non-zero-exit", "invalid-json", "wrong-shape"],
)
def test_failed_run_is_reported_failed(tmp_path, kwargs):
    write_run(tmp_path, "primary", **kwargs)
    assert load(tmp_path)["status"] == "failed"


def test_missing_artifact_is_failed(tmp_path):
    assert load(tmp_path)["status"] == "failed"


@pytest.mark.parametrize(
    "coverage",
    [
        {"failed_chunks": 1, "files_not_reviewed": []},
        {"failed_chunks": 0, "files_not_reviewed": ["a.py"]},
    ],
)
def test_incomplete_coverage_is_partial_but_keeps_findings(tmp_path, coverage):
    write_run(tmp_path, "primary", [issue()], coverage=coverage)
    result = load(tmp_path)
    assert result["status"] == "partial"
    assert len(result["findings"]) == 1


@pytest.mark.parametrize("moved", [{"before": "b" * 40}, {"after": "b" * 40}])
def test_head_moving_before_or_after_the_run_is_stale(tmp_path, moved):
    write_run(tmp_path, "primary", [issue()], **moved)
    result = load(tmp_path)
    assert result["status"] == "stale"
    assert result["findings"] == []


def test_one_failed_model_still_publishes_the_other_marked_incomplete(tmp_path):
    write_run(tmp_path, "primary", [issue()])
    write_run(tmp_path, "secondary", exit_code=1)
    body = cpr.render([load(tmp_path), load(tmp_path, "secondary")], SHA)
    assert "Incomplete review" in body
    assert "Primary only (1)" in body
    assert "secondary review failed" in body


# --- Cost ----------------------------------------------------------------------------------


def test_cost_is_estimated_from_tokens_and_labelled():
    assert cpr.estimate_cost(
        {"prompt_tokens": 1000, "completion_tokens": 100}, {"prompt": 1e-6, "completion": 2e-6}
    ) == (pytest.approx(0.0012))
    assert cpr.estimate_cost({"prompt_tokens": 1}, None) is None
    assert cpr.estimate_cost({}, {"prompt": 1, "completion": 1}) is None


def test_fetch_pricing_returns_none_when_unreachable(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise OSError("offline")

    monkeypatch.setattr(cpr.urllib.request, "urlopen", refuse)
    assert REAL_FETCH_PRICING("vendor/primary") is None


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


def run_main(tmp_path, gh, *extra):
    # main reads and writes fixed directories; point them at the test's temporary directory.
    argv = [
        "--guard-sha", SHA,
        "--primary-model", "vendor/primary", "--secondary-model", "vendor/secondary",
        "--repo", "o/r", "--pr", "5", *extra,
    ]  # fmt: skip
    return cpr.main(argv, gh)


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.setattr(cpr, "RESULTS_DIR", tmp_path)
    monkeypatch.setattr(cpr, "OUT_DIR", tmp_path / "out")
    monkeypatch.setattr(cpr, "fetch_pricing", lambda _model: {"prompt": 1e-6, "completion": 1e-6})


def posted(gh):
    return [c for c in gh.calls if c[1] is not None]


def test_main_publishes_one_comment_and_writes_artifacts(tmp_path):
    write_run(tmp_path, "primary", [issue()])
    write_run(tmp_path, "secondary", [issue()])
    gh = FakeGh()
    assert run_main(tmp_path, gh, "--publish") == 0
    assert len(posted(gh)) == 1
    body = (tmp_path / "out" / "consolidated.md").read_text()
    assert "Found by both models (1)" in body
    assert "estimated" in body
    assert json.loads((tmp_path / "out" / "consolidated.json").read_text())["sha"] == SHA


def test_main_publishes_an_out_of_date_notice_when_a_review_is_stale(tmp_path):
    write_run(tmp_path, "primary", [issue()], after="b" * 40)
    write_run(tmp_path, "secondary", [issue()])
    gh = FakeGh()
    run_main(tmp_path, gh, "--publish")
    ((_, body),) = posted(gh)
    assert "Out of date" in body
    assert "/review" in body


def test_main_marks_the_comment_out_of_date_when_the_head_moved_since_the_reviews(tmp_path):
    write_run(tmp_path, "primary", [issue()])
    write_run(tmp_path, "secondary", [issue()])
    gh = FakeGh()
    gh.head = "c" * 40
    run_main(tmp_path, gh, "--publish")
    ((_, body),) = posted(gh)
    assert "Out of date" in body


def test_a_failed_head_lookup_is_stale_with_its_own_reason(tmp_path):
    write_run(tmp_path, "primary", [issue()], after="unknown")
    result = load(tmp_path)
    assert result["status"] == "stale"
    assert "could not be checked" in result["reason"]


def _ok(role, findings):
    return {"role": role, "model": f"v/{role}", "status": "ok", "reason": "", "usage": {},
            "latency": 1, "findings": findings}  # fmt: skip


def test_empty_sections_are_left_out():
    body = cpr.render([_ok("primary", [finding()]), _ok("secondary", [])], SHA)
    assert "Primary only (1)" in body
    assert "Secondary only" not in body
    assert "Found by both" not in body
    assert "None." not in body


def test_a_review_with_no_findings_says_so_in_one_line():
    body = cpr.render([_ok("primary", []), _ok("secondary", [])], SHA)
    assert "No findings." in body
    assert "###" not in body


def test_a_long_finding_is_shortened_in_the_comment_only():
    long = finding(content="word " * 200)
    body = cpr.render([_ok("primary", [long]), _ok("secondary", [])], SHA)
    line = next(line for line in body.splitlines() if line.startswith("- **app/x.py"))
    assert len(line) < cpr.MAX_SHOWN + 60
    assert line.endswith("…")
    assert len(long["content"]) > cpr.MAX_SHOWN


def test_an_up_to_date_comment_has_no_out_of_date_notice(tmp_path):
    write_run(tmp_path, "primary", [issue()])
    write_run(tmp_path, "secondary", [issue()])
    gh = FakeGh()
    run_main(tmp_path, gh, "--publish")
    ((_, body),) = posted(gh)
    assert "Out of date" not in body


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


def test_a_reported_security_concern_is_kept_and_escaped():
    found = cpr.parse_findings(
        {"key_issues_to_review": [], "security_concerns": "Yes, token leaks <b>@owner</b>"}
    )
    assert [f["header"] for f in found] == ["Security concerns"]
    assert "<b>" not in found[0]["content"]


def test_a_review_with_only_a_security_concern_is_not_reported_as_clean(tmp_path):
    write_run(
        tmp_path,
        "primary",
        raw=json.dumps(
            {"review": {"key_issues_to_review": [], "security_concerns": "Yes, a secret is logged"}}
        ),
    )
    result = load(tmp_path)
    assert result["status"] == "ok"
    assert len(result["findings"]) == 1


@pytest.mark.parametrize("review", [{}, {"key_issues_to_review": "none"}])
def test_a_review_without_a_key_issues_list_is_partial(tmp_path, review):
    write_run(tmp_path, "primary", raw=json.dumps({"review": review}))
    assert load(tmp_path)["status"] == "partial"


def test_long_similar_findings_are_still_shared():
    base = " ".join(f"word{i % 17} alpha{i % 5} beta{i % 7}" for i in range(40))
    edited = base.replace("word3", "term3").replace("alpha2", "gamma2").replace("beta4", "delta4")
    assert len(base) > 200
    shared, only_p, only_s = cpr.dedupe([finding(content=base)], [finding(content=edited)])
    assert (len(shared), len(only_p), len(only_s)) == (1, 0, 0)


def test_replay_without_publish_never_calls_github(tmp_path):
    write_run(tmp_path, "primary", [issue()])
    write_run(tmp_path, "secondary", [issue()])
    gh = FakeGh()
    run_main(tmp_path, gh)
    assert gh.calls == []
    assert (tmp_path / "out" / "consolidated.md").exists()


def test_comment_is_capped_below_githubs_limit(monkeypatch):
    monkeypatch.setattr(cpr, "MAX_COMMENT", 5000)
    long_findings = [finding(file=f"f{i}.py", content="word " * 200) for i in range(10)]
    result = {"role": "primary", "model": "m", "status": "ok", "reason": "", "findings": long_findings,
              "usage": {}, "latency": 1}  # fmt: skip
    other = {**result, "role": "secondary", "findings": long_findings * 5}
    body = cpr.render([result, other], SHA)
    assert len(body) == 5000
    assert body.startswith(cpr.MARKER)


def test_fetch_pricing_reads_the_named_model(monkeypatch):
    import io

    models = {"data": [{"id": "other/m", "pricing": {"prompt": "9", "completion": "9"}},
                       {"id": "vendor/primary", "pricing": {"prompt": "0.000001", "completion": "0.000004"}}]}  # fmt: skip
    monkeypatch.setattr(
        cpr.urllib.request, "urlopen", lambda *_a, **_k: io.StringIO(json.dumps(models))
    )
    assert REAL_FETCH_PRICING("vendor/primary") == {"prompt": 1e-6, "completion": 4e-6}
    assert REAL_FETCH_PRICING("missing/model") is None


def test_missing_token_usage_reports_cost_unavailable_not_zero(tmp_path):
    write_run(tmp_path, "primary", [issue()])
    path = tmp_path / "pr-review-primary" / "review.json"
    data = json.loads(path.read_text())
    data["usage"] = {}
    path.write_text(json.dumps(data))
    result = load(tmp_path)
    assert result["usage"] == {}
    result["estimated_cost"] = cpr.estimate_cost(result["usage"], {"prompt": 1, "completion": 1})
    other = {**result, "role": "secondary"}
    assert "cost unavailable" in cpr.render([result, other], SHA)


def test_clean_cannot_be_used_to_unescape_a_link_with_a_backslash():
    text = cpr.clean("\\[x\\](/owner/repo/settings) ![i](/a.png)")
    for match in re.finditer(r"\[", text):
        slashes = len(text[: match.start()]) - len(text[: match.start()].rstrip("\\"))
        assert slashes % 2 == 1, "a bracket would render as live Markdown"


@pytest.mark.parametrize("code", [124, 137])
def test_timed_out_review_is_reported_as_failed_with_the_reason(tmp_path, code):
    write_run(tmp_path, "primary", exit_code=code)
    result = load(tmp_path)
    assert result["status"] == "failed"
    assert "timed out" in result["reason"]


def test_partial_json_is_kept_when_the_cli_exits_with_an_error(tmp_path):
    write_run(tmp_path, "primary", [issue()], exit_code=1)
    path = tmp_path / "pr-review-primary" / "review.json"
    path.write_text(json.dumps({"review": {"key_issues_to_review": [issue()]}}))
    result = load(tmp_path)
    assert result["status"] == "partial"
    assert len(result["findings"]) == 1


def test_partially_reviewed_files_alone_make_a_review_partial(tmp_path):
    write_run(tmp_path, "primary", [issue()], coverage={"files_partially_reviewed": ["big.py"]})
    assert load(tmp_path)["status"] == "partial"


def test_findings_without_a_known_location_are_never_merged():
    unknown = finding(start=0, end=0)
    shared, only_p, only_s = cpr.dedupe([unknown], [finding()])
    assert (shared, len(only_p), len(only_s)) == ([], 1, 1)


def test_non_english_findings_are_compared_by_their_text():
    a = finding(header="缺陷", content="空输入时程序会崩溃")
    same = finding(header="缺陷", content="空输入时程序会崩溃")
    other = finding(header="安全", content="数据库连接在超时后没有关闭")
    assert len(cpr.dedupe([a], [same])[0]) == 1
    shared, only_p, only_s = cpr.dedupe([a], [other])
    assert (shared, len(only_p), len(only_s)) == ([], 1, 1)


def test_findings_whose_text_normalises_to_nothing_are_not_merged():
    empty = finding(header="!!", content="???")
    shared, _only_p, _only_s = cpr.dedupe([empty], [finding(header="!!", content="???")])
    assert shared == []


def test_model_slugs_are_shown_as_configured_including_underscores(tmp_path):
    write_run(tmp_path, "primary")
    write_run(tmp_path, "secondary")
    results = [
        cpr.load_result(tmp_path, "primary", "vendor/my_model-1.5:free", SHA),
        cpr.load_result(tmp_path, "secondary", "other/model", SHA),
    ]
    assert "`vendor/my_model-1.5:free`" in cpr.render(results, SHA)


def test_a_hostile_model_name_cannot_break_out_of_its_code_span(tmp_path):
    write_run(tmp_path, "primary")
    write_run(tmp_path, "secondary")
    hostile = "x` @owner <b>[l](http://e.test)"
    results = [
        cpr.load_result(tmp_path, "primary", hostile, SHA),
        cpr.load_result(tmp_path, "secondary", "other/model", SHA),
    ]
    header = cpr.render(results, SHA).splitlines()[3]
    assert header.count("`") == 6
    for bad in ("@", "<", "[", "("):
        assert bad not in header
