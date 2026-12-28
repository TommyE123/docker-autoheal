---
name: coderabbit-review
description: "Use only when the user asks, after pushing a substantive PR to `main`: wait for green PR checks, request CodeRabbit reviews by GitHub comment, fix in-scope findings, and report blockers without monitoring indefinitely."
---

# CodeRabbit PR Review

Run this only when the user tells you to, for a pushed substantive PR targeting `main`. Automatic
reviews stay off, and the owner merges.

## Ground rules

- Never post `@coderabbitai full review` or `@coderabbitai review` unless the user has told you to.
  That includes follow-ups after a fix push. Without the instruction, report that no CodeRabbit
  review has been requested, and stop.
- All evidence must be for the current pushed head (`head.sha`). Recheck the head, its checks,
  and any new reviews or comments just before requesting a review or reporting the PR ready. If the
  head changed, go back to the CI gate.
- An intentionally skipped job that you verified (such as the Docker smoke test on a fork PR) is
  not applicable, not passing. Investigate any other skipped, neutral or missing check.
- Read new comments and reviews from people and other bots too. Act on actionable in-scope feedback,
  but don't treat every suggestion as a required fix, or wait for reviewers who haven't commented.
- Respect no-commit and no-push instructions. If they stop a fix from being pushed, stop
  before any PR reply or review request.
- Don't resolve threads automatically, keep a review database, or post about rate limits on the PR.
  Report blockers to the user, not on the PR.

## 1. CI gate (per pushed head)

1. Confirm the PR targets `main`, the head is pushed, and GitHub access works.
2. Read the head's check runs and status with the `gh api` forms in `CLAUDE.md`. While checks are
   pending, `sleep 60` and read them again, at most 10 times per pushed head.
3. Every applicable check must pass. Fix in-scope failures, validate each fix, and push.
4. Inspect MegaLinter's findings even if its job passed, and fix the ones this PR introduced or
   worsened, nonblocking warnings included, under `.claude/rules/megalinter.md`. If you can't
   classify one, compare narrowly against `main` or earlier results. If it is still unclear, report
   that and stop.
5. Make at most two CI fix-and-push rounds per invocation, counting those after CodeRabbit fixes.

Report the blocker and stop, without requesting a review, if checks are still pending after 10
attempts, an unrelated failure blocks green CI, the same failure persists after a fix, or anything
PR-related is unresolved after two rounds.

## 2. Request a review

Check existing requests and responses first. Don't duplicate an active request, or one that already
covers the current head.

- If no full review has completed, post a top-level PR comment: `@coderabbitai full review`.
- If one completed and a new head has been pushed since, post `@coderabbitai review` once all checks
  are green, but only if the user told you to. Fixing findings doesn't count as being told.

## 3. Wait for the review

Read the PR's reviews and conversation comments every 60 seconds, at most 10 times, looking for a
CodeRabbit review of the requested head. An acknowledgment, silence, a skipped review or a review
of an older head doesn't count. Re-read its reply to your command each time, because an
acknowledgment may be edited into a rate-limit notice.

- **It arrives:** report that CodeRabbit reviewed that head and what it found. That alone doesn't
  make the PR ready.
- **You are rate limited:** stop at once. Don't retry, and don't comment on the PR.
- **Still pending after 10 checks:** stop without another request. It can take 15 minutes or more,
  so report it as "not received yet", never as "never reviewed".

In every case, read the reviews and comments one final time before you report, and assess anything
new. If the review has landed, treat it as arrived. If not, tell the user "review not completed" and
why.

## 4. Handle findings

1. Read the inline comments (`pulls/<PR>/comments --paginate`; the reviews endpoint doesn't return
   them). They include older reviews and replies, so keep top-level comments (no `in_reply_to_id`)
   and skip only threads already handled: resolved, or answered with the fix and its commit, or
   the reason it was left or disputed. Don't filter by `commit_id` alone, or an unresolved finding
   from an earlier review would be dropped.

   REST comments don't say whether a thread is resolved. In Claude Code cloud sessions, read
   `resolved` from `gh api repos/<owner>/<repo>/pulls/<PR>/ccr/review_threads`, whose `comment_ids`
   hold the REST comment IDs. Elsewhere, use `gh api graphql` selecting `reviewThreads(first: 100)
   { nodes { isResolved comments(first: 1) { nodes { databaseId } } } }`.
2. Check each remaining finding against the current code and the Evidence Threshold and Scope and
   Noise sections of `REVIEW.md`. In scope means lines this PR changed. Report a nit about
   unrelated code to the user instead of fixing it.
3. If the review covers the current head, checks are green and there is no finding to fix, leave or
   dispute, report the PR ready for the owner and stop.
4. Fix every in-scope finding you agree with, whatever its severity, nits included. Validate the
   fixes and push them together, then run the CI gate for the new head. You may leave a finding that
   "Worth Fixing" in `REVIEW.md` allows. Don't change code for one you disagree with, and don't
   dismiss it silently.
5. Reply once in each finding's thread: the fix and its commit once the CI gate is green, why a valid
   finding was left, or why you disagree, with the code and your evidence. Findings you left or
   disagree with get a reply even when there was nothing to push. If a finding has no
   thread, identify it in a PR comment. Don't request another review.
6. Wait 60 seconds, then read CodeRabbit's replies in those threads. Don't reply again; report any
   that disagree or raise a new point.
7. Recheck the final head, its checks, and any new reviews or comments before reporting. Never start
   an unbounded fix/review loop.

## Owner change requests

An outstanding owner change request assigned to Claude supersedes an earlier clean review, which
doesn't cover the new head. Clarify any material ambiguity, make only the requested change with
targeted validation, and run the CI gate. Then reply once in the owner's thread, or in a PR comment
linking their request, with the fix and its commit.

## Resuming later

Inspect the head, checks, earlier requests, replies and results afresh. If a review completed late,
handle its findings. If one is still active, report it as pending. If a request was rate limited,
or stayed silent past the wait with no sign of an active review, that review is still owed: send
one new request only if the user told you to, and otherwise report it as outstanding. Don't repeat
replies, or request a review of an unchanged head that has already had one.

## Reporting

- List findings not actioned, each with a one-line reason.
- Report genuine out-of-scope defects and ask whether to file an issue. Don't fix them or create
  one.
- A clean CodeRabbit review posts "No actionable comments" and a Merge Risk badge instead of the
  `REVIEW.md` format. Once it is confirmed to cover the current head, treat it as clean only if
  Merge Risk is low or minimal. Otherwise, assess further before reporting the PR ready.
