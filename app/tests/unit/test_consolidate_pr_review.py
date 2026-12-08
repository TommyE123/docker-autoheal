"""Behaviour tests for .github/scripts/consolidate_pr_review.py (issues #397 and #408).

The script merges the PR-Agent reviews of one to five models into one pull request comment.
These tests cover the parts that decide what a reader sees: N-way de-duplication with
attribution, ordering and the size cap, handling of untrusted model output, failed, partial and
stale runs, and creating or updating the single comment.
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


def shape(groups):
    """(models that found it, header) per group, in the order dedupe returns them."""
    return [(len(g["models"]), g["header"]) for g in groups]


# --- Deduplication -------------------------------------------------------------------------


def test_same_file_overlapping_lines_and_similar_text_are_shared():
    groups = cpr.dedupe(
        results_of(
            [finding(content="Crashes on empty input", start=10, end=12)],
            [finding(content="Crashes on empty input!", start=11, end=14)],
        )
    )
    assert [g["models"] for g in groups] == [["vendor/m1", "vendor/m2"]]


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
    groups = cpr.dedupe(results_of([finding()], [finding(**other)]))
    assert sorted(g["models"] for g in groups) == [["vendor/m1"], ["vendor/m2"]]


def test_ambiguous_match_is_not_merged():
    groups = cpr.dedupe(
        results_of([finding(start=10, end=20)], [finding(start=10, end=11), finding(start=15)])
    )
    assert all(len(g["models"]) == 1 for g in groups)
    assert len(groups) == 3


def test_a_finding_reported_by_three_models_keeps_every_model_in_config_order():
    groups = cpr.dedupe(results_of([finding()], [], [finding()], [finding(start=11)]))
    assert [g["models"] for g in groups] == [["vendor/m1", "vendor/m3", "vendor/m4"]]


def test_a_transitive_group_with_two_findings_from_one_model_is_not_merged():
    # m1's two findings each match a different neighbour, which chains all four together.
    groups = cpr.dedupe(
        results_of(
            [finding(start=10, end=12), finding(start=16, end=18)],
            [finding(start=12, end=14)],
            [finding(start=14, end=16)],
        )
    )
    assert len(groups) == 4
    assert all(len(g["models"]) == 1 for g in groups)


def test_a_chain_of_neighbouring_locations_is_not_merged():
    # Lines 10-12 and 14-16 do not overlap, so the middle finding cannot join them.
    groups = cpr.dedupe(
        results_of(
            [finding(start=10, end=12)],
            [finding(start=12, end=14)],
            [finding(start=14, end=16)],
        )
    )
    assert len(groups) == 3
    assert all(len(g["models"]) == 1 for g in groups)


def test_findings_are_ordered_security_then_agreement_then_config_then_model_order():
    security = cpr.parse_findings(
        {"key_issues_to_review": [], "security_concerns": "Yes, a token is logged"}
    )
    first = finding(file="a.py", header="m2 first")
    second = finding(file="b.py", header="m2 second")
    shared = finding(file="c.py", header="shared")
    only_m1 = finding(file="d.py", header="m1 only")
    groups = cpr.dedupe(results_of([only_m1, shared], [first, second, shared], [*security, shared]))
    assert shape(groups) == [
        (1, "Security concerns"),
        (3, "shared"),
        (1, "m1 only"),
        (1, "m2 first"),
        (1, "m2 second"),
    ]


def test_findings_without_a_known_location_are_never_merged():
    groups = cpr.dedupe(results_of([finding(start=0, end=0)], [finding()]))
    assert len(groups) == 2


def test_long_similar_findings_are_still_shared():
    base = " ".join(f"word{i % 17} alpha{i % 5} beta{i % 7}" for i in range(40))
    edited = base.replace("word3", "term3").replace("alpha2", "gamma2").replace("beta4", "delta4")
    assert len(base) > 200
    groups = cpr.dedupe(results_of([finding(content=base)], [finding(content=edited)]))
    assert shape(groups) == [(2, "Bug")]


def test_non_english_findings_are_compared_by_their_text():
    a = finding(header="缺陷", content="空输入时程序会崩溃")
    same = finding(header="缺陷", content="空输入时程序会崩溃")
    other = finding(header="安全", content="数据库连接在超时后没有关闭")
    assert len(cpr.dedupe(results_of([a], [same]))) == 1
    assert len(cpr.dedupe(results_of([a], [other]))) == 2


def test_findings_whose_text_normalises_to_nothing_are_not_merged():
    empty = finding(header="!!", content="???")
    assert len(cpr.dedupe(results_of([empty], [finding(header="!!", content="???")]))) == 2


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
    header = cpr.render(results, SHA).splitlines()[3]
    assert header.count("`") == 6
    for bad in ("@", "<", "[", "("):
        assert bad not in header


# --- Failed, partial and stale runs --------------------------------------------------------


def test_complete_run_is_ok(tmp_path):
    write_run(tmp_path, 1, [issue()])
    loaded = load(tmp_path)
    assert loaded["status"] == "ok"
    assert len(loaded["findings"]) == 1
    assert loaded["usage"] == {"prompt_tokens": 1000, "completion_tokens": 200}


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
    assert "### Found by one model (1)" in body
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
    assert "### Found by one model (1)" in body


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
    assert "### Found by" not in body
    assert "### Findings" not in body


def test_a_single_enabled_model_gets_one_list_and_a_not_cross_checked_note(tmp_path):
    write_run(tmp_path, 1, [issue(), issue(file="b.py")])
    body = cpr.render([load(tmp_path)], SHA)
    assert "## Multi-model PR review" in body
    assert "only one model is enabled" in body.lower()
    assert "not cross-checked" in body
    assert "### Findings (2)" in body
    assert "Found by more than one model" not in body
    assert "· model `vendor/m1`." in body


def test_a_single_model_with_no_findings_says_none(tmp_path):
    write_run(tmp_path, 1)
    body = cpr.render([load(tmp_path)], SHA)
    assert "### Findings (0)\nNone." in body
    assert "Incomplete review" not in body


def test_findings_list_every_model_that_reported_them(tmp_path):
    for slot in (1, 2, 3):
        write_run(tmp_path, slot, [issue()] if slot != 2 else [issue(file="z.py")])
    body = cpr.render([load(tmp_path, slot) for slot in (1, 2, 3)], SHA)
    assert "### Found by more than one model (1)" in body
    assert "· `vendor/m1`, `vendor/m3`" in body
    assert "**z.py:10-12** Bug: Crashes on empty input · `vendor/m2`" in body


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
    assert body.rstrip().endswith("list prices._")
    hidden, total = omission(body)
    assert total == 10
    assert hidden == total - body.count("\n- **")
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
    assert hidden == total - body.count("\n- **")
    assert "Out of date" in body
    assert "### Run details" in body


def test_agreed_findings_are_kept_before_single_model_ones_when_space_runs_out():
    singles = [finding(file=f"s{i}.py", content=f"{i} " + "word " * 150) for i in range(9)]
    shared = finding(file="shared.py", header="Shared", content="agreed " * 100)
    body = cpr.render(results_of([*singles, shared], [shared]), SHA)
    assert "### Found by more than one model (1)" in body
    assert "**shared.py:10-12** Shared" in body
    assert "### Found by one model (" in body
    assert " shown)" in body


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
    assert cpr.estimate_cost({"prompt_tokens": 1}, None) is None
    assert cpr.estimate_cost({}, {"prompt": 1, "completion": 1}) is None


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


def test_missing_token_usage_reports_cost_unavailable_not_zero(tmp_path):
    write_run(tmp_path, 1, [issue()])
    path = tmp_path / "1" / "review.json"
    data = json.loads(path.read_text())
    data["usage"] = {}
    path.write_text(json.dumps(data))
    loaded = load(tmp_path)
    assert loaded["usage"] == {}
    loaded["estimated_cost"] = cpr.estimate_cost(loaded["usage"], {"prompt": 1, "completion": 1})
    assert "cost unavailable" in cpr.render([loaded], SHA)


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
    return cpr.main(argv, gh)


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
    assert "Found by more than one model (1)" in body
    assert "estimated" in body
    saved = json.loads((tmp_path / "out" / "consolidated.json").read_text())
    assert saved["sha"] == SHA
    assert saved["findings"][0]["models"] == MODELS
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
    assert [r["status"] for r in saved["results"]] == ["ok", "failed", "ok"]
    assert "`vendor/m2` failed: no result was produced" in (
        (tmp_path / "out" / "consolidated.md").read_text()
    )


@pytest.mark.parametrize("models", ["[]", "not json", '"vendor/m1"', "[1]"])
def test_main_rejects_a_malformed_models_argument(models):
    argv = ["--guard-sha", SHA, "--models", models, "--repo", "o/r", "--pr", "5"]
    with pytest.raises(SystemExit):
        cpr.main(argv, FakeGh())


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
