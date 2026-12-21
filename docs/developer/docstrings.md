# Docstring policy

Ruff's missing-docstring rules `D100`, `D101`, `D103` and `D104` are enabled in
`.linter-rules/.ruff.toml`. This page records the policy behind that configuration (issue #8,
Phase 9 of the Ruff programme), the baseline it was based on, and the findings that are
deliberately not remediated.

## Baseline (before Phase 9)

Measured with `ruff check <path> --select D` (Ruff 0.16.9, target `py315`, preview off,
Dockerfile `python:3.15-slim`, commit `dd3742f`). `D` was previously not selected. The complete
per-rule counts and the findings by file and line are in the
[issue #8 comments](https://github.com/TommyE123/docker-autoheal/issues/8).

| Scope                         | Findings |
|-------------------------------|----------|
| `app/` excluding `app/tests/` | 737      |
| `app/tests/`                  | 2,098    |
| `.github/scripts`             | 7        |
| `.claude/hooks`               | 2        |

Of the 737 findings in `app/` outside the tests, 51 are missing docstrings (all read
individually) and 686 are style findings on docstrings that already exist. The style findings
were classified automatically and 14 of them were read as a sample, about 2%. The sample is not
an assessment of every style finding.

## Policy

- **Gate:** `D100`, `D101`, `D103` and `D104` apply to every Python file Ruff lints except
  tests: `app/` outside `app/tests/`, `.github/scripts`, `.claude/hooks`, and any new Python
  file outside tests. `.claude/hooks` is included on purpose.
- **Tests:** `app/tests/` ignores `D` through `per-file-ignores`. Test docstrings are not a
  documentation surface.
- **Public API:** this is an application, not a library. What matters is the HTTP API (routes
  and their request and response models), the configuration schema, and what each package is
  for. A Python name without a leading underscore is not automatically public API.
- **What a docstring says:** the purpose and the externally observable behaviour, in terms
  of what a caller or reader needs. Describe parameters, return values, exceptions and side
  effects only when the signature does not already say it. Don't restate the name or the
  implementation, and don't state guarantees (ordering, idempotency, thread safety,
  persistence) the code does not provide.
- **Private code:** not required to have docstrings. Most already has them (129 of 135
  private functions and methods), and the existing ones are not rewritten.
- **FastAPI and Pydantic:** a route handler's docstring becomes the OpenAPI operation
  description, and a Pydantic model's docstring becomes its schema `description`. Treat both as
  user-visible text and compare `app.openapi()` before and after changing them.
- **User documentation:** don't copy it into docstrings. Link to it or leave it where it is.
- **Exceptions:** `app/models/__init__.py` ignores `D104` through `per-file-ignores`. The package
  holds no modules and nothing imports it, so a docstring would only describe its current
  (empty) contents, which goes stale as soon as a module is added.

## Retained findings

| Rule                                                                           | Findings in `app/` | Reason                                                                                                                                                                                                                                                                                                                                                     |
|--------------------------------------------------------------------------------|--------------------|------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `D102`                                                                         | 20                 | A deliberate decision. 17 are `DockerClient` Protocol stubs (14) and standard-library overrides (3) whose documentation is elsewhere. 3 (`UptimeKumaMonitor.get_container_status`, `is_container_mapped`, `should_restart_from_uptime_kuma`) would be useful, but gating `D102` would force the other 17 or need per-file carve-outs.                      |
| `D107`                                                                         | 4                  | Three trivial constructors already covered by their class docstring (`MaskedCredentialError`, `RestartTracker`, `AutoHealService`). `ConfigManager.__init__` does real I/O and would be better described in its class docstring.                                                                                                                           |
| `D200`, `D202`, `D205`, `D209`, `D212`, `D400`, `D401`, `D411`, `D413`, `D415` | 686                | The project has no adopted docstring convention: summaries start on the first or second line, and Google-style sections are used without a stated standard. They sit on docstrings that exist, 72 of the D400/D415 findings are on route handlers, where a text change alters the OpenAPI document, and an automatic fix needs a review of each docstring. |
| all `D` rules in `app/tests/`                                                  | 2,098 (tests)      | Out of scope; ignored in `per-file-ignores`.                                                                                                                                                                                                                                                                                                               |
| `D401` in `.github/scripts`                                                    | 7                  | Style rule, same reason as above.                                                                                                                                                                                                                                                                                                                          |

These findings are not protected by a ratchet. There is no baseline file and nothing in CI stops
them from increasing: a new violation of a rule outside the gate is not detected. The counts are
a measurement at one commit.

## Ruff programme close-out

With this phase (issue #8) the nine-phase Ruff programme is closed. Closing it does not mean every
planned rule family is enabled: at close-out `G` and `TRY` were not selected. `G` (logging format)
was enabled afterwards in [#518](https://github.com/TommyE123/docker-autoheal/issues/518); `TRY` is
still not selected. Further Ruff work is normal maintenance or a separately scoped follow-up issue,
not an implied Phase 10.

**Enforced.** Every family selected in `.linter-rules/.ruff.toml` runs in MegaLinter on each pull
request. That includes `ANN`, with the exceptions in [type-annotations.md](type-annotations.md),
the four docstring rules on this page, `G`
([#518](https://github.com/TommyE123/docker-autoheal/issues/518)), and the nine zero-finding
families enabled by
[#522](https://github.com/TommyE123/docker-autoheal/issues/522): `FAST`, `PGH`, `T10`, `SLOT`,
`FLY`, `INP`, `ICN`, `INT` and `YTT`. When they were enabled, each had no findings in `app`,
`.github/scripts` and `.claude/hooks`, and a repository-wide
`ruff check --config .linter-rules/.ruff.toml .` was also clean.

**Measured, not enforced.** The retained findings: the `D` rules in the table above, and the `ANN`
findings listed in [type-annotations.md](type-annotations.md). Nothing detects a new violation of a
rule that is not selected, and no baseline file or ratchet protects the existing counts.

**Not enabled.**

- `TRY` (exception handling) had 88 findings in production code and 52 in tests when measured.
  [#519](https://github.com/TommyE123/docker-autoheal/issues/519) covers `TRY400`, `TRY401` and
  `TRY300`; `TRY003` and `TRY301` are proposed as ignored there, with reasons.
- `FA` (future annotations) is not selected because it conflicts with the policy in
  [type-annotations.md](type-annotations.md). It had no findings when measured.
- `A` (builtin shadowing) is not selected. It has one finding, `A002` at
  `app/tests/unit/test_dev_stack_files.py:260`, where `log_message(self, format, *args)` overrides
  `BaseHTTPRequestHandler.log_message`. The owner decides whether to rename or add a justified
  `noqa`.
- `TD` (todo-comment rules) and `FIX` (fixme/todo markers) had no findings when measured, but
  they were not in the set that #522 required, so they stay unselected until the owner decides.

**Other open follow-ups** (none of them is part of this programme):

- [#520](https://github.com/TommyE123/docker-autoheal/issues/520): `FURB`.
- [#521](https://github.com/TommyE123/docker-autoheal/issues/521): ban `typing.TYPE_CHECKING`.
- [#523](https://github.com/TommyE123/docker-autoheal/issues/523): blind `except` handlers (`BLE`).
- [#524](https://github.com/TommyE123/docker-autoheal/issues/524): extra pyright checks.
