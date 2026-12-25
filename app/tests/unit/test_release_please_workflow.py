"""Contract checks for the Release Please integration.

Release Please itself owns Conventional-Commits parsing and SemVer
calculation - these tests don't reimplement or re-verify that. They pin
down the handful of things this repository's own configuration and
workflow must get right: the bootstrap point, the starting version, and
that Docker publishing is gated on - and consumes - Release Please's own
output rather than recalculating anything.
"""

import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = (REPO_ROOT / ".github" / "workflows" / "release-please.yml").read_text(encoding="utf-8")
MUTATION_UPDATER = (REPO_ROOT / ".github" / "workflows" / "update-mutation-results.yml").read_text(
    encoding="utf-8"
)
AUTO_MERGE_WORKFLOW = (
    REPO_ROOT / ".github" / "workflows" / "release-please-auto-merge.yml"
).read_text(encoding="utf-8")


def test_config_bootstraps_from_the_initial_import_commit():
    config = json.loads((REPO_ROOT / "release-please-config.json").read_text())

    # This is the repository's initial import commit, at version 2.3.0.
    # Bootstrapping here stops release-please from treating that import as an
    # unreleased change.
    assert config["bootstrap-sha"] == "b73516ce24472171f4279f126e57fca5f82235cd"
    assert config["packages"]["."]["release-type"] == "simple"

    # Release notes live on GitHub Releases, not a committed CHANGELOG.md.
    assert config["skip-changelog"] is True

    expected_sections = {
        "feat": "Features",
        "fix": "Bug Fixes",
        "deps": "Dependencies",
        "perf": "Performance Improvements",
        "revert": "Reverts",
        "chore": "Chores",
        "docs": "Documentation",
        "style": "Styles",
        "refactor": "Refactors",
        "test": "Tests",
        "build": "Build System",
        "ci": "Continuous Integration",
    }

    actual_sections = {
        section["type"]: section["section"]
        for section in config["changelog-sections"]
        if not section.get("hidden")
    }

    assert actual_sections == expected_sections


def test_mutation_commits_are_hidden_from_release_notes():
    config = json.loads((REPO_ROOT / "release-please-config.json").read_text())

    sections = {section["type"]: section for section in config["changelog-sections"]}
    assert sections["mutation"].get("hidden") is True
    assert not sections["feat"].get("hidden")
    assert not sections["fix"].get("hidden")


def test_mutation_updater_push_trigger_ignores_only_the_badge_and_keeps_dispatch():
    # paths-ignore skips a push only when every changed file is ignored, so a
    # badge-only push does not loop but a mixed or code push still runs.
    expected = (
        "  push:\n"
        "    branches:\n"
        "      - main\n"
        "    paths-ignore:\n"
        '      - ".github/badges/mutation.json"\n'
        "  workflow_dispatch:\n"
    )
    assert expected in MUTATION_UPDATER
    assert "    paths:" not in MUTATION_UPDATER


def test_mutation_updater_skips_release_merges_but_not_dispatch():
    assert (
        "if: \"${{ github.event_name == 'workflow_dispatch' || "
        "!startsWith(github.event.head_commit.message, 'chore(main): release') }}\""
    ) in MUTATION_UPDATER
    # Job-level, so a skipped run never takes the group from a queued real run.
    assert "\nconcurrency:" not in MUTATION_UPDATER
    assert "    concurrency:\n      group: update-mutation-results" in MUTATION_UPDATER


def test_mutation_updater_keeps_stale_result_and_badge_only_safeguards():
    assert "steps.fresh.outputs.current == 'true'" in MUTATION_UPDATER
    # Main moving only by badge-only commits (the updater's own merge) is not stale.
    assert "compare/$head...$current" in MUTATION_UPDATER
    assert '.status == \\"ahead\\"' in MUTATION_UPDATER
    assert 'all(. == \\"$BADGE_FILE\\")' in MUTATION_UPDATER
    assert "add-paths: .github/badges/mutation.json" in MUTATION_UPDATER
    assert '[ "$files" = "$BADGE_FILE" ]' in MUTATION_UPDATER


def test_manifest_starts_from_the_actual_last_released_version():
    manifest = json.loads((REPO_ROOT / ".release-please-manifest.json").read_text())

    # release-please bumps this on every Release PR, so pin the shape (a
    # real SemVer, not a fresh-repo default) rather than a specific version -
    # a literal here would fail on every open Release PR by design.
    version = manifest["."]
    assert version not in ("0.0.0", "0.1.0")
    assert re.fullmatch(r"\d+\.\d+\.\d+", version)


def test_version_file_matches_the_manifest():
    # The "simple" release-type maintains version.txt as its version file -
    # it must exist and agree with the manifest, or release-please's next
    # bump would be calculated from the wrong starting point.
    manifest = json.loads((REPO_ROOT / ".release-please-manifest.json").read_text())
    assert (REPO_ROOT / "version.txt").read_text(encoding="utf-8").strip() == manifest["."]


def test_api_version_is_bumped_by_release_please_and_matches_the_manifest():
    config = json.loads((REPO_ROOT / "release-please-config.json").read_text())
    manifest = json.loads((REPO_ROOT / ".release-please-manifest.json").read_text())

    # Release Please only rewrites a file listed in extra-files, and only on
    # lines carrying the x-release-please-version annotation. Both halves are
    # needed, or the version shown in /api/swagger and /api/openapi.json silently goes
    # stale again at the next release.
    assert "app/api/api.py" in config["packages"]["."]["extra-files"]

    api_source = (REPO_ROOT / "app" / "api" / "api.py").read_text(encoding="utf-8")
    annotated = [line for line in api_source.splitlines() if "x-release-please-version" in line]
    assert len(annotated) == 1
    assert f'version="{manifest["."]}"' in annotated[0]


def test_docker_job_only_runs_when_a_release_was_actually_created():
    # Whole lines, so that neither a commented-out nor a widened condition passes
    assert re.search(
        r"^    if: needs\.release-please\.outputs\.release_created == 'true'$",
        _job_block(WORKFLOW, "docker-release"),
        re.MULTILINE,
    )
    assert re.search(
        r"^      release_created: \$\{\{ steps\.release\.outputs\.release_created \}\}$",
        _job_block(WORKFLOW, "release-please"),
        re.MULTILINE,
    )


def test_beta_job_runs_after_release_please_regardless_of_release_creation():
    beta_job_match = re.search(r"(?ms)^  beta-build:\n(.*?)(?=^  [\w-]+:\n|\Z)", WORKFLOW)
    assert beta_job_match is not None
    beta_job = beta_job_match.group(1)

    assert re.search(r"^    needs: release-please$", beta_job, re.MULTILINE)
    assert "release_created" not in beta_job


def test_docker_job_consumes_the_release_please_tag_not_its_own_calculation():
    assert "type=raw,value=${{ needs.release-please.outputs.tag_name }}" in WORKFLOW
    assert "type=raw,value=latest" in WORKFLOW
    # No independent version math (git tag/describe based calculation) left behind.
    assert "git tag" not in WORKFLOW
    assert "git describe" not in WORKFLOW


def test_release_please_and_docker_publish_are_one_workflow_run():
    # Same-workflow job gating (needs:/if:), not a second workflow waiting on
    # a tag/release event - see the workflow's own comments for why.
    assert "on:\n  push:\n    branches:\n      - main" in WORKFLOW
    assert "needs: release-please" in WORKFLOW


def test_docker_publishing_targets_are_unchanged():
    assert "docker.io/${{ vars.DOCKERHUB_USERNAME }}/docker-autoheal" in WORKFLOW
    assert "ghcr.io/${{ github.repository_owner }}/docker-autoheal" in WORKFLOW
    assert "linux/amd64,linux/arm64" in WORKFLOW


def test_beta_job_only_keeps_beta_on_docker_hub_and_prunes_old_ghcr_beta_tags():
    assert "type=raw,value=beta" in WORKFLOW
    assert "type=raw,value=beta-{{sha}}" in WORKFLOW
    assert "delete-tags:" in WORKFLOW
    assert "beta-[0-9a-f]{7}" in WORKFLOW
    assert "keep-n-tagged: 20" in WORKFLOW
    assert "exclude-tags:" in WORKFLOW
    assert "^beta$|^latest$" in WORKFLOW
    assert "steps.meta-dockerhub.outputs.tags" in WORKFLOW
    assert "steps.meta-ghcr.outputs.tags" in WORKFLOW


def test_release_please_uses_a_non_default_token_so_its_pr_gets_normal_checks():
    # The default GITHUB_TOKEN is deliberately prevented by GitHub from
    # triggering other workflow runs, so a Release PR authored with it never
    # gets validate-title/unit-tests run and can never satisfy Protect Main.
    assert "token: ${{ secrets.RELEASE_PLEASE_TOKEN }}" in WORKFLOW


def test_weekly_workflow_is_dispatch_only_while_the_github_schedule_is_disabled():
    # GitHub's schedule event was not firing for this repository, so the
    # weekly run is triggered externally through workflow_dispatch instead.
    assert "workflow_dispatch:" in AUTO_MERGE_WORKFLOW
    assert "\n  schedule:" not in AUTO_MERGE_WORKFLOW


def test_weekly_workflow_has_a_race_safe_concurrency_group():
    assert "group: release-please-auto-merge" in AUTO_MERGE_WORKFLOW
    assert "cancel-in-progress: false" in AUTO_MERGE_WORKFLOW


def test_weekly_workflow_matches_the_release_pr_by_repository_specific_characteristics():
    # Title/version is explicitly excluded as the selector since it changes
    # every release; match on the PR's stable, repository-specific shape.
    assert '--base main --state open --label "autorelease: pending"' in AUTO_MERGE_WORKFLOW
    assert '.headRefName == "release-please--branches--main"' in AUTO_MERGE_WORKFLOW
    assert ".headRepositoryOwner.login == $owner" in AUTO_MERGE_WORKFLOW
    assert ".headRepository.name == $repo" in AUTO_MERGE_WORKFLOW


def test_weekly_workflow_does_not_match_on_author():
    # release-please.yml authenticates with a PAT (RELEASE_PLEASE_TOKEN), so
    # the Release PR is authored by that PAT's account, not
    # github-actions[bot]. Matching on author would silently stop finding
    # the PR the moment that token started being used.
    assert ".author.login" not in AUTO_MERGE_WORKFLOW
    assert "number,author," not in AUTO_MERGE_WORKFLOW


def test_weekly_workflow_fails_safely_on_multiple_matches_without_merging():
    assert 'count" -eq 1' in AUTO_MERGE_WORKFLOW
    assert "exit 1" in AUTO_MERGE_WORKFLOW
    assert "expected at most 1" in AUTO_MERGE_WORKFLOW


def test_weekly_workflow_is_idempotent_when_auto_merge_already_enabled():
    assert "autoMergeRequest != null" in AUTO_MERGE_WORKFLOW
    assert "already_enabled" in AUTO_MERGE_WORKFLOW


def test_weekly_workflow_delegates_to_native_auto_merge_only():
    # Must enable native auto-merge and get out of the way - no polling,
    # no manual merge, no re-implementation of check/approval logic.
    assert "gh pr merge" in AUTO_MERGE_WORKFLOW
    assert "--auto" in AUTO_MERGE_WORKFLOW
    assert "--squash" in AUTO_MERGE_WORKFLOW
    assert "sleep" not in AUTO_MERGE_WORKFLOW
    assert "while" not in AUTO_MERGE_WORKFLOW


def _job_block(workflow: str, job: str) -> str:
    """Return the text of one top-level job, up to the next job or the end."""
    match = re.search(
        rf"^  {re.escape(job)}:\n(.*?)(?=^  \S|\Z)", workflow, re.MULTILINE | re.DOTALL
    )
    assert match, f"job {job!r} not found"
    return match.group(1)


def test_weekly_workflow_uses_least_privilege_permissions():
    # gh authenticates with the RELEASE_PLEASE_TOKEN PAT, so neither the
    # workflow nor the job needs any GITHUB_TOKEN permission.
    assert re.search(r"^permissions: \{\}$", AUTO_MERGE_WORKFLOW, re.MULTILINE)
    job = _job_block(AUTO_MERGE_WORKFLOW, "auto-merge-release-pr")
    assert re.search(r"^    permissions: \{\}$", job, re.MULTILINE)
    assert not re.search(r"^\s*[\w-]+: (read|write)\b", job, re.MULTILINE)
    # With no default-token permissions, the job only works on the PAT.
    assert re.search(
        r"^      GH_TOKEN: \$\{\{ secrets\.RELEASE_PLEASE_TOKEN \}\}$", job, re.MULTILINE
    )


def test_release_please_job_holds_no_github_token_permissions():
    # The action authenticates with the RELEASE_PLEASE_TOKEN PAT, so the
    # job grants the default token nothing.
    job = _job_block(WORKFLOW, "release-please")
    assert re.search(r"^    permissions: \{\}$", job, re.MULTILINE)
    assert not re.search(r"^\s*[\w-]+: (read|write)\b", job, re.MULTILINE)
    assert re.search(
        r"^          token: \$\{\{ secrets\.RELEASE_PLEASE_TOKEN \}\}$", job, re.MULTILINE
    )


def test_weekly_workflow_enables_auto_merge_with_the_non_default_token():
    # gh pr merge --auto authenticates via GH_TOKEN. The default
    # GITHUB_TOKEN can have its resulting merge-completion push suppressed
    # from triggering release-please.yml's own push trigger - the same
    # class of problem release-please.yml itself was fixed for.
    assert "GH_TOKEN: ${{ secrets.RELEASE_PLEASE_TOKEN }}" in AUTO_MERGE_WORKFLOW
    assert "GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}" not in AUTO_MERGE_WORKFLOW


# Jobs that skip for a badge-only PR, per workflow. The smoke test has its own test below, and
# so does unit-tests (the required check).
BADGE_SKIPPED_JOBS = {
    "tests": ["frontend-tests"],
    "docker-build": ["build-amd64", "arm64-startup"],
    "mega-linter": ["megalinter"],
}


def test_badge_only_pr_skips_ci_without_path_filters_or_failing_open():
    # A workflow-level paths filter would leave the required unit-tests check pending, so the
    # skip is per job. !cancelled() keeps a failed `changes` job from skipping the real checks.
    for name, skipped_jobs in BADGE_SKIPPED_JOBS.items():
        text = (REPO_ROOT / ".github" / "workflows" / f"{name}.yml").read_text(encoding="utf-8")
        triggers, jobs = text.split("\njobs:\n", 1)
        assert "paths" not in triggers
        assert "uses: ./.github/workflows/badge-only-check.yml" in jobs
        for job in skipped_jobs:
            block_match = re.search(rf"(?ms)^  {job}:\n(.*?)(?=^  [\w-]+:\n|\Z)", jobs)
            assert block_match is not None
            block = block_match.group(1)
            assert re.search(r"^    needs: changes$", block, re.MULTILINE), (name, job)
            assert (
                "    if: ${{ !cancelled() && needs.changes.outputs.badge-only != 'true' }}\n"
                in block
            ), (name, job)


def test_smoke_test_still_runs_when_the_changes_job_fails_and_skips_with_the_build():
    # success() also checks ancestors, so without !cancelled() a failed `changes` job would skip it
    # even though build-amd64 ran; the result check keeps it skipped when the build is skipped.
    text = (REPO_ROOT / ".github" / "workflows" / "docker-build.yml").read_text(encoding="utf-8")
    job_match = re.search(r"(?ms)^  smoke-test:\n(.*?)(?=^  [\w-]+:\n|\Z)", text)
    assert job_match is not None
    job = job_match.group(1)

    assert re.search(r"^    needs: build-amd64$", job, re.MULTILINE)
    assert "    if: ${{ !cancelled() && needs.build-amd64.result == 'success' }}\n" in job


def test_required_unit_tests_job_always_runs_and_validates_the_badge_for_badge_only_prs():
    text = (REPO_ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
    job_match = re.search(r"(?ms)^  unit-tests:\n(.*?)(?=^  [\w-]+:\n|\Z)", text)
    assert job_match is not None
    job = job_match.group(1)

    # A job skipped by `if` counts as passing for the required check, so it must not be skipped.
    assert "    if: ${{ !cancelled() }}\n" in job
    assert (
        "if: ${{ needs.changes.outputs.badge-only == 'true' }}\n        run: .github/scripts/validate-badge.sh"
        in job
    )
    # Every expensive step is skipped for a badge-only PR.
    for step in (
        "Install dependencies",
        "Run unit tests with coverage",
        "Upload coverage reports to Codecov",
    ):
        assert (
            f"name: {step}\n        if: ${{{{ needs.changes.outputs.badge-only != 'true' }}}}"
            in job
        )
