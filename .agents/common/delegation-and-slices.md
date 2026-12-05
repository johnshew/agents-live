---
type: instructions
description: Delegation model using context-preserving operational slices, Phase 0 design consensus, cross-family review/fix loops, VERIFY, and break-decider rules.
ms.date: 2026-12-05
---
# Delegation, operational slices, and cross-family review

## 1. Context-preserving operational slices

- Decompose non-trivial modifications into **self-contained operational
  slices** so each coding and review pass stays focused and preserves clean
  context.
- Each slice states its exact goal, files in scope, out-of-scope boundaries,
  and verification criteria before execution starts.

## 2. Three-phase cross-family execution loop

Apply the [proportionality test](decisions.md#3-proportionality-test) first:
**skip Phase 0 for 1-file mechanical edits.** For multi-file, architectural,
risky, or cross-repo changes, pair a coder and adversarial reviewer from
**different model families** so shared blind spots are caught:

| Role | Default model (repos may override locally) | Responsibility |
| --- | --- | --- |
| **Coder** | `gpt-6.2-sol` | Drafts Phase 0 plan, implements slice, runs `VERIFY`, reviews reviewer edits, commits |
| **Adversarial reviewer** | `gemini-4-neon` | Critiques Phase 0 plan, reviews diff/tests, may apply clean scoped fixes directly |

### Phase 0 - Pre-coding design consensus (before writing code)

1. The coder outlines what it plans to do: target files, approach, edge
   cases, risks, and the exact `VERIFY` test plan.
2. The cross-family reviewer critiques the plan for logic flaws, missed edge
   cases, over-engineering, or contract breaks.
3. Coder and reviewer iterate until they reach **explicit consensus** on the
   plan. Do not start coding until Phase 0 converges (escalate to the human
   only on a genuine deadlock or product-scope decision).

### Phase 1 - Build + `VERIFY`

1. The coder implements the agreed slice cleanly without unrelated edits.
2. **`VERIFY` ("a test that cannot fail is not evidence"):** For every bug
   fix, prove the new regression test **fails without the fix** (pre-fix run
   or temporary revert/stash check) and **passes with the fix**. Record that
   proof in the slice/PR summary.

### Phase 2 - Adversarial review, fixing, and convergence

1. The cross-family reviewer reviews the diff and test evidence, and may
   apply clean, tightly scoped fixes directly when faster than round-tripping
   prose comments.
2. The coder reviews any reviewer edits, re-runs tests, applies any
   remaining fixes, and commits (or prepares the PR) once clean.
3. Coder and reviewer loop until **both agree** the slice is correct, minimal,
   and verified.

## 3. Break-decider rule for red tests or CI checks

Whenever a test or CI check fails during a slice or PR, classify it
explicitly before proceeding:

| Classification | Meaning | Allowed action |
| --- | --- | --- |
| **`inherited`** | Proven pre-existing failure on base branch (verified with evidence) | Note evidence and proceed only if local repo policy permits |
| **`related`** | Caused by or coupled to this slice | Fix and re-verify before completing |
| **`unknown`** | Root cause not yet proven | **Never merge or mark complete on `unknown`** - investigate until reclassified |
