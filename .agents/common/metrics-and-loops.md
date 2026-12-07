---
type: instructions
description: Operational and development feedback loops, post-ship verification, override tracking, and watcher liveness.
ms.date: 2026-12-06
---
# Metrics and feedback loops

## 1. Closed-loop post-ship `MEASURE`

Every change closes with an explicit verification of live or real-world
effect:

- **Code / service repos:** After merge or deployment, check live service
  health, logs, or runtime behavior after a short soak. If the expected
  effect did not materialize, open a new follow-up item rather than assuming
  the merge fixed it.
- **Coordination / knowledge repos:** Confirm the underlying outcome (sent
  reply, updated calendar state, resolved ask) rather than stopping at a
  draft or note.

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
