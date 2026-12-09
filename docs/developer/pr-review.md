# Multi-model pull request review

`.github/workflows/pr-agent.yml` reviews a pull request with one to five OpenRouter models and
posts one consolidated comment. The review is advisory: it adds no approval, blocking or merge
behaviour. Issues #397 and #408 have the background.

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
   Invalid configuration fails this job, before any model is called.
2. **review** runs once per enabled model, as a dynamic matrix. Each job is numbered by its
   slot (1 to 5, in configuration order) and named after its model. It runs PR-Agent's CLI image
   with a read-only token and `--output`/`--json-output`, so PR-Agent writes files and posts
   nothing. The jobs never see each other's output, and one failing does not stop the others.
   Each uploads its review and a `meta.json` (slot, model, exit code, latency, and the PR head
   before and after the run) as the artifact `pr-review-<slot>`.
3. **consolidate** has no OpenRouter key. It downloads every `pr-review-*` artifact and runs
   `.github/scripts/consolidate_pr_review.py`, which merges the reviews and creates or updates
   the one comment that starts with `<!-- autoheal-pr-review -->`. It also uploads
   `consolidated-pr-review`. A slot without an artifact is reported as failed.

## The comment

The comment lists the commit, the models, the findings, failed or partial reviews, token counts
and an **estimated** cost. Findings are in two sections, **Found by more than one model** and
**Found by one model**, and each finding names every model that reported it.

Findings are merged only when the file matches, the line ranges overlap and the text is similar,
and only when the match is unambiguous in both directions for each pair of models. Matches are
joined across models, but a group that would hold two findings from the same model is split
back up. Anything uncertain stays separate. Severity or category alone never merges findings.

With one enabled model the comment keeps the same heading, shows one **Findings** list instead
of the two sections, and says that only one model is enabled, so its findings were not
cross-checked.

The whole comment, including the marker, headings, notices and run details, is capped at
6,000 characters. PR-Agent's key issues carry no severity, so findings are added in this order
until the next one would not fit:

1. security concerns (PR-Agent's own `security_concerns` field);
2. the number of models that found it, most first;
3. the model's position in `REVIEW_MODELS`;
4. the model's own order.

When findings do not fit, the comment says how many were omitted and the order used. Nothing
is dropped silently, and `consolidated.json` in the `consolidated-pr-review` artifact keeps
every finding.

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

## Data handling

The diff, the pull request text and `REVIEW.md` are sent through OpenRouter to the provider that
serves each model. Check OpenRouter's account privacy and logging settings, and the data
retention policy of each provider, before enabling a model. The routing is not pinned:
OpenRouter may pick any provider that serves the slug.
