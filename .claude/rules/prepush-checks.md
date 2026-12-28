# Pre-push checks

Targeted checks around a push, so that CI doesn't find what you could have found locally.
`.claude/rules/testing.md` says how much to run.

## 1. Sync first

Before the first push of a session, and after any pause, run `git fetch origin <branch>` if the branch
already exists on the remote. If the remote has commits you don't have, merge them with
`git merge origin/<branch>`, not a rebase. This is separate from merging `origin/main`, which
`.claude/rules/branch-currency.md` covers.

## 2. Lint the file types you changed

`.linter-rules/.mega-linter.yml` lists the linters, and most configs are in `.linter-rules/`. Run every
linter for each file type you changed. If you changed a linter's config, run that linter on the files
it affects. Only comment-only edits are exempt, as `.claude/rules/testing.md` defines them.

- **Markdown:** markdownlint, which limits lines to 100 characters (`MD013`), and
  `npx markdown-table-formatter --check <file>`. A table can pass the first and fail the second.
- **Python:** pyright, including on files that use the code you changed, and ruff on the files you
  changed only (unless you changed its config), with `--config .linter-rules/.ruff.toml`. Without
  that option ruff uses its defaults and reformats unrelated code.
- **Static analysis:** what the repository's rules flag in the code you touched, such as Semgrep's on
  logging calls.

## 3. Python version and coverage

Run the unit tests under the Python version the `Dockerfile` targets, with a path under
`app/tests/unit/`. The system `python3` may be older and fail to import the test fixtures.

```bash
uv run --python "$(sed -En 's/^FROM python:([0-9.]+).*/\1/p' Dockerfile | head -1)" \
  --with-requirements requirements-dev.txt pytest <path>
```

When you add or change Python code, add `--cov=<module>` for the modules you touched, and test the new
branches, including failure and startup paths. When behaviour changes, check that existing tests still
reach the paths they were written for: a test can keep passing without exercising its error path.

## 4. SonarCloud, after each push

SonarCloud only analyses the pushed head of a PR. Check it after each push, and right after opening
the PR, instead of waiting for CI to fail. Wait until its check on the pushed head has completed
(`commits/<sha>/check-runs`), then run:

```bash
curl -sS "https://sonarcloud.io/api/project_pull_requests/list?project=TommyE123_docker-autoheal"
curl -sS "https://sonarcloud.io/api/issues/search?componentKeys=TommyE123_docker-autoheal&pullRequest=<N>&resolved=false"
```

The first call shows the commit analysed for each PR. Trust the second only once that matches the
pushed head, because it also returns `"total":0` with HTTP 200 for an unanalysed head, a wrong PR
number or a wrong key. Never report a count you haven't read. Fix issues the PR introduced, and leave
pre-existing ones alone.

Take coverage from the `output.title` of the `codecov/patch` and `codecov/project` check runs once
they have completed. Codecov's PR comment can show a stale base. SonarCloud doesn't import coverage,
so its "Coverage on New Code" always reads 0.0%, which is not a failure.

## 5. Docs, searched by concept

When behaviour changes, search `docs/` and the README for the concept (for example "authentication"),
not only the phrases you expect. Update any statement the change makes false.

## 6. PR descriptions

State only what is true when you write it, and update the description when the work changes, including
figures such as the number of tests. Don't describe a check you have replaced, and don't promise to
report results later.
