---
name: simplification-review
description: Review proposed Autoheal dependencies, workflows, automation, tooling, or infrastructure for simpler maintainable alternatives before implementation, or review a finished local diff for bloated tests and code that can be cut.
---

# Simplification Review

Two modes: a proposal review (below) and a finished-diff review (last section).

## Proposal review

Use when a proposal adds or significantly changes dependencies, CI/CD, release/version automation,
build/development tooling, configuration machinery, generic utilities, or repository infrastructure.
This is an on-demand review, not a required phase for every change.

Before designing custom machinery, check these in order:

1. Existing Autoheal code
2. Existing dependencies
3. GitHub / GitHub Actions, including repository settings such as rulesets. A setting only the
   owner can change is still an option: propose it rather than replacing it with code.
4. Docker / Compose
5. The language or runtime standard library
6. Established third-party tools or actions
7. Simplifying or removing the requirement
8. Only then, custom code

For non-trivial tooling choices, weigh:

- maintenance burden
- maturity and adoption
- security and release activity
- integration complexity
- lock-in and operational cost

Don't add a dependency merely to remove a small amount of code, and don't assume third-party
software is automatically better. Recommend the smallest maintainable approach with a brief
rationale and any material trade-offs. Don't change files as part of this review.

A best-effort guard, such as a hook or a deny pattern, stays best effort: list its known gaps
rather than growing it to cover every case.

## Finished-diff review

Use on the local diff against `origin/main` (run `git fetch origin main` first), after the work
passes validation. Ask:

- Are the tests proportionate to the change?
- Does an existing helper, fixture or dependency already do this?
- Is there a speculative branch or abstraction nothing exercises?
- Can part of the diff be dropped without changing behaviour?

List the proposed cuts and don't change files; the session decides which to apply, and the PR
description says what was dropped and why. A cut that lowers coverage or the mutation score is not
a simplification.
