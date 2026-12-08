"""Behaviour tests for .github/scripts/review_models.py (issue #408).

The script validates the REVIEW_MODELS repository variable before any model is called and turns
it into the review job matrix. The invariants: an unset (or empty, which GitHub cannot tell apart)
variable keeps the built-in defaults, anything else invalid fails clearly, configuration can
only set a model ID, whether it is enabled and its reasoning effort, and a reachable catalogue
must list every enabled model.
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
    "review_models", REPO_ROOT / ".github" / "scripts" / "review_models.py"
)
assert _spec is not None
assert _spec.loader is not None
rm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rm)

DOCS = REPO_ROOT / "docs" / "developer" / "pr-review.md"
DEEPSEEK = "deepseek/deepseek-v4.1-flash-1017"
GLM = "z-ai/glm-5.3-flash"
EXPERIMENTAL = ("tencent/hy4-flash", "upstage/solar-mini-4-5", "inclusionai/ling-3.0-flash")


def entry(
    model: object = "vendor/model", enabled: object = True, reasoning: object = "none", **extra
):
    return {"id": model, "enabled": enabled, "reasoning": reasoning, **extra}


def config(*entries):
    return json.dumps(list(entries))


def catalogue(*models, reasoning=True):
    return {m: ["max_tokens", *(["reasoning"] if reasoning else [])] for m in models}


def run(capsys, raw, fetch=None, tmp_path=None):
    env = {} if raw is None else {"REVIEW_MODELS": raw}
    if tmp_path is not None:
        env["GITHUB_OUTPUT"] = str(tmp_path / "output")
    code = rm.main(env, fetch or (lambda: catalogue(DEEPSEEK, GLM, "vendor/model", "vendor/b")))
    return code, capsys.readouterr().out


def errors(raw):
    with pytest.raises(rm.ConfigError) as caught:
        rm.parse(raw)
    return caught.value.errors


# --- Unset, empty and malformed ------------------------------------------------------------


@pytest.mark.parametrize("raw", [None, ""], ids=["unset", "empty"])
def test_unset_or_empty_falls_back_to_the_current_two_models(raw):
    assert rm.parse(raw) == [
        {"id": DEEPSEEK, "enabled": True, "reasoning": "none"},
        {"id": GLM, "enabled": True, "reasoning": "low"},
    ]


def test_the_defaults_cannot_be_changed_through_the_returned_list():
    rm.parse(None)[0]["reasoning"] = "high"
    assert rm.parse(None)[0]["reasoning"] == "none"


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (" ", "blank"),
        ("\n\t", "blank"),
        ("[{", "not valid JSON"),
        ("{'id': 'a/b'}", "not valid JSON"),
        ("[]", "non-empty JSON array"),
        ("null", "non-empty JSON array"),
        ('{"id": "a/b", "enabled": true, "reasoning": "none"}', "non-empty JSON array"),
        ('"a/b"', "non-empty JSON array"),
        ("5", "non-empty JSON array"),
        ('["a/b"]', "must be an object"),
    ],
    ids=[
        "whitespace",
        "newline-tab",
        "truncated",
        "single-quotes",
        "empty-array",
        "null",
        "object",
        "string",
        "number",
        "bare-id",
    ],
)
def test_invalid_values_fail_and_never_fall_back(raw, message):
    assert any(message in error for error in errors(raw))


# --- Entry schema --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "extra",
    [
        {"api_key": "sk-or-v1-secret"},
        {"base_url": "https://evil.test"},
        {"host": "evil.test"},
        {"env": {"OPENROUTER__KEY": "x"}},
        {"OPENROUTER__API_BASE": "https://evil.test"},
        {"max_tokens": 100},
    ],
    ids=["api-key", "base-url", "host", "env", "env-name", "max-tokens"],
)
def test_any_key_beyond_id_enabled_and_reasoning_is_rejected_without_echoing_it(extra):
    (error,) = errors(config(entry(**extra)))
    assert "unsupported key" in error
    for key, value in extra.items():
        assert key not in error
        assert str(value) not in error


@pytest.mark.parametrize("missing", ["id", "enabled", "reasoning"])
def test_every_key_is_required_including_reasoning(missing):
    item = entry()
    del item[missing]
    assert errors(config(item)) == [f"REVIEW_MODELS entry 1 is missing {missing!r}"]


@pytest.mark.parametrize("reasoning", ["", "None", "max", "off", None, 0, False, ["low"]], ids=repr)
def test_reasoning_must_be_one_of_the_documented_efforts(reasoning):
    (error,) = errors(config(entry(reasoning=reasoning)))
    assert "reasoning must be one of none, minimal, low, medium, high, xhigh" in error


@pytest.mark.parametrize("reasoning", rm.REASONING)
def test_every_documented_effort_is_accepted(reasoning):
    assert rm.parse(config(entry(reasoning=reasoning)))[0]["reasoning"] == reasoning


@pytest.mark.parametrize("enabled", ["true", 1, 0, None])
def test_enabled_must_be_a_json_boolean(enabled):
    (error,) = errors(config(entry(enabled=enabled)))
    assert "enabled must be true or false" in error


@pytest.mark.parametrize(
    "model",
    [
        "no-vendor",
        "Vendor/model",
        "vendor/",
        "/model",
        "vendor/model/extra",
        "vendor/model\n::set-output name=x::y",
        "https://evil.test/model",
        "vendor/" + "m" * 94,
        5,
        None,
    ],
    ids=[
        "no-slash",
        "uppercase",
        "no-model",
        "no-vendor",
        "two-slashes",
        "newline",
        "url",
        "too-long",
        "number",
        "null",
    ],
)
def test_ids_must_be_short_openrouter_slugs_and_are_not_echoed(model):
    (error,) = errors(config(entry(model=model)))
    assert "id must be an OpenRouter slug" in error
    assert "set-output" not in error


def test_the_longest_allowed_id_is_accepted():
    model = "vendor/" + "m" * 93
    assert len(model) == rm.MAX_ID
    assert rm.parse(config(entry(model=model)))[0]["id"] == model


def test_disabled_entries_are_validated_too():
    (error,) = errors(config(entry(), entry(model="vendor/b", enabled=False, reasoning="maybe")))
    assert error.startswith("REVIEW_MODELS entry 2")


def test_every_problem_is_reported_at_once():
    assert len(errors(config(entry(reasoning="x"), entry(model="bad", enabled="no")))) == 3


def test_duplicate_ids_fail_even_when_one_is_disabled():
    (error,) = errors(config(entry(), entry(enabled=False, reasoning="low")))
    assert "vendor/model more than once" in error


# --- Enabled count -------------------------------------------------------------------------


def test_zero_enabled_models_fail():
    (error,) = errors(config(entry(enabled=False)))
    assert "enables 0 models; enable 1 to 5" in error


def test_six_enabled_models_fail():
    (error,) = errors(config(*(entry(model=f"vendor/m{i}") for i in range(6))))
    assert "enables 6 models" in error


def test_one_and_five_enabled_models_pass_with_disabled_ones_alongside():
    disabled = [entry(model=f"off/m{i}", enabled=False) for i in range(3)]
    assert len(rm.parse(config(entry(), *disabled))) == 4
    five = [entry(model=f"vendor/m{i}") for i in range(5)]
    assert len(rm.parse(config(*five, *disabled))) == 8


# --- OpenRouter catalogue ------------------------------------------------------------------


def test_an_enabled_id_missing_from_the_catalogue_fails(capsys):
    code, out = run(capsys, config(entry(model="vendor/gone")), lambda: catalogue(DEEPSEEK))
    assert code == 1
    assert "::error::vendor/gone is not in OpenRouter's model catalogue" in out
    assert "matrix=" not in out


def test_a_disabled_id_missing_from_the_catalogue_is_fine(capsys):
    raw = config(entry(model=DEEPSEEK), entry(model="vendor/gone", enabled=False))
    code, _ = run(capsys, raw, lambda: catalogue(DEEPSEEK))
    assert code == 0


def test_an_unreachable_catalogue_skips_the_check_with_a_warning(capsys):
    code, out = run(capsys, config(entry(model="vendor/unknown")), lambda: None)
    assert code == 0
    assert "::warning::OpenRouter's model catalogue could not be fetched" in out


def test_reasoning_on_a_model_without_the_parameter_is_only_a_hint(capsys):
    raw = config(entry(reasoning="low"), entry(model="vendor/b", reasoning="none"))
    code, out = run(capsys, raw, lambda: catalogue("vendor/model", "vendor/b", reasoning=False))
    assert code == 0
    assert out.count("::warning::") == 1
    assert "::warning::vendor/model does not list reasoning" in out


def test_invalid_configuration_fails_before_the_catalogue_is_fetched(capsys):
    calls = []
    code, out = run(capsys, "[]", lambda: calls.append(1))
    assert (code, calls) == (1, [])
    assert out.startswith("::error::")


def test_fetch_catalogue_reads_supported_parameters(monkeypatch):
    data = {"data": [{"id": "a/b", "supported_parameters": ["reasoning", 5]}, {"id": "c/d"}]}
    monkeypatch.setattr(
        rm.urllib.request, "urlopen", lambda *_a, **_k: io.StringIO(json.dumps(data))
    )
    assert rm.fetch_catalogue() == {"a/b": ["reasoning"], "c/d": []}


@pytest.mark.parametrize("payload", ["not json", '{"models": []}', '{"data": [{"name": "x"}]}'])
def test_fetch_catalogue_returns_none_when_unusable(monkeypatch, payload):
    monkeypatch.setattr(rm.urllib.request, "urlopen", lambda *_a, **_k: io.StringIO(payload))
    assert rm.fetch_catalogue() is None


def test_fetch_catalogue_returns_none_when_unreachable(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise OSError("offline")

    monkeypatch.setattr(rm.urllib.request, "urlopen", refuse)
    assert rm.fetch_catalogue() is None


def test_fetch_catalogue_returns_none_on_a_truncated_response(monkeypatch):
    def truncated(*_args, **_kwargs):
        raise http.client.IncompleteRead(b"")

    monkeypatch.setattr(rm.urllib.request, "urlopen", truncated)
    assert rm.fetch_catalogue() is None


# --- Outputs -------------------------------------------------------------------------------


def outputs(tmp_path):
    lines = (tmp_path / "output").read_text().splitlines()
    return {name: json.loads(value) for name, value in (line.split("=", 1) for line in lines)}


def test_the_matrix_has_numbered_slots_for_enabled_models_in_config_order(capsys, tmp_path):
    raw = config(
        entry(model="vendor/b", reasoning="low"),
        entry(model="off/x", enabled=False),
        entry(model="vendor/model"),
    )
    code, out = run(capsys, raw, tmp_path=tmp_path)
    assert code == 0
    assert outputs(tmp_path) == {
        "matrix": {
            "include": [
                {"slot": 1, "model": "vendor/b", "reasoning": "low"},
                {"slot": 2, "model": "vendor/model", "reasoning": "none"},
            ]
        },
        "models": ["vendor/b", "vendor/model"],
    }
    assert "Reviewing with vendor/b, vendor/model from REVIEW_MODELS." in out


def test_unset_writes_the_default_matrix(capsys, tmp_path):
    code, out = run(capsys, None, tmp_path=tmp_path)
    assert code == 0
    assert outputs(tmp_path)["models"] == [DEEPSEEK, GLM]
    assert "from the defaults" in out


def test_five_enabled_models_fill_five_slots(capsys, tmp_path):
    models = [f"vendor/m{i}" for i in range(5)]
    code, _ = run(
        capsys, config(*(entry(model=m) for m in models)), lambda: catalogue(*models), tmp_path
    )
    assert code == 0
    assert [i["slot"] for i in outputs(tmp_path)["matrix"]["include"]] == [1, 2, 3, 4, 5]


def test_without_github_output_the_outputs_are_printed(capsys):
    code, out = run(capsys, None)
    assert code == 0
    assert re.search(r"^matrix=\{\"include\":", out, re.MULTILINE)


# --- Documentation -------------------------------------------------------------------------


def documented_example():
    match = re.search(r"```json\n(.*?)```", DOCS.read_text(encoding="utf-8"), re.DOTALL)
    assert match, "docs/developer/pr-review.md has no JSON example"
    return match[1]


def test_the_documented_example_is_valid_and_keeps_experimental_models_disabled():
    entries = rm.parse(documented_example())
    enabled = {e["id"]: e["reasoning"] for e in entries if e["enabled"]}
    assert enabled == {DEEPSEEK: "none", GLM: "low"}
    assert {e["id"] for e in entries if not e["enabled"]} == set(EXPERIMENTAL)


def test_no_experimental_model_is_a_default():
    assert not {e["id"] for e in rm.DEFAULT_MODELS} & set(EXPERIMENTAL)
