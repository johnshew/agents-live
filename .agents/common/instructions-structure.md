---
type: instructions
description: Three-tier instruction management model (common rules, thin project AGENTS.md, and on-demand runbooks), update classification, precedence, and drift guard.
ms.date: 2026-12-10
---
# Three-tier instruction management

Keep agent instructions small, non-duplicative, and easy to maintain by
organizing every rule into one of three explicit tiers.

## 1. The three tiers

| Tier | Location | Loaded | Owns |
| --- | --- | --- | --- |
| **Tier 1 — Common rules** | `.agents/common/` | Wave 1 core always (via `AGENTS.md` Start Here); other synced common files on demand | Cross-repo standards synced from `johnshew/agent-standards` |
| **Tier 2 — Project rules** | `AGENTS.md` | Always (~100–150 lines max) | Repo-local invariants and routing table to Tier 3 |
| **Tier 3 — Optional runbooks & role guides** | `.agents/*.md`, `.agents/runbooks/`, or `docs/runbooks/` | On demand (only when triggered by task) | Repo-specific role/operating guides, task procedures, checklists, and playbooks |

### Tier 1 — Common rules (`.agents/common/`)

- **Keep startup context lean:** Only the Wave 1 core files
  (`core-principles.md`, `decisions.md`, and `board.md`) are always loaded at
  startup via `AGENTS.md`.
- Other cross-repo standards synced in `.agents/common/` —
  `delegation-and-slices.md`, `metrics-and-loops.md`,
  `instructions-structure.md`, and harness guides — are routed on demand when
  relevant (aligning with `common/README.md`).
- **Never fork locally.** If a common rule needs clarification or a new
  cross-repo lesson emerges, propose the improvement upstream via a PR to
  `johnshew/agent-standards` and pull it back with `sync_common.py`.

### Tier 2 — Project rules (`AGENTS.md`)

- Thin, always-loaded entry point targeting **~100–150 lines max**.
- Links the always-loaded Tier 1 core files (`core-principles.md`,
  `decisions.md`, `board.md`) in its **Start Here** section, then states only
  true repo-local invariants:
  - Repository layout and ownership boundaries
  - Account, Git, push, and merge gates
  - Security and data-handling boundaries
  - Build, lint, and test commands
  - A routing table pointing to on-demand Tier 1 files and Tier 3 guides/runbooks
- **Watcher-first startup for coordinator repos:** Coordinator repositories
  list arming dual watchers (primary + backup watchdog) as the first
  cold-start action in `Start Here` and link both
  [harness-copilot.md](harness-copilot.md) and
  [harness-claude-code.md](harness-claude-code.md).
- **Never duplicate Tier 1 prose.** When vendoring or updating a Tier 1 file,
  delete any overlapping local text in `AGENTS.md` in the same change.

### Tier 3 — Optional helpful runbooks & role guides (`.agents/*.md`, `.agents/runbooks/`, or `docs/runbooks/`)

- **Existing `.agents/*.md` role guides:** Repo-specific operating,
  coordinator, and role guides in `.agents/*.md` are **Tier 3** (loaded on
  demand through `AGENTS.md`'s routing table), not always-loaded Tier 2,
  unless a specific file is a true always-needed invariant.
- Holds task-specific, on-demand procedures (for example release checklists,
  incident recovery, soak playbooks, and migrations).
- Loaded only when triggered by a matching task via the `AGENTS.md` routing
  table — never pasted into the always-loaded entry point.
- **Freshness metadata:** Include a `last-verified` date (such as `ms.date`
  or `last-verified: YYYY-MM-DD`) in each runbook so stale procedures are
  easy to spot, re-verify, or prune.

## 2. Update rule (classify before writing)

Whenever adding or updating instructions, classify each item first instead of
appending prose to `AGENTS.md`:

1. **Applies across repositories?** Put it in **Tier 1** via an upstream PR to
   `johnshew/agent-standards`, then sync.
2. **Always-needed repo-local invariant?** Put a concise rule or routing row
   in **Tier 2** (`AGENTS.md`), keeping it within the ~100–150 line budget.
3. **Only needed for a specific role, workflow, or event?** Put it in **Tier 3**
   (`.agents/*.md`, `.agents/runbooks/`, or `docs/runbooks/`) with a
   `last-verified` date and add a one-line pointer in `AGENTS.md`.

## 3. Precedence

- **Safety, security, merge gates, account boundaries, and rules requiring the
  developer's own decision or confirmation (such as cross-repo read gates or
  personal-decision rules):** The **stricter** rule always wins across tiers
  (for example, local repo gates, cross-repo read gates, or the Human-Reserved
  list cannot be silently weakened by another tier).
- **General operating guidance:** **Tier 1** common rules win where both
  Tier 1 and **Tier 2** cover the same ground. When a conflict appears,
  remove or update the stale Tier 2 wording rather than leaving
  contradictory rules in place.
- **Repo-local specifics:** Tier 2 owns repo-specific layout, commands,
  account/data boundaries, and explicitly pre-authorized named actions;
  Tier 3 supplies step-by-step procedures that follow Tier 1 and Tier 2.

## 4. Drift guard

Run `sync_common.py` in coordinator checks and CI so Tier 1 stays in sync
across repositories without silent drift:

```bash
python .agents/tools/sync_common.py --manifest .agents/common/UPSTREAM.json
```

- Exit `0` confirms local `.agents/common/` files and `synced_sha` match
  upstream `main`.
- `MODIFIED` and `MISSING` **fail closed** (indicating a local fork or
  damaged vendored file) and should fail checks/CI until reconciled.
- `UPSTREAM_AHEAD` is a **warning** in coordinator checks with a sync-by date
  from the upstream announcement — **do not fail repo CI on `UPSTREAM_AHEAD`**
  so upstream updates never break unrelated repository builds.
- Pass `--audit` to run the `AGENTS.md` compliance audit in addition to sync
  verification (or `--audit-only` to run it standalone): it verifies that
  `AGENTS.md` exists, links `common/core-principles.md`, `common/decisions.md`,
  and `common/board.md`, includes a `board_watch.py --session` startup step
  (directly or in a 1-hop linked `.agents/` file), warns if `AGENTS.md`
  exceeds the 150-line budget, and warns if a coordinator `AGENTS.md` is
  missing either harness runbook link (`common/harness-copilot.md` and
  `common/harness-claude-code.md`) or watcher-first cold-start guidance.
