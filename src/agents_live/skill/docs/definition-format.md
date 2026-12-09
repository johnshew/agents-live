---
title: Definition format
description: Agent Skills layout and Agents Live execution metadata schema
ms.date: 2026-12-07
ms.topic: reference
---

# Definition format

An Agents Live definition uses one of two layouts:

- `<discovery-root>/<name>/SKILL.md` is a conforming Agent Skill. `name` must
  match its directory.
- `<discovery-root>/<name>.md` is the Agents Live flat-file extension. `name`
  must match the filename stem.

Four standard discovery roots are searched: `Agents/`, `.claude/skills/`,
`.github/skills/`, and `.agents/skills/`. Set `agent_directories = ["foo"]` in
`.agents-live.toml` or the `[tool.agents-live]` table in `pyproject.toml` to
add your own repository-relative roots to that set. Discovery is immediate,
not recursive. Standard Agent Skills fields remain at the top level. Optional
unattended execution policy uses quoted string values under `metadata` with
the `agents-live.` prefix.

The three client skill roots hold skills written for other tools, so Agents
Live only claims a definition there when it carries `agents-live.` execution
metadata. A guidance-only skill in `.claude/skills/` is invisible to
`agents-live`, and a file there that fails to parse is reported as broken only
when it mentions `agents-live.`. Naming one of those roots in
`agent_directories` claims it for the repository, and it is then treated like
any other root. When a name exists in both `Agents/` and a client skill root,
the `Agents/` definition wins so a newly visible skill cannot re-route a
command that already worked.

```yaml
---
name: link-check
description: Checks documentation links. Use when reviewing documentation health.
metadata:
  agents-live.schema-version: "2"
  agents-live.selector: "claude/sonnet:high"
  agents-live.schedule: "0 7 * * 1"
  agents-live.watch: "docs/** !node_modules/** debounce 5s"
  agents-live.mode: "plan"
---
```

## Schema version 2

| Key | Encoding | Default and constraint |
|---|---|---|
| `agents-live.schema-version` | string | Required when any `agents-live.` key exists. `"2"` for the current processor contract, or `"1"` for the earlier one, which is removed in 7.0. |
| `agents-live.selector` | selector | Required. `provider[/model][:effort]`; `none` requires a processor. |
| `agents-live.schedule` | schedule or JSON string array | Optional. Five-field cron, including month and weekday names, or one of the eight documented `@` names. |
| `agents-live.watch` | watch expression | Optional. Includes, `!` excludes, then optional `debounce <duration>`. |
| `agents-live.mode` | enum | `plan` by default; `plan`, `write`, or `pipeline`. |
| `agents-live.result-path` | absolute PipelineMcp path | Optional in `pipeline` mode only. The declared value becomes `structured` in `run --json`; absence is nonfatal. |
| `agents-live.allow-tools` | JSON string array | Empty by default. Narrows unattended authority; it is not standard `allowed-tools`. For Claude `write` mode, a non-empty list uses default permissions and allows only the listed tools, including path-scoped `Edit(...)`/`Write(...)` rules and named `mcp__...` tools. An empty list retains skip-permissions behavior. Claude `plan` mode remains limited to `Read`, `Glob`, and `Grep`. |
| `agents-live.mcps` | JSON string array | Empty by default. Explicitly opts named servers from `.mcp.json` or `.vscode/mcp.json` into the otherwise isolated provider session. |
| `agents-live.env` | JSON string map | Empty by default. Do not store secrets. |
| `agents-live.transcript` | `true` or `false` | `true` by default. |
| `agents-live.timeout` | positive integer | Provider or processor timeout in seconds; `120` by default. |
| `agents-live.overall-timeout` | positive integer | Shared execution deadline in seconds, including pre/provider/post steps, probes and retries. Defaults to `agents-live.timeout` or `120`. Cleanup is separately bounded and recorded. |
| `agents-live.timeout-retries` | integer 0-10 | Maximum timeout retries; `1` by default, only while overall time remains. Use `0` for diagnostic runs without retries. |
| `agents-live.empty-retries` | integer 0-10 | Maximum empty-completion retries; `2` by default. Use `0` together with timeout-retries to disable retries. |
| `agents-live.pre-processor` | relative path | Optional, relative to the skill directory. |
| `agents-live.post-processor` | relative path | Optional, relative to the skill directory. |
| `agents-live.post-on-failure` | `true` or `false` | `false` by default. Run the postprocessor after provider timeout/error with the last attempt's partial store. The run remains failed. |
| `agents-live.post-timeout` | positive integer | `30` seconds by default. Requires post-on-failure. Reserve this allowance, capped at half the overall budget, for postprocessing after failure. Only a failed provider caps the postprocessor at this timeout; after success, the processor timeout and remaining overall deadline apply. |
| `agents-live.output-schema` | JSON object or relative path | Optional JSON Schema for provider output. Claude and Codex enforce it during generation; other providers are validated after local JSON extraction. |
| `agents-live.output-max-bytes` | positive integer | Parsed completion or declared pipeline-result size cap; 10 MiB by default. Does not count provider event telemetry. |
| `agents-live.output-path-roots` | JSON string array | Optional repository-relative path allowlist. |
| `agents-live.output-provenance` | `strict` | Optional strict whole-output JSON requirement. |

Metadata keys and values must be strings, and every metadata value must be
quoted. JSON is compact and uses stable key ordering. Metadata owned by other
clients is preserved.

Watch paths are repository-relative. A regular file can be watched directly,
but every literal path component before a glob must be a directory. For
example, `notes.md/**` is invalid when `notes.md` is a file.

A schedule runs on the machine's local wall clock on every platform. The
crontab line is the schedule itself, Task Scheduler triggers use start
boundaries computed from the local anchor and converted to explicit UTC instants
with a `Z` suffix. Each run checks whether the schedule is due against current
local time. Windows registers one daily trigger for regular schedules, repeating
at their natural interval; irregular lists use exact arithmetic runs rather than
extra minute wakes. Windows accepts at most 48 triggers per task; a complex
expression that exceeds this limit is rejected before replacing the existing
task, with an error naming the schedule. Simplify its minute and hour lists.
Automatic maintenance, normally every five minutes, notices
host UTC offset changes and re-registers clock tasks once. Windows wakes daily for a
schedule restricted by day, weekday or month; a wake that is not due ends
quietly as `not-due`. On Linux and macOS, a crontab line that sets `CRON_TZ` or
`TZ` prevents adding agent schedules until it is removed. A day or weekday
field that starts with `*` is a wildcard, as in cron. A run due within the hour
around a daylight saving or time zone change can be missed or run twice. Windows
can also miss runs until the next maintenance pass repairs the UTC anchors.

Pipeline retries start from read-only prepared inputs, not the previous attempt's
mutable output. A retry that never writes a result does not inherit one. Earlier
partial results remain diagnostic evidence, not a later attempt's postprocessor
input. In-flight puts from an expired attempt are refused. Prepared inputs,
including `/run/deadline`, stay read-only. `run --no-retry` disables both retry
classes; `run --timeout SECONDS` can lower, never raise, the overall budget.

Each stdout and stderr diagnostic stream retains at most 64 MiB. Above that
limit the host drains the stream, retaining a prefix and tail rather than killing
an otherwise valid pipeline run. Transcripts expose retention strategy, original
byte counts and limit; final tail telemetry can preserve usage. A declared pipeline
result still fails its independent output cap. Truncated non-pipeline completion
fails closed with `diagnostic_output_limit`, because complete business output
cannot be certified. The business result is never silently truncated.

## Forward compatibility

A repository is often synced to a host before the tool on it is upgraded, so
the loader has to say which of the two is behind.

An `agents-live.` key this release does not recognise is ignored. A key is
only added for a capability that is additive, so an older runtime honours the
rest of the definition and runs it. `status --json` reports such keys in
`unknown_metadata`, and `doctor` fails with a diagnostic explaining that each
key may be a typo or may require a newer runtime.

A change to what an existing key means is not additive, and raises the schema
version instead. A definition declaring a version above the one the running
release implements is refused: the run is abandoned and recorded under
`runtime_outdated`, naming the installed version and the upgrade command. The
definition is not malformed, so its trigger stays installed and the agent
resumes once the tool is upgraded.

`allowed-tools` and `agents-live.allow-tools` are different security
contracts. The standard field pre-approves tools for interactive skill use.
The Agents Live key can only narrow tools during an unattended run.

Provider sessions do not implicitly run repository-controlled hooks, workspace
MCP servers, or project extensions. Provider project instructions are also
disabled so the definition body is the unattended instruction source. This
policy is the same for Claude, Copilot, and Codex and does not depend on whether
a CLI has previously trusted the checkout. A repository MCP server runs only
when its name appears in `agents-live.mcps`; a missing or malformed named
server fails the run before the provider starts. Repository hooks and project
extensions have no unattended opt-in surface.

Claude uses normal print mode with empty setting sources, disabled slash
commands and hooks, strict explicit MCP configuration, and instruction,
memory, connector, and IDE discovery disabled. Native subscription login is
preserved without moving or extracting credentials. Explicit API-key and
cloud-provider environment settings retain Claude's native precedence; an
`ANTHROPIC_API_KEY` takes precedence over subscription login in print mode.
Inherited `CLAUDE_CODE_SIMPLE` and `CLAUDE_CODE_SAFE_MODE` are disabled because
they suppress subscription credentials or explicit MCP tools respectively.
Managed settings remain authoritative: these controls do not override managed
restrictions. Resolve conflicting policy with the administrator, not by
dropping isolation flags. Claude Code 2.1.263 or newer is required. Dispatch
checks the native version before sending the model prompt, and `doctor`
checks the same minimum. Older, unreadable, or failed version probes refuse
execution with `cli_version_unsupported`; update Claude and rerun `doctor`.
Unsupported CLI flags fail the run instead of falling back to an unisolated
launch. Native Windows validation uses Claude Code 2.1.263.
Copilot uses a fresh run-scoped configuration home. Secure
credential-store login continues to work; on a host without a credential
store, supply `COPILOT_GITHUB_TOKEN`, `GH_TOKEN`, or `GITHUB_TOKEN` because
credentials stored below the normal Copilot configuration home are not read.
Codex reuses authentication from `CODEX_HOME` while `--ignore-user-config`
suppresses user and repository configuration, instructions, hooks, rules, and
undeclared MCP servers. Run `codex login status` to verify authentication.
Selected Codex MCP servers reject literal `env`, `headers`, and `http_headers`
values; use `env_vars`, `bearer_token_env_var`, or `env_http_headers` so only
environment-variable names, rather than their credential values, enter the
command line.

The loader rejects duplicate keys, tabs, anchors, aliases, merge keys,
explicit tags, byte-order marks, unknown top-level fields, and the retired
5.x names.

## Pipeline seed values

A `pipeline` definition can pre-populate the run-scoped side channel with
fenced `put` blocks in its body:

````markdown
```put /output/result/$schema
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "type": "object",
  "required": ["summary"]
}
```
````

The path must start with `/`, and the fence body must be one JSON value.
Agents Live parses the blocks in document order before any processor or
provider runs. Seeded paths are read-only to the agent, so an output schema or
referenced schema document cannot be replaced by the value it validates.

Use a pre-processor for values that depend on files, changed paths, or current
host state. In `mode: pipeline`, pre-processors and post-processors receive
`PIPELINE_MCP_URL` and `PIPELINE_MCP_TOKEN` and can use the MCP SDK to call
`put` and `get`. Outside pipeline mode those variables are not set.

[processors.md](processors.md) documents the whole processor contract: how each
file is launched, what arrives in the environment and on stdin, and what
changes with execution mode.

## Migrating from 5.x

`agents-live migrate` rewrites the frontmatter of `Agents/<name>.md` in place
and changes nothing else. The definition keeps its path, and processors keep
theirs; only the reference spelling changes, from repository-relative
`Agents/handlers/x.py` to skill-relative `handlers/x.py`.

Prefer that. It is the smallest change that makes a 5.x definition valid, and
it is the safest: a 5.x processor commonly derives the repository root from
its own location, so moving it silently changes what `__file__` means. Sharing
one `Agents/handlers/` or `Agents/lib/` directory across definitions keeps
working, because nothing is copied.

`--bundle` converts to `Agents/<name>/SKILL.md` instead, copying each
processor into the bundle's `scripts/` directory. Choose it per definition,
when you want a self-contained skill that can be moved or published on its
own, and check any processor that computes paths from `__file__`. A shared
helper referenced by several definitions is copied into each one, so the
copies can then drift.

Both forms are first-class. A flat `<name>.md` and a `<name>/SKILL.md` bundle
are discovered in every effective discovery root, and both use the same
metadata contract. The bundle is the conforming Agent
Skill; the flat file is the Agents Live extension.

Migration preserves an exact file watch as an exact pattern. A path ending in
`/` or `\\`, or one that names an existing directory, becomes a recursive
`/**` pattern. Explicit globs are preserved. A path that does not exist yet and
has no trailing directory separator stays exact rather than being guessed to
be a directory.

`migrate` scans every effective discovery root except unclaimed standard
client skill roots. A repository can opt a client root into migration by
naming it in `agent_directories`. A file that already carries `agents-live.`
metadata is skipped, so a scan reports only what is still to do and a
converted repository reports nothing.

Three 5.x fields have no portable equivalent, so the conversion stops rather
than guessing:

| Retired field | Where it goes |
|---|---|
| `owner` | Host assignment is machine-local, not repository content. Delete the field, then run `agents-live start --name <name>` on the host that should own the definition. |
| `env` | Values may be secrets. Delete the field and supply the values from the host environment of the run. |
| `runtime` carrying arguments | A selector is `provider[/model][:effort]` and cannot hold a space. Set `agents-live.selector` to the provider name the runtime plugin registers under 6.0. |

Every refusal names the file it came from. Run `agents-live migrate --dry-run`
first to see the whole set before changing anything.

### Upgrading a machine that is already running agents

The upgrade has two halves, the tool and the definitions, and a host spends
some time holding one without the other. Neither order loses work.

A 5.x runtime holding converted definitions abstains. Its orphan sweep
compares the running set against discovered *file names*, and an in-place
conversion does not move or rename anything, so nothing looks deleted. Behind
that, 5.x already refuses to prune a definition whose file exists but does not
parse. Its trigger convergence reports such a definition as missing rather
than rewriting it. Every scheduled run fails with `no runtime: declared` and
the health beacon degrades, which is loud and reversible; the triggers stay.

A 6.0 runtime holding unconverted definitions abstains too. It reports each
one as unloadable, keeps its installed trigger, and does not initialise
started state from a repository whose definitions did not all load, which
preserves the one chance it has to adopt the 5.x triggers. After
`agents-live migrate`, those triggers are matched to their new canonical
identifiers and the agents that were started stay started.

So choose the order for what else has to move. A repository that declares
plugins in `.agents-live.toml` is easiest converted first: 6.0 refuses a
plugin still registered under the retired `agents_live.agents` group, so
converting first lets one `agents-live upgrade` install the runtime and the
ported plugin together, where upgrading first needs a second run after the
definitions arrive.

Confirm either way with `agents-live status`, and start anything that is not
started.

From 6.0 onward the definitions can lead safely on their own. A definition
declaring a schema version the installed release does not implement is refused
with an upgrade remedy, recorded as `runtime_outdated`, and its trigger is
kept.

Each discovered definition receives a canonical identifier of the form
`<name>-<path-hash>`. The hash uses the normalized repository-relative prompt
path, so moving a checkout preserves identity while moving the definition does
not. Commands accept a plain name when it is unique and otherwise require the
canonical identifier.
