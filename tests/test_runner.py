from __future__ import annotations

import base64
import json
import os
import subprocess

import pytest

from maintenance import runner
from maintenance.config import load_config
from maintenance.runner import (
    RunnerError,
    _checks_environment,
    _matrix_checks,
    forbidden_paths,
)


def _matrix(**overrides):
    value = {
        "repository": "acme/service",
        "commit_author_name": "Maintenance Bot",
        "commit_author_email": "bot@example.com",
        "model": "auto",
        "base_branch": "main",
        "checks": [["python", "-m", "pytest"]],
        "draft_pr": True,
        "dry_run": False,
    }
    value.update(overrides)
    return json.dumps(value)


def _prepare_changed_tree(monkeypatch, paths=None):
    monkeypatch.delenv("MAINTENANCE_BASE_SHA", raising=False)
    monkeypatch.delenv("MAINTENANCE_BASE_BRANCH", raising=False)
    monkeypatch.setattr(runner, "_git_status", lambda cwd: b" M src/app.py\0")
    monkeypatch.setattr(runner, "changed_paths", lambda cwd: paths or ["src/app.py"])
    monkeypatch.setattr(runner, "has_open_automated_pr", lambda repository, cwd: False)


def _write_pr_metadata(cwd, **overrides):
    metadata = {
        "title": "refactor: simplify app startup",
        "description": "Removes duplicate startup logic so initialization stays consistent.",
    }
    metadata.update(overrides)
    (cwd / ".git").mkdir()
    (cwd / runner.PR_METADATA_PATH).write_text(json.dumps(metadata), encoding="utf-8")


def test_forbidden_paths_include_nested_gitmodules_and_sensitive_directories():
    paths = [
        "src/module.py",
        ".github/workflows/ci.yml",
        ".GitHub/Workflows/release.yml",
        ".github/actions/release/action.yml",
        "vendor/.gitmodules",
        "nested/.GitModules",
        "docs/workflows-not-actions.md",
    ]

    assert forbidden_paths(paths) == [
        ".GitHub/Workflows/release.yml",
        ".github/actions/release/action.yml",
        ".github/workflows/ci.yml",
        "nested/.GitModules",
        "vendor/.gitmodules",
    ]


def test_matrix_requires_at_least_one_check():
    with pytest.raises(RunnerError, match="at least one command"):
        _matrix_checks({"checks": []})


def test_run_checks_rejects_empty_check_list(tmp_path):
    with pytest.raises(RunnerError, match="at least one command"):
        runner._run_checks([], tmp_path)


def test_matrix_rejects_control_characters_in_checks():
    with pytest.raises(RunnerError, match="control characters"):
        _matrix_checks({"checks": [["python", "-m\n", "pytest"]]})


def test_configured_checks_do_not_receive_workflow_tokens(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "maintenance-pat")
    monkeypatch.setenv("GITHUB_TOKEN", "workflow-token")
    monkeypatch.setenv("VIRTUAL_ENV", "/opt/orchestrator/.venv")
    monkeypatch.setenv("PATH", f"/opt/orchestrator/.venv/bin{os.pathsep}/usr/bin")

    environment = _checks_environment()

    assert "GH_TOKEN" not in environment
    assert "GITHUB_TOKEN" not in environment
    assert "VIRTUAL_ENV" not in environment
    assert environment.get("PATH") == "/usr/bin"


@pytest.mark.parametrize(
    "repository",
    ["owner/../repo", "owner/repo/name", "-owner/repo", "owner/.repo", "owner/repo name"],
)
def test_finalizer_rejects_malformed_repository_identifiers(repository):
    with pytest.raises(RunnerError, match="matrix repository"):
        runner.finalize(_matrix(repository=repository))


def test_push_token_is_passed_outside_command_line(monkeypatch, tmp_path):
    monkeypatch.setenv("GH_TOKEN", "secret-token")
    monkeypatch.setenv("GITHUB_TOKEN", "workflow-token")
    captured = {}

    def fake_checked(command, cwd, *, env=None, capture_output=False):
        captured["command"] = command
        captured["env"] = env

    monkeypatch.setattr(runner, "_checked", fake_checked)

    runner._git_with_app_token(["push", "origin", "maintenance/test"], tmp_path, "secret-token")

    rendered_command = " ".join(captured["command"])
    encoded = base64.b64encode(b"x-access-token:secret-token").decode("ascii")
    assert "secret-token" not in rendered_command
    assert encoded not in rendered_command
    assert "core.hooksPath=/dev/null" in rendered_command
    assert "core.fsmonitor=false" in rendered_command
    assert "credential.helper=" in rendered_command
    assert "GH_TOKEN" not in captured["env"]
    assert "GITHUB_TOKEN" not in captured["env"]
    assert captured["env"]["GIT_CONFIG_KEY_0"] == "http.extraheader"
    assert captured["env"]["GIT_CONFIG_VALUE_0"] == f"AUTHORIZATION: basic {encoded}"


def test_finalize_dry_run_checks_without_publishing(monkeypatch, tmp_path, capsys):
    _prepare_changed_tree(monkeypatch)
    _write_pr_metadata(tmp_path)
    checked = []
    monkeypatch.setattr(runner, "_run_checks", lambda checks, cwd: checked.extend(checks))

    def unexpected_checked(*args, **kwargs):
        raise AssertionError("dry run attempted a publishing command")

    monkeypatch.setattr(runner, "_checked", unexpected_checked)

    assert runner.finalize(_matrix(dry_run=True), tmp_path) == 0
    assert checked == [["python", "-m", "pytest"]]
    assert "no branch, commit, push, or pull request" in capsys.readouterr().out


def test_finalize_rejects_changed_base_revision(monkeypatch, tmp_path):
    monkeypatch.setenv("MAINTENANCE_BASE_SHA", "a" * 40)
    monkeypatch.setattr(runner, "_git_head", lambda cwd: "b" * 40)

    with pytest.raises(RunnerError, match="changed HEAD"):
        runner.finalize(_matrix(), tmp_path)


def test_finalize_rejects_forbidden_changes_created_by_checks(monkeypatch, tmp_path):
    _prepare_changed_tree(monkeypatch)
    path_sets = iter([["src/app.py"], ["src/app.py", ".github/workflows/ci.yml"]])
    monkeypatch.setattr(runner, "changed_paths", lambda cwd: next(path_sets))
    monkeypatch.setattr(runner, "_run_checks", lambda checks, cwd: None)

    with pytest.raises(RunnerError, match="configured checks changed forbidden paths"):
        runner.finalize(_matrix(dry_run=True), tmp_path)


def test_finalize_stages_commits_pushes_and_creates_pr(monkeypatch, tmp_path):
    _prepare_changed_tree(monkeypatch)
    _write_pr_metadata(tmp_path)
    monkeypatch.setenv("GH_TOKEN", "secret-token")
    monkeypatch.setattr(runner, "_run_checks", lambda checks, cwd: None)
    monkeypatch.setattr(runner, "_maintenance_branch", lambda: "maintenance/test")
    commands = []
    environments = []

    class Result:
        stdout = ""

    def fake_checked(command, cwd, *, env=None, capture_output=False):
        commands.append(command)
        environments.append(env)
        return Result()

    def fake_git_bytes(command, cwd):
        if command == runner._git_command("diff", "--cached", "--name-only", "-z"):
            return b"src/app.py\0"
        if command == runner._git_command("diff", "--cached", "--raw", "-z"):
            return b":100644 100644 1111111 2222222 M\0src/app.py\0"
        raise AssertionError(f"unexpected git_bytes command: {command}")

    pushed = []
    created = []
    monkeypatch.setattr(runner, "_checked", fake_checked)
    monkeypatch.setattr(runner, "_git_bytes", fake_git_bytes)
    monkeypatch.setattr(runner, "_git_with_app_token", lambda command, cwd, token: pushed.append((command, token)))
    monkeypatch.setattr(runner, "_create_pr", lambda *args: created.append(args))

    assert runner.finalize(_matrix(), tmp_path) == 0
    assert runner._git_command("switch", "--create", "maintenance/test") in commands
    assert runner._git_command("add", "--all") in commands
    assert runner._git_command("commit", "-m", "refactor: simplify app startup") in commands
    assert all(env is not None and "GH_TOKEN" not in env for env in environments)
    assert pushed == [(["push", "https://github.com/acme/service.git", "HEAD:refs/heads/maintenance/test"], "secret-token")]
    assert created[0][1:5] == ("acme/service", "maintenance/test", "main", True)
    assert created[0][-2:] == (
        "refactor: simplify app startup",
        "Removes duplicate startup logic so initialization stays consistent.",
    )


def test_pr_metadata_requires_concise_single_line_values(tmp_path):
    _write_pr_metadata(tmp_path, title="x" * 73)

    with pytest.raises(RunnerError, match="title.*exceeds 72"):
        runner._pr_metadata(tmp_path)


@pytest.mark.parametrize("separator", ["\u0085", "\u2028", "\u2029"])
def test_pr_metadata_rejects_unicode_line_separators(tmp_path, separator):
    _write_pr_metadata(tmp_path, description=f"first{separator}second")

    with pytest.raises(RunnerError, match="description.*Unicode line breaks"):
        runner._pr_metadata(tmp_path)


def test_pr_metadata_allows_multiline_description_but_single_line_title(tmp_path):
    _write_pr_metadata(tmp_path, description="Line one.\n\n- Verified with pytest.")
    title, description = runner._pr_metadata(tmp_path)
    assert title == "refactor: simplify app startup"
    assert "\n" in description

    (tmp_path / runner.PR_METADATA_PATH).write_text(
        json.dumps({"title": "line1\nline2", "description": "Valid."}),
        encoding="utf-8",
    )
    with pytest.raises(RunnerError, match="title.*single line"):
        runner._pr_metadata(tmp_path)


def test_finalize_rejects_unexpected_paths_dirtied_by_checks(monkeypatch, tmp_path):
    _prepare_changed_tree(monkeypatch)
    path_sets = iter([["src/app.py"], ["src/app.py", "dist/bundle.js"]])
    monkeypatch.setattr(runner, "changed_paths", lambda cwd: next(path_sets))
    monkeypatch.setattr(runner, "_run_checks", lambda checks, cwd: None)

    with pytest.raises(RunnerError, match="dirtied unexpected paths.*dist/bundle.js"):
        runner.finalize(_matrix(dry_run=True), tmp_path)


def test_prepare_and_publish_round_trip_with_real_git_repo(monkeypatch, tmp_path):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)

    target = tmp_path / "target"
    subprocess.run(["git", "clone", str(origin), str(target)], check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=target, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=target, check=True)
    (target / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=target, check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=target, check=True)
    subprocess.run(["git", "branch", "-M", "main"], cwd=target, check=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=target, check=True, capture_output=True)

    # Simulate Copilot editing an existing file and adding a new file.
    (target / "app.py").write_text("x = 2\n", encoding="utf-8")
    (target / "helper.py").write_text("y = 3\n", encoding="utf-8")
    metadata_file = tmp_path / "maintenance-pr.json"
    metadata_file.write_text(
        json.dumps({"title": "refactor: update value", "description": "Updates x.\nAdds helper."}),
        encoding="utf-8",
    )
    monkeypatch.setenv("MAINTENANCE_PR_METADATA_PATH", str(metadata_file))
    base_sha = subprocess.run(
        ["git", "-C", str(target), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    monkeypatch.setenv("MAINTENANCE_BASE_SHA", base_sha)
    monkeypatch.delenv("MAINTENANCE_BASE_BRANCH", raising=False)

    proposals_root = tmp_path / "proposals"
    proposal_dir = proposals_root / "proposal-acme--service"
    gh_output = tmp_path / "gh-output"

    entry = json.loads(_matrix(artifact_name="proposal-acme--service", checks=[["git", "diff", "--check"]]))
    assert runner.prepare(json.dumps(entry), target, proposal_dir, gh_output) == 0
    assert "has_proposal=true" in gh_output.read_text(encoding="utf-8")

    # Publish applies the patch onto a fresh clone from origin and opens the PR.
    monkeypatch.setenv("GH_TOKEN", "pat-secret")
    monkeypatch.setattr(runner, "has_open_automated_pr", lambda repository, cwd: False)
    monkeypatch.setattr(runner, "_maintenance_branch", lambda: "maintenance/test-publish")

    real_git_with_token = runner._git_with_app_token

    def local_git_with_token(command, cwd, token):
        rewritten = [str(origin) if arg == "https://github.com/acme/service.git" else arg for arg in command]
        real_git_with_token(rewritten, cwd, token)

    created = []
    monkeypatch.setattr(runner, "_git_with_app_token", local_git_with_token)
    monkeypatch.setattr(runner, "_create_pr", lambda *args: created.append(args))

    plan_matrix_json = json.dumps({"include": [entry]})
    assert runner.publish_proposals(plan_matrix_json, proposals_root) == 0
    assert len(created) == 1
    assert created[0][1:5] == ("acme/service", "maintenance/test-publish", "main", True)

    # Verify pushed commit on origin contains both files.
    show = subprocess.run(
        ["git", "--git-dir", str(origin), "show", "--stat", "refs/heads/maintenance/test-publish"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "app.py" in show
    assert "helper.py" in show

    # A proposal generated for a different base revision must not be published.
    proposal_metadata = json.loads((proposal_dir / "proposal.json").read_text(encoding="utf-8"))
    proposal_metadata["base_sha"] = "0" * 40
    (proposal_dir / "proposal.json").write_text(json.dumps(proposal_metadata), encoding="utf-8")
    assert runner.publish_proposals(plan_matrix_json, proposals_root) == 1

    # Tampered patch digest must be rejected by publish.
    proposal_metadata["base_sha"] = base_sha
    (proposal_dir / "proposal.json").write_text(json.dumps(proposal_metadata), encoding="utf-8")
    (proposal_dir / "proposal.patch").write_text("tampered\n", encoding="utf-8")
    assert runner.publish_proposals(plan_matrix_json, proposals_root) == 1


def test_plan_matrix_filters_open_pr_and_idle_repos_and_attaches_recent_prs(monkeypatch, tmp_path):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        """
version: 1
defaults:
  checks:
    - [git, diff, --check]
  skip_if_no_activity: true
repositories:
  - owner: acme
    name: open-pr
  - owner: acme
    name: idle-repo
  - owner: acme
    name: active-repo
""",
        encoding="utf-8",
    )
    config = load_config(cfg_path)

    prs_by_repo = {
        "acme/open-pr": [
            {"number": 1, "title": "open", "state": "OPEN", "headRefName": "maintenance/1"},
        ],
        "acme/idle-repo": [
            {
                "number": 2,
                "title": "old",
                "state": "MERGED",
                "headRefName": "maintenance/2",
                "mergedAt": "2026-11-30T17:00:00Z",
            },
        ],
        "acme/active-repo": [
            {
                "number": 7,
                "title": "Avoid reparsing matrix",
                "state": "CLOSED",
                "headRefName": "maintenance/7",
                "closedAt": "2026-11-23T17:00:00Z",
                "comments": [{"body": "Closing: negligible improvement."}],
            },
        ],
    }

    monkeypatch.setattr(runner, "_list_maintenance_prs", lambda repo, cwd: prs_by_repo[repo])
    monkeypatch.setattr(
        runner,
        "_has_commits_since",
        lambda repo, since, base_branch, cwd: repo == "acme/active-repo",
    )

    matrix, decisions = runner.plan_matrix(config)
    assert [e["repository"] for e in matrix["include"]] == ["acme/active-repo"]
    assert "Avoid reparsing matrix" in matrix["include"][0]["recent_prs_prompt"]
    assert "negligible improvement" in matrix["include"][0]["recent_prs_prompt"]
    assert ("acme/open-pr", "skipped", "open maintenance PR") in decisions
    assert any(repo == "acme/idle-repo" and status == "skipped" for repo, status, _ in decisions)

    # Explicit single-repo filter bypasses inactivity skipping.
    filtered_matrix, _ = runner.plan_matrix(config, repository_filter="acme/idle-repo")
    assert [e["repository"] for e in filtered_matrix["include"]] == ["acme/idle-repo"]


def test_parse_iso_timestamp_ignores_timestamps_without_timezone():
    assert runner._parse_iso_timestamp("2026-12-01T00:00:00") is None
    assert runner._parse_iso_timestamp("2026-12-01T00:00:00Z").isoformat() == "2026-12-01T00:00:00+00:00"


def test_pr_metadata_is_required_for_changed_tree(monkeypatch, tmp_path):
    _prepare_changed_tree(monkeypatch)
    monkeypatch.setattr(runner, "_run_checks", lambda checks, cwd: None)

    with pytest.raises(RunnerError, match="did not provide pull request metadata"):
        runner.finalize(_matrix(dry_run=True), tmp_path)


def test_pr_metadata_supports_external_metadata_path(monkeypatch, tmp_path):
    external = tmp_path / "external-pr.json"
    external.write_text(
        json.dumps({"title": "fix: avoid shadowing", "description": "Keeps metadata out of target .git."}),
        encoding="utf-8",
    )
    monkeypatch.setenv("MAINTENANCE_PR_METADATA_PATH", str(external))

    assert runner._pr_metadata(tmp_path / "repo") == (
        "fix: avoid shadowing",
        "Keeps metadata out of target .git.",
    )
