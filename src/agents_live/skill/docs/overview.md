---
title: Agents Live overview
description: Safe local automation for standard Agent Skill definitions
ms.date: 2026-12-14
ms.topic: overview
---

# Agents Live

Agents Live adds scheduled and file-change automation to conforming Agent
Skills. It uses the host's native trigger store, runs provider CLIs locally,
and keeps repository content separate from machine-local started state and
observability.

## Definition

Each runnable definition is either a standard `<name>/SKILL.md` bundle or an
Agents Live flat `<name>.md` document in one of the standard discovery roots
(`Agents/`, `.claude/skills/`, `.github/skills/`, `.agents/skills/`) or a
repository-relative root you configure. Standard Agent Skills properties stay
at the top level; Agents Live policy uses quoted `agents-live.*` metadata.
Flat documents use the same content schema but are an Agents Live extension,
not conforming Agent Skills.

```yaml
---
name: markdown-polisher
description: Polishes Markdown documents after they change.
metadata:
  agents-live.schema-version: "2"
  agents-live.selector: "claude"
  agents-live.mode: "write"
  agents-live.watch: "docs/** debounce 1s"
---

Polish the changed Markdown while preserving its meaning.
```

See [Definition format](definition-format.md) for the complete registry and
strict parsing rules.

## Three lifecycle verbs

```bash
agents-live run markdown-polisher
agents-live start markdown-polisher
agents-live stop markdown-polisher
```

`run` executes once. `start` records that the definition should run
automatically on this host and converges all durable triggers and watchers.
`stop` clears that recorded fact and converges again. Re-running any command is
safe.

Operational commands such as `status`, `doctor`, `logs`, and `repos` inspect or
repair the system without adding another lifecycle vocabulary. The public
heartbeat command is gone. On WSL, convergence stages a distinct liveness task,
waits for a fresh beacon, and only then replaces the prior task.

Cross-machine assignment is optional. Repository registration and ownership
backend installation leave a project local-only. Run
`agents-live ownership enable` to validate the backend and owners document
before enabling transfers; `agents-live ownership status` reports the mode.

Host Settings share the user XDG `agents-live/config.toml` with the repository
registry. If that file is unreadable or malformed, `init` skips enrollment
and runtime setup, exits with an error, and omits the normal next steps.
Fix `config.toml` directly and rerun `init`.
Use `agents-live config show`, `config set KEY VALUE`, or
`config reset KEY` (all support `--json`); `status` reports effective settings
and `doctor` validates them. Self-update policy defaults to `auto`, provider
CLI policy to `check`, and optional WSL keep-alive and dashboard auto-start/
browser auto-open to off. Periodic maintenance checks component versions every
six hours and applies automatic updates only between runs. Runtime updates
stage validated side-by-side generations and restore the previous generation
if activation fails. Provider updates require explicit `auto` policy or
`agents-live updates --apply`; `updates --check` only checks, and `--dry-run`
refreshes the check cache while installing nothing. All support `--json`.
Failed releases are not automatically reapplied until a newer version is
available; explicit `updates --apply` or dashboard Update now retries a
previously failed version, subject to idle and off-policy gates.
Saving settings does not change host services. Dashboard Settings includes a
Host Settings panel with per-provider overrides, cached versions and failures,
Check for updates, and Update now. First-run interactive `init` shows the
shared defaults and offers configuration; `--yes`, `--non-interactive`, and
non-TTY runs never prompt or run upgrades. Dashboard launches use the saved
port and browser preference unless `--port`, `--open`, or `--no-open` overrides
them. Auto-start and WSL keep-alive remain preferences, not service installers.
Unreadable user config warns and skips optional settings, repository enrollment,
and runtime convergence during `init`, without blocking skill installation.
Ctrl-C during settings prompts skips the remaining prompts.
All dashboard pages, APIs, and socket connections require loopback Host and
Origin headers on the listening port (Origin may be absent).
Unknown settings produce per-key
warnings without discarding valid settings. Invalid update policies disable
the affected updates (`off`); other invalid settings use their defaults,
without hiding agents. `status` and `doctor` report cached
component checks and failures without update network calls. Recover with
`config reset <key>` or edit `config.toml` directly.

## Safety model

- `plan` allows read-oriented provider work and is the default.
- `write` enables provider-side writes.
- `pipeline` adds the run-scoped pipeline MCP resource.
- A `none` selector, not a mode, selects a processor-only run and requires at
  least one processor.
- `agents-live.allow-tools` narrows unattended authority. It is distinct from
  the standard Agent Skills `allowed-tools` property.
- Output schemas, path roots, byte caps, and strict provenance are enforced
  before a post-processor receives output.
- Definitions and repository registries never contain machine-local started
  state, process records, logs, credentials, or host assignment.

The quick-start Markdown polisher uses `write` mode for a minimal first run.
The complete [plan and pipeline variants](markdown-polisher.md) perform the
same task with schema validation and deterministic processors that enforce the
changed-file set before writing.

Malformed definitions fail closed. An unreadable registry or started-state
record causes convergence to abstain rather than prune. Two narrower failures
hold rather than withdraw what is already installed: a registered repository
that cannot be read, and a started definition that no longer parses. Both are
reported by `status` and `doctor`, and `stop` still withdraws either one.

## Architecture

The runtime and agent ports do not import each other.

- `runtime/` owns trigger persistence, detached processes, change streams,
  child processes, health, and convergence.
- `agent/` owns pure `load`, `shape`, `prepare`, `interpret`, and `outcome`
  functions around `PRE`, `AGENT`, and `POST` steps.
- `dispatch.py` performs the fixed pipeline and owns retries and run-scoped
  resources.
- `state/` owns repository registration and started facts.
- `obs/` owns the versioned event schema.
- `cli/` composes those seams.

Only immutable records made from primitive values cross a seam. Host behavior
lives behind POSIX and Windows adapters; provider quirks live behind Claude,
Copilot, Codex, and deterministic fake-provider plugins.

Use `agents-live run NAME --no-content-logs` to retain operational metadata
without recording run content in Agents Live logs. `status --json` advertises
the capability and `run --json` confirms the selected mode. This does not
change the caller's live output or control what providers and tools save on
their own. See the [run command reference](commands.md#run).

One-shot `run` verifies that its local process trees have stopped on timeout or
cancellation. `run --json` reports the result as `descendants_stopped`.

Run diagnostics retain lock acquire waits and hold times, planned versus actual
clock launch times, and the producing runtime version and generation.
Use `agents-live logs --sql` for max/p95 timings and the `clock_fires` view for
missed or skipped fires within recorded schedule intent. The dashboard's Timing
panel exposes the same queries plus watcher exit codes, bounded stderr tails
and termination reasons. Maintenance checks actual watch-loop progress rather
than only process markers. See [diagnostics](diagnostics.md#locks-clock-fires-and-runtime-identity).

## Installation

Install at least one supported provider CLI through its current official
installer, then use the verified release bootstrap. It selects the latest
stable release by default, authenticates release bytes before activation, and
does not resolve Agents Live through a configured Python index:

- [Claude Code](https://code.claude.com/docs/en/setup)
- [GitHub Copilot CLI](https://docs.github.com/en/copilot/how-tos/copilot-cli/cli-getting-started)
- [OpenAI Codex CLI](https://learn.chatgpt.com/docs/codex/cli)

```bash
curl -fsSL \
  https://github.com/johnshew/agents-live/releases/latest/download/install.sh | sh
agents-live init --repo /path/to/repository
agents-live doctor
```

On Linux and WSL, the installer exposes `agents-live` and `al` through
`~/.local/bin`. Open a new shell if that directory was not already on the
current shell's `PATH`. Installation refuses to replace either name when it
already exists there and does not point to the stable `current` command;
remove or rename the conflicting command, then rerun the installer.

On native Windows, run the release `install.ps1` from PowerShell. Every
published installer asset is stamped with its release version, so a script
downloaded from a version-specific release path needs no version argument.
The `latest` path selects the latest stable release. Both scripts install uv
when needed, retire an uncontested legacy uv tool installation after activating
the generation, and expose the stable command. The Windows installer updates
the current PowerShell process as well as the persistent user `PATH`.
`doctor` validates the active generation, ownership record, and stable commands;
`upgrade` uses the same authenticated generation path, and `uninstall` removes
the owned installation.

For an exact published Windows release, download and run the bootstrap with its
complete version. URI-encode the tag in the direct GitHub URL; the
downloaded script already carries the original version:

```powershell
$version = "<published-version>"
$tag = [Uri]::EscapeDataString("v$version")
$installer = Join-Path $env:TEMP "agents-live-install-$version.ps1"
Invoke-WebRequest `
  "https://github.com/johnshew/agents-live/releases/download/$tag/install.ps1" `
  -OutFile $installer
& $installer

$agentsLiveBin = Join-Path $env:LOCALAPPDATA "agents-live\current\Scripts"
& (Join-Path $agentsLiveBin "agents-live.exe") --version
```

GitHub encodes a PEP 440 local-version `+` as `%2B`. An existing PowerShell or
activated virtual environment may retain a PATH snapshot from before
installation. Open a new terminal, or prepend `$agentsLiveBin` to `$env:Path`
for that process, when the absolute `current` command is healthy but bare
`agents-live` is missing or resolves an older version.

The installation root is a local version store: complete PEP 440 versions are
retained side by side and `current` selects one. Numbered release candidates
therefore coexist on the same release line. Source plugins remain in their
declaring repositories and load directly into the selected runtime; they are
not installed into a generation. Across registered repositories, declarations
with the same plugin name and byte-identical source share one imported module.
Different sources using that name, or distinct providers claiming the same
provider name, fail with the conflicting repositories and plugin files named.
`doctor --all-repos` reports each declaration's health.
When a generation is selected, its own command
converges native triggers and still-started watchers; work already running may
finish on the immutable version where it began.
Activation does not wait for in-flight agent runs. They finish on their original
immutable version while new launches use the selected version; shared per-agent
locks prevent overlap. Version removal and collection preserve versions still in
use. Runtime maintenance and conflicting mutations can still refuse activation.
Watcher-triggered runs also finish unharmed: busy watcher trees are preserved,
and replacement of their subscription is deferred until completion and handoff.
Convergence rechecks ownership before spawning and removes idle duplicate watcher
trees, preferring the selected generation.
Use `agents-live versions list` to inspect the store,
`versions activate VERSION` to roll back, `versions remove VERSION` to
discard an inactive candidate, and `versions collect` to retain the active
version plus one rollback while removing older unheld versions.

The package also installs `al` as an exact shorthand for `agents-live`, so
`al status` and `agents-live status` are interchangeable. uv refuses the
installation if an unrelated `al` executable already exists; remove or rename
that executable before retrying rather than using `--force`.

Python 3.12 or newer is required. POSIX schedules use the user crontab and
watchers use `inotifywait`. Native Windows schedules use Task Scheduler and
watchers use directory change notifications.

Automatic maintenance rotates framework logs and removes retained transcripts
and processor output after 30 days by default. Set `retention_days` to a
positive integer in `.agents-live.toml` (or `[tool.agents-live]`) to change the
repository policy. Rotated records remain available through `agents-live logs`
until their retention boundary.

To receive push-style notifications when a dispatched run fails, set
`[notifications]` with `failure_sink = "path/to/failures.jsonl"` in
`.agents-live.toml` (or `[tool.agents-live.notifications]` in
`pyproject.toml`). Relative paths resolve against the repository root. Each
failed run appends one compact JSONL line without secrets or full prompts, and
sink write errors never interrupt dispatch completion. See
[diagnostics](diagnostics.md#failure-notifications).

On native Windows, install a provider CLI through WinGet, then run the verified
PowerShell bootstrap:

```powershell
winget install Anthropic.ClaudeCode
# Or: winget install GitHub.Copilot
irm https://github.com/johnshew/agents-live/releases/latest/download/install.ps1 | iex
agents-live --repo C:\path\to\repository init
```

The installed `.claude/skills/agents-live/` payload is tool-managed and carries
a directory-local `.gitignore`; project-authored sibling skills are unaffected.
For an existing repository that already tracks the payload, run
`git rm -r --cached .claude/skills/agents-live`, then
`git add -f .claude/skills/agents-live/.gitignore`. Agents Live never changes the
Git index itself.

For details, see the [command reference](commands.md) and [diagnostics
guide](diagnostics.md).
