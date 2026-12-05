"""Command-line interface used locally and by the planning workflow."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .config import ConfigError, load_config, matrix_json
from .runner import (
    RunnerError,
    _write_summary,
    finalize,
    has_open_automated_pr,
    plan_matrix,
    prepare,
    publish_proposals,
)


def _boolean(value: str) -> bool:
    normalized = value.casefold()
    if normalized not in {"true", "false"}:
        raise argparse.ArgumentTypeError("expected true or false")
    return normalized == "true"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="maintenance")
    subparsers = parser.add_subparsers(dest="command", required=True)

    validate = subparsers.add_parser("validate", help="validate a configuration file")
    validate.add_argument("--config", default="config.yaml", type=Path)
    validate.add_argument("--json", action="store_true", help="emit a machine-readable validation summary")

    matrix = subparsers.add_parser("matrix", help="emit a GitHub Actions include matrix")
    matrix.add_argument("--config", default="config.yaml", type=Path)
    matrix.add_argument("--filter", default="", help="limit the matrix to one owner/name repository")
    matrix.add_argument(
        "--dry-run",
        default=False,
        type=_boolean,
        metavar="true|false",
        help="include a dry-run flag in each matrix entry",
    )
    matrix.add_argument(
        "--resolve-github",
        action="store_true",
        help="query GitHub to skip open-PR/idle repositories and attach recent PR context",
    )
    matrix.add_argument(
        "--summary",
        default="",
        help="optional Markdown file (such as GITHUB_STEP_SUMMARY) to append planning decisions",
    )
    matrix.add_argument(
        "--output",
        default="-",
        help="output destination; use - for stdout or a GitHub Actions output file",
    )

    check_open_pr = subparsers.add_parser("check-open-pr", help="check for an open maintenance/* PR")
    check_open_pr.add_argument("repository", help="target owner/name")

    prepare_parser = subparsers.add_parser("prepare", help="validate changes and export a proposal artifact")
    prepare_parser.add_argument("--matrix-json", help="matrix object; defaults to MAINTENANCE_MATRIX_JSON")
    prepare_parser.add_argument("--repo-root", default=".", type=Path)
    prepare_parser.add_argument("--proposal-dir", type=Path, help="directory to write proposal.patch and proposal.json")
    prepare_parser.add_argument("--github-output", type=Path, help="optional GITHUB_OUTPUT file")

    publish_parser = subparsers.add_parser("publish", help="apply and publish verified proposal artifacts")
    publish_parser.add_argument("--matrix-json", help="matrix object; defaults to MAINTENANCE_MATRIX_JSON")
    publish_parser.add_argument("--proposals-dir", default=".", type=Path)
    publish_parser.add_argument("--summary", default="", help="optional Markdown summary file")

    finalize_parser = subparsers.add_parser("finalize", help="run safety gates and publish directly")
    finalize_parser.add_argument("--matrix-json", help="matrix object; defaults to MAINTENANCE_MATRIX_JSON")
    finalize_parser.add_argument("--repo-root", default=".", type=Path)
    return parser


def _write_matrix_output(output: str, matrix: str, has_targets: bool, dry_run: bool) -> None:
    if output == "-":
        print(matrix)
        return
    output_path = Path(output)
    try:
        with output_path.open("a", encoding="utf-8") as stream:
            stream.write(f"matrix={matrix}\n")
            stream.write(f"has_targets={'true' if has_targets else 'false'}\n")
            stream.write(f"dry_run={'true' if dry_run else 'false'}\n")
    except OSError as error:
        raise ConfigError(f"could not write GitHub Actions output {output_path}: {error}") from error


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    arguments = parser.parse_args(argv)
    try:
        if arguments.command == "check-open-pr":
            print("true" if has_open_automated_pr(arguments.repository) else "false")
            return 0
        if arguments.command == "prepare":
            return prepare(
                arguments.matrix_json,
                arguments.repo_root,
                arguments.proposal_dir,
                arguments.github_output,
            )
        if arguments.command == "publish":
            return publish_proposals(
                arguments.matrix_json,
                arguments.proposals_dir,
                arguments.summary or None,
            )
        if arguments.command == "finalize":
            return finalize(arguments.matrix_json, arguments.repo_root)

        config = load_config(arguments.config)
        if arguments.command == "validate":
            enabled_count = sum(repository.enabled for repository in config.repositories)
            summary = {
                "valid": True,
                "version": config.version,
                "repositories": len(config.repositories),
                "enabled_repositories": enabled_count,
            }
            if arguments.json:
                print(json.dumps(summary, separators=(",", ":"), sort_keys=True))
            else:
                print(
                    f"{arguments.config}: valid ({len(config.repositories)} repositories, "
                    f"{enabled_count} enabled)"
                )
            return 0

        if arguments.resolve_github:
            matrix_data, decisions = plan_matrix(config, arguments.filter, arguments.dry_run)
            matrix = json.dumps(matrix_data, separators=(",", ":"), sort_keys=True)
            has_targets = bool(matrix_data["include"])
            if arguments.summary:
                _write_summary(Path(arguments.summary), "Maintenance plan", decisions)
        else:
            matrix = matrix_json(config, arguments.filter, arguments.dry_run)
            has_targets = bool(json.loads(matrix)["include"])

        _write_matrix_output(arguments.output, matrix, has_targets, arguments.dry_run)
        return 0
    except ConfigError as error:
        print(f"maintenance: {error}", file=sys.stderr)
        return 2
    except RunnerError as error:
        print(f"maintenance: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
