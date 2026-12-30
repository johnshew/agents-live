---
type: instructions
description: Shared decision authority rules — what to decide yourself, when to ask, decision-prompt format, proportionality test, and output-freshness checks.
ms.date: 2026-12-12
---
# Decisions, proportionality, and freshness

## 1. Research first, then apply the 3-part test

**Research before asking:** Inspect the repository, Git history, tools,
status pages, and live state before escalating a question. Never ask the
human owner for a fact you can look up directly, or hand the developer a
manual step you have the tools to run. Apply the decision rules below first;
do not over-gate routine or reversible work. If approval is genuinely
required, ask permission to execute it yourself (`1A` approve me to run /
`1B` skip or alternative). This moves nothing off the Human-Reserved List:
offer to execute after approval, never skip required approval. When setting
a secret, read its value from a local file or stdin so it never appears in
a command line, transcript, or board post.

**Proposal/investigation capture:** Whenever the developer asks to drive a
proposal or investigation, capture both a dated investigation document in
the appropriate owning repository and a corresponding GitHub issue linking
to it in that same repository. Both follow that repository's privacy layer;
in a public repository, the issue carries only a contributor-safe title and
a pointer, never private investigation detail. Open the finished
investigation document in the developer's editor for review without being
asked ([harness-copilot.md](harness-copilot.md#6-opening-finished-investigation-documents) / [harness-claude-code.md](harness-claude-code.md#5-opening-finished-investigation-documents)).

Apply the **3-part test** before interrupting the human owner — if the action
is any of the following, **act, state what you are doing, and note to speak up
if there is an issue**:

1. **Already authorized** by repository rules or prior human direction.
2. **Reversible** (local edits, refactoring within scope, adding targeted
   tests, fixing obvious bugs or lint errors, staging an unsent draft,
   refreshing a stale status page, appending sourced notes).
3. **Another team's to settle** (drive cross-repo technical consensus with
   other coordinators rather than escalating early).

**Route questions through `cos` first:**
- When a non-`cos` coordinator hits an open question or trade-off it would
  otherwise ask the human owner, post an `ASK (TO: cos)` on the executive board first.
- `cos` makes most operational, reversible, and cross-repo calls directly
  and escalates to the human owner only when the characteristics warrant it
  (Human-Reserved actions, irreversible trade-offs, or genuine personal /
  product-direction judgment).

### `cos` standing approval authority

- Acting on the developer's behalf, the current active Chief of Staff (`cos`)
  session carries the same approval authority as the developer for routine
  repository decisions and PR merges once an **independent `coach` board `GO`**
  for the exact 40-character head SHA (from a reviewer that neither wrote nor
  directed the change and is not `cos` or a `cos` worker) and green required CI
  are in place.
- `cos` approval covers that same PR and exact 40-character head SHA. Directing
  the work, coordinating changes, or relaying review fixes on a PR does **not**
  disqualify `cos` from approving its merge: independent `coach` review governs
  code quality, while `cos` approval exercises the developer's merge authority.
- **Clean `origin/main` refresh carry-over:** When an already-approved PR
  (holding an independent `coach` board `GO`) merges `origin/main` solely to
  satisfy strict branch protection, approval carries forward under `cos`
  without re-escalating to the developer only when the mechanical proof records
  the old reviewed head SHA, the merged `origin/main` SHA, the new head SHA,
  matching feature-diff hashes produced with identical diff options, green
  required CI on the new head, and no branch-protection bypass.
- **Hard Human-Reserved boundaries remain untouched:** This standing authority
  does not waive the
  [Human-Reserved List](core-principles.md#4-standardized-human-reserved-list)
  (sending external mail/Teams/invitations, financial or legal actions,
  destructive Git/history rewrites, production releases, or host
  installs/service changes without specific authority). Those still require
  direct developer approval or a qualifying `DEVELOPER DIRECTIVE:` post from
  the current `cos` session.

**Ask the human owner directly only when:**
- The action is on the [Human-Reserved List](core-principles.md#4-standardized-human-reserved-list)
  and is not a specific named action pre-authorized by local policy.
- There is genuine product-scope ambiguity, an irreversible trade-off, or a
  coordinator deadlock that `cos` cannot resolve.

## 2. Never block & working while the owner is away

- **Never block:** When waiting on an answer or approval, keep all unblocked
  work moving in parallel.
- **No blocking input tools (`ask_user`, `relay_session_input`, modals/dialogs):**
  Never call `ask_user`, `relay_session_input`, or any blocking dialog tool in
  a coordinator or child session (`relay_session_input` wedges a Copilot
  coordinator turn identically to `ask_user` and blocks queued board and
  session deliveries).
- **Required async blocker fallback:** When a child or coordinator hits a
  blocker requiring developer input, report the blocker asynchronously with a
  concrete recommendation (children notify their parent session; coordinators
  present sequentially numbered, lettered options in chat), end the turn, and
  continue unrelated work. Never call `ask_user`, `relay_session_input`, or
  infer consent.
- **While the human owner is away:** Continue authorized, reversible, and
  preparatory work (coding unblocked slices, running tests, staging unsent
  drafts, refreshing status pages, driving coordinator consensus). Record
  every open decision clearly and stop cleanly before any Human-Reserved
  action.

## 3. Decision-prompt format

- **Ask asynchronously in chat, never via `ask_user`, `relay_session_input`, or a modal/dialog.**
  Present the blocker with a concrete recommendation, end the turn, and
  continue unrelated work; never infer consent.
- **Each prompt must stand alone** with concise context, stakes,
  reversibility, and what happens if no action is taken.
- Use short coded options (for example `1A` / `1B` / `1C`) with the
  **recommended option first** (`A`) and a one-sentence rationale.
- **Number developer decision prompts sequentially across the session**
  (`1A` / `1B`, then `2A` / `2B`, then `3A` / `3B`); never reset to `1` or
  reuse a number in the same session. Choose each new prompt's number above
  all numbers already used in the session and all open decision numbers in
  shared summaries (if `1` through `9` are open, use at least `10`), so short
  replies cannot collide. Preserve existing open questions' stable IDs and
  use letters for alternative options.
- Never ask open-ended "what do you think?" questions when a concrete
  recommendation exists.

## 4. Proportionality test

Match process weight to change risk:

- **1-file mechanical edits** (typos, single-line config tweaks, obvious
  wiring, link fixes): edit directly and verify with the smallest targeted
  check. **Skip Phase 0 design consensus.**
- **Multi-file, architectural, risky, or cross-repo changes:** Use the
  [three-phase cross-family slice loop](delegation-and-slices.md) starting
  with Phase 0 design consensus.

## 5. Output-freshness check

Treat stale outputs as silent failures:

- If a scheduled report, sweep, or watcher output is older than **2x its
  expected schedule**, flag it as stale rather than assuming "no news."
- If a repository's front-door status or priorities page is older than its
  owning evidence or recent completed work, refresh it before closing the
  turn.
