# Maintenance orchestrator

Runs one low-risk GitHub Copilot maintenance task per trusted repository every Sunday (22:17 UTC), verifies the change in an isolated runner, and opens a `maintenance/*` PR from a separate clean publish job.

## How it works

```text
plan (MAINTENANCE_GITHUB_TOKEN)
  │  validates config.yaml, skips open maintenance/* PRs & inactive repos
  ▼
propose ×3 (github.token + optional MAINTENANCE_READ_TOKEN — no write PAT)
  │  clones target, installs target mise tools, runs Copilot + checks,
  │  uploads verified binary patch + PR metadata artifact (1-day retention)
  ▼
publish (clean ubuntu-latest, MAINTENANCE_GITHUB_TOKEN — never runs target code)
  │  resolves repo/author/base/draft from plan matrix, re-checks open PRs,
  │  applies patch to fresh clone, pushes maintenance/* branch, opens PR
  ▼
summary (github.token + optional MAINTENANCE_HEALTHCHECK_URL)
     writes job/step failure table to step summary, pings Healthchecks.io
```

## Setup

Enable Copilot for the account or organization, then configure repository secrets:

| Secret | Required | Scope / Purpose |
| --- | --- | --- |
| `MAINTENANCE_GITHUB_TOKEN` | Yes | Fine-grained PAT scoped to target repos (`Contents: RW`, `Pull requests: RW`, `Metadata: R`). Avoid classic `repo` tokens; track expiration. |
| `MAINTENANCE_READ_TOKEN` | Private targets | Read-only PAT (`Contents: R`) for `propose` checkouts (public targets use `github.token`). |
| `MAINTENANCE_HEALTHCHECK_URL` | No | Healthchecks.io ping URL called by `summary` (`/fail` on any job failure). |

```bash
gh secret set MAINTENANCE_GITHUB_TOKEN
```

## Configuration

Copy `config.example.yaml` to `config.yaml` (keep credentials in GitHub Actions secrets, never in `config.yaml`):

```yaml
version: 1
defaults:
  enabled: true
  model: auto
  commit_author:
    name: Maintenance Bot
    email: maintenance-bot@users.noreply.github.com
  base_branch: null          # null = repository default branch
  instructions: null         # appended to safety prompt (max 8,000 chars)
  checks:                    # argv arrays shown to Copilot and run from repo root
    - [bun, test]
  mise_tools: null           # null = install all tools from target's mise.toml
  skip_if_no_activity: false # skip scheduled runs with no commits since last maintenance/* PR
  draft_pr: true
  runs_on: ubuntu-latest

repositories:
  - owner: acme
    name: service
    instructions: |
      Prefer type-safety and test-coverage improvements.
      Do not change public API behavior.
    checks:
      - [bun, test]
      - [python, -m, pytest, -q]
    mise_tools: [bun, python]
    skip_if_no_activity: true

  - owner: acme
    name: docs-site
    enabled: false           # excluded from the workflow matrix
```

Notes:
- Repository fields override `defaults`; every enabled repository requires at least one real test, lint, or build check.
- Don't duplicate guidance already in a target repository's `AGENTS.md`.
- Target `mise` tools install in an isolated sibling checkout separate from this repo's `mise.toml`.
- Commits use `commit_author`, while push/PR attribution belongs to the PAT owner (use a linked email and merge into the default branch for profile contribution credit).

## Run & validate

Preview one repository without creating a branch, commit, push, or PR (`repository` must match an enabled `owner/name`; ignores `skip_if_no_activity`):

```bash
gh workflow run maintenance.yml \
  --field repository=acme/service \
  --field dry_run=true
```

Validate locally:

```bash
task init                    # install mise tools, Python env, and git hooks
./scripts/validate-config.sh # validate config.yaml
task ci                      # secret scan, ruff, shellcheck, actionlint, pytest
```

## Guardrails

Only configure trusted repositories—their instructions run inside the agent session.

`publish` rejects proposals with:
- failed checks or unexpected paths dirtied by checks
- changed commits or branches
- modifications under `.github/workflows/` or `.github/actions/` (case-insensitive)
- `.gitmodules` changes or staged git submodules
- empty diffs or patch digest mismatches
- missing, malformed, or overly long Copilot-generated PR metadata

## Local review automation

`noon.yaml` schedules a Monday 10:00 AM Herdr `reviewer` agent that evaluates all open `maintenance/*` PRs (including drafts): fixes issues, marks safe drafts ready and merges them, closes unhelpful ones instead of leaving drafts behind, and escalates unresolved blockers via Tell (`tell.yaml`).
