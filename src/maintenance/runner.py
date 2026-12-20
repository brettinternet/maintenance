"""Post-agent safety checks and fine-grained PAT-backed publication."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unicodedata
import urllib.parse
import uuid
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .config import ConfigError, MaintenanceConfig, RepositoryConfig, parse_repository_identifier


class RunnerError(RuntimeError):
    """Raised when a maintenance run cannot safely continue."""


FORBIDDEN_PATH_PREFIXES = (".github/workflows", ".github/actions")
FORBIDDEN_PATH_NAMES = (".gitmodules",)
PR_METADATA_PATH = Path(".git/maintenance-pr.json")
PR_TITLE_MAX_LENGTH = 72
PR_DESCRIPTION_MAX_LENGTH = 1000
RECENT_PRS_LIMIT = 5
RECENT_PR_COMMENT_MAX_LENGTH = 180
CHECK_TIMEOUT_SECONDS = 600
_HARDENED_GIT_FLAGS = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")


def forbidden_paths(paths: Sequence[str]) -> list[str]:
    """Return changed paths that the maintenance agent is not allowed to edit."""

    rejected: set[str] = set()
    for path in paths:
        normalized = path.replace("\\", "/").casefold()
        if (
            normalized in FORBIDDEN_PATH_NAMES
            or any(normalized.endswith(f"/{name}") for name in FORBIDDEN_PATH_NAMES)
            or any(
                normalized == prefix or normalized.startswith(f"{prefix}/")
                for prefix in FORBIDDEN_PATH_PREFIXES
            )
        ):
            rejected.add(path)
    return sorted(rejected)


def _reject_forbidden_paths(paths: Sequence[str], context: str = "forbidden paths changed") -> None:
    rejected = forbidden_paths(paths)
    if rejected:
        raise RunnerError(f"{context}: " + ", ".join(rejected))


def _git_command(*args: str) -> list[str]:
    return ["git", *_HARDENED_GIT_FLAGS, *args]


def _gh_binary() -> str:
    return os.environ.get("MAINTENANCE_GH_BIN") or "gh"


def _run(
    command: Sequence[str],
    cwd: Path,
    *,
    env: Mapping[str, str] | None = None,
    capture_output: bool = False,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            list(command),
            cwd=cwd,
            env=dict(env) if env is not None else None,
            check=False,
            capture_output=capture_output,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        rendered = " ".join(command)
        raise RunnerError(f"command timed out after {timeout}s: {rendered}") from error
    except OSError as error:
        rendered = " ".join(command)
        raise RunnerError(f"could not run {rendered!r}: {error}") from error


def _checked(
    command: Sequence[str],
    cwd: Path,
    *,
    env: Mapping[str, str] | None = None,
    capture_output: bool = False,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    result = _run(command, cwd, env=env, capture_output=capture_output, timeout=timeout)
    if result.returncode != 0:
        detail = ""
        if capture_output:
            detail = (result.stderr or result.stdout).strip()
        if detail:
            raise RunnerError(f"command failed ({result.returncode}): {' '.join(command)}\n{detail}")
        raise RunnerError(f"command failed ({result.returncode}): {' '.join(command)}")
    return result


def _git_bytes(command: Sequence[str], cwd: Path) -> bytes:
    try:
        result = subprocess.run(
            list(command),
            cwd=cwd,
            env=_checks_environment(),
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as error:
        raise RunnerError(f"could not run {' '.join(command)!r}: {error}") from error
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise RunnerError(f"command failed ({result.returncode}): {' '.join(command)}\n{detail}")
    return result.stdout


def _nul_paths(output: bytes) -> list[str]:
    return [entry.decode("utf-8", "surrogateescape") for entry in output.split(b"\0") if entry]


def _git_status(cwd: Path) -> bytes:
    return _git_bytes(_git_command("status", "--porcelain=v1", "-z"), cwd)


def _git_head(cwd: Path) -> str:
    result = _checked(
        _git_command("rev-parse", "HEAD"),
        cwd,
        env=_checks_environment(),
        capture_output=True,
    )
    return result.stdout.strip()


def changed_paths(cwd: Path) -> list[str]:
    """Return tracked and untracked paths that would be candidates for commit."""

    tracked = _nul_paths(_git_bytes(_git_command("diff", "--name-only", "-z", "HEAD"), cwd))
    untracked = _nul_paths(_git_bytes(_git_command("ls-files", "--others", "--exclude-standard", "-z"), cwd))
    return sorted(set(tracked + untracked))


def _repository_identifier(value: Any) -> str:
    try:
        return parse_repository_identifier(value, "matrix repository")
    except ConfigError as error:
        raise RunnerError(str(error)) from error


def _github_environment() -> dict[str, str]:
    token = os.environ.get("GH_TOKEN")
    if not token:
        raise RunnerError("GH_TOKEN is required for target repository operations")
    return os.environ.copy()


def has_open_automated_pr(repository: str, cwd: Path | None = None) -> bool:
    """Detect an existing open PR from this orchestrator's branch namespace."""

    repository = _repository_identifier(repository)
    environment = _github_environment()
    working_directory = cwd or Path.cwd()
    result = _checked(
        [
            _gh_binary(),
            "pr",
            "list",
            "--repo",
            repository,
            "--state",
            "open",
            "--limit",
            "1000",
            "--json",
            "headRefName",
        ],
        working_directory,
        env=environment,
        capture_output=True,
    )
    try:
        pull_requests = json.loads(result.stdout or "[]")
    except json.JSONDecodeError as error:
        raise RunnerError("gh returned invalid JSON while checking open maintenance PRs") from error
    if not isinstance(pull_requests, list):
        raise RunnerError("gh returned an unexpected response while checking open maintenance PRs")
    return any(
        isinstance(pull_request, dict)
        and isinstance(pull_request.get("headRefName"), str)
        and pull_request["headRefName"].startswith("maintenance/")
        for pull_request in pull_requests
    )


def _load_matrix(argument: str | None) -> dict[str, Any]:
    raw = argument if argument is not None else os.environ.get("MAINTENANCE_MATRIX_JSON", "")
    if not raw:
        raise RunnerError("MAINTENANCE_MATRIX_JSON is required")
    try:
        matrix = json.loads(raw)
    except json.JSONDecodeError as error:
        raise RunnerError("MAINTENANCE_MATRIX_JSON is not valid JSON") from error
    if not isinstance(matrix, dict):
        raise RunnerError("MAINTENANCE_MATRIX_JSON must be an object")
    return matrix


def _matrix_string(matrix: Mapping[str, Any], key: str) -> str:
    value = matrix.get(key)
    if not isinstance(value, str) or not value or any(unicodedata.category(character) == "Cc" for character in value):
        raise RunnerError(f"matrix field {key!r} must be a non-empty string")
    return value


def _matrix_checks(matrix: Mapping[str, Any]) -> list[list[str]]:
    value = matrix.get("checks", [])
    if not isinstance(value, list):
        raise RunnerError("matrix checks must be a list of argv arrays")
    if not value:
        raise RunnerError("matrix checks must contain at least one command")
    checks: list[list[str]] = []
    for command_index, command in enumerate(value):
        if not isinstance(command, list) or not command or any(not isinstance(argument, str) for argument in command):
            raise RunnerError(f"matrix checks[{command_index}] must be a non-empty argv array")
        if any(any(unicodedata.category(character) == "Cc" for character in argument) for argument in command):
            raise RunnerError(f"matrix checks[{command_index}] must not contain control characters")
        if not command[0]:
            raise RunnerError(f"matrix checks[{command_index}][0] must not be empty")
        checks.append(command)
    return checks


def _base_branch(matrix: Mapping[str, Any], cwd: Path, repository: str) -> str:
    configured = matrix.get("base_branch")
    if configured is not None:
        if not isinstance(configured, str) or not configured:
            raise RunnerError("matrix base_branch must be a non-empty string or null")
        return configured
    expected = os.environ.get("MAINTENANCE_BASE_BRANCH")
    if expected:
        return expected
    result = _checked(
        [_gh_binary(), "repo", "view", repository, "--json", "defaultBranchRef", "--jq", ".defaultBranchRef.name"],
        cwd,
        env=_github_environment(),
        capture_output=True,
    )
    branch = result.stdout.strip()
    if not branch:
        raise RunnerError("could not determine the repository default branch")
    return branch


def _checks_environment() -> dict[str, str]:
    environment = os.environ.copy()
    # Checks and local git commands must not receive workflow/PAT credentials
    # or inherit the orchestrator's Python virtualenv.
    environment.pop("GH_TOKEN", None)
    environment.pop("GITHUB_TOKEN", None)
    virtual_env = environment.pop("VIRTUAL_ENV", None)
    if virtual_env and "PATH" in environment:
        venv_bin = str(Path(virtual_env) / "bin")
        path_entries = [entry for entry in environment["PATH"].split(os.pathsep) if entry != venv_bin]
        environment["PATH"] = os.pathsep.join(path_entries)
    return environment


def _run_checks(checks: Sequence[Sequence[str]], cwd: Path) -> None:
    if not checks:
        raise RunnerError("configured checks must contain at least one command")
    environment = _checks_environment()
    for index, command in enumerate(checks, start=1):
        print(f"Running configured check {index}: {' '.join(command)}")
        result = _run(command, cwd, env=environment, timeout=CHECK_TIMEOUT_SECONDS)
        if result.returncode != 0:
            raise RunnerError(f"configured check {index} failed with exit code {result.returncode}")


def _maintenance_branch() -> str:
    timestamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    return f"maintenance/{timestamp}-{uuid.uuid4().hex[:12]}"


def _pr_metadata_path(cwd: Path) -> Path:
    configured = os.environ.get("MAINTENANCE_PR_METADATA_PATH")
    if configured:
        return Path(configured)
    return cwd / PR_METADATA_PATH


def _validate_pr_metadata(metadata: Any) -> tuple[str, str]:
    if not isinstance(metadata, dict):
        raise RunnerError("Copilot pull request metadata must be a JSON object")

    title = metadata.get("title")
    if not isinstance(title, str) or not title.strip():
        raise RunnerError("Copilot pull request metadata 'title' must be a non-empty string")
    title = title.strip()
    if any(unicodedata.category(character) in {"Cc", "Zl", "Zp"} for character in title):
        raise RunnerError("Copilot pull request metadata 'title' must be a single line")
    if len(title) > PR_TITLE_MAX_LENGTH:
        raise RunnerError(f"Copilot pull request metadata 'title' exceeds {PR_TITLE_MAX_LENGTH} characters")

    description = metadata.get("description")
    if not isinstance(description, str) or not description.strip():
        raise RunnerError("Copilot pull request metadata 'description' must be a non-empty string")
    description = description.strip()
    if any(
        (unicodedata.category(character) == "Cc" and character != "\n")
        or unicodedata.category(character) in {"Zl", "Zp"}
        for character in description
    ):
        raise RunnerError(
            "Copilot pull request metadata 'description' must not contain control characters or Unicode line breaks"
        )
    if len(description) > PR_DESCRIPTION_MAX_LENGTH:
        raise RunnerError(
            f"Copilot pull request metadata 'description' exceeds {PR_DESCRIPTION_MAX_LENGTH} characters"
        )
    return title, description


def _pr_metadata(cwd: Path) -> tuple[str, str]:
    metadata_path = _pr_metadata_path(cwd)
    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise RunnerError("Copilot did not provide pull request metadata") from error
    except (OSError, json.JSONDecodeError) as error:
        raise RunnerError(f"could not read Copilot pull request metadata: {error}") from error
    return _validate_pr_metadata(metadata)


def _reject_submodules(cwd: Path) -> None:
    raw = _git_bytes(_git_command("diff", "--cached", "--raw", "-z"), cwd)
    for token in raw.split(b"\0"):
        if token.startswith(b":"):
            fields = token[1:].decode("utf-8", "replace").split()
            if len(fields) >= 2 and fields[1] == "160000":
                raise RunnerError("staged changes include a git submodule entry")


def _reject_unexpected_check_changes(before: set[str], after: Sequence[str]) -> None:
    unexpected = sorted(set(after) - before)
    if unexpected:
        raise RunnerError("configured checks dirtied unexpected paths: " + ", ".join(unexpected))


def _verify_base_state(cwd: Path, git_env: Mapping[str, str]) -> str:
    expected_head = os.environ.get("MAINTENANCE_BASE_SHA")
    current_head = _git_head(cwd) if expected_head else ""
    if expected_head:
        if len(expected_head) != 40 or any(character not in "0123456789abcdef" for character in expected_head):
            raise RunnerError("MAINTENANCE_BASE_SHA must be a 40-character commit SHA")
        if current_head != expected_head:
            raise RunnerError("Copilot changed HEAD; refusing to publish an agent-created commit")
    expected_branch = os.environ.get("MAINTENANCE_BASE_BRANCH")
    if expected_branch:
        current_branch = _checked(
            _git_command("branch", "--show-current"),
            cwd,
            env=git_env,
            capture_output=True,
        ).stdout.strip()
        if current_branch != expected_branch:
            raise RunnerError("Copilot changed branches; refusing to publish")
    return current_head or expected_head or ""


def _parse_iso_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC)


def _format_recent_prs(pull_requests: Sequence[Mapping[str, Any]]) -> str:
    lines: list[str] = []
    for pull_request in pull_requests:
        state = str(pull_request.get("state") or "").upper()
        if state == "OPEN":
            continue
        number = pull_request.get("number")
        title = str(pull_request.get("title") or "").strip()
        if not title:
            continue
        label = "merged" if pull_request.get("mergedAt") else "closed, not merged"
        line = f"- #{number} ({label}): {title}"
        if label == "closed, not merged":
            comments = pull_request.get("comments")
            if isinstance(comments, list) and comments:
                last_body = str(comments[-1].get("body") or "").strip()
                if last_body:
                    compact = " ".join(last_body.split())
                    if len(compact) > RECENT_PR_COMMENT_MAX_LENGTH:
                        compact = compact[: RECENT_PR_COMMENT_MAX_LENGTH - 1].rstrip() + "…"
                    line += f' — "{compact}"'
        lines.append(line)
        if len(lines) >= RECENT_PRS_LIMIT:
            break
    return "\n".join(lines)


def _list_maintenance_prs(repository: str, cwd: Path) -> list[dict[str, Any]]:
    result = _checked(
        [
            _gh_binary(),
            "pr",
            "list",
            "--repo",
            repository,
            "--state",
            "all",
            "--limit",
            "20",
            "--json",
            "number,title,state,headRefName,createdAt,closedAt,mergedAt,comments",
        ],
        cwd,
        env=_github_environment(),
        capture_output=True,
    )
    try:
        pull_requests = json.loads(result.stdout or "[]")
    except json.JSONDecodeError as error:
        raise RunnerError(f"gh returned invalid JSON while inspecting {repository}") from error
    if not isinstance(pull_requests, list):
        raise RunnerError(f"gh returned an unexpected response while inspecting {repository}")
    return [
        pull_request
        for pull_request in pull_requests
        if isinstance(pull_request, dict)
        and isinstance(pull_request.get("headRefName"), str)
        and pull_request["headRefName"].startswith("maintenance/")
    ]


def _has_commits_since(repository: str, since: datetime, base_branch: str | None, cwd: Path) -> bool:
    query = urllib.parse.urlencode(
        {
            "since": (since + timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "per_page": "1",
            **({"sha": base_branch} if base_branch else {}),
        }
    )
    result = _checked(
        [_gh_binary(), "api", f"repos/{repository}/commits?{query}"],
        cwd,
        env=_github_environment(),
        capture_output=True,
    )
    try:
        commits = json.loads(result.stdout or "[]")
    except json.JSONDecodeError as error:
        raise RunnerError(f"gh returned invalid JSON while checking commits for {repository}") from error
    return isinstance(commits, list) and len(commits) > 0


def _plan_one_repository(
    repository: RepositoryConfig,
    *,
    dry_run: bool,
    respect_inactivity: bool,
    cwd: Path,
) -> tuple[dict[str, Any] | None, tuple[str, str, str]]:
    maintenance_prs = _list_maintenance_prs(repository.repository, cwd)
    if any(str(pr.get("state") or "").upper() == "OPEN" for pr in maintenance_prs):
        return None, (repository.repository, "skipped", "open maintenance PR")

    if respect_inactivity and repository.skip_if_no_activity and maintenance_prs:
        timestamps = [
            ts
            for pr in maintenance_prs
            for ts in (
                _parse_iso_timestamp(pr.get("mergedAt")),
                _parse_iso_timestamp(pr.get("closedAt")),
                _parse_iso_timestamp(pr.get("createdAt")),
            )
            if ts is not None
        ]
        if timestamps:
            latest = max(timestamps)
            if not _has_commits_since(repository.repository, latest, repository.base_branch, cwd):
                return None, (repository.repository, "skipped", f"no commits since {latest.strftime('%Y-%m-%d')}")

    recent_prs_prompt = _format_recent_prs(maintenance_prs)
    return (
        repository.matrix_entry(dry_run, recent_prs_prompt=recent_prs_prompt),
        (repository.repository, "queued", "ready"),
    )


def plan_matrix(
    config: MaintenanceConfig,
    repository_filter: str | None = None,
    dry_run: bool = False,
    *,
    cwd: Path | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], list[tuple[str, str, str]]]:
    """Build the Actions matrix while filtering out open-PR and idle repositories."""

    selected = config.selected_repositories(repository_filter)
    working_directory = cwd or Path.cwd()
    respect_inactivity = not (repository_filter or "").strip()

    with ThreadPoolExecutor(max_workers=min(6, max(1, len(selected)))) as executor:
        results = list(
            executor.map(
                lambda repository: _plan_one_repository(
                    repository,
                    dry_run=dry_run,
                    respect_inactivity=respect_inactivity,
                    cwd=working_directory,
                ),
                selected,
            )
        )

    entries = [entry for entry, _ in results if entry is not None]
    decisions = [decision for _, decision in results]
    return {"include": entries}, decisions


def _write_github_output(output_path: Path | None, values: Mapping[str, str]) -> None:
    if output_path is None:
        return
    try:
        with output_path.open("a", encoding="utf-8") as stream:
            for key, value in values.items():
                stream.write(f"{key}={value}\n")
    except OSError as error:
        raise RunnerError(f"could not write GitHub Actions output {output_path}: {error}") from error


def _write_summary(summary_path: Path | None, heading: str, rows: Sequence[tuple[str, str, str]]) -> None:
    if summary_path is None or not rows:
        return
    lines = [
        f"## {heading}",
        "",
        "| Repository | Status | Detail |",
        "| --- | --- | --- |",
        *[f"| `{repo}` | {status} | {detail} |" for repo, status, detail in rows],
        "",
    ]
    try:
        with summary_path.open("a", encoding="utf-8") as stream:
            stream.write("\n".join(lines))
    except OSError as error:
        raise RunnerError(f"could not write step summary {summary_path}: {error}") from error


def prepare(
    matrix_argument: str | None = None,
    repo_root: str | Path = ".",
    proposal_dir: str | Path | None = None,
    github_output: str | Path | None = None,
) -> int:
    """Validate an unprivileged Copilot change and export a binary Git patch artifact."""

    matrix = _load_matrix(matrix_argument)
    _repository_identifier(_matrix_string(matrix, "repository"))
    checks = _matrix_checks(matrix)
    dry_run = matrix.get("dry_run", False)
    if not isinstance(dry_run, bool):
        raise RunnerError("matrix dry_run must be a boolean")

    cwd = Path(repo_root).resolve()
    if not cwd.is_dir():
        raise RunnerError(f"repository directory does not exist: {cwd}")

    output_path = Path(github_output) if github_output else None
    git_env = _checks_environment()
    base_sha = _verify_base_state(cwd, git_env)

    if not _git_status(cwd):
        print("Working tree is clean; skipping proposal.")
        _write_github_output(output_path, {"has_proposal": "false"})
        return 0

    paths = changed_paths(cwd)
    _reject_forbidden_paths(paths)
    paths_before_checks = set(paths)

    _run_checks(checks, cwd)
    paths_after_checks = changed_paths(cwd)
    _reject_forbidden_paths(
        paths_after_checks,
        context="configured checks changed forbidden paths",
    )
    _reject_unexpected_check_changes(paths_before_checks, paths_after_checks)
    if not _git_status(cwd):
        print("Configured checks left a clean working tree; skipping proposal.")
        _write_github_output(output_path, {"has_proposal": "false"})
        return 0

    title, description = _pr_metadata(cwd)

    if dry_run:
        print("Dry run: checks passed; no proposal artifact, branch, commit, push, or pull request was created.")
        _write_github_output(output_path, {"has_proposal": "false"})
        return 0

    if proposal_dir is None:
        raise RunnerError("--proposal-dir is required unless dry_run is true")

    _checked(_git_command("add", "--all"), cwd, env=git_env)
    staged_paths = _nul_paths(_git_bytes(_git_command("diff", "--cached", "--name-only", "-z"), cwd))
    _reject_forbidden_paths(staged_paths, context="forbidden paths staged")
    _reject_submodules(cwd)
    if not staged_paths:
        print("Nothing is staged after safety checks; skipping proposal.")
        _write_github_output(output_path, {"has_proposal": "false"})
        return 0

    patch_bytes = _git_bytes(_git_command("diff", "--cached", "--binary"), cwd)
    if not patch_bytes:
        print("Staged diff is empty; skipping proposal.")
        _write_github_output(output_path, {"has_proposal": "false"})
        return 0

    destination = Path(proposal_dir)
    destination.mkdir(parents=True, exist_ok=True)
    (destination / "proposal.patch").write_bytes(patch_bytes)
    proposal_metadata = {
        "title": title,
        "description": description,
        "base_sha": base_sha,
        "patch_sha256": hashlib.sha256(patch_bytes).hexdigest(),
    }
    (destination / "proposal.json").write_text(
        json.dumps(proposal_metadata, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    _write_github_output(output_path, {"has_proposal": "true"})
    print(f"Prepared maintenance proposal in {destination}.")
    return 0


def _publish_one_proposal(entry: Mapping[str, Any], proposal_dir: Path, token: str) -> tuple[str, str]:
    repository = _repository_identifier(_matrix_string(entry, "repository"))
    author_name = _matrix_string(entry, "commit_author_name")
    author_email = _matrix_string(entry, "commit_author_email")
    checks = _matrix_checks(entry)
    draft = entry.get("draft_pr", True)
    if not isinstance(draft, bool):
        raise RunnerError("matrix draft_pr must be a boolean")
    dry_run = entry.get("dry_run", False)
    if not isinstance(dry_run, bool):
        raise RunnerError("matrix dry_run must be a boolean")
    if dry_run:
        return "skipped", "dry run"

    metadata_file = proposal_dir / "proposal.json"
    patch_file = proposal_dir / "proposal.patch"
    try:
        proposal = json.loads(metadata_file.read_text(encoding="utf-8"))
        patch_bytes = patch_file.read_bytes()
    except (OSError, json.JSONDecodeError) as error:
        raise RunnerError(f"invalid proposal artifact for {repository}: {error}") from error

    title, description = _validate_pr_metadata(proposal)
    expected_base_sha = proposal.get("base_sha")
    if expected_base_sha not in (None, ""):
        if (
            not isinstance(expected_base_sha, str)
            or len(expected_base_sha) != 40
            or any(character not in "0123456789abcdef" for character in expected_base_sha)
        ):
            raise RunnerError(f"proposal base SHA is invalid for {repository}")
    expected_digest = proposal.get("patch_sha256")
    if not isinstance(expected_digest, str) or hashlib.sha256(patch_bytes).hexdigest() != expected_digest:
        raise RunnerError(f"proposal patch digest mismatch for {repository}")
    if not patch_bytes:
        return "skipped", "empty patch"

    with tempfile.TemporaryDirectory(prefix="maintenance-publish-") as temporary_directory:
        work_dir = Path(temporary_directory)
        if has_open_automated_pr(repository, work_dir):
            return "skipped", "open maintenance PR"

        resolved_base_branch = _base_branch(entry, work_dir, repository)
        repo_url = f"https://github.com/{repository}.git"
        clone_dir = work_dir / "repo"
        _git_with_app_token(
            [
                "clone",
                "--depth",
                "1",
                "--branch",
                resolved_base_branch,
                "--single-branch",
                repo_url,
                str(clone_dir),
            ],
            work_dir,
            token,
        )

        if expected_base_sha:
            clone_head = _git_head(clone_dir)
            if clone_head != expected_base_sha:
                raise RunnerError(
                    f"proposal base SHA mismatch for {repository}: "
                    f"expected {expected_base_sha}, found {clone_head}"
                )

        git_env = _checks_environment()
        branch = _maintenance_branch()
        _checked(_git_command("switch", "--create", branch), clone_dir, env=git_env)
        _checked(_git_command("apply", "--index", "--binary", str(patch_file.resolve())), clone_dir, env=git_env)

        staged_paths = _nul_paths(_git_bytes(_git_command("diff", "--cached", "--name-only", "-z"), clone_dir))
        _reject_forbidden_paths(staged_paths, context="forbidden paths staged")
        _reject_submodules(clone_dir)
        if not staged_paths:
            return "skipped", "empty diff after apply"

        _checked(
            _git_command(
                "-c",
                f"user.name={author_name}",
                "-c",
                f"user.email={author_email}",
                "commit",
                "-m",
                title,
            ),
            clone_dir,
            env=git_env,
        )
        _git_with_app_token(["push", repo_url, f"HEAD:refs/heads/{branch}"], clone_dir, token)
        _create_pr(
            clone_dir,
            repository,
            branch,
            resolved_base_branch,
            draft,
            author_name,
            checks,
            title,
            description,
        )
        kind = "draft PR" if draft else "PR"
        return "published", f"{kind} from `{branch}`: {title}"


def publish_proposals(
    matrix_argument: str | None = None,
    proposals_dir: str | Path = ".",
    summary_path: str | Path | None = None,
) -> int:
    """Apply and publish verified proposal artifacts using authoritative plan metadata."""

    matrix = _load_matrix(matrix_argument)
    entries = matrix.get("include")
    if not isinstance(entries, list):
        raise RunnerError("MAINTENANCE_MATRIX_JSON must contain an 'include' list")

    token = os.environ.get("GH_TOKEN")
    if not token:
        raise RunnerError("GH_TOKEN is required to publish maintenance changes")

    root = Path(proposals_dir)
    rows: list[tuple[str, str, str]] = []
    failures = 0

    for entry in entries:
        if not isinstance(entry, dict):
            raise RunnerError("matrix include entries must be objects")
        repository = _repository_identifier(_matrix_string(entry, "repository"))
        artifact_name = _matrix_string(entry, "artifact_name")
        proposal_path = root / artifact_name
        if not proposal_path.is_dir():
            rows.append((repository, "no proposal", "clean or failed in propose"))
            continue
        try:
            status, detail = _publish_one_proposal(entry, proposal_path, token)
            print(f"{repository}: {status} ({detail})")
            rows.append((repository, status, detail))
        except RunnerError as error:
            failures += 1
            print(f"maintenance: {repository}: {error}", file=sys.stderr)
            rows.append((repository, "failed", str(error).splitlines()[0]))

    _write_summary(Path(summary_path) if summary_path else None, "Maintenance publish results", rows)
    return 1 if failures else 0


def _git_with_app_token(command: Sequence[str], cwd: Path, token: str) -> None:
    encoded = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
    environment = _checks_environment()
    environment.update(
        {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "http.extraheader",
            "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {encoded}",
        }
    )
    _checked(
        ["git", *_HARDENED_GIT_FLAGS, "-c", "credential.helper=", *command],
        cwd,
        env=environment,
    )


def _create_pr(
    cwd: Path,
    repository: str,
    branch: str,
    base_branch: str,
    draft: bool,
    author_name: str,
    checks: Sequence[Sequence[str]],
    title: str,
    description: str,
) -> None:
    body = "\n".join(
        [
            description,
            "",
            "---",
            f"Automated maintenance by `{author_name}`. Configured checks: `{len(checks)}`.",
        ]
    )
    environment = _github_environment()
    with tempfile.TemporaryDirectory(prefix="maintenance-pr-") as temporary_directory:
        body_path = Path(temporary_directory) / "body.md"
        body_path.write_text(body + "\n", encoding="utf-8")
        command = [
            _gh_binary(),
            "pr",
            "create",
            "--repo",
            repository,
            "--head",
            branch,
            "--base",
            base_branch,
            "--title",
            title,
            "--body-file",
            str(body_path),
        ]
        if draft:
            command.append("--draft")
        _checked(command, cwd, env=environment)


def finalize(matrix_argument: str | None = None, repo_root: str | Path = ".") -> int:
    """Run post-agent gates and publish one safe change when appropriate."""

    matrix = _load_matrix(matrix_argument)
    repository = _repository_identifier(_matrix_string(matrix, "repository"))
    author_name = _matrix_string(matrix, "commit_author_name")
    author_email = _matrix_string(matrix, "commit_author_email")
    checks = _matrix_checks(matrix)
    base_branch = matrix.get("base_branch")
    if base_branch is not None and (not isinstance(base_branch, str) or not base_branch):
        raise RunnerError("matrix base_branch must be a non-empty string or null")
    draft = matrix.get("draft_pr", True)
    if not isinstance(draft, bool):
        raise RunnerError("matrix draft_pr must be a boolean")
    dry_run = matrix.get("dry_run", False)
    if not isinstance(dry_run, bool):
        raise RunnerError("matrix dry_run must be a boolean")

    cwd = Path(repo_root).resolve()
    if not cwd.is_dir():
        raise RunnerError(f"repository directory does not exist: {cwd}")

    git_env = _checks_environment()
    _verify_base_state(cwd, git_env)

    if not _git_status(cwd):
        print("Working tree is clean; skipping commit and pull request.")
        return 0

    paths = changed_paths(cwd)
    _reject_forbidden_paths(paths)
    paths_before_checks = set(paths)

    if has_open_automated_pr(repository, cwd):
        print("An open automated maintenance PR already exists; skipping this repository.")
        return 0

    _run_checks(checks, cwd)
    paths_after_checks = changed_paths(cwd)
    _reject_forbidden_paths(
        paths_after_checks,
        context="configured checks changed forbidden paths",
    )
    _reject_unexpected_check_changes(paths_before_checks, paths_after_checks)
    if not _git_status(cwd):
        print("Configured checks left a clean working tree; skipping commit and pull request.")
        return 0

    # Re-check after the potentially long-running checks to avoid a pileup if
    # another run opened a maintenance PR while this run was working.
    if has_open_automated_pr(repository, cwd):
        print("An open automated maintenance PR appeared during checks; skipping this repository.")
        return 0

    title, description = _pr_metadata(cwd)

    if dry_run:
        print("Dry run: checks passed; no branch, commit, push, or pull request was created.")
        return 0

    token = os.environ.get("GH_TOKEN")
    if not token:
        raise RunnerError("GH_TOKEN is required to publish maintenance changes")
    resolved_base_branch = _base_branch(matrix, cwd, repository)
    branch = _maintenance_branch()
    _checked(_git_command("switch", "--create", branch), cwd, env=git_env)
    _checked(_git_command("config", "user.name", author_name), cwd, env=git_env)
    _checked(_git_command("config", "user.email", author_email), cwd, env=git_env)
    _checked(_git_command("add", "--all"), cwd, env=git_env)
    staged_paths = _nul_paths(_git_bytes(_git_command("diff", "--cached", "--name-only", "-z"), cwd))
    _reject_forbidden_paths(staged_paths, context="forbidden paths staged")
    _reject_submodules(cwd)
    if not staged_paths:
        print("Nothing is staged after safety checks; skipping commit and pull request.")
        return 0
    _checked(_git_command("commit", "-m", title), cwd, env=git_env)
    push_url = f"https://github.com/{repository}.git"
    _git_with_app_token(["push", push_url, f"HEAD:refs/heads/{branch}"], cwd, token)
    _create_pr(
        cwd,
        repository,
        branch,
        resolved_base_branch,
        draft,
        author_name,
        checks,
        title,
        description,
    )
    print(f"Created {'draft ' if draft else ''}maintenance PR from {branch}.")
    return 0


def check_open_pr_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="check-open-maintenance-pr")
    parser.add_argument("repository", help="target owner/name")
    arguments = parser.parse_args(argv)
    try:
        print("true" if has_open_automated_pr(arguments.repository) else "false")
        return 0
    except RunnerError as error:
        print(f"maintenance: {error}", file=sys.stderr)
        return 1


def finalize_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="finalize-maintenance")
    parser.add_argument("--matrix-json", help="matrix object; defaults to MAINTENANCE_MATRIX_JSON")
    parser.add_argument("--repo-root", default=".", type=Path)
    arguments = parser.parse_args(argv)
    try:
        return finalize(arguments.matrix_json, arguments.repo_root)
    except RunnerError as error:
        print(f"maintenance: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(finalize_main())
