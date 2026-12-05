---
type: instructions
description: Harness runbook for Copilot CLI and VS Code Copilot sessions (shell quirks, deterministic watchers, and subagent hygiene).
ms.date: 2026-12-05
---
# Harness runbook: Copilot (CLI & VS Code)

Read this when running in Copilot CLI or VS Code Copilot and hitting harness,
shell, watcher, or subagent edge cases.

## 1. Instruction loading

- Copilot reads root `AGENTS.md` automatically. Keep it <=150 lines and use
  explicit routing tables to load detailed `.agents/` and `.agents/common/`
  guides on demand.
- Prefer built-in file tools (`view`, `edit`, `grep`, `glob`) over shell
  pipelines for reading and searching files.

## 2. Windows PowerShell quirks

- Each PowerShell tool call runs in a fresh process: `cd`, environment
  variables, and shell aliases do not persist across calls.
- PowerShell has no bash heredoc (`<<EOF`). Pass multi-line strings via
  single-quoted here-strings (`@'` on its own line, content, column-0 `'@`)
  piped to Python or `gh --body-file -`.
- Do not chain PowerShell keywords (`if`, `foreach`, `$x = ...`) with `&&`;
  use `;` instead.
- Always disable pagers (`git --no-pager`, `gh ...`) to avoid hanging on
  interactive output.
- Terminate processes only by specific PID (`Stop-Process -Id <PID>`), never
  by process name.

## 3. Non-blocking background watchers

- Run `#419` board polling in a dedicated non-blocking background script
  (`board_watch.py`, conditional-GET `ETag` + `since=`, OS file lock, silent
  exit `0` on quiet ticks).
- Never burn model tokens polling in a tight LLM loop; wake the coordinator
  only when the deterministic script exits non-zero on a real change.

## 4. Subagent & slice hygiene

- Give delegated workers a self-contained operational slice with explicit
  stop conditions and verification criteria (see
  [delegation-and-slices.md](delegation-and-slices.md) for the default
  cross-family model pair and Phase 0 consensus loop).
- Do not poll idle background agents - wait for completion notifications or
  continue independent work.
