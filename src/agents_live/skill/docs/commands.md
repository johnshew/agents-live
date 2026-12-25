---
title: Agents Live commands
description: Command reference for lifecycle, diagnostics, and repository operations
ms.date: 2026-12-14
ms.topic: reference
---

# Agents Live commands

The lifecycle vocabulary is `run`, `start`, and `stop`. Operational commands
inspect, diagnose, migrate, or manage repositories without introducing another
word for lifecycle state.

```bash
agents-live run <name>
agents-live start <name>
agents-live stop <name>
```

`--repo PATH_OR_ALIAS` pins a registered repository. `--json` requests stable
machine-readable output where a command supports it.

## Lifecycle

`versions list` shows release classification separately from source and
validation time. Text uses short local dates with a timezone; JSON uses UTC
and separate `channel`, `status`, and `source` fields. `local-artifact` is a
source, not a release classification. Local stable-numbered artifacts without
an explicit decision are shown as unclassified.

Use `upgrade --from <wheel> --candidate` when installing a local release
candidate. Record a decision with `versions classify <version> rejected`
or `versions classify <version> released`. Classification changes no
generation files and selects no runtime. Development versions are shown as
development builds. `versions activate <version>` explicitly selects a runtime;
successful selections appear as `generation.activate` administrative events.

Numbered RC packages retain their full version, such as `1.2.3rc2`, beside stable
versions. Deliberately restore a retained version with `versions activate` when
rejecting a candidate, then verify all-repository health and watcher restoration.
Different final build attempts can share the stable package version but must not
overwrite a sealed installed version containing different bytes. Use `versions
remove <inactive-version>` only after restoration and its ownership/liveness
checks pass, then install the next exact wheel. Release preparation evidence is
retained separately from the runtime version store. Ordinary upgrades continue
to resolve stable releases, not RCs.

`upgrade --from <wheel>` builds or verifies the wheel's immutable environment
before selection and checks registered source plugins with that environment's
interpreter. Candidate plugin errors are reported unchanged; a probe that cannot
start, times out after 60 seconds, or returns an invalid response blocks selection.
Upgrades without `--from` keep the running runtime's plugin check.

Activation through `versions activate`, `install-release --activate`, or
`upgrade` preserves started intent across registered repositories. In-flight
`run` processes do not block activation or lose their repository locks; they
finish on their original immutable generation. New launches use the selected
generation and skip an agent still locked by an old run. Active runtime
maintenance, a held launch gate, unavailable process inventory or unavailable
repositories still block activation.

Under the launch gate, activation withdraws triggers, gives idle watchers five
seconds to exit, terminates remaining idle owned watchers, and verifies they
stopped before changing the selected version. Watchers whose pid or descendants
hold a live run lock are preserved without waiting for the run to finish.
Unverifiable lock ownership or ancestry conservatively preserves watcher trees.
New dispatches and convergence are gated during that
window. Maintenance under the selected version reinstalls schedules and
restarts watchers from the unchanged started intent. A failure attempts to
restore the previous selection and its automation; a failed restoration is
reported explicitly. Activation does not promise to release files held by
unrelated applications or by the activating CLI itself.
Busy watchers finish and record their current fire before checking pause and
the selected generation. If activation has completed, the old watcher hands off
to the selected runtime; if still paused, it exits and maintenance restores it.
Replacement of that subscription is deferred while its run is active, avoiding
an additional watcher alongside the draining one. Scheduled and manual
launches can use the selected runtime immediately, subject to per-agent locks.

Generation removal and collection independently check running processes before
deletion, preserving in-use versions even when the rollback retention count is
zero. Unavailable process inventory refuses deletion rather than assuming idle.

### `run`

Runs a definition once through the fixed pre-processor, provider, and
post-processor pipeline. A manual run does not change started state.
The provider session does not run implicit repository hooks, workspace MCP
servers, or project extensions, and provider project instructions are disabled
even when the provider has previously trusted the checkout. Only servers
explicitly listed in `agents-live.mcps` are added. See
[Definition format](definition-format.md) for provider authentication effects.

```bash
agents-live run link-check
agents-live run link-check --changed-files '["docs/index.md"]'
agents-live run link-check -p "Focus on the authentication pages"
agents-live run link-check -o dry-run -o account=team-inbox
agents-live run link-check --timeout 300 --no-retry
```

`--timeout SECONDS` lowers the definition's overall execution budget, never
raises it. Zero, negative and above-budget values are usage errors rejected
before dispatch claims budget or records a run. All steps, provider probes and
retries share that budget.
`--no-retry` disables both timeout and empty-completion retries for diagnostics.

`agents-live status --json` advertises `capabilities.verified_descendant_cancellation`.
One-shot runs verify that local provider, processor, and helper process trees
have stopped before returning from a timeout or cancellation. In `run --json`,
`descendants_stopped: true` confirms teardown (including when no child was
running); `false` with `teardown_error` means exit could not be confirmed.
A cancelled run exits nonzero with `category: "cancelled"`. A timeout during
an attempt can be reported even if a later retry succeeds.

Cancellation handles `SIGINT` and `SIGTERM` on POSIX and Ctrl+C and Ctrl+Break on
Windows. Teardown can take a few seconds beyond the execution deadline. POSIX
verification covers descendants in the launched process group, not programs
that deliberately leave it. It does not cover remote work or uncatchable
termination of the CLI itself.

The absolute deadline is exposed to processors as `AGENTS_LIVE_DEADLINE` and
to pipeline agents at read-only `/run/deadline`. Cleanup has its own bounded,
reported duration and can finish after the execution deadline.

`-p/--prompt` and `--prompt-file` add instructions for this run only, without
editing the definition. `--prompt-file -` reads them from stdin, and the two
sources are mutually exclusive.

Quoting differs by shell, and getting it wrong is the usual first problem:

```bash
agents-live run link-check -p "Focus on the auth pages; ignore drafts"
agents-live run link-check -p 'Leave $HOME and `backticks` literal'
```

```powershell
agents-live run link-check -p "Focus on the auth pages; ignore drafts"
agents-live run link-check -p 'Leave $HOME and `backticks` literal'
```

In PowerShell a double-quoted string expands `$name` and treats a backtick as
an escape, so single quotes are the safe default for anything containing them.
In Bash the equivalent trap is `$` and backticks inside double quotes. Either
way, `--prompt-file` avoids the question entirely and is the better choice for
more than a sentence. Claude, Copilot, and Codex receive the resolved prompt
on stdin, so prompt size does not consume the host command line.

`-o/--option` passes values to the processors. The presence of `=` is the whole
grammar: `-o dry-run` is a flag and `-o account=team-inbox` carries a value.
Both reach every processor as `AGENTS_LIVE_OPTIONS`, described in
[processors.md](processors.md). Neither instructions nor options are recorded
into an installed trigger, so an ad hoc run cannot change what a schedule does.

`run --json` returns the outcome text, structured value, transcript, usage,
and run ID. A pipeline definition may declare one canonical MCP result with
`agents-live.result-path`. When declared, `structured` is that path's value and
`result_status` is `published` or `not_published`; absence remains nonfatal and
does not change the run status or exit code. Definitions without a result path
retain the existing envelope and do not emit `result_status`.

Installed schedule and watcher artifacts use hidden origin and artifact-marker
flags. They are runtime contracts, not author-facing options.

### `context`

Prints the resolved command line, working directory, and environment for one
run step without executing it.

```bash
agents-live context link-check --role pre
agents-live context link-check --role agent --json
agents-live context link-check --changed-files '["docs/index.md"]' \
  -p "Focus on authentication" -o dry-run
```

The command accepts the same invocation instructions, changed files, and
processor options as `run`. It names the step's control, log, and output paths
but does not create them. A post-processor preview cannot know its future stdin,
so `stdin_available` is false. Pipeline contexts are available only while the
run-scoped MCP server exists and are rejected by this read-only preview.

### `start`

Records one or every valid definition as started on this machine, collects the
complete desired subscription set across registered repositories, and invokes
the one convergence operation.

```bash
agents-live start link-check
agents-live start --all
agents-live start link-check --dry-run
agents-live start link-check --transfer-here
agents-live start link-check --transfer-to hostname/runtime/uuid
```

Dry-run previews the same diff without writing started state, triggers,
processes, or the repository registry. Both `start --dry-run` and `stop --dry-run`
require the resolved target repository to be registered, not the caller's
current directory when the agent resolves elsewhere. For an unregistered
target, register it explicitly with
`agents-live repos add PATH` before previewing. No repo-register event is emitted
by the refusal.

`--transfer-here` claims an agent for this runtime and starts it here.
`--transfer-to` assigns it to another runtime, named by the full identity
`status --json` reports, and withdraws its triggers from this host. Both
require registry ownership to be explicitly enabled first. Use
`agents-live ownership enable` after installing the ownership backend. A
refused transfer in local mode does not change project configuration, registry
assignments, repository registration, or host triggers. Use `--transfer-here`
to recover an agent whose owner value cannot be matched to any runtime.
The JSON status row includes `owner`, `is_owner`, and `ownership_available` so
automation can distinguish remote assignment from missing local runtime state.

### `ownership`

Cross-machine assignment is optional and local-only by default. Installing an
ownership backend or registering a repository does not enable it.

```bash
agents-live ownership status
agents-live ownership enable
```

`ownership status` reports `local`, `registry`, or `registry-unavailable`.
`ownership enable` validates project configuration, the installed backend, and
any existing owners document before writing `ownership = "registry"`. If
validation fails, project configuration is unchanged. An absent owners document
is initialized safely by the backend on the first assignment. Repositories that
already declare registry ownership remain enabled.

### `stop`

Records a definition as stopped and converges the complete desired set. The
definition remains in the repository.

```bash
agents-live stop link-check
agents-live stop link-check --dry-run
```

Every `start` and `stop` that is not a dry run records one `agent-start` or
`agent-stop` administrative event per affected agent, including each agent
`start --all` selects. The event names the agent (`target_name`,
`target_agent`), its repository, the previous and new started state, the
outcome (`ok`, `refused`, or `failed`), an `error_category` when it did not
succeed, and the redacted command. `agents-live logs --agent NAME` and
`agents-live logs timeline NAME` include these events alongside the agent's
own runs.

### Cross-repository resolution

`run`, `start`, `stop`, and `status` look in the selected repository first.
When the name is not there, they search the registered repositories in alias
order and use the single repository that answers, printing which one it was.
When several answer, `run`, `start`, and `stop` stop and list the qualified
`<alias>/<identifier>` choices instead of guessing; `status` only reports, so
it lists every match. Pinning a repository with `--repo`, or invoking from a
persisted trigger, keeps the search local. `run --json` names the repository
that ran the agent.

## Operations

- `config [show]` shows effective user Host Settings without requiring a
  repository. `config set KEY VALUE` saves an override; `config reset KEY`
  removes it, restoring its default (or provider inheritance). All support
  `--json`. The existing XDG user `agents-live/config.toml` retains its
  repository registry and unrelated sections. Unknown
  keys inside Host Settings sections warn per key, retaining known settings.
  Invalid update modes recover to `off` with a warning, including individual
  provider overrides instead of inheriting a possibly automatic policy.
  A non-table `updates` disables both runtime and provider policies; a non-table
  `updates.providers` disables inherited provider updates. Other invalid
  settings recover to their normal defaults.
  Invalid `config set` input fails without rewriting the file.
  Recovery errors name `config reset <key>` or editing `config.toml` directly.
  Reset can remove an existing unknown key from a Host Settings table, and
  removing the last override also removes its empty managed section.
  Saving settings never changes WSL tasks or dashboard services.
  The dashboard Settings dialog includes Host Settings, provider overrides,
  cached update checks and failures, Check for updates, and Update now.
  Update now uses the same idle/admission and off-policy gates as `updates
  --apply`, including retrying a previously failed version; checking never installs.
  Invalid settings warn without preventing
  dashboard startup. Host services and scheduled tasks are not installed.
  The localhost-only `/api/host-settings` GET returns settings, cached
  components, warnings and a `csrf_token`. POST accepts
  `{"action":"set","key":"dashboard.port","value":"8231"}` or
  `{"action":"reset","key":"dashboard.port"}`.
  POST `/api/host-settings/updates` accepts `{"action":"check"}` or
  `{"action":"apply"}`. Both POST endpoints require the token in
  `X-Agents-Live-CSRF`; cross-origin and nonlocal requests are rejected.
  JSON bodies above 64 KiB return HTTP 413, including streamed bodies.
  Every dashboard HTTP request and WebSocket upgrade, including Socket.IO,
  requires a loopback Host on the listening port. Origin, if present, must
  also be a loopback HTTP origin on that port; foreign and null origins are rejected.
  Host recovery and reboot wake are outside core.
  Supported dotted keys and defaults:

  | Key | Values | Default |
  | --- | --- | --- |
  | `updates.agents_live` | `auto`, `check`, `off` | `auto` |
  | `updates.provider_default` | `auto`, `check`, `off` | `check` |
  | `updates.providers.<cli-name>` | `auto`, `check`, `off` | Inherits `provider_default` |
  | `wsl.keep_alive` | `true`, `false` | `false` |
  | `dashboard.auto_start` | `true`, `false` | `false` |
  | `dashboard.port` | Integer 1 through 65535 | `8231` |
  | `dashboard.auto_open_browser` | `true`, `false` | `false` |

  For example, `agents-live config set updates.providers.copilot auto`
  opts that CLI into idle-only automatic updates. Plugin CLI names use
  the same override table; dots in a CLI name remain part of that name.
  `agents-live config set updates.agents_live off` disables self-update
  policy; provider `check` means a read-only outdatedness check.
- `updates [--check | --apply] [--dry-run]` checks enabled components.
  With no flags it only checks, as does `--check`. Explicit `--apply`
  updates both `auto` and `check` components, never `off`; `--dry-run`
  refreshes the check cache while installing nothing. `--json` includes
  per-component versions, last check/attempt timestamps, results, errors,
  and busy deferrals. Explicit checks bypass the six-hour cache; periodic
  maintenance checks and failed attempts wait six hours before checking again.
  A failed or interrupted replacement records `failed_version` and prevents
  unattended retries of that release or older releases. A newer release may
  update automatically; explicit `--apply` can retry the failed release.
  Busy pending updates retry from cached versions on the next maintenance
  tick. Check and update failures appear in `agents-live logs`.
  Runtime updates require a self-managed installation and use authenticated
  official release wheels, validated side-by-side generations, plugin
  dependency preservation, and rollback on activation failure. Run locks
  across all repository state and managed provider children prevent updates.
  Unparseable run locks defer updates until older than 24 hours, matching
  stale-run recovery; live-process locks always defer regardless of age.
  The shared launch gate prevents a new run during replacement.
  Built-in provider checks query npm metadata. Claude uses its native
  `claude update`; Copilot and Codex replacement currently supports npm-owned
  installations only and refuses to convert native installations to npm.
  Upstream prereleases are reported as `non-stable` and are not installed.
  Missing provider CLIs are not installed. Plugins extend `ProviderCli.updates`
  with per-host `ProviderUpdate` descriptors: latest-version argv,
  optional safe upgrade argv with `{version}`, and optional npm ownership
  guard. Current versions use `ProviderCli.probe_argv`. Plugins own the
  safety of their declared updater; providers without metadata remain usable.
  Update subprocesses use disposable neutral working directories, never the
  caller's project directory or its `.npmrc`. Relative installation paths
  resolve against the caller's directory before launching those subprocesses.
  Atomic cached results live in the XDG state `component-updates.json`,
  separate from user configuration, under a single-flight lock.
  Future cache timestamps trigger one immediate check after clock rollback,
  then resume the normal checking interval.
  Maintenance quarantines corrupt cache files with a unique `.corrupt` suffix
  and rebuilds the cache, recording a warning. Status and doctor stay read-only.
- `--version` reports the installed version and its `release`, `candidate`,
  `development`, or `unknown` classification. Historical development artifacts also report their commit when encoded in
  the package version.
- `status [name] [--all-repos]` reports definitions and their started or
  stopped state, preceded by the same runtime identity. Started definitions
  with missing schedule or watcher registrations are flagged on their status
  line and in `trigger_liveness`. Its JSON envelope includes the runtime
  identity in the additive `runtime` object and effective Host Settings in
  `host_settings`, also summarized in readable output. Bad Host Settings
  never hide agent status: both repository scopes retain valid settings and
  report warnings on stderr or in the additive JSON `warnings` array.
  `component_updates` reports cached checks and failures without network calls.
- `doctor [--all-repos] [--repair] [--dry-run]` reports runtime health. A
  normal invocation checks and repairs only the selected repository; pass
  `--all-repos` to inspect every registered repository. It fails when a started
  definition has a missing schedule registration or active watcher. `--repair`
  invokes the same convergence path as lifecycle changes within that scope.
  The Host Settings check validates user config and reports invalid values
  without a traceback. `doctor --quick` reports a failed settings check
  alongside its normal cached-health or maintenance-refresh checks; bad
  settings never short-circuit those checks.
  Component update failures and unfinished attempts are reported from the
  cache as warnings (`advisory: true` in JSON). They do not affect host
  health or the exit code, and `doctor` does not contact registries.
- `doctor --quick` is the fast agent-facing automatic-maintenance check. It
  always emits JSON. A cached host health record younger than 70 minutes
  returns immediately, including an actionable category and remedy when the
  cached record is degraded. A missing, invalid, or stale record runs automatic
  maintenance once and checks again. The command exits nonzero unless a current
  healthy record exists after that attempt. Its health refresh skips component
  checks and updates. It checks only the runtime where it
  runs.
- `logs` and `logs timeline` query local event records. Default log columns
  include `run_id` and `has_transcript`. `logs transcript RUN_ID` renders one
  provider-neutral conversation; `--agent NAME --last N` selects recent runs,
  `--summary` bounds prompt and final text, `--json` returns normalized data,
  and `--raw` prints one private provider envelope for deep diagnosis.
  `--attempt N` selects a retry; `--attempts` exposes retained attempt provenance.
  Unfinished runs expose bounded snapshots without being marked complete.
  `logs --sql` also exposes lock wait/hold and gate-wait measurements, runtime
  identity, and the `clock_fires` and `clock_coverage` views for launch lag and
  inferred missed fires, watcher exit codes, bounded stderr tails and
  convergence termination reasons. See [timing recipes](diagnostics.md#locks-clock-fires-and-runtime-identity).
- `lock PATH [--timeout SECONDS] -- COMMAND [ARGS...]` runs one command while
  holding the same cross-platform advisory lock used by Agents Live. It opens
  the lock file in append mode so another contender cannot replace the locked
  inode. A zero timeout fails immediately with exit code 75; a positive timeout
  waits for that many seconds. Use this wrapper from handlers, processors, and
  plugins instead of importing `fcntl`, which is POSIX-only and provides no
  exclusion when an ImportError fallback silently continues on Windows.
  Successful acquisitions and releases are queryable with operation and run
  identity; processor invocations inherit their parent agent run identity.
- `smoketest` exercises an end-to-end provider path.
- `init [--repo PATH] [--yes | --non-interactive]` initializes or registers a
  workspace. First-run interactive setup shows Host Settings and offers to
  configure them. Non-TTY input/output, `--yes`, and `--non-interactive` never
  prompt. Existing preferences are preserved; this step runs no update checks
  or upgrades and installs no services. Per-provider overrides can be changed
  later in Dashboard Host Settings or with `config set`.
  Unreadable user config prints a warning and skips settings prompts,
  repository enrollment, and runtime convergence, but still installs the skill
  and exits successfully. Repair `config.toml` directly and rerun `init`.
  Ctrl-C during settings prompts skips the remaining prompts without a traceback.
- `upgrade` upgrades the tool or its installed skill payload. An installed
  self-managed runtime resolves and verifies the official latest stable release,
  stages it beside the active generation, and switches the `current` link;
  `--from <wheel>` uses the same generation builder for candidate acceptance.
  The full PEP 440 version names the directory, including the RC number,
  so successive candidates on one release line do not collide. Before
  sealing, the builder validates all registered repositories and installs their
  declared plugin wheels into the candidate. Version directories are retained.
  After `current` moves, the selected version runs host maintenance to converge
  native triggers and still-started watchers; running processes may finish on
  the prior generation without blocking activation. A package-manager or
  checkout command cannot replace itself; run the official bootstrap once to
  establish the self-managed installation.
- `versions list|classify|activate|remove|collect` manages the immutable version
  store. `activate VERSION` selects a validated installed generation for
  rollback or recovery. `remove VERSION` deletes one inactive, unheld
  generation. `collect [--retain N]` removes older inactive generations while
  preserving the active generation, every generation still in use, and one
  rollback generation by default.
- `migrate [PATHS] [--dry-run] [--bundle]` is the one-shot 5.x converter. It
  rewrites `Agents/<name>.md` frontmatter in place, leaving processors where
  they are; `--bundle` converts to `<name>/SKILL.md` and copies them instead.
  A scan covers every effective discovery root except unclaimed standard
  client skill roots. A repository can opt a client root into migration by
  naming it in `agent_directories`.
- `uninstall` removes host integration and the self-managed installation root,
  including installer-added PATH exposure. If a watcher
  from that installation does not stop within the grace period, the command
  exits nonzero before host cleanup and names the processes to stop. On native
  Windows, a successful command queues final tree removal until its own
  processes exit.
- `repos list|add|default|remove` manages the repository registry.
- `completions bash|zsh|powershell|--update` emits shell completions.
- `dashboard` opens the local operational UI and prints its clickable loopback
  URL before serving. The default port comes from Host Settings (8231 when
  unset) and reports a conflict
  rather than silently moving. Pass `--port next` to select the first available
  port at or above 8231. `dashboard list` includes each recorded dashboard's
  URL; an explicit numeric `--port` keeps selecting that exact port.
  Browser auto-open follows `dashboard.auto_open_browser`; `--open` and
  `--no-open` explicitly override it. Auto-start is a saved preference only.

`init` and skill upgrades install a directory-local `.gitignore` under
`.claude/skills/agents-live/`. The managed payload stays out of repository
status while sibling skills remain visible. The tool never changes the Git
index. If an existing repository already tracks the payload, untrack it once:

```bash
git rm -r --cached .claude/skills/agents-live
git add -f .claude/skills/agents-live/.gitignore
```

The former public `heartbeat` command is not part of 6.0. On WSL, liveness is
runtime-owned: convergence registers a staged task under a distinct name,
waits for a fresh beacon, swaps it into place, then removes the prior task.

## Definition creation

Create `Agents/<name>/SKILL.md` and put execution policy under quoted
`agents-live.*` metadata. Copy one of the shipped starter directories when
useful. See [Definition format](definition-format.md).

<!-- BEGIN GENERATED CLI -->
## CLI grammar

The public command surface is generated from the declarative command
spec. `VALUE`, `NAME`, `PATH`, and `ALIAS` are terminal values.

```ebnf
invocation   ::= "agents-live" pre_command* ( command post_command* | help_word )
help_word    ::= "-h" | "--help" | "help" [ COMMAND | "--all" ] | "--version" | ""
pre_command  ::= "--json" | "--repo" ( PATH | ALIAS )
post_command ::= "--json" | "-h" | "--help" | "help"
command      ::= updates | config | context | run | start | stop | status | logs | smoketest | doctor | lock | init | upgrade | versions | migrate | uninstall | repos | ownership | supervisor | completions | dashboard
updates      ::= "updates" [ "--check" ] [ "--apply" ] [ "--dry-run" ]
config       ::= "config" [ ( "show" | "set" KEY VALUE | "reset" KEY ) ]
context      ::= "context" ( NAME | "--name" NAME ) [ "--role" ( "pre" | "agent" | "post" ) ] [ "--changed-files" VALUE ] [ ( "-p" | "--prompt" ) VALUE ] [ "--prompt-file" VALUE ] [ ( "-o" | "--option" ) VALUE ]
run          ::= "run" ( NAME | "--name" NAME ) [ "--changed-files" VALUE ] [ ( "-p" | "--prompt" ) VALUE ] [ "--prompt-file" VALUE ] [ ( "-o" | "--option" ) VALUE ] [ "--quiet" ] [ "--timeout" VALUE ] [ "--no-retry" ]
start        ::= "start" ( NAME | "--name" NAME | "--all" ) [ ( "--dry-run" | "-n" ) ] [ "--transfer-here" ] [ "--transfer-to" VALUE ]
stop         ::= "stop" ( NAME | "--name" NAME ) [ ( "--dry-run" | "-n" ) ]
status       ::= "status" [ NAME ] [ "--all-repos" ]
logs         ::= "logs" ( logs_query | "transcript" transcript_args | "timeline" timeline_args )
logs_query   ::= [ NAME ] [ "--log" VALUE ] [ "--all" ] [ "--agent" VALUE ] [ "--since" VALUE ] [ "--until" VALUE ] [ "--phase" VALUE ] [ "--status" VALUE ] [ "--trigger" VALUE ] [ "--slow" VALUE ] [ "--errors" ] [ ( "-n" | "--limit" | "--tail" ) VALUE ] [ "--columns" VALUE ] [ "--order-by" VALUE ] [ "--desc" ] [ "--asc" ] [ "--sql" VALUE ] [ "--format" ( "table" | "jsonl" | "csv" ) ] [ "--check-schema" ]
transcript_args ::= [ RUN_ID ] [ "--agent" VALUE ] [ "--last" VALUE ] [ "--since" VALUE ] [ "--errors" ] [ "--attempt" VALUE ] [ "--attempts" ] [ "--summary" ] [ "--raw" ]
timeline_args ::= [ FILTER ] [ "--all" ] [ "--since" VALUE ] [ "--last" VALUE ] [ "--logs" VALUE ]
smoketest    ::= "smoketest" [ "--runtime" VALUE ] [ "--model" VALUE ]
doctor       ::= "doctor" [ "--all-repos" ] [ "--repair" ] [ "--dry-run" ] [ "--quick" ]
lock         ::= "lock" PATH COMMAND [ "--timeout" VALUE ]
init         ::= "init" [ "--repo" VALUE ] [ ( "--yes" | "-y" ) ] [ "--non-interactive" ]
upgrade      ::= "upgrade" [ "--from" VALUE ] [ "--candidate" ]
versions     ::= "versions" ( "list" | "classify" VERSION ( "candidate" | "rejected" | "released" ) | "activate" VERSION | "remove" VERSION | "collect" [ "--retain" VALUE ] )
migrate      ::= "migrate" [ PATHS ] [ "--dry-run" ] [ "--bundle" ]
uninstall    ::= "uninstall" [ "--distro" VALUE ] [ "--retain-state" ]
repos        ::= "repos" ( "list" | "add" PATH | "default" [ REPO ] [ "--clear" ] | "remove" REPO )
ownership    ::= "ownership" ( "status" | "enable" )
supervisor   ::= "supervisor" ( "ensure-role" ROLE [ "--host" VALUE ] [ "--state-dir" VALUE ] [ "--cwd" VALUE ] [ "--wedge-threshold" VALUE ] [ "--max-failures" VALUE ] [ "--failure-window" VALUE ] [ "--model" VALUE ] [ "--owner-pid" VALUE ] [ "--reset" ] | "status" [ ROLE ] [ "--host" VALUE ] [ "--state-dir" VALUE ] [ "--wedge-threshold" VALUE ] | "fence" ROLE [ "--host" VALUE ] [ "--state-dir" VALUE ] [ "--reason" VALUE ] | "stop" ROLE [ "--host" VALUE ] [ "--state-dir" VALUE ] )
completions  ::= "completions" ( "bash" | "zsh" | "powershell" | "--update" )
dashboard    ::= "dashboard" ( dashboard_query | "list" | "stop" stop_args )
dashboard_query ::= [ PROJECT ] [ "--native" ] [ "--open" ] [ "--no-open" ] [ "--dev" ] [ "--port" VALUE ] [ "--all-repos" ]
stop_args ::= [ "--port" VALUE ] [ "--all" ]
```

## CLI command and flag table

| command | dispatch | root | probes | JSON | all repos | name sugar | flags | summary |
|---|---|---|---|---|---|---|---|---|
| updates | in-process | none |  | yes |  |  | --check, --apply, --dry-run | Check or apply idle-only component updates. |
| config | in-process | none |  | yes |  |  |  | Inspect or edit shared user Host Settings. |
| config show | in-process | none |  | yes |  |  |  | Show effective Host Settings. |
| config set | in-process | none |  | yes |  |  |  | Save one Host Setting without applying host changes. |
| config reset | in-process | none |  | yes |  |  |  | Remove an override and restore its default. |
| context | in-process | registry |  | yes |  | yes | --name, --role, --changed-files, -p, --prompt, --prompt-file, -o, --option | Inspect what one run step would receive. |
| run | in-process | required |  | yes |  | yes | --name, --changed-files, -p, --prompt, --prompt-file, -o, --option, --quiet, --timeout, --no-retry | Execute an agent once. |
| start | in-process | required | schedule, watch | yes |  | yes | --name, --all, --dry-run, -n, --transfer-here, --transfer-to | Start automatic runs for an agent. |
| stop | in-process | required | schedule | yes |  | yes | --name, --dry-run, -n | Stop automatic runs and keep the definition. |
| status | in-process | registry |  | yes | yes |  | --all-repos | List agents and whether each is started; --json also reports the resolved runtime version, channel and commit. |
| logs | subprocess | registry |  | yes |  |  | --log, --all, --agent, --since, --until, --phase, --status, --trigger, --slow, --errors, -n, --limit, --tail, --columns, --order-by, --desc, --asc, --sql, --format, --check-schema | Query logs and correlated event timelines. |
| logs transcript | subprocess | registry |  | yes |  |  | --agent, --last, --since, --errors, --attempt, --attempts, --summary, --raw | Read a normalized run conversation. |
| logs timeline | subprocess | registry |  | yes |  |  | --all, --since, --last, --logs | Show a correlated event timeline. |
| smoketest | in-process | required | schedule, watch | yes |  |  | --runtime, --model | Run end-to-end validation. |
| doctor | in-process | markerless |  | yes | yes |  | --all-repos, --repair, --dry-run, --quick | Check environment and installation readiness. |
| lock | in-process | none |  |  |  |  | --timeout | Run a command while holding a cross-platform file lock. |
| init | in-process | none |  | yes |  |  | --repo, --yes, -y, --non-interactive | Initialize the global or repository workspace. |
| upgrade | in-process | none |  | yes |  |  | --from, --candidate | Upgrade runtime and project skill payloads. |
| versions | in-process | none |  | yes |  |  |  | Manage installed runtime versions. |
| versions list | in-process | none |  |  |  |  |  | List installed versions. |
| versions classify | in-process | none |  |  |  |  |  | Record a version's release status. |
| versions activate | in-process | none |  |  |  |  |  | Select an installed version. |
| versions remove | in-process | none |  |  |  |  |  | Remove one inactive version. |
| versions collect | in-process | none |  |  |  |  | --retain | Remove old inactive versions. |
| migrate | in-process | required |  |  |  |  | --dry-run, --bundle | Convert 5.x flat definitions. |
| uninstall | in-process | none |  |  |  |  | --distro, --retain-state | Remove host integrations and the installed runtime. |
| repos | in-process | none |  | yes |  |  |  | Manage registered repositories. |
| repos list | in-process | none |  |  |  |  |  | List registered repositories. |
| repos add | in-process | none |  |  |  |  |  | Register a repository. |
| repos default | in-process | none |  |  |  |  | --clear | Set or clear the fallback repository. |
| repos remove | in-process | none |  |  |  |  |  | Remove a registered repository. |
| ownership | in-process | required |  | yes |  |  |  | Manage optional cross-machine ownership. |
| ownership status | in-process | required |  | yes |  |  |  | Report local, registry enabled, or unavailable state. |
| ownership enable | in-process | required |  | yes |  |  |  | Explicitly enable registry ownership for this project. |
| supervisor | in-process | none |  | yes |  |  |  | Manage single-owner headless coordinator leases. |
| supervisor ensure-role | in-process | none |  | yes |  |  | --host, --state-dir, --cwd, --wedge-threshold, --max-failures, --failure-window, --model, --owner-pid, --reset | Ensure one healthy coordinator owns (host, role). |
| supervisor status | in-process | none |  | yes |  |  | --host, --state-dir, --wedge-threshold | Inspect coordinator leases and health state. |
| supervisor fence | in-process | none |  | yes |  |  | --host, --state-dir, --reason | Fence the current owner of a role and bump its epoch. |
| supervisor stop | in-process | none |  | yes |  |  | --host, --state-dir | Stop and fence the current owner of a role. |
| completions | in-process | none |  |  |  |  | --update | Generate shell completion scripts. |
| dashboard | subprocess | registry |  |  | yes |  | --native, --open, --no-open, --dev, --port, --all-repos | Open the interactive control panel. |
| dashboard list | subprocess | none |  |  |  |  |  | List dashboards this host is running. |
| dashboard stop | subprocess | none |  |  |  |  | --port, --all | Stop a dashboard this host is running. |
<!-- END GENERATED CLI -->
