---
title: Agents Live Repository Guidance
description: Guidance for coding agents working in the agents-live repository
---

**agents-live** is a Python package that adds safe, local automation - cron and
file-watch dispatch, safety wrappers, and operations - to standard Claude Code
and GitHub Copilot agent definitions. Start with [README.md](README.md) for what
the tool does; this file routes how to work on it.

## Start here

1. **Before changing code:** check `gh issue list` and refresh
   `.reports/release-report.md` (`git fetch origin --prune && uv run --script tools/release-report.py`)
   to confirm active release cycles and target branches.

## Continuous Development and Learning

CDL and GLP are active by default: follow [CDL](.agents/cdl-glp/cdl.md),
[GLP](.agents/cdl-glp/glp.md), and the [project adaptation](.agents/cdl-glp/README.md)
(which holds the detailed local policy and harness overrides).

- Begin the final message of every reply to a user message with:
  `Steering: <classification>; new goals: <list or none>; still open: <list or none>; continue until: <condition>.`
  Enforced by [.github/hooks/steering.json](.github/hooks/steering.json) and
  [.claude/settings.json](.claude/settings.json) via [tools/steering-hook.py](tools/steering-hook.py).
- Present developer decisions as plain text following [.agents/decisions.md](.agents/decisions.md);
  never use `ask_user`. Run GLP with independent readback before stopping and
  report in plain language.

## Load before acting

| When you are... | Read first |
|---|---|
| Selecting a subagent model | [.agents/subagent-models.md](.agents/subagent-models.md) |
| Asking the developer to decide | [.agents/decisions.md](.agents/decisions.md) |
| Changing code, coordinating delegates, or running tests | [.agents/development.md](.agents/development.md) |
| Comparing source, wheel, and installed-tool behavior | [.agents/testing.md](.agents/testing.md) |
| Adding, changing, or deleting a test | [docs/testing-methodology.md](docs/testing-methodology.md) |
| Cutting a release or checking release-cycle routing and history | [.agents/release.md](.agents/release.md) and [docs/development-release-process.md](docs/development-release-process.md) |
| Reporting release cycles and numbered RC state | [.agents/release-report.md](.agents/release-report.md) |
| Creating, running, or debugging triggered agents in this checkout | [.agents/agents-live.md](.agents/agents-live.md) |
| Changing the skill payload, docs, or templates | [src/agents_live/skill/SKILL.md](src/agents_live/skill/SKILL.md) and [docs/](src/agents_live/skill/docs/) |
| Recording a design decision or checking project direction | [docs/README.md](docs/README.md) and [docs/backlog.md](docs/backlog.md) |
| Investigating runtime behavior (debounce, watchers, adapters) | [approach.md](src/agents_live/skill/docs/approach.md), then [key-learnings.md](src/agents_live/skill/docs/key-learnings.md) |

## Quick commands

```bash
uv run --with-editable . python -m unittest discover -s tests -v # tests
uv run --with-editable . agents-live smoketest          # framework smoke
uv run --with-editable . agents-live --help              # CLI from source
uv run --script tools/pre-release-audit.py               # release audit
uv run --script tools/release.py --cycle-status          # retained attempts
uv run --script tools/coordinator-check.py               # what changed since last check
uv run --script tools/local-deploy.py --repo <live-repository> --rc <next-rc>
uv run --script tools/release.py --publish --attempt <final-attempt> --yes
```

## Rules

- **Use `uv`, never plain `python3`.** Package requires Python 3.12+; PEP 723
  scripts run via `uv run --script`.
- **Keep the tree and GitHub writes export-clean.** Everything ships to PyPI: no
  PII, secrets, hostnames, or machine-specific paths in code, docs, commits,
  issues, or PRs.
- **Explicit approval for significant new features.** Significant new features
  require explicit developer approval before implementation or merge.
- **Strict repository-boundary hygiene.** Commits, pull requests, code,
  comments, docstrings, filenames, and tests must remain strictly self-contained
  to this repository and must never reference external projects, agents,
  requirements, investigation codes, internal workflows, or sibling repositories
  unless part of this repository's public contract.
- **Isolate branch work in a dedicated worktree.** Use the primary checkout only
  when clean and on the target branch; otherwise create a worktree from the
  target, verify ancestry before committing or pushing, and remove it when done.
  Never `git checkout`, `git reset`, or `git stash` tracked files.
- **Merge approval.** PRs require explicit developer approval and green CI
  before merge.
- **Explicit approval for high-impact operations.** External messages/sends,
  destructive Git operations or shared-history rewrites, production releases,
  and host installations require explicit developer approval. See
  [.agents/release.md](.agents/release.md).
- **Use the `origin` owner's GitHub account for writes.** Clear `GITHUB_TOKEN`;
  bind `GH_TOKEN` per process via `gh auth token --user <origin-owner>`.
  Verify `gh api user --jq .login` there; never switch global `gh` sign-in on a shared host.
  See [.agents/development.md](.agents/development.md#standard-workflow-and-detailed-rules)
  for workflow, UTC issue dates, dashboard lifecycle, and commit hygiene.
- **Tests stay portable; `Agents/` is runtime, not source.** Keep README and
  [overview.md](src/agents_live/skill/docs/overview.md) in sync. Never
  hand-parse runtime logs; use `agents-live logs` and `agents-live logs timeline`.
- **Work items live in GitHub issues; only themes live in `docs/backlog.md`.**
  No backward-compatibility shims without asking. Keep agent memory to pointers
  (except machine-specific facts excluded by export-clean).
- **Style:** no em dashes; no emojis or icons unless the developer asks.

## Structure

- `src/agents_live/` - package: CLI, runtime modules, and vendored skill (`skill/`)
- `tests/` - export-safe smoke and seam suites
- `tools/` - release, audit, validation, and coordination scripts
- `docs/` - repository design documents and high-level backlog (not shipped)
- `Agents/` - local triggered-agent runtime dir (handlers, logs)
- `.agents/` - repository development, testing, and release guides
- `.github/workflows/` - CI: publish to PyPI on GitHub release

<!-- GLP consolidation: 2026-11-26T16:36:22Z; base=795d69753648eb72bde09c6af2f237668ba4d885 -->
