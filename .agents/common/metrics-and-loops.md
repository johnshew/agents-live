---
type: instructions
description: Operational and development feedback loops, post-ship verification, override tracking, and watcher liveness.
ms.date: 2026-12-26
---
# Metrics and feedback loops

## 1. Closed-loop post-ship `MEASURE`

Every change closes with an explicit verification of live or real-world
effect, following the 4-stage
[Definition of Done (`Merged != Done`)](core-principles.md#definition-of-done-merged--done):

- **Promoter-gated products** (such as Knowledge Navigator): keep status at
  `Merged on main (unshipped)` until packaged in an RC, then
  `Shipped in RC (unverified)` until Promoter independently verifies the
  original symptom is resolved on that RC with real data and records a
  per-issue `Verified` / `Failed` verdict list. Only items marked `Verified`
  transition to `Done (verified)`.
- **Non-Promoter code / service repos:** After merge or deployment, verify
  live service health, logs, or runtime behavior on real data after a short
  soak (unit tests and merge commits alone remain stage 2). If the expected
  effect did not materialize, open a follow-up item rather than assuming the
  merge fixed it.
- **Coordination / knowledge repos:** Confirm the underlying outcome (sent
  reply, updated calendar state, resolved ask) rather than stopping at a
  draft or note.
- **Auto-closed issues are not proof:** GitHub auto-closing an issue via
  `Closes #NNN` on PR merge only confirms stage 2
  (`Merged on main (unshipped)`), never stage 4 (`Done (verified)`).

### Coach / effectiveness audit: premature Done claims (target: `0`)

Coach and effectiveness audits must check coordinator and `cos` status
reports, board posts, and handoffs for **premature Done claims** — any report
calling a task Done, Complete, or Fixed when it is still at stage 2
(`Merged on main (unshipped)`) or stage 3 (`Shipped in RC (unverified)`), or
citing GitHub issue auto-close or unit-test passes without independent
real-data verification (and a Promoter `Verified` entry for Promoter-gated
products).

- **Target:** `0` premature Done claims per audit window.
- **On violation:** Flag the claim as an effectiveness defect, correct the
  reported stage to its true lifecycle state, and record the root cause in
  the owning repo's lessons log.

## 2. Human override & veto tracking

- Treat every human correction, veto, or rollback of an agent proposal as a
  high-signal metric.
- Record recurring overrides in `logs/agent-learning/` (or the repo's
  equivalent lessons log) with root cause and fix.
- If a category of autonomous decisions triggers repeated human vetoes,
  demote that category back to ask-first / shadow mode until the underlying
  rule or tool is fixed.

## 3. Build and test loop speed

- Fast feedback loops are a prerequisite for reliable agent iteration: target
  **seconds to a few minutes** for targeted build and test runs.
- Run the smallest test selector that covers the slice first; escalate to
  full suites only when needed.
- Flag any suite that consistently blocks fast iteration as a high-leverage
  engineering fix.

### Fleet testing philosophy

- **Default to the real system.** Live external APIs, multi-repo Git/Markdown
  corpora, local SQLite caches, and live browser UX meet at integration,
  data-scale, authentication, concurrency, and rendering boundaries. These
  are where high-impact defects surface and mocks give the least confidence.
- **Keep unit substitutes narrow.** `workiq-cache` unit tests may mock
  dependencies for pure, deterministic logic. Those tests are not evidence of
  live integration or UX behavior.
- **Promoter and UX acceptance are live-only.** Use no mocks, fixtures, or
  synthetic corpora. Exercise the real system end to end. Enable missing live
  capabilities through approved paths rather than mocking them; mark affected
  checks blocked and continue runnable checks in the meantime.

## 4. Deterministic watcher liveness & freshness

- A quiet watcher and a blind/crashed watcher look identical unless liveness
  is observable.
- Every background polling script (`board_watch.py`) must persist both
  `last_check_utc` and `last_non_304_utc` in its local state file and support
  a stale-watcher check. Practical stale-watcher thresholds live in
  [watchers.md](watchers.md) and the per-harness runbooks
  ([harness-claude-code.md](harness-claude-code.md),
  [harness-copilot.md](harness-copilot.md)): **15 min** (`--max-age 900`) for
  shell-loop watchers and **45 min** (`--max-age 2700`) for 20-min
  child-session loops, both catching a dead watcher within **60 min**.
- Keep the **2x schedule freshness rule** for scheduled coordinator outputs
  (see [decisions.md](decisions.md#4-output-freshness-check)).
