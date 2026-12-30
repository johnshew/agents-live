---
type: instructions
description: Read to understand how the shared Common Pack is structured, vendored, and updated across standalone repositories.
ms.date: 2026-12-11
---
# Shared Common Pack (`.agents/common/`)

This folder holds the **domain-free, content-free** baseline instructions
shared across our repositories. Vendored repositories keep their own
standalone copy so they never depend on another repo at runtime.
Public/exported repositories may instead use the
[three privacy layers](instructions-structure.md#5-publicexported-repositories-three-privacy-layers):
contributor-safe public instructions, tiny user-level machine instructions,
and a gitignored private overlay routing coordinators to one local clone.

## Precedence

1. **Stricter rule always wins for boundaries:** For safety, security, merge
   gates, account boundaries, or rules requiring the developer's own decision
   or confirmation (such as cross-repo read gates, personal-decision rules,
   and the Human-Reserved list), the **stricter rule always wins** across
   shared and local instructions (local rules may only pre-authorize a
   *specific named action*, never weaken the list globally).
2. **Shared `.agents/common/` wins on overlapping general rules:** Where both
   `.agents/common/` and local project instructions cover the same ground,
   shared `.agents/common/` wins; remove or update stale overlapping local
   prose rather than leaving contradictory rules in place.
3. **Project-specific instructions** (root `AGENTS.md` and local `.agents/`
   guides) own goals, priorities, architecture, data/account boundaries,
   Git/PR/release rules, and build/test commands.

## Subtraction rule (adoption must shrink local prose)

Vendoring a Common Pack file **must remove the overlapping local prose in
the same change**. Adoption should reduce total instruction lines across
repos, never duplicate rules in two places.

## Wave 1 core pack & optional extensions

Only the three Wave 1 core files (`core-principles.md`, `decisions.md`, and
`board.md`) are always loaded at startup. All other files synced in
`.agents/common/` (`instructions-structure.md`, `delegation-and-slices.md`,
`metrics-and-loops.md`, `watchers.md`, `messaging.md`, and harness guides) are
routed on demand when relevant. Vendor `messaging.md` by default alongside
`core-principles.md` so its conditional link always resolves; it adds no
startup token cost. `sync_common.py` fails closed if this companion is
missing from the manifest or disk, or is placed in a different directory.
When vendoring `instructions-structure.md`, also vendor `learning-protocol.md`
so its on-demand link resolves.

| File | Wave | Loading | Scope |
| --- | --- | --- | --- |
| [core-principles.md](core-principles.md) | Wave 1 (core) | Always | `MEASURE`, Definition of Done (`Merged != Done`), safety-in-tools, lessons -> machinery, Human-Reserved list, Trust & Inform rubric |
| [decisions.md](decisions.md) | Wave 1 (core) | Always | Decide-yourself vs. ask, decision-prompt format, proportionality test, output freshness |
| [board.md](board.md) | Wave 1 (core) | Always | Harness-neutral board content-free guard, 3-line ASK protocol, pre-edit notices |
| [instructions-structure.md](instructions-structure.md) | Wave 1 | On demand | Three-tier loading structure, structured Tier 3 Agent Skill format, public/exported privacy layers, update rule, precedence, drift guards |
| [learning-protocol.md](learning-protocol.md) | Wave 1 companion | On demand | Event-driven retrospectives, four-destination routing, Tier-1 budgets, cold-start findability, runbook and metric ownership |
| [delegation-and-slices.md](delegation-and-slices.md) | Wave 2 (code repos) | On demand | Context-preserving slices, Phase 0 design consensus, cross-family review/fix loop, Trust & Inform review gate, `VERIFY`, break-decider |
| [metrics-and-loops.md](metrics-and-loops.md) | Wave 2 | On demand | Post-ship `MEASURE`, premature-Done audit (`target: 0`), veto tracking, [fleet testing philosophy](metrics-and-loops.md#fleet-testing-philosophy), build/test speed, watcher liveness |
| [watchers.md](watchers.md) | Wave 2 | On demand | Watcher contract: deterministic, silent, self-sustaining, tick plus watchdog; `board_watch.py` exit codes |
| [harness-copilot.md](harness-copilot.md) | Harness | On demand | Copilot CLI / VS Code mechanisms only |
| [harness-claude-code.md](harness-claude-code.md) | Harness | On demand | Claude Code mechanisms only |
| [sources.md](sources.md) | Optional | On demand | Markdown Sources format and local checker |
| [actionable-summaries.md](actionable-summaries.md) | Optional | On demand | Actionable summary, topline, and priority document rubric plus deterministic publish gate (`actionable_summary_check.py`): live checkboxes, verified source links, pre-written drafts, scannable layout, plain English, and refresh durability |
| [gh-oauth-runbook.md](gh-oauth-runbook.md) | Optional | On demand | Headless `gh` OAuth scope refresh and shared-host-safe inactive-account login |
| [lean-ci-runbook.md](lean-ci-runbook.md) | Optional | On demand | Local-first testing and lean GitHub Actions CI checklist |
| [messaging.md](messaging.md) | Wave 1 companion (default) | On demand | Outbound Mail, Teams messages, and calendar invitations, including event creation, changes, and cancellations; approval, fidelity, OOF checks, framing, formatting, and draft rules |
| [UPSTREAM.json](UPSTREAM.json) | Manifest | Tool-only | Upstream repo, synced commit SHA, repo-relative paths, per-file SHA-256 hashes |

Shared deterministic tools shipped alongside Wave 1: `board_watch.py`,
`run_hidden.py`, `board_read.py`, `board_post_check.py`, `sync_common.py`, and
`heartbeat.py`. Invoke shared Python tools with `uv run` by default (never
repo-local virtual environments or `pip install`).
Vendor [the model policy](delegation-models.json),
[its checker](../tools/delegation_models.py),
[the silent launcher](../tools/run_hidden.py), and
[the heartbeat runner](../tools/heartbeat.py) (with
[its sync checker](../tools/sync_common.py)) alongside `board_watch.py` and
the delegation runbooks. `sync_common.py` enforces these companion files in
the Common Pack manifest so adopting repos stay in sync cleanly. Use their
existing `common/` and `tools/` layout and record them in `UPSTREAM.json`.
After model changes merge upstream, sync the fleet and replace copied local
model tables with a link.

## Standalone vendoring, tracking & PR-back runbook

- **Standing read/sync authority:** Every authorized repo has standing
  authority to read `<owner>/agent-standards` and vendor/sync
  `.agents/common/` and `.agents/tools/` at a pinned commit without a
  per-item developer ask; writes to `<owner>/agent-standards` go via PR /
  `cos`.
- **Strictly content-free:** Never place personal data, work data, secrets,
  emails, local absolute paths, or domain-specific business facts in
  `.agents/common/` or the upstream `agent-standards` repo.
- **Line endings:** `sync_common.py` normalizes CRLF to LF before computing
  SHA-256 hashes so Windows checkouts match upstream `UPSTREAM.json` hashes.
  Repos may also add `.agents/common/*.md -text` in `.gitattributes` as
  optional defense-in-depth.

### 1. Automatic tracking (zero LLM tokens)

Pass `--manifest <abs-path-to-UPSTREAM.json>` to `board_watch.py` so it runs
`heartbeat.py` as a non-blocking subprocess on persisted deadlines (emitting
deduplicated `HEALTH` alerts on exit code `3`, silent when nominal), or run
the standalone command below (for example at session start or in CI):

```bash
uv run --no-project --script .agents/tools/sync_common.py --manifest .agents/common/UPSTREAM.json
```

- **Exit `0` (silent):** Local vendored files and `synced_sha` match
  `<owner>/agent-standards@main`. No action needed.
- **Exit `1` (`MODIFIED` / `MISSING` vs. `UPSTREAM_AHEAD`):**
  - `MODIFIED` and `MISSING` **fail closed** (local fork or damaged vendored
    file) and should fail CI / checks until reconciled.
  - `UPSTREAM_AHEAD` is a **warning** in coordinator checks with a sync-by
    date from the upstream announcement — **do not fail repo CI on
    `UPSTREAM_AHEAD`**.

### 2. Inspecting upstream changes & pulling updates (never silent)

When `sync_common.py` reports `UPSTREAM_AHEAD local=<old> remote=<new>`:

1. **Inspect the upstream commit log and changed files:**
   ```bash
   gh api repos/<owner>/agent-standards/compare/<old>...<new> \
     --jq '{commits: [.commits[] | "\(.sha[0:8]) \(.commit.message | split("\n")[0])"], files: [.files[].filename]}'
   ```
2. **Review each changed file you vendor** (pull files listed in your
   `UPSTREAM.json` and any required companions — include `messaging.md`
   alongside `core-principles.md`; Wave 1 core repos do not need Wave 2
   files until ready):
   ```bash
   gh api repos/<owner>/agent-standards/contents/<path>?ref=<new> --jq .content | base64 -d
   ```
3. **Apply cleanly & subtract overlap:** Copy the reviewed updates into
   `.agents/common/` and `.agents/tools/`, delete any newly overlapping local
   prose in the same change, update `synced_sha` and per-file `sha256` hashes
   in `.agents/common/UPSTREAM.json`, run tests + `sync_common.py` (must exit
   `0`), and land via a normal local commit or PR.

### 3. Proposing updates back to `<owner>/agent-standards`

- **Contribution & merge policy:** Any team or coordinator may open a pull
  request against `<owner>/agent-standards` from a feature branch; `coach`
  provides cross-family review; only `cos` merges to `main`. If no `coach`
  session is available, another cross-family reviewer or the developer
  reviews before `cos` merges; do not self-merge unreviewed substantive
  changes.

When a repo discovers a generalizable lesson, harness quirk, or tool fix:

1. Clone or branch `<owner>/agent-standards`, make the edit on a feature
   branch, and run `python -m unittest discover -s tools` and
   `python -m unittest discover -s tests` plus
   `tools/board_post_check.py` on every edited Markdown file.
2. Open a PR against `<owner>/agent-standards` (`main`). Fail-closed CI
   verifies tests and content-free hygiene, and once reviewed and merged
   under the policy above, every other repo picks up the change on its next
   `sync_common.py` check.
