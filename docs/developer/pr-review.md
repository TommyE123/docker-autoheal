# Multi-model pull request review

`.github/workflows/pr-agent.yml` reviews a pull request with one to five OpenRouter models and
posts one consolidated comment. The review is advisory: it adds no approval, blocking or merge
behaviour. Issues #397, #408 and #409 have the background.

## Running a review

Reviews are opt-in because every run bills OpenRouter. Nothing runs when a pull request is
opened or pushed to. Comment exactly `/review` on a pull request (owners, members and
collaborators only) to review its current head, and comment again after new commits to refresh
it. Both triggers run the workflow and scripts from the default branch, so a pull request cannot
change how it is reviewed (a manual run started from another branch is refused), and a
change to the workflow only takes effect once it is merged. Also restrict the `pr-agent`
environment to the default branch in the repository settings, so no other ref can read the key.

## How it works

1. **guard** checks eligibility (human sender, trusted commenter; same-repository open
   pull request, which excludes forks), reads the head SHA, and runs
   `.github/scripts/review_models.py` to validate `REVIEW_MODELS` and build the model matrix.
   Invalid configuration fails this job, before any model is called. It also records the PR's
   changed file and line counts and the [configuration version](#configuration-version).
2. **review** runs once per enabled model, as a dynamic matrix. Each job is numbered by its
   slot (1 to 5, in configuration order) and named after its model. It runs PR-Agent's CLI image
   with a read-only token and `--output`/`--json-output`, so PR-Agent writes files and posts
   nothing. The jobs never see each other's output, and one failing does not stop the others.
   Each uploads its review and a `meta.json` (slot, model, configured reasoning, exit code,
   latency, and the PR head before and after the run) as the artifact `pr-review-<slot>`.
3. **consolidate** has no OpenRouter key. It downloads every `pr-review-*` artifact and runs
   `.github/scripts/consolidate_pr_review.py`, which lays the reviews out and creates or updates
   the one comment that starts with `<!-- autoheal-pr-review -->`. It also uploads
   `consolidated-pr-review` and writes the run's Job Summary (see [Telemetry](#telemetry)). A
   slot without an artifact is reported as failed.

## The comment

The comment lists the commit, the models, the findings, and failed, partial or out-of-date
reviews, and ends with a link to the workflow run. Timing, token counts and the estimated cost
are not in the comment: they are in the run's Job Summary and in `consolidated.json` (see
[Telemetry](#telemetry)). There is one section per model, in `REVIEW_MODELS` order, headed by
the model ID. Each lists that model's findings, or "None." when it finished with none, and a
failed, partial or out-of-date model shows its status instead. A finding belongs to the model
whose section it is in. Findings from different models are not compared or merged, so two
models reporting the same problem list it twice. A single enabled model gets one section.

The whole comment, including the marker, headings, notices and the run link, is capped at
6,000 characters. PR-Agent's key issues carry no severity, so when the findings do not all fit,
they are chosen in this order until the next one would not fit:

1. security concerns (PR-Agent's own `security_concerns` field);
2. the model's position in `REVIEW_MODELS`;
3. the model's own order.

The chosen findings are still shown in their model's section, in that model's own order. The
comment says how many findings were omitted and the order used. Nothing is dropped silently, and
`consolidated.json` in the `consolidated-pr-review` artifact keeps every finding, each with its
model.

## Configuration

Set the repository variable `REVIEW_MODELS` (Settings, Secrets and variables, Actions,
Variables). It controls which models run, so models can be added, removed, enabled or disabled
without a code change. The value is a JSON array. Each entry has exactly these keys:

| Key         | Value                                                                       |
|-------------|-----------------------------------------------------------------------------|
| `id`        | OpenRouter slug (`vendor/model`), at most 100 characters, unique            |
| `enabled`   | `true` or `false`. Add new entries as `false`                               |
| `reasoning` | `none`, `minimal`, `low`, `medium`, `high` or `xhigh`. Required, no default |

Example, matching the current setup:

```json
[
  {"id": "deepseek/deepseek-v4.1-flash-1017", "enabled": true, "reasoning": "none"},
  {"id": "z-ai/glm-5.3-flash", "enabled": true, "reasoning": "low"},
  {"id": "tencent/hy4-flash", "enabled": false, "reasoning": "none"},
  {"id": "upstage/solar-mini-4-5", "enabled": false, "reasoning": "none"},
  {"id": "inclusionai/ling-3.0-flash", "enabled": false, "reasoning": "none"}
]
```

The last three entries are candidates only. Their slugs, reasoning values and provider data
policies have not been verified, so they stay disabled until each is checked as described
below.

Validation, in the guard job:

- There are no built-in models. An unset `REVIEW_MODELS` fails the run, and so does an empty one,
  because GitHub passes both as an empty string. `/review` posts nothing until the variable is set.
- A value of only whitespace, invalid JSON, `[]`, `null`, or anything other than an array of
  entries fails.
- Any other key in an entry fails, so the configuration cannot set API keys, base URLs,
  endpoints, hosts or environment-variable names. The key stays in the `OPENROUTER_API_KEY`
  secret of the `pr-agent` environment. Rejected values are not echoed in the log.
- Disabled entries are validated too. IDs must be unique, and 1 to 5 entries must be enabled.
- Enabled IDs are checked against OpenRouter's public model catalogue. An ID that is not listed
  fails. If the catalogue cannot be fetched, the check is skipped with a warning and the review
  continues. A reasoning effort other than `none` on a model that does not list `reasoning` as
  a supported parameter only gives a warning: the provider's response is authoritative.

There is no fallback model: a failed review is reported, never rerun on another model.

### Reasoning effort

`reasoning` is required because a model that reasons by default produced calls of about 130,000
output tokens during testing. PR-Agent reads it as `OPENROUTER__REASONING_EFFORT` from the
environment of each review job, because its repository file cannot differ per model. Accepted
values differ by model, and the provider's response is authoritative. Verified values:

- `deepseek/deepseek-v4.1-flash-1017`: `none`, verified with a live review. It finishes in
  about 30 seconds; at higher effort it spent minutes and about 40,000 output tokens.
- `z-ai/glm-5.3-flash`: `low`. It rejects `none` with "Reasoning is mandatory for this
  endpoint".

PR-Agent does not reject a value it does not accept: it logs a warning and treats it as unset,
which for a reasoning-capable model falls back to PR-Agent's global default effort. The
validation above is the only guard, so it allows only the six values listed.

### Adding or enabling a model

1. Confirm the slug and its pricing on OpenRouter.
2. Check the data retention and training policy of every provider that serves the slug before
   enabling it on private diffs (see [Data handling](#data-handling)).
3. Add the entry with `"enabled": false`, then enable it and try the reasoning value with a live
   `/review` before relying on it. Record the verified value here.

### What cannot be configured

Only `reasoning` is passed through to PR-Agent. PR-Agent 0.51.0 also reads other OpenRouter
settings from the environment, such as `max_tokens` and provider routing (`provider_only`,
`provider_order`), but they are deliberately not exposed: each new key is a way to change what
the review sends or where. Nothing else, such as temperature or a JSON schema, is set per
model.

### Retired variables

`PR_REVIEW_MODEL_PRIMARY`, `PR_REVIEW_MODEL_SECONDARY`, `PR_REVIEW_REASONING_PRIMARY` and
`PR_REVIEW_REASONING_SECONDARY` are no longer read. Delete them from the repository variables,
and set `REVIEW_MODELS` instead. It is required: nothing replaces the old defaults.

## Failures and stale results

- A model that fails, or produces no usable output, is shown as failed and the comment says the
  review is incomplete. The other models' findings are still published.
- Unreviewed chunks or files make a review partial.
- A review PR-Agent could not parse is failed, and one without a key issues list is partial.
  Neither is shown as "no problems found".
- When no model produced a usable review, the comment says **No usable review** and lists no
  findings, rather than looking like a clean review.
- PR-Agent cannot pin a commit: it reviews whatever the PR head is when it fetches the diff.
  Each review job compares the head with the guarded SHA before and after the run, and the
  consolidation step compares it again before publishing. If any check differs, the findings
  from that run are not trusted and the comment says it is out of date. Comment `/review` again
  to review the latest commit. A push in the middle of a PR-Agent API call can still slip
  through, which the checks cannot rule out. Concurrency cancellation is an extra safeguard.
- Security concerns reported by a model are listed as a finding.
- Model output is untrusted. The script escapes HTML, mentions, links and Markdown, caps
  lengths, and only parses JSON.

## Replay and evaluation

Run the workflow manually with a `pr_number` to replay a pull request, including a closed one.
A replay uploads artifacts and never creates or edits a comment, and runs in its own concurrency
group so it cannot cancel the live review. Raw reviews and the
consolidated JSON are kept for 30 days for periodic assessment.

## Telemetry

Every review run records how each model performed, so models can be compared on findings, speed,
reliability and cost. It is written to `consolidated.json` in the `consolidated-pr-review`
artifact and to the run's Job Summary (on the workflow run page). The comment only links to the
run.

A value that was not reported is `null` and its field name is listed in the record's
`unavailable` array (a missing coverage field as `coverage.<field>`), so it is never shown as 0.
The Job Summary shows it as `n/a`. PR-Agent sums token usage over its calls and writes 0 for a
component nothing reported, so a 0 token count is recorded as unavailable too.

| Metric                                | Availability | Source                                                        |
|---------------------------------------|--------------|---------------------------------------------------------------|
| Model ID, configured reasoning        | AVAILABLE    | `REVIEW_MODELS`, via `meta.json`                              |
| Effective reasoning                   | UNAVAILABLE  | PR-Agent may clamp or ignore the configured value             |
| Status, error kind, exit code         | DERIVED      | `meta.json` and `review.json`                                 |
| Latency                               | AVAILABLE    | Workflow wall time, including the image pull                  |
| Review duration                       | DERIVED      | The slowest model's latency                                   |
| Findings returned                     | DERIVED      | Key issues plus a security concern, before the 10-finding cap |
| Valid findings                        | DERIVED      | See below                                                     |
| Input, output and total tokens        | AVAILABLE    | `review.json` `usage`, when PR-Agent reports it               |
| Reasoning tokens                      | UNAVAILABLE  | Not in PR-Agent's output files                                |
| Estimated cost                        | DERIVED      | Tokens times OpenRouter's public list price                   |
| Billed cost                           | UNAVAILABLE  | Only on the OpenRouter Activity page                          |
| Provider, retries, finish reason      | UNAVAILABLE  | Not in PR-Agent's output files                                |
| Coverage (chunks, files not reviewed) | AVAILABLE    | `review.json` `coverage`, as counts only                      |
| Changed files, additions, deletions   | AVAILABLE    | The pull request, read by the guard job                       |
| Head SHA, workflow SHA, trigger       | AVAILABLE    | The guard job and the workflow run                            |
| Configuration version, PR-Agent image | AVAILABLE    | See [Configuration version](#configuration-version)           |

The error kinds are `timeout`, `exit_nonzero`, `no_artifact`, `unparseable_output`,
`missing_key_issues`, `unreadable_key_issues`, `incomplete_coverage`, `stale_head` and
`head_unchecked`, or `null` for a complete review. A model that never ran, because the PR head
had already moved, records its latency and exit code as unavailable.

A **valid finding** is a key issue that is a JSON object with a non-empty `relevant_file` and a
non-empty `issue_header` or `issue_content`, within the 10-finding cap, or a security concern
other than "No". Only reviews whose head was verified count, so a stale run has 0 valid findings.
The count is telemetry only: it does not filter what the comment shows.

### Estimated and billed cost

The estimated cost is each model's reported input and output tokens times OpenRouter's public
list price, fetched once per run without a key. It is shown to five decimal places and labelled
"list price, not billed". It is not spend: OpenRouter routes each call to a provider, which can
bill differently (about twice the estimate was observed for one model). The billed cost is only on
the OpenRouter Activity page, because reading it needs the OpenRouter key, which the consolidate
job deliberately does not have. When any model has no usage or no price, the total says how many
models it leaves out.

Costs are only known after a run, so no per-review cost limit can be enforced. The only hard cap
is a credit limit on the OpenRouter key.

### Configuration version

`config_version` is a SHA-256 over `.pr_agent.toml`, `REVIEW.md` and `REVIEW_MODELS` (parsed and
re-serialised, so whitespace and key order do not change it), computed by the guard job from the
default branch. It is approximate: a merge to the default branch while the run is in progress is
not captured. The pinned PR-Agent image is a separate field, `pr_agent_image`.

### `consolidated.json`

`schema_version` is 1. The other top-level keys are:

- `review`: one record for the run. `repo`, `pr`, `head_sha`, `workflow_sha`, `trigger`,
  `generated_at` (UTC), `changed_files`, `additions`, `deletions`, `duration_seconds_max`,
  `models_ok`, `models_partial`, `models_failed`, `models_stale`, `findings_total`,
  `estimated_cost_total`, `estimated_cost_complete`, `config_version`, `pr_agent_image`,
  `not_exposed_by_pr_agent` and `unavailable`.
- `models`: one record per model invocation. `slot`, `model`, `reasoning_configured`, `status`,
  `reason`, `error_kind`, `exit_code`, `latency_seconds`, `findings_returned`, `findings_valid`,
  `prompt_tokens`, `completion_tokens`, `total_tokens`, `estimated_cost` (unrounded), `coverage`
  and `unavailable`.
- `findings`: every finding, each with `id`, `model`, `file`, `start`, `end`, `header`,
  `content` and `security`. The `id` (`F1`, `F2`, ...) is unique within the record but not stable
  across runs, because findings change between them.

Each finding also has reserved feedback fields for a later human review: `feedback`
(`unreviewed` by default, later `confirmed`, `rejected` or `duplicate`), `feedback_at`,
`feedback_by` and `feedback_note`, all `null` until set. Nothing sets them automatically, and they
do not affect the comment.

The record holds no secrets, diffs, raw `review.md` or `REVIEW_MODELS` contents (only its hash),
and coverage lists counts rather than file names.

### Retention

Artifacts are kept for 30 days (`retention-days`), and the Job Summary for as long as the
workflow run. There is no long-term store, database or dashboard. To aggregate runs, download the
records before they expire, for example with `gh run download <run-id> -n consolidated-pr-review`.

## Data handling

The diff, the pull request text and `REVIEW.md` are sent through OpenRouter to the provider that
serves each model. Check OpenRouter's account privacy and logging settings, and the data
retention policy of each provider, before enabling a model. The routing is not pinned:
OpenRouter may pick any provider that serves the slug.
