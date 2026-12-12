---
title: Runtime and Provider CLI Component Updates
description: Proposed idle-only maintenance for runtime and provider CLI updates between managed runs
ms.date: 2026-12-12
ms.topic: concept
---

# Runtime and provider CLI component updates

## Status and scope

Proposal for [#668](https://github.com/johnshew/agents-live/issues/668),
recorded on 2026-12-11 and refined by developer directive `cos-379` on
2026-12-12. Slice 1 implements the shared Host Settings model and CLI
inspection/editing. Slice 2 implements idle-only runtime maintenance,
provider update descriptors, explicit `updates` CLI, and cached diagnostics.
Slice 3 implements Dashboard Host Settings, local read/write and on-demand
update APIs, first-run controls, and dashboard launch preferences.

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

- Host auto-start and WSL keep-alive are preferences only; service/task
  installation remains an explicit user operation outside this feature.
- Copilot and Codex automatic replacement currently supports npm-owned
  installations only; native installers must be updated manually.

## Proposed low-risk design

### Provider-owned update contract

Extend `ProviderCli` in
[agent/values.py](../../src/agents_live/agent/values.py) with optional
per-platform check and update commands. Built-in providers declare commands
for `copilot`, `claude`, and `codex`; external plugins register their own.
Core contains no private provider names, package sources, or installation
details. A provider without update metadata remains usable but is not
automatically updated.

### Shared Host Settings and refined defaults

Use the existing standard user `$XDG_CONFIG_HOME/agents-live/config.toml`
(default `~/.config/agents-live/config.toml`), alongside `default_repo` and
`[repos]`. Do not create a second host configuration file.

```toml
[updates]
agents_live = "auto"
provider_default = "check"

[updates.providers]
# Optional overrides also accept plugin CLI names.
copilot = "auto"

[wsl]
keep_alive = false

[dashboard]
auto_start = false
port = 8231
auto_open_browser = false
```

- Agents Live self-update defaults to `auto`: idle-only, side-by-side
  generation staging and swap through the existing upgrade path, preserving
  plugins. Switching to `check` or `off` must be easy.
- Provider CLIs (`copilot`, `claude`, `codex`, and plugin CLIs) default to
  `check`: read-only outdatedness checks, notification when outdated, and a
  one-click update action. `auto` is an easy explicit opt-in, globally or per
  provider. `off` disables that component's maintenance.
- Arbitrary provider CLI names use `updates.providers.<cli-name>`; omitted
  providers inherit `provider_default`. No provider update metadata or runner
  is introduced in Slice 1.
- Optional Windows-to-WSL keep-alive defaults off. It refers to the existing
  Windows-side distro heartbeat/liveness mechanism, not a second keep-alive
  daemon. Slice 1 does not change current WSL convergence or install/remove
  its liveness task.
- Dashboard preferences describe process auto-start, an explicit port
  (1 through 65535, default 8231), and browser auto-open. Defaults match
  today's explicit launch, fixed port, and opt-in `--open` behavior.
- Host recovery and reboot wake remain outside Agents Live core.

All host-facing entry points share this model: Dashboard Settings,
`agents-live config`/`status`/`doctor`, and first-run `init`. Slice 1 provides
`config [show]`, `config set KEY VALUE`, and `config reset KEY`, including
`--json`; `status` reports effective preferences and `doctor` validates
them alongside cached quick-health or maintenance-refresh results, without
skipping those checks. Unknown keys inside managed sections and invalid
values report recovery through `config reset <key>` or directly editing
`config.toml`. Status continues listing agents, retaining valid Host Settings
and recovering invalid values individually with warnings (including JSON
`warnings`), for either repository scope.
Reset can remove an unknown key and prunes every empty managed table.
Unrelated top-level sections and repository registry entries are preserved
with atomic writes under the existing config lock.

Saving a preference does not enable services or execute updates immediately.
Slice 2 adds the periodic update runner; Slice 3 implements Dashboard Settings
and first-run `init` controls. Dashboard port and browser defaults apply on the
next launch, with explicit flags taking precedence.
The earlier proposed `mode`, `self_upgrade`, and `interval_hours` fields
are not part of the Slice 1 schema. Maintenance cadence and retry eligibility
belong to Slice 2, with check times cached in XDG state.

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

Support `--dry-run` to refresh the check cache while installing nothing,
and `--json` for explicit machine-readable results, including busy
deferrals and failures. Explicit output does not require routine
maintenance notifications when nothing changed.

## Implementation verification

Slice 2 uses `cli/component_updates.py` with injected version checkers and
command runners. This composition belongs in the CLI layer so the pure
agent and runtime ports do not import each other.
Periodic maintenance checks every six hours, including failure
backoff. Busy pending updates retry from cached versions at the next tick.
`agents-live updates [--check | --apply] [--dry-run] [--json]` provides explicit
checks or updates. Explicit apply includes check policies but never off.
Malformed update policies fail closed to `off`, including provider overrides;
missing settings retain the documented defaults and unknown keys only warn.
Malformed update tables disable both policies; malformed provider tables
disable inherited provider updates. Non-update settings retain default recovery.
Provider metadata is declared per host through `ProviderCli.updates` and
`ProviderUpdate`; no provider-name branches are added to core.

The runtime stages authenticated official release wheels, includes installed
plugin dependency versions before sealing, validates the CLI and plugin
compatibility, then invokes existing generation activation and rollback with
an additional active-run check under the launch gate. Normal manual
activation retains its prior behavior. A run starting during staging prevents
activation. Provider replacement holds the launch gate through health
verification. Native Copilot/Codex installs are never converted to npm.
All update subprocesses use disposable neutral working directories so a
project's `.npmrc` cannot redirect the updater. Relative installation paths
are anchored before entering those directories. Unparseable run locks use the
same 24-hour stale-age fallback as dispatch; live PID locks never age out.

State writes use the single-flight component lock and atomic replacement
under XDG state. Status and doctor read the cache without registry calls.
Quick doctor's health refresh explicitly skips component maintenance.
Future cache timestamps are immediately due after clock rollback, with future
attempt timestamps normalized so subsequent ticks retain the cooldown. Maintenance
quarantines corrupt cache files under its lock, preserves the original bytes,
records a warning, and rebuilds atomic state. Read-only diagnostics never
quarantine files. Failed or interrupted replacements record `failed_version`;
automatic retries wait for a strictly newer release, while explicit `--apply`
may retry the same release.
Portable tests inject all package/network effects and exercise busy runs,
provider children, lock contention, admission races, policy inheritance,
plugin metadata, dry runs, cached diagnostics, failure backoff, and real
generation rollback in disposable installation roots.
Round 2 regressions cover malformed unattended policies, cache corruption and
clock rollback, failed-version suppression and manual retry, corrupt-lock aging,
neutral subprocess directories with relative install roots, and dry-run
cache/output behavior.

Implementation under [#668](https://github.com/johnshew/agents-live/issues/668)
should add portable unit and seam tests for idle gating, concurrent run
admission, single-flight execution, failure backoff, quiet current-state
checks, plugin extensibility, and `--dry-run`/`--json` results.
Slice 1 tests cover defaults, provider overrides, config editing and resets,
registry preservation in both directions, invalid input, and status/doctor
reporting. It does not claim updater, Dashboard Settings, or first-run wizard
verification.

Slice 3 uses the same locked configuration writer and admission-gated update
engine, with worker-thread API actions so checks and replacements do not block
the dashboard event loop. Host Settings APIs require a local peer and Host
header, reject foreign origins, and require a per-process CSRF token for writes.
GET reads cached versions only. The settings panel surfaces validation warnings,
failed versions and update results without installing host services.
Interactive first-run setup offers to edit shared defaults. Non-TTY, `--yes`,
and `--non-interactive` paths never prompt or run network upgrades.
