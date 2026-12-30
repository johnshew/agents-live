---
type: instructions
description: Delegation model covering coordinator-vs-worker split, execution-slice matrix, context-preserving operational slices, Phase 0 design consensus, cross-family review/fix loops, VERIFY, and break-decider rules.
ms.date: 2026-12-11
---
# Delegation, operational slices, and cross-family review

## 1. Coordinator vs. worker split

- **Coordinators stay thin and responsive:** keep coordinator sessions focused
  on triage, routing, tracking, and decision synthesis.
- **Delegate mechanical execution; require concise, exact evidence:** delegate
  mechanical execution (syncs, builds, tests, scans, and isolated PRs) to
  workers while the coordinator retains planning, judgment, and final
  sign-off. Workers return **concise, exact evidence** — PR URL, exact commit
  SHA, pass/fail counts, and exact failing lines or a log file path — never
  giant raw stdout dumps and never vague paraphrase.
- **Delegate non-trivial implementation to background workers:** the
  coordinator may do a 1-file edit inline when it takes a few minutes and needs
  no test run; anything longer, multi-file, or needing a test or PR run goes to
  a background worker instead of polluting coordinator context.
- **One voice on collaboration boards:** workers report results back to their
  coordinator and do not post directly to collaboration boards; only the
  coordinator posts (see [board.md](board.md#coordinator-ownership-and-transitions)).
- **Coordinator verification ownership:** verify every worker's key claim
  against the actual source (diff, test output, commit on `origin`) before
  reporting its stage, report the exact lifecycle stage per
  [Definition of Done (`Merged != Done`)](core-principles.md#definition-of-done-merged--done)
  (never collapsing a merged PR into Done), and name any workers still running
  at handoff.
- **Terse `Ack.` on non-actionable updates:** Reply with a terse `Ack.` (and
  nothing else) on non-actionable status updates or relays from background
  agents, watchers, and workers to minimize turn and token overhead.
- **Context-preserving operational slices:** decompose non-trivial
  modifications into **self-contained operational slices** so each coding and
  review pass stays focused and preserves clean context. Each slice states its
  exact goal, files in scope, out-of-scope boundaries, and verification
  criteria before execution starts.
- State each slice's writer authority and exact worktree; reviewers write only when explicitly authorized.
- For Copilot child sessions, include the [explicit `send_message` callback and no-blocking-dialog rule](harness-copilot.md#4-subagent--slice-hygiene)
  in every kickoff prompt (explicitly forbidding `ask_user`,
  `relay_session_input`, and blocking dialog tools; report blockers
  asynchronously with a concrete recommendation, end the turn, and never infer
  consent).
- **Auto-archive finished one-shot `ghcpa` child sessions:** `ghcpa`
  coordinators must automatically call `archive_session` on finished one-shot
  child sessions immediately after their task or PR is verified merged or
  closed (when no open PR, ongoing work, or attached automation remains) so
  idle `copilot` and MCP server processes do not accumulate in memory. Keep
  persistent utility sessions (for example, `cos-editor`), active
  watchers/listeners, and automation-backed sessions open (see
  [harness-copilot.md](harness-copilot.md#4-subagent--slice-hygiene) and
  [watchers.md](watchers.md#watcher-contract)).

## 2. Execution slice matrix

Apply the [proportionality test](decisions.md#3-proportionality-test) and
choose the right execution slice before starting:

| Slice type | Execution pattern | Verification |
| --- | --- | --- |
| **1-file mechanical / doc slice** | Inline or single background worker; skip Phase 0 | Direct verification (diff, lint, or targeted tests) |
| **Read-only research / audit slice** | Isolated read-only worker | Structured evidence with file/line citations |
| **Multi-file feature or bugfix slice** | Paired cross-family coder + adversarial reviewer (`Phase 0` consensus -> `Phase 1` build + `VERIFY` -> `Phase 2` adversarial review & convergence) | `VERIFY` proof + adversarial convergence |
| **High-risk / architectural / cross-repo slice** | Isolated Git worktree + paired cross-family coder/reviewer (`Phase 0` -> `Phase 1` -> `Phase 2`) | `VERIFY` + adversarial convergence + explicit post-merge soak/measurement verification |

## 3. Three-phase cross-family execution loop

For multi-file, architectural, risky, or cross-repo changes, pair a coder and
adversarial reviewer from **different model families** so shared blind spots
are caught:

### Delegation model selection and evidence

Use the [canonical model data](delegation-models.json) for both harnesses.
Project `AGENTS.md` and local runbooks must link here instead of copying
model IDs; document only project-specific exceptions locally.
Read the row matching the task before dispatch. The first entry is the
default; use a later entry only if capacity prevents using the default.
If a row lists no fallback, follow its reason and do not silently substitute.
Classify routine fixes as `implementation`, not `complex_implementation` or
`hard_reasoning`. Use `complex_implementation` only for bounded leaf slices
with complex concurrency, state-machine, or protocol logic — or as the
designated escalation implementer when an `implementation` pair fails to
converge — and reserve the high-rigor tier (`complex_implementation`,
`strict_review`, `hard_reasoning`, `plan_critique`) for bounded leaf tasks
rather than coordinator sessions.
Model choice does not replace the required effort or cross-family review rule.

At dispatch, record one entry per worker in the project's gitignored
`delivery.jsonl` using the worker harness, task type and model selected by the
launch. If the harness reports a different actual model in its usage records,
also record that model so drift is visible. Do not poll workers for self-reports.
From a consumer checkout, substitute its local delivery log path below:

```text
python .agents/tools/delegation_models.py record .local/delivery.jsonl <harness> <task_type> <model>
python .agents/tools/delegation_models.py check .local/delivery.jsonl
```

`record` preserves valid model IDs even when they drift and reports the mismatch.
Run `check` in the coordinator's delivery check. It ignores other producers'
JSON objects and old policy revisions, and is quiet when there is no log or
no current drift. Exit 1 flags drift or malformed rows in the current revision;
exit 2 means the log or policy could not be read or the policy is invalid.
Keep the append-only log local.

### Phase 0 — Pre-coding design consensus (before writing code)

1. The coder outlines what it plans to do: target files, approach, edge
   cases, risks, and the exact `VERIFY` test plan.
2. The cross-family reviewer critiques the plan for logic flaws, missed edge
   cases, over-engineering, or contract breaks.
3. Coder and reviewer iterate until they reach **explicit consensus** on the
   plan. Do not start coding until Phase 0 converges (escalate to the human
   only on a genuine deadlock or product-scope decision).

### Phase 1 — Build + `VERIFY`

1. The coder implements the agreed slice cleanly without unrelated edits.
2. **`VERIFY` ("a test that cannot fail is not evidence"):** For every bug
   fix, prove the new regression test **fails without the fix** (pre-fix run
   or temporary revert/stash check) and **passes with the fix**. Record that
   proof in the slice/PR summary.

### Phase 2 — Adversarial review, fixing, and convergence

1. The cross-family reviewer reviews the diff and test evidence, and may
   apply clean, tightly scoped fixes directly when faster than round-tripping
   prose comments.
2. The coder reviews any reviewer edits, re-runs tests, applies any
   remaining fixes, and commits (or prepares the PR) once clean.
3. Coder and reviewer loop until **both agree** the slice is correct, minimal,
   and verified.

- **Three-round review cap & escalation:** After 3 review rounds without `GO`,
  author and reviewer pause to reconcile acceptance criteria explicitly before
  starting round 4. When an initial `implementation` coder/reviewer pair fails
  to converge, `complex_implementation` is the designated escalation
  implementer: hand implementation to a fresh `complex_implementation` worker
  after reconciling acceptance criteria rather than looping the same routine
  coder.
- **Run what you review:** Any reviewer of a documentation or tooling change
  that prescribes a command sequence must run that exact command sequence
  before posting `GO`.
- **Validate the check:** Test a check on a known-good case before raising a `NO-GO`.
- **Proportionate review gate:** Apply the [Trust & Inform rubric](core-principles.md#6-trust--inform-rubric-proportionate-security);
  do not block (`NO-GO`) on Tier-3 non-threats or demand disproportionate
  hardening against an authorized local human user (not an agent session
  sharing that OS identity).

## 4. Break-decider rule for red tests or CI checks

Whenever a test or CI check fails during a slice or PR, classify it
explicitly before proceeding:

| Classification | Meaning | Allowed action |
| --- | --- | --- |
| **`inherited`** | Proven pre-existing failure on base branch (verified with evidence) | Note evidence and proceed only if local repo policy permits |
| **`related`** | Caused by or coupled to this slice | Fix and re-verify before completing |
| **`unknown`** | Root cause not yet proven | **Never merge or mark complete on `unknown`** — investigate until reclassified |
