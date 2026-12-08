# Two-model pull request review

`.github/workflows/pr-agent.yml` reviews a pull request with two OpenRouter models and posts
one consolidated comment. The review is advisory: it adds no approval, blocking or merge
behaviour. Issue #397 has the background.

## Running a review

Reviews are opt-in because every run bills OpenRouter. Nothing runs when a pull request is
opened or pushed to. Comment exactly `/review` on a pull request (owners, members and
collaborators only) to review its current head, and comment again after new commits to refresh
it. Both triggers run the workflow and script from the default branch, so a pull request cannot
change how it is reviewed (a manual run started from another branch is refused), and a
change to the workflow only takes effect once it is merged. Also restrict the `pr-agent`
environment to the default branch in the repository settings, so no other ref can read the key.

## How it works

1. **guard** checks eligibility (human sender, trusted commenter; same-repository open
   pull request, which excludes forks), reads the head SHA, and validates the model slugs.
2. **review** runs once per model, as a matrix. Each job runs PR-Agent's CLI image with a
   read-only token and `--output`/`--json-output`, so PR-Agent writes files and posts nothing.
   The jobs never see each other's output. Each uploads its review and a `meta.json` (exit
   code, latency, and the PR head before and after the run) as the artifact `pr-review-<role>`.
3. **consolidate** has no OpenRouter key. It runs `.github/scripts/consolidate_pr_review.py`,
   which merges the two reviews and creates or updates the one comment that starts with
   `<!-- autoheal-pr-review -->`. It also uploads `consolidated-pr-review`.

The comment lists the commit, both models, findings found by both models, findings unique to
each, failed or partial reviews, token counts and an **estimated** cost. Findings are shared
only when the file matches, the line ranges overlap and the text is similar, and only when the
match is unambiguous in both directions. Anything uncertain stays separate.

The comment is kept short: sections with no findings are left out, and each finding is cut to
about 240 characters. The full text of every finding stays in the `pr-review-<role>` and
`consolidated-pr-review` artifacts.

## Configuration

Set these as repository variables (Settings, Secrets and variables, Actions, Variables). Each
can change without a code change. If unset, the defaults in the guard job apply.

- `PR_REVIEW_MODEL_PRIMARY`: default `deepseek/deepseek-v4.1-flash-1017`.
- `PR_REVIEW_MODEL_SECONDARY`: default `z-ai/glm-5.3-flash`.
- `PR_REVIEW_REASONING_PRIMARY`: default `none`.
- `PR_REVIEW_REASONING_SECONDARY`: default `low`.

The values must be OpenRouter slugs (`vendor/model`) and must differ. An invalid value fails
the guard job. There is no fallback model. The key is the `OPENROUTER_API_KEY` secret of the
`pr-agent` environment.

The reasoning variables set OpenRouter's reasoning effort (`none`, `minimal`, `low`, `medium`,
`high` or `xhigh`) for each role, and PR-Agent reads them from the environment because its
repository file cannot differ per model. Support differs by model. The defaults come from
observed runs: DeepSeek finishes in about 30 seconds with reasoning off, but at higher effort it
spent minutes and about 40,000 output tokens, while GLM rejects `none` with "Reasoning is
mandatory for this endpoint". Set the effort again whenever you change a model.

## Failures and stale results

- A model that fails, or produces no usable output, is shown as failed and the comment says the
  review is incomplete. The other model's findings are still published.
- Unreviewed chunks or files make a review partial.
- PR-Agent cannot pin a commit: it reviews whatever the PR head is when it fetches the diff.
  Each review job compares the head with the guarded SHA before and after the run, and the
  consolidation step compares it again before publishing. If any check differs, the findings
  from that run are not trusted and the comment says it is out of date. Comment `/review` again
  to review the latest commit. A push in the middle of a PR-Agent API call can still slip
  through, which the checks cannot rule out. Concurrency cancellation is an extra safeguard.
- A review without a key issues list is shown as partial, not as "no problems found".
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
serves each model. Check OpenRouter's account privacy and logging settings before relying on
this. The routing is not pinned: OpenRouter may pick any provider that serves the slug.
