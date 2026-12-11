---
type: instructions
description: Local-first testing and lean GitHub Actions CI checklist for private repositories.
ms.date: 2026-12-11
---
# Local-first testing & lean CI

Keep private-repository GitHub Actions usage within monthly compute allowances:

- **Test and lint locally before pushing:** Run unit tests and linters locally
  so CI verifies ready commits instead of acting as a debug loop.
- **Avoid duplicate `push` + `pull_request` triggers on private repos:** Trigger
  `push` only on `main` (or omit `push` on feature branches) and run
  `pull_request` on open PRs so each PR push runs once, not twice.
- **Cancel superseded runs:** Set top-level `concurrency` with
  `cancel-in-progress: true` grouped by workflow and ref.
- **Disable Actions on archive repos:** Turn off GitHub Actions in repository
  settings for archived or inactive private repositories.

When monitoring monthly usage with `tools/actions_budget_check.py`, any
unrecognized GitHub billing `product` halts the check with exit `2`
(fail-closed) until `KNOWN_PRODUCTS` is updated.
