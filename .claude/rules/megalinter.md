# MegaLinter findings

MegaLinter is configured in `.linter-rules/.mega-linter.yml` and runs on pull requests to `main`.

1. Read the check's output, and sort each finding into one of three groups:
   - introduced by the PR
   - worsened by the PR: it was there before, and the PR adds more violations
   - already there and unrelated
2. Fix the first two groups in the code itself. Leave the third alone unless the task is to clean it
   up.
3. Validate the fix under `.claude/rules/testing.md`, then commit and push under `CLAUDE.md`.
   MegaLinter's own run stays authoritative.

## Do not game it

Never hide a genuine finding the PR is responsible for. That rules out:

- disabling a linter, or adding an unnecessary exclusion or suppression
- weakening rules, thresholds (coverage included) or severity levels
- removing legitimate code, or weakening or removing tests, to satisfy a linter or improve coverage
- any other way around CI

Change `.linter-rules/.mega-linter.yml`, including how it treats findings that were already there,
only when the task explicitly asks for it.
