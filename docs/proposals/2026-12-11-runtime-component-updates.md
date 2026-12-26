---
title: Runtime and Provider CLI Component Updates
description: Idle-only maintenance for runtime and provider CLI updates between managed runs
ms.date: 2026-12-26
ms.topic: concept
---

# Runtime and provider CLI component updates

## Status and scope

- **Status:** **Done** (implemented across all three phases on December 12, 2026;
  advisory health-check follow-up merged December 15, 2026; shipped in
  `agents-live` `6.9.6` on December 20, 2026 and included in `6.9.7` on
  December 26, 2026).
- **What is done:** Shared Host Settings in `config.toml` with `config` CLI
  inspection and editing; idle-only, single-flight runtime and provider CLI
  component updates with the `updates` CLI, failure backoff, and cached
  `status`/`doctor` diagnostics (with update advisories kept non-failing in
  `doctor`); and Dashboard Host Settings, local settings and update APIs, and
  interactive first-run setup preferences.
- **What remains:** Nothing in the original proposal scope for
  [#668](https://github.com/johnshew/agents-live/issues/668). Two intentional
  boundaries remain by design:
  1. Host auto-start and WSL keep-alive are saved preferences rather than
     automatic service or task installation.
  2. Automatic replacement for Copilot and Codex covers npm-managed installs,
     while native installers remain manual.

The goal is to keep Agents Live and built-in or plugin-registered provider
CLIs current between runs without interrupting agent execution or scheduled
dispatch.

## Background

Before this feature shipped, version checks and upgrades were partial:

- [cli/update_check.py](../../src/agents_live/cli/update_check.py) supplied an
  interactive-TTY PyPI notice for `agents-live` itself, with a one-hour cache,
  without updating the runtime or provider CLIs.
- [cli/commands/upgrade.py](../../src/agents_live/cli/commands/upgrade.py)
  provided manual runtime upgrades using side-by-side generations for
  self-managed installations while preserving declared plugins.
- Provider CLIs (`copilot`, `claude`, `codex`, and plugin-registered CLIs)
  were checked for executable availability and launchability in
  `doctor`/preflight, normally through a `--version` probe.
  [ProviderCli](../../src/agents_live/agent/values.py) also supported a
  declared minimum-version guard, which verified compatibility rather than
  whether the installed CLI was current.

## Intentional boundaries

- Host auto-start and WSL keep-alive are saved preferences only; service and
  task installation remains an explicit user operation outside this feature.
- Copilot and Codex automatic replacement supports npm-managed installations
  only; native installers are left untouched and must be updated manually.

## Implemented design

### Provider-owned update contract

`ProviderCli` in [agent/values.py](../../src/agents_live/agent/values.py)
declares optional per-platform check and update commands through
`ProviderCli.updates` and `ProviderUpdate`. Built-in providers declare commands
for `copilot`, `claude`, and `codex`; external plugins register their own.
Core contains no private provider names, package sources, or installation
details. A provider without update metadata remains usable and is skipped by
automatic updates.

### Shared Host Settings and defaults

Host Settings live in the existing standard user
`$XDG_CONFIG_HOME/agents-live/config.toml` (default
`~/.config/agents-live/config.toml`), alongside `default_repo` and `[repos]`,
rather than a separate host configuration file.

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
  plugins. Users can switch to `check` or `off` at any time.
- Provider CLIs (`copilot`, `claude`, `codex`, and plugin CLIs) default to
  `check`: read-only outdatedness checks, notification when outdated, and a
  one-click update action. `auto` is an explicit opt-in, globally or per
  provider. `off` disables that component's maintenance.
- Arbitrary provider CLI names use `updates.providers.<cli-name>`; omitted
  providers inherit `provider_default`.
- Optional Windows-to-WSL keep-alive defaults off. It refers to the existing
  Windows-side distro heartbeat/liveness mechanism rather than a second
  keep-alive daemon. Saving this preference does not change WSL convergence or
  install or remove its liveness task.
- Dashboard preferences describe process auto-start, an explicit port
  (1 through 65535, default 8231), and browser auto-open. Defaults match
  explicit launch, fixed port, and opt-in `--open` behavior.
- Host recovery and reboot wake remain outside Agents Live core.

All host-facing entry points share this model: Dashboard Settings,
`agents-live config`/`status`/`doctor`, and first-run `init`. The `config` CLI
provides `config [show]`, `config set KEY VALUE`, and `config reset KEY`,
including `--json`. `status` reports effective preferences and `doctor`
validates them alongside cached quick-health or maintenance-refresh results
without skipping those checks, keeping update advisories non-failing in
`doctor`. Unknown keys inside managed sections and invalid values report
recovery through `config reset <key>` or directly editing `config.toml`.
`status` continues listing agents, retaining valid Host Settings and recovering
invalid values individually with warnings (including JSON `warnings`), for
either repository scope. `config reset` can remove an unknown key and prunes
empty managed tables. Unrelated top-level sections and repository registry
entries are preserved with atomic writes under the existing config lock.

Saving a preference does not enable services or execute updates immediately.
Dashboard port and browser defaults apply on the next launch, with explicit
flags taking precedence. Maintenance cadence and retry eligibility are managed
by the periodic updater, with check times cached in XDG state.

### Idle-only, single-flight maintenance

Maintenance runs from the periodic host maintenance loop or explicitly via
`agents-live updates`.

Before any update, maintenance requires zero active managed runs and zero
active `provider-child` processes. It checks active run locks as well as
process state, and coordinates the idle check and update with run admission so
a new run cannot start between them. When busy, it defers cleanly to the next
idle tick. This protects running agents and avoids replacing binaries held open
on Windows.

A single-flight lock coordinates periodic and explicit invocations. Maintenance
holds the lock through the check or update operation and releases it on
completion or failure. Active runs are never terminated and locked files are
never force-replaced to make an update succeed.

### Quiet operation and failure isolation

Maintenance remains quiet when components are current. Structured observability
events for updates and failures are inspectable through `agents-live logs`.
Failed checks or updates back off for 6 to 24 hours, and updater failures never
disrupt scheduled agent dispatches.

`--dry-run` refreshes the check cache while installing nothing, and `--json`
returns explicit machine-readable results, including busy deferrals and
failures. Explicit output omits routine maintenance noise when nothing changed.

## Implementation and verification

### CLI and update engine

[cli/component_updates.py](../../src/agents_live/cli/component_updates.py)
implements the update engine with injected version checkers and command
runners. Keeping this composition in the CLI layer avoids coupling the pure
agent and runtime ports.

Periodic maintenance checks every six hours, including failure backoff. Busy
pending updates retry from cached versions at the next tick.
`agents-live updates [--check | --apply] [--dry-run] [--json]` provides
explicit checks or updates; explicit `--apply` includes `check` policies and
never applies `off` policies. Malformed update policies fail closed to `off`,
including provider overrides; missing settings retain documented defaults and
unknown keys warn. Malformed `[updates]` tables disable both policies, and
malformed `[updates.providers]` tables disable inherited provider updates,
while non-update settings retain default recovery.

### Safe staging, activation, and subprocess isolation

The runtime stages authenticated official release wheels, includes installed
plugin dependency versions before sealing, validates CLI and plugin
compatibility, and invokes existing generation activation and rollback with an
additional active-run check under the launch gate. Manual activation retains
its prior behavior, while a run starting during staging prevents automatic
activation. Provider replacement holds the launch gate through health
verification. Native Copilot and Codex installs are never converted to npm.

All update subprocesses run in disposable neutral working directories so a
project's `.npmrc` cannot redirect the updater, with relative installation
paths anchored before entering those directories. Unparseable run locks use the
same 24-hour stale-age fallback as dispatch; live PID locks never age out.

### State caching and diagnostics

State writes use the single-flight component lock and atomic replacement under
XDG state. `status` and `doctor` read the cache without registry calls, and
update advisories remain non-failing in `doctor`. Quick `doctor` health
refreshes explicitly skip component maintenance.

Future cache timestamps are treated as immediately due after clock rollback,
with future attempt timestamps normalized so subsequent ticks retain the
cooldown. Maintenance quarantines corrupt cache files under its lock, preserves
the original bytes, records a warning, and rebuilds atomic state; read-only
diagnostics never quarantine files. Failed or interrupted replacements record
`failed_version`; automatic retries wait for a strictly newer release, while
explicit `--apply` may retry the same release.

### Dashboard and first-run setup

Dashboard Host Settings and local update endpoints use the same locked
configuration writer and admission-gated update engine, running checks and
replacements on worker threads so they do not block the dashboard event loop.
Host Settings APIs require a local peer and `Host` header, reject foreign
origins, and require a per-process CSRF token for writes. `GET` reads cached
versions only. The settings panel surfaces validation warnings, failed
versions, and update results without installing host services.

Interactive first-run `init` setup offers to edit shared defaults. Non-TTY,
`--yes`, and `--non-interactive` paths never prompt or run network upgrades.

### Test coverage

Portable unit and seam tests inject all package and network effects and cover
config defaults, provider overrides, editing and resets, bidirectional registry
preservation, invalid input handling, `status`/`doctor` cached reporting
(including non-failing update advisories), idle gating, active provider
children, lock contention, concurrent run admission races, single-flight
execution, policy inheritance, plugin metadata, failure backoff, real
generation rollback in disposable installation roots, malformed unattended
policies, cache corruption and clock rollback, failed-version suppression and
manual retry, corrupt-lock aging, neutral subprocess directories with relative
install roots, `--dry-run`/`--json` behavior, Dashboard API security and
settings flows, and non-interactive first-run setup guards.
