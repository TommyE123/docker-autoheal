# How much to validate

CI does the full repository validation. Locally, use the smallest check that covers the change, so
that credits aren't spent repeating CI's work.

| Change                                                                                        | Validation                                  |
|-----------------------------------------------------------------------------------------------|---------------------------------------------|
| Comments only, unless a tool reads them (such as `noqa`)                                      | None                                        |
| Anything else, including prose in Markdown, docstrings, help text and text read at runtime    | The smallest relevant test or check         |
| Shared code, integration behaviour, test infrastructure, configuration, or several components | Broader tests over everything it can affect |

- Before running a check, decide whether the change can affect what it validates. Another check having
  run, a reviewer's comment, or an unrelated change to the tree is not a reason to run it again.
- Once CI passes, treat it as the baseline. After a small review fix, use targeted validation unless
  the affected area grows.
- Don't reproduce the whole CI pipeline locally unless you are investigating a CI failure or were
  asked to.
- Don't inspect unchanged files, workflows or history again without a reason.
