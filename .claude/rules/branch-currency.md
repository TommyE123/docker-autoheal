# Keeping the PR branch current with main

A PR branch being behind `main` is normal and usually harmless. Update it when any of these is
true, and not otherwise:

- GitHub reports a conflict with `main`.
- A required check or a branch-protection rule needs the branch to be up to date.
- The work depends on, or could be invalidated by, something that changed in `main`. For example, the
  code being fixed was modified, or CI fails for a reason already fixed on `main`.

Don't update it merely because `main` moved, and don't check again on every push.

To update, merge rather than rebase, so that pushed commits aren't rewritten:

```bash
git fetch origin main
git merge origin/main
```

Then:

1. Resolve conflicts by understanding both changes. Never accept one side automatically.
2. Re-run targeted validation for the changed code.
3. Push under `CLAUDE.md`, and let CI do the full validation.
