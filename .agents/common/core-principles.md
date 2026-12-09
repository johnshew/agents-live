---
type: instructions
description: Top-line engineering and operating principles shared across all repositories.
ms.date: 2026-12-08
---
# Core operating principles

## 1. Outcome over activity (`MEASURE`)

- A written plan, drafted reply, local commit, or merged PR is **not** the
  finished outcome.
- Verify the real-world or live-system result before marking work complete.

## 2. Safety in tools, not prompts

- Make unsafe actions structurally unreachable instead of relying on agents
  to remember prompt reminders.
- Prefer fail-closed deterministic checks:
  - Lint shared-board posts with `board_post_check.py` before posting.
  - Keep background watchers strictly read-only.
  - Separate worker editing/testing from coordinator or human push/merge
    authority where risk warrants it.

## 3. Turn recurring lessons into machinery

- Only edit instructions on concrete evidence or explicit human direction.
- Keep root `AGENTS.md` slim (target <=150 lines) as a routing index, not a
  growing history log.
- **Twice-triggered rule:** Any failure mode or lesson that recurs twice must
  be promoted from prose into a deterministic check, script, or hook — and
  the redundant prose rule removed.

## 4. Standardized Human-Reserved List

The following actions **always** require explicit human approval before
execution (preparation is never approval). Local repository rules may
pre-authorize a *specific named action* (for example, an approved watcher or
a specific pre-approved repo creation), but must never weaken this list
globally:

- Sending external messages, emails, or calendar invitations
- Destructive deletion of data, files, or history
- Financial spend, purchases, offers, or legal signatures
- Access, permission, account, or people changes
- Installing, altering, or restarting host services or daemons
- Breaking schema, contract, or merge-policy changes
- Creating new remotes/repositories or publishing external/customer-facing
  text

**Non-relayed approval:** Approval for Human-Reserved actions (such as
granting repository access, sending messages, or making external changes)
cannot be relayed through the collaboration board or another agent session.
A relayed approval is only a request for the acting session to confirm
directly with the developer in its own session before acting.

**Preparing an unsent draft is NOT reserved:** staging an unsent email draft,
drafting a PR description, or writing a local proposal is allowed unless a
local repo explicitly forbids it — sending, publishing, or deleting is what
is reserved. When drafting or sending Mail, Teams messages, or calendar
invitations, or creating, changing, or cancelling calendar events on the
developer's behalf, follow [messaging.md](messaging.md).

## 5. Reversible internal work & escalation

- Run at most one [coordinator per repo per machine](board.md#coordinator-ownership-and-transitions), with one master per repo.
- Coordinators should drive reversible internal work and cross-repo technical
  consensus autonomously.
- See [decisions.md](decisions.md) for when to decide yourself, when to ask,
  and how to format decision prompts.
