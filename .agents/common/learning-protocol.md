---
type: instructions
description: Event-driven learning, retrospective routing, and runbook hygiene.
owner: agent-standards maintainers
last-verified: 2026-12-11
ms.date: 2026-12-11
---
# Learning & Retrospective Protocol

## Purpose and triggers

Faster cold starts, zero repeat mistakes, fewer review rounds: keep Tier-1
startup lean and route deep procedures to on-demand runbooks.

Act only on evidence: a post-GO defect, repeat failure, watcher gap, missing
rule/runbook, or developer correction. Do not schedule busywork sweeps.

## Route to one of four destinations (default: owning project)

1. **`johnshew/agent-standards`:** Universal principles, cross-repo governance
   and review rules, shared tool contracts. Promote only when the lesson
   changes behavior in most repositories.
2. **Personal/account ops repository (private):** Personal multi-step
   runbooks and credential/account-map pointers only; never raw secrets,
   account names, or hostnames.
3. **Work ops repository (private):** Work-related runbooks, processes, and
   information capture, strictly separated from personal operations.
4. **Owning project repository (default when unsure):** Repo-local
   architecture, build/test/deploy quirks, and domain guides.

**Discard instead:** One-off or easily re-derived details need no durable destination.

## Capture the smallest durable fix

- **Capture expansively:** Log key learnings generously in the appropriate
  owning repository's learning log or knowledge base to preserve experience.
- **Update instructions conservatively:** A captured learning is not
  automatically an instruction update. Keep a high bar: core instructions
  focus on goals, inviolables, and principles; procedures belong in optional
  runbooks.
- **Discover on demand:** Keep upfront reading minimal; use lean routing
  pointers to find the specific runbook or learning record only when working
  on that kind of task.
- **Repo-backed portability over harness memory:** Put durable learning in
  the owning Git repository, not agent-tool memory; follow the
  [portability principle](instructions-structure.md#repo-backed-portability-over-harness-memory)
  for minimal per-user routing and portability across machines, OSes, and harnesses.
- Record the failure, evidence, owning repository, owner, and corrective
  action in the destination's existing issue or lessons log; link rather
  than copy. For developer-requested proposals or investigations, follow
  the [dual-capture rule](decisions.md#1-research-first-then-apply-the-3-part-test):
  document and issue share the same owning repository and its privacy layer;
  public issues carry only a contributor-safe title and pointer, never private detail.
- Prefer a deterministic fix for repeatable behavior; apply the
  [core principles](core-principles.md#3-turn-recurring-lessons-into-machinery)
  rather than adding another prose procedure.
- **Tier-1 budget:** Nothing enters an always-loaded Tier-1 file unless
  the change names what it replaces or stays within that file's line budget.
  Record the before/after line counts in the change.
- **Removal notice:** Whenever an instruction is intentionally removed or
  moved, post a board notice naming its new home (including the check or
  script replacing prose); for outright retirement, link the recorded
  retirement decision instead of implying a replacement exists.

## Verify findability and ownership

- **Cold-start test:** Give a fresh worker only `AGENTS.md` and a one-line
  task. Verify it reaches the target runbook in <=3 file reads, counting the
  entry file; record the route and fix routing if it takes longer.
- **Runbook hygiene:** Stamp every runbook with an owner and last-verified
  date. Re-verify when a triggering event exposes stale steps, not by sweep.
- **Metrics:** Track only owned metrics with a named recorder. An unknown
  value is fine when explicitly marked unknown; an unowned metric is not.
