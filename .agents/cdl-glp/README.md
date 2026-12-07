---
title: Continuous Development and Learning Adoption
description: Portable contracts and local authority, evidence, and privacy boundaries
---

# Continuous Development and Learning

Adopted portable bundle **1.16.2**: [CDL](cdl.md) contract **1.15.2** and
[GLP](glp.md) contract **1.4.0**. Provenance: the authorized portable instruction
bundle, reviewed for this adoption on 2026-10-04. Only canonical contract text is
vendored; source-project learning appends, operational records, private policies
and optional hook documentation are not part of this adoption. No source-project
identity or location is needed to use these contracts.

The contracts are operating instructions, not skills, hooks, schedules or
background services. [AGENTS.md](../../AGENTS.md#continuous-development-and-learning)
explicitly activates them and owns project-specific policy. Existing
[CLAUDE.md](../../CLAUDE.md) routes Claude clients to that entry point; clients
that load AGENTS.md use it directly. Other harnesses must supply the same entry
point to their agents. No fresh-client behavioral acceptance is claimed by
document or export checks alone.

## Local Adaptation

The canonical contracts below are preserved without project-specific additions.
The following explicit overrides in AGENTS.md take precedence over their defaults:

- In the GitHub Copilot app or Copilot CLI, harness session history replaces a
  local `logs/cdl/` session log and per-update checklist. Still provide answer-first
  final accounting of goals/workstreams, outstanding checks, learning, publication
  and open decisions; include evidence in delegate handoffs; and run GLP with
  independent readback. Other harnesses retain the log and checklist rules below.
- For other harnesses, session logs live in gitignored `logs/cdl/` and remain
  local-only. Do not track, commit or publish them, including receipt-only
  checkpoints. Sanitize instruction and learning changes for publication instead
  of publishing operational records.
  The ignore rule is not retroactive: preserve pre-adoption records already
  tracked on main unchanged as historical evidence. New session logs stay untracked.
- For other harnesses, use ASCII checklist markers `[x]` and `[ ]`, not Unicode
  symbols, under the project's existing style rule.
- Describe each workstream by its purpose for the developer, what is ready or
  blocked, and the next action. Omit session IDs, SHAs and code names unless
  requested or needed for a technical handoff.
- Project authority and current user restrictions control all writes, delegation,
  validation and delivery. CDL does not authorize publishing concurrent edits or
  bypassing release gates. Routine prose does not add broad validation gates.

GLP appends go to the owning existing `.agents/` guide or root instructions.
Existing learning records remain evidence; adoption does not migrate or erase
them. Domain knowledge remains in project docs and issues. Formal consolidation
is separately scoped and accounted for, not an automatic rewrite or publication.

## Detailed Operating Policy

This policy overrides the portable contracts' tracked-log, checkpoint-all-edits
and publication defaults. Existing project safety, validation and release rules
prevail; CDL/GLP add no write, integration, release or deployment authority.

- **Steering and continuation:** assess every steering input before acting
  (classification, new goals, current goals, continuation conditions, workstream
  states). Begin the final message of every reply to a user message, in every
  harness, with `Steering: <classification>; new goals: <list or none>; still open: <list or none>; continue until: <condition>.`
  Put the answers in that same final message because earlier text collapses with
  tool calls. Preserve compatible unfinished goals and explicit sequencing
  dependencies. A question or status request does not pause work. Continue
  authorized, unblocked work until acceptance, an explicit pause/stop, or a
  genuine boundary prevents it.
- **Decisions:** present developer decisions as plain text in the reply,
  following [decisions.md](../decisions.md); never use a blocking question tool
  such as `ask_user`, because a pending form captures later messages as its
  answer instead of steering. Continue independent work while a decision is
  open. Give plain-language context, lead with a recommendation, and explain the
  benefit, cost, and risk of the alternatives.
- **Status updates and checklists:** after steering and completion summaries,
  provide a brief workstream/phase/verified-delta/next-action update. Harnesses
  other than the GitHub Copilot app and Copilot CLI also show a scoped
  single-line checklist using ASCII `[x]` and `[ ]`. Refresh status at
  meaningful phase, checkpoint, blocker and resumption changes without repeating
  unchanged ceremony.
- **Completion and GLP:** before reporting completion, run session analysis and
  the GLP learning pass, apply any necessary authorized durable updates and
  independently read them back. Record supported `no_change` when appropriate;
  account for formal consolidation separately. Before stopping, put the answer
  first, then account for every goal and workstream, outstanding checks,
  learning, publication and open decisions in the final visible message after
  the last tool call.
- **Delegation:** delegate substantive work when allowed and supported, within
  the current user's scope, tool restrictions and project policies. Give
  delegates clear scope and require compact evidence reports; the supervisor
  verifies acceptance. Keep long work in detached child sessions or processes.
- **Evidence and privacy:** cite relative document/section links, contract
  versions, compared revisions or hashes, source/observation dates and exact
  check results; label user direction, observation, inference and uncertainty.
  Sanitize durable records and external writes for the export/privacy boundary:
  no personal repository/account/machine names, source paths, secrets, raw logs
  or private source policies.
- **Validation:** use existing development/testing and release gates for the
  touched boundary; do not weaken required gates or invent extra broad gates
  for routine prose. Documentation-only changes use the export/link audit and
  `git diff --check`. Reuse unchanged passing evidence under
  [testing.md](../testing.md).
- **Authority and concurrency:** do not infer commit, push, PR, merge,
  deployment, runtime, schedule or hook permission from CDL/GLP activation. An
  explicit user request to open a PR authorizes committing the current branch's
  scoped changes, pushing that branch and opening the requested PR unless a
  current restriction forbids it; it does not authorize merge or deployment.
  Preserve concurrent work, review diffs and index scope, and stage explicit
  authorized paths only. Never automatically publish another writer's edits or
  sweep uncommitted changes into a checkpoint.