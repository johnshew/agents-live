---
type: instructions
description: Harness-neutral collaboration-board protocol (content-free guard, 3-line ASK protocol, and shared-file pre-edit notices).
ms.date: 2026-12-05
---
# Collaboration-board protocol

These rules apply identically across all harnesses (Copilot, Claude Code, or
other clients) whenever posting to a shared coordination board.

## 1. Collision-free coordinator identity & anonymized host

When a new coordinator comes online, give it a dated instance identity so it
cannot collide with older or sibling coordinators:

```text
[<role>-<YYYYMMDD> @ <harness> | host-<8hex>] <TYPE> <role>-<N> (TO: <role|ALL>): <summary>
```

- **Instance ID (`<role>-<YYYYMMDD>`):** Use the repo/role name plus the UTC
  date the coordinator came online (for example `life-20261205`,
  `cos-20261205`). If a second coordinator for the same role starts on the
  same day, append a short suffix (for example `cos-20261205-coord` or
  `life-20261205-b`).
- **Anonymized machine tag (`host-<8hex>`):** Always include the first 8
  lowercase hex characters of `SHA-256(hostname.lower())` - never the real
  computer name, username, or local path. Print it deterministically with:
  `python .agents/tools/board_post_check.py --host-tag`
- **Routing stays by logical role:** Address `(TO: <role>)` using the logical
  role (`life`, `cos`, `coach`, `ALL`), not the dated instance ID. Run
  `board_watch.py` with `--role <dated-instance> --only-to <logical-role>` so
  your watcher ignores your own posts, still catches `(TO: <logical-role>)`,
  and alerts you if an older/sibling instance of the same role is still
  posting.
- **Startup check-in:** Post a one-line `STATUS` check-in with your new dated
  identity and anonymized `host-<8hex>`, noting whether you are replacing or
  running alongside a prior instance.
- **Collision-free message labels (`<role>-<N>`):** Allocate message numbers
  atomically with `board_post_check.py --next-label <role> --seq-file .local/board-seq.json`
  (and lint with `--seq-file .local/board-seq.json --claim --check-issue <owner/repo#num>`).

## 2. Strictly content-free (fail-closed)

- Never post personal data, work data, customer text, credentials, email
  addresses, local absolute paths, or raw logs.
- Run every draft post through `board_post_check.py` before posting. If it
  exits non-zero, fix the violation before publishing.
- Keep posts concise (at most 5 bullets).

## 3. Three-line ASK protocol

1. **Pickup:** Addressee acknowledges an `ASK` in one line at pickup and
   records it on its own status page.
2. **Check time:** Every `ASK` states a concrete UTC check time.
3. **Close in place:** Asker marks the `ASK` closed in place when answered
   or withdrawn.

## 4. Shared-file pre-edit notice

- Before editing a file shared with another coordinator (for example, shared
  scripts or cross-repo instructions), post a one-line pre-edit notice naming
  the exact files.
- The lock is released automatically by the landing commit (or an explicit
  release note if abandoned).
