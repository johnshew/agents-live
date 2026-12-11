---
title: Recovery Supervisor
description: Opt-in local coordinator liveness checks and Layer 1 recovery alerts
ms.date: 2026-12-11
ms.topic: how-to
---

# Recovery supervisor

The opt-in Layer 1 supervisor checks configured local coordinator watchers
without calling a model. It can reopen a VS Code workspace and notify the
signed-in user when a watcher remains stale. It does not automate the UI,
resume chat sessions, restart provider CLIs, or re-arm in-session watchers.
Opening a workspace is not proof that its coordinator resumed.

## Configuration

Create `~/.config/agents-live/recovery-supervisor.toml`, or select another
file with `--config PATH`. `XDG_CONFIG_HOME` overrides `~/.config`.

```toml
stale_threshold_seconds = 600
desktop_toast = true
reopen_vscode = false
vscode_command = "code"

# Optional. Omit this table to disable network notifications.
[board]
repo = "owner/project"
issue = 1
# gh_user = "account"
role = "supervisor"
# host_label = "workstation"

[[repos]]
name = "project"
path = "/absolute/path/to/project"
state_file = ".local/board-watch-state.json"
checker = ".agents/tools/board_watch.py"
# reopen_vscode = true
vscode_args = []
```

Replace the example path with an absolute local repository path. On Windows,
TOML literal strings allow backslashes without escaping. Only `name` and
`path` are required for each repository; all other values above show defaults.
Repository names must be unique. Checker and state paths resolve relative to
that repository, unless absolute. The checker must support
`--check-liveness --state PATH --max-age SECONDS`, exiting zero when healthy
and one when stale. Each local check has a 15-second timeout.

The optional board requires both `repo` and a positive `issue`. Its notice
contains only the configured role, optional host label, and stale repository
count, never paths, watcher output, or repository names. Labels and `gh_user`
accept letters, digits, periods, underscores and hyphens. When `gh_user` is
set, authentication uses `gh auth token --user` and verifies that identity
with a process-local `GH_TOKEN`; global sign-in is never changed.
`GITHUB_TOKEN` is removed from board subprocess environments. Without
`gh_user`, the current process's `gh` authentication is used.

## Commands

```console
agents-live supervisor check --config recovery-supervisor.toml
agents-live supervisor check --config recovery-supervisor.toml --dry-run --json
agents-live supervisor install --config recovery-supervisor.toml
agents-live supervisor status --config recovery-supervisor.toml --json
agents-live supervisor uninstall
```

Every command accepts `--json`. `check` returns zero for an entirely healthy
pass and one for stale repositories or errors. Healthy checks are silent
unless JSON is requested, make no network calls, and launch no notifications
or workspaces. Resolved incident records are cleared. Notification errors are
reported and left pending for retry. `status` reads configuration, installation,
and incident state without executing checkers.

`--dry-run` runs only the local read-only liveness checkers and previews due
actions in JSON. It never writes incident state, acquires a lock, launches
VS Code, emits a toast, or posts a notice.

## Task Scheduler and incident state

Installation is Windows-only and creates a single task,
`\AgentsLive\recovery-supervisor.host`, independent of repository tasks:

- User logon (`LogonTrigger`).
- Wake from sleep (`EventTrigger` on the System log, provider
  `Microsoft-Windows-Power-Troubleshooter`, event ID 1).
- Every ten minutes (`TimeTrigger`, indefinite `PT10M` repetition).

The task runs only in the installing user's signed-in session using
`InteractiveToken`, least privilege, and no stored password. `pythonw` runs
`agents_live.runtime.hosts.hidden`, which starts `agents-live supervisor check`
with `CREATE_NO_WINDOW`. Installation requires `pythonw` beside the current
interpreter and verifies the registered task by reading it back. The task
ignores overlapping scheduled fires; manual checks share an incident lock.
It does not wake a sleeping machine. Uninstall removes only this owned task.

Incident records live in
`~/.local/state/agents-live/recovery-supervisor-state.json`;
`XDG_STATE_HOME` overrides `~/.local/state`. Writes are atomic.
Each repository records `first_stale_utc`, `last_reason`,
`notified_toast_utc`, `notified_board_utc`, `reopened_boot_id`, and
`reopened_utc`. Layer 1 reopens at most once per incident, including across
boots; `reopened_boot_id` is reserved and remains null.

A reported stale age at or above the threshold triggers attention immediately,
including after a long sleep. Missing or unreadable watcher state and dead
locks without a reported age first receive one threshold-length grace period.
Due repositories share one desktop toast and one board notice per pass, each
deduplicated per incident. A healthy check clears that repository's record,
so a later outage can notify again. Changing a repository name starts a new
incident identity. Failed notifications are reported, not recorded as success.
Workspace reopening defaults off and can be overridden per repository.
On Windows, the standard `code.cmd` launcher is translated to its adjacent
native VS Code CLI so workspace paths and arguments never pass through a
command shell. Other custom batch layouts require a native executable instead.

Desktop toasts use Windows PowerShell WinRT APIs without extra dependencies.
They use Windows PowerShell's application identity with an Agents Live title.
Windows notification settings can suppress display even when submission
succeeds. The supervisor never treats toast submission or workspace launch
as evidence of coordinator recovery.
