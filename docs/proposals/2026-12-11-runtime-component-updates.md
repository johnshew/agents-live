---
title: Runtime and Provider CLI Component Updates
description: Proposed idle-only maintenance for runtime and provider CLI updates between managed runs
ms.date: 2026-12-11
ms.topic: concept
---

# Runtime and provider CLI component updates

## Status and scope

Proposal for [#668](https://github.com/johnshew/agents-live/issues/668),
recorded on 2026-12-11. This document captures the audit and low-risk design,
not implemented behavior. The issue remains the implementation work item.

The goal is to keep Agents Live and built-in or plugin-registered provider
CLIs current between runs without interrupting agent execution or scheduled
dispatch.

## Current state

- [cli/update_check.py](../../src/agents_live/cli/update_check.py) supplies an
  interactive-TTY PyPI notice for `agents-live` itself, with a one-hour cache.
  It does not update the runtime or provider CLIs.
- [cli/commands/upgrade.py](../../src/agents_live/cli/commands/upgrade.py)
  provides manual runtime upgrades using side-by-side generations for
  self-managed installations and preserves declared plugins.
- Provider CLIs (`copilot`, `claude`, `codex`, and plugin-registered CLIs)
  are checked for executable availability and launchability in
  `doctor`/preflight, normally through a successful `--version` probe.
  [ProviderCli](../../src/agents_live/agent/values.py) also supports a
  declared minimum-version guard. Neither probe success nor meeting a
  minimum version establishes whether the installed CLI is current.

## Gaps

- No latest-version or outdatedness check, or automated update, for
  built-in or plugin-registered provider CLIs.
- No unattended component update cadence.
- No plugin-extensible update/check hook on `ProviderCli`.
- No update-specific active-run and file-lock guard coordinating runtime
  and provider CLI maintenance.

## Proposed low-risk design

### Provider-owned update contract

Extend `ProviderCli` in
[agent/values.py](../../src/agents_live/agent/values.py) with optional
per-platform check and update commands. Built-in providers declare commands
for `copilot`, `claude`, and `codex`; external plugins register their own.
Core contains no private provider names, package sources, or installation
details. A provider without update metadata remains usable but is not
automatically updated.

### Explicit policy

Add a configurable `[updates]` section in
`~/.config/agents-live/config.toml`:

- `mode = "off" | "check" | "auto"` selects disabled maintenance,
  read-only outdatedness checks, or automatic updates.
- `interval_hours = 24` sets the default cadence, with per-component
  overrides.
- Optional `self_upgrade` enables runtime updates through the existing
  `agents-live upgrade` side-by-side generation path, preserving plugins.

Automatic mutation requires an explicit policy opt-in. Cache check times
and retry eligibility in XDG state so unattended maintenance does not
repeat work on every host tick.

### Idle-only, single-flight maintenance

Run maintenance from the periodic host maintenance loop or an explicit
CLI command, such as a proposed `agents-live updates` command.

Before any update, require zero active managed runs and zero active
`provider-child` processes. Consult active run locks as well as process
state, and coordinate the idle check and update with run admission so a
new run cannot start between them. Defer cleanly to the next idle tick
when busy. This protects running agents and avoids replacing binaries
held open on Windows.

Use a single-flight lock across periodic and explicit invocations.
Hold it through the check/update operation, and release it on completion
or failure. Do not terminate active runs or force replacement of locked
files to make an update succeed.

### Quiet operation and failure isolation

Remain completely quiet when components are current. Record structured
observability events for updates and failures, inspectable through
`agents-live logs`. Failed checks or updates back off for 6 to 24 hours;
updater failures never disrupt scheduled agent dispatches.

Support `--dry-run` to report intended actions without updating components,
and `--json` for explicit machine-readable results, including busy
deferrals and failures. Explicit output does not require routine
maintenance notifications when nothing changed.

## Implementation verification

Implementation under [#668](https://github.com/johnshew/agents-live/issues/668)
should add portable unit and seam tests for idle gating, concurrent run
admission, single-flight execution, failure backoff, quiet current-state
checks, plugin extensibility, and `--dry-run`/`--json` results. This
documentation-only proposal changes no runtime behavior.
