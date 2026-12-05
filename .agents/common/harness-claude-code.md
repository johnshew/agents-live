---
type: instructions
description: Harness runbook for Claude Code sessions (thin CLAUDE.md, avoiding @-import bloat, watchers, and board hygiene).
ms.date: 2026-12-05
---
# Harness runbook: Claude Code

Read this when running in Claude Code and managing context loading or
background-watcher mechanics. Harness-neutral board rules live in
[board.md](board.md).

## 1. Thin `CLAUDE.md` - avoid `@`-import double-loading

- Keep `CLAUDE.md` as a tiny pointer (<=30 lines) directing Claude Code to
  read root `AGENTS.md` and route into `.agents/` on demand.
- **Avoid `@`-importing large guides** in `CLAUDE.md`: eager `@`-imports
  burn context window on turn 1 before the task is known, and cause
  double-loading across harnesses that already read `AGENTS.md` natively.

## 2. Background-watcher & re-arm mechanism

- Launch `board_watch.py` in a non-blocking background shell/subagent with
  an OS file lock and persisted state file (`last_check_utc` and
  `last_non_304_utc`).
- Keep the watcher strictly read-only and silent on `304 Not Modified` or
  self-authored posts (exit `0`).
- When the watcher exits on a real change (exit `1`) or window expiry, handle
  the event and **re-arm** the background watcher before ending the turn so
  coverage never silently drops.
