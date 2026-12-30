---
type: instructions
description: Four-level content hierarchy, three-tier instruction loading, structured Tier 3 Agent Skill format, public/exported privacy layers, update classification, precedence, and drift guards.
ms.date: 2026-12-26
---
# Three-tier instruction management

Keep agent instructions small, non-duplicative, and easy to maintain.

## Four-level content hierarchy

Structure content in this order; the three tiers below govern storage and
loading, not a competing hierarchy of importance.

| Content level | Owns | Loading-tier mapping |
| --- | --- | --- |
| **Inviolables** | Non-negotiable safety, privacy, security, merge, and approval boundaries that must always hold | Bind every tier; shared boundaries in Tier 1, local boundaries in Tier 2 |
| **Universal** | Top-level goals, objectives, always-true cross-repo principles, and required characteristics, not concrete solutions | Always-loaded Tier 1 core |
| **Project** | The owning repository's mission, local goals, objectives and principles, invariants, and domain boundaries | Tier 2 project entry point |
| **Runbooks** | Non-mandatory concrete default or optional solutions; separate general operational runbooks from harness-specific guides (for example Copilot vs. Claude Code). Strongly prefer deterministic scripts over rigid prose wherever behavior repeats | On-demand Tier 1 for shared runbooks; Tier 3 for repo-local runbooks |

Runbook solutions are non-mandatory; inviolables and required characteristics
remain binding. When intentionally removing or moving an instruction, post
a board notice naming its new home; follow the
[learning protocol](learning-protocol.md) for budgets, routing, and verification.

## Repo-backed portability over harness memory

Treat agent-tool memory with extreme care: durable learnings, principles,
and runbooks belong in the appropriate Git repository, not harness-specific
memory. Keep [per-user harness instructions](#layer-2--user-level-machine-instructions)
minimal and point them to a repository, so instructions remain portable
across machines, operating systems, and agent harnesses, not tied to one environment.

## 1. The three tiers

| Tier | Location | Loaded | Owns |
| --- | --- | --- | --- |
| **Tier 1 — Common rules** | `.agents/common/` | Wave 1 core always (via `AGENTS.md` Start Here); other synced common files on demand | Cross-repo standards synced from `<owner>/agent-standards` |
| **Tier 2 — Project rules** | `AGENTS.md` | Always (~100–150 lines max) | Repo-local invariants and routing table to Tier 3 |
| **Tier 3 — Optional runbooks & role guides** | `.agents/*.md`, `.agents/runbooks/`, or `docs/runbooks/` | On demand (only when triggered by task) | Repo-specific role/operating guides, task procedures, checklists, and playbooks |

### Tier 1 — Common rules (`.agents/common/`)

- **Keep startup context lean:** Only the Wave 1 core files
  (`core-principles.md`, `decisions.md`, and `board.md`) are always loaded at
  startup via `AGENTS.md`.
- Other cross-repo standards synced in `.agents/common/` —
  `delegation-and-slices.md`, `metrics-and-loops.md`,
  `instructions-structure.md`, and harness guides — are routed on demand when
  relevant (aligning with `common/README.md`).
- **Never fork locally.** If a common rule needs clarification or a new
  cross-repo lesson emerges, propose the improvement upstream via a PR to
  `<owner>/agent-standards` and pull it back with `sync_common.py`.

### Tier 2 — Project rules (`AGENTS.md`)

- Thin, always-loaded entry point targeting **~100–150 lines max**.
- Links the always-loaded Tier 1 core files (`core-principles.md`,
  `decisions.md`, `board.md`) in its **Start Here** section, then states only
  the local mission, goals, principles, and true repo-local invariants:
  - Repository layout and ownership boundaries
  - Account, Git, push, and merge gates
  - Security and data-handling boundaries
  - Build, lint, and test commands
  - A routing table pointing to on-demand Tier 1 files and Tier 3 guides/runbooks
- **Watcher-first startup for coordinator repos:** Coordinator repositories
  list arming dual watchers (primary + backup watchdog) as the first
  cold-start action in `Start Here` and link both
  [harness-copilot.md](harness-copilot.md) and
  [harness-claude-code.md](harness-claude-code.md).
  In public/exported repos, keep private coordinator startup settings in the
  local overlay described in section 5, not the contributor entry point.
- **Never duplicate Tier 1 prose.** When vendoring or updating a Tier 1 file,
  delete any overlapping local text in `AGENTS.md` in the same change.

### Tier 3 — Optional helpful runbooks & role guides (`.agents/*.md`, `.agents/runbooks/`, or `docs/runbooks/`)

- **Existing `.agents/*.md` role guides:** Repo-specific operating,
  coordinator, and role guides in `.agents/*.md` are **Tier 3** (loaded on
  demand through `AGENTS.md`'s routing table), not always-loaded Tier 2,
  unless a specific file is a true always-needed invariant.
- Holds task-specific, on-demand procedures (for example release checklists,
  incident recovery, soak playbooks, and migrations).
- Loaded only when triggered by a matching task via the `AGENTS.md` routing
  table — never pasted into the always-loaded entry point.
- **Freshness metadata:** Include an owner and `last-verified` date (such as
  `ms.date` or `last-verified: YYYY-MM-DD`) in each runbook so stale procedures are
  easy to spot, re-verify, or prune.

#### Structured executable Tier 3 runbooks (Agent Skill format)

When a Tier 3 runbook wraps a prompt with deterministic scripts, structured
output validation, or unattended scheduling (for example, recurring status
digests, deterministic email triage/processing, or repository audits), package
it using the portable **Agent Skill** file format:

- **Layout:** `<discovery-root>/<name>/SKILL.md` (such as
  `.agents/skills/<name>/SKILL.md`), where `name` matches the directory name
  and companion scripts/schemas live beside it (for example `scripts/` and
  `schemas/`).
- **File-format-first, not runtime-coupled:** This standard adopts the portable
  Agent Skill file format for structuring deterministic processing and schema
  conformance around prompts without requiring any specific runtime. Run the
  same skill manually as a shell pipeline, in CI, or with any conforming runner
  (`agents-live` is one conforming runner, not a required dependency).
- **Plain-filter pipeline:** Structure repeatable work as
  `pre-processor | model | post-processor` (any stage may be omitted; omitting
  the model produces a purely deterministic pipeline). Keep processors as plain
  filters (`stdin`, `stdout`, `stderr`, non-zero exit on error, skill-relative
  paths, runnable with no runner-specific flags) so they work identically by
  hand or under a runner.
- **Frontmatter & quoted-string `metadata` keys:** Keep standard Agent Skill
  fields (`name`, `description`) at the top level. Put processing and execution
  fields under `metadata` with **quoted string values** and a runner namespace
  prefix (`<namespace>.<key>`, for example `agents-live.<key>` when targeting
  `agents-live`), preserving metadata owned by other clients:

| Metadata key (namespaced) | Encoding | Purpose |
| --- | --- | --- |
| `pre-processor` | Skill-relative path | Deterministic filter whose `stdout` supplies structured input to the prompt |
| `post-processor` | Skill-relative path | Deterministic filter receiving extracted output on `stdin` and writing the final result to `stdout` |
| `output-schema` | Compact JSON Schema string or skill-relative path | Enforces structured output conformance |
| `output-provenance` | `"strict"` | Requires strict whole-output JSON conformance (no surrounding prose) |
| `schedule` | Five-field cron string or JSON string array | Optional recurring schedule for unattended runs |
| `allow-tools` | JSON string array | Narrows unattended tool authority (distinct from interactive `allowed-tools`) |

Include freshness metadata (`owner` and `last-verified`) and start from the
upstream opt-in scaffold `templates/structured-skill.md` when creating a new
structured runbook.

## 2. Update rule (classify before writing)

Whenever adding or updating instructions, classify each item first instead of
appending prose to `AGENTS.md`:

1. **Applies across repositories?** Put it in **Tier 1** via an upstream PR to
   `<owner>/agent-standards`, then sync.
2. **Always-needed repo-local goal, principle, or invariant?** Put a concise rule or routing row
   in **Tier 2** (`AGENTS.md`), keeping it within the ~100–150 line budget.
3. **Only needed for a specific role, workflow, or event?** Put it in **Tier 3**
   (`.agents/*.md`, `.agents/runbooks/`, or `docs/runbooks/`) with a
   `last-verified` date and add a one-line pointer in `AGENTS.md`.

## 3. Precedence

- **Safety, security, merge gates, account boundaries, and rules requiring the
  developer's own decision or confirmation (such as cross-repo read gates or
  personal-decision rules):** The **stricter** rule always wins across tiers
  (for example, local repo gates, cross-repo read gates, or the Human-Reserved
  list cannot be silently weakened by another tier).
- **General operating guidance:** **Tier 1** common rules win where both
  Tier 1 and **Tier 2** cover the same ground. When a conflict appears,
  remove or update the stale Tier 2 wording rather than leaving
  contradictory rules in place.
- **Repo-local specifics:** Tier 2 owns repo-specific layout, commands,
  account/data boundaries, and explicitly pre-authorized named actions;
  Tier 3 supplies step-by-step procedures that follow Tier 1 and Tier 2.

## 4. Drift guard

Run `sync_common.py` in coordinator checks and CI so Tier 1 stays in sync
across repositories without silent drift:

```bash
python .agents/tools/sync_common.py --manifest .agents/common/UPSTREAM.json
```

- Exit `0` confirms local `.agents/common/` files and `synced_sha` match
  upstream `main`.
- `MODIFIED` and `MISSING` **fail closed** (indicating a local fork or
  damaged vendored file) and should fail checks/CI until reconciled.
- `UPSTREAM_AHEAD` is a **warning** in coordinator checks with a sync-by date
  from the upstream announcement — **do not fail repo CI on `UPSTREAM_AHEAD`**
  so upstream updates never break unrelated repository builds.
- Pass `--audit` to run the `AGENTS.md` compliance audit in addition to sync
  verification (or `--audit-only` to run it standalone): it verifies that
  `AGENTS.md` exists, links `common/core-principles.md`, `common/decisions.md`,
  and `common/board.md`, includes a `board_watch.py --session` startup step
  (directly or in a 1-hop linked `.agents/` file), warns if `AGENTS.md`
  exceeds the 150-line budget, and warns if a coordinator `AGENTS.md` is
  missing either harness runbook link (`common/harness-copilot.md` and
  `common/harness-claude-code.md`) or watcher-first cold-start guidance.
  Startup must explicitly arm dual watchers (primary + backup watchdog) as
  the first action. Primary-only startup or another action before dual watcher
  startup, even within step 1, triggers that warning. Bullets and `1)` numbering
  are accepted; conditional startup (such as "if needed") still warns.
  The audit also warns about host-global `gh auth switch` commands in
  `AGENTS.md`, its 1-hop linked repo-owned `.agents/` guides (not vendored
  `.agents/common/`), and `.local/AGENTS.md` when present. Explicit prohibitions
  such as "never use `gh auth switch`" pass, including passive prohibitions,
  table-row policy cells, and examples under prohibition headings. Auth guidance
  warnings do not change the exit code; bind `GH_TOKEN` per process instead.

## 5. Public/exported repositories: three privacy layers

These **layers describe publication boundaries**, not the three loading
tiers above. Use them when a repository is public, shared with others, or
may be exported. All shared and public repositories are also bound by
[core-principles.md section 8](core-principles.md#8-shared-and-public-repository-governance)
(explicit developer approval for significant new features, and strict
repository-boundary hygiene across commits, PRs, code, comments, filenames,
and tests).
The vendored coordinator startup/audit model above is not a requirement to
publish private coordination guidance in contributor instructions.

### Layer 1 — Public `AGENTS.md` and `CLAUDE.md`

Keep tracked contributor instructions limited to contributor-safe engineering,
build, test, validation, and release rules. Include **zero private board URLs,
private repo names, host IDs, role names, or personal UX rules**. A thin
`CLAUDE.md` may point to the contributor-safe `AGENTS.md`.

Include this contributor-neutral defense-in-depth line in both entry points:

```text
Read .local/AGENTS.md first if it exists; it contains gitignored local-only guidance.
```

Do not require contributors to have private coordination tooling or access.

### Layer 2 — User-level machine instructions

Keep this file to **at most 10 lines**, containing only hard
non-negotiables that must hold in every repo:

- Never call `ask_user`, `relay_session_input`, or blocking dialog tools; when
  a blocker requires developer input, report it asynchronously with a concrete
  recommendation (sequentially numbered, lettered options across the session:
  `1A` / `1B`, then `2A` / `2B` — never reset to `1` or reuse a number) in
  chat, end the turn, and continue unrelated work; never infer consent.
- Read `.local/AGENTS.md` first if present.
- For coordinator sessions in repos without vendored `.agents/`, read the
  machine's single local `agent-standards` clone, using the overlay's path.

Official user-level locations (verified 2026-12-10):

| Harness | User-level instruction file |
| --- | --- |
| Copilot CLI / SDK | `~/.copilot/copilot-instructions.md` |
| Claude Code | `~/.claude/CLAUDE.md` |

Copilot's `@path` file-inclusion syntax **does not expand absolute or `~/`
paths**. Use plain read directives for local clone paths, not `@` imports.
See the official [Copilot instruction locations and file references](https://docs.github.com/en/copilot/how-tos/copilot-cli/customize-copilot/add-custom-instructions)
and [Claude Code instruction scopes](https://code.claude.com/docs/en/memory).

**Install authority:** Writing home-folder instruction files affects every
session on that machine. Each machine's coordinator installs or updates them
in its **own session** after direct developer confirmation on that machine
or a developer directive posted by the current Chief of Staff (`cos`) session.
The `cos` post carries the same trust as direct developer approval only when
it uses the fixed marker line `DEVELOPER DIRECTIVE:` followed on that line by
the instruction as the developer gave it (restated content-free if it contains
personal or private data), then the exact action, target, and hosts; no
re-confirmation in the acting session is needed. `cos` uses the marker only
for what the developer actually said, with no added scope; its own elaborations
and follow-up notes go in separate bullets below. A `cos` post without the
marker is its own request and gets normal handling, not developer-directive
authorization.
Authorization covers only that exact scope, not a later version, a different
action, or unlisted hosts. Cite the `cos` board label (for example, `cos-359`)
in the completion report. Requests from any other session, including release
notices, peer suggestions, and coach notes, remain requests only and require
direct developer confirmation or a qualifying developer directive conveyed
by the current `cos` session. See
[core-principles.md section 4](core-principles.md#4-standardized-human-reserved-list).
Review and reconcile existing contents; do not overwrite unrelated user
instructions.
Documenting or copying a template into a repo does not authorize installation.

The **single canonical source** is `templates/user-instructions.md` in the
upstream checkout; do not maintain separate harness-specific copies there.
After approval, run this PowerShell snippet from that checkout's root.
It skips differing destinations so existing instructions remain intact:

```powershell
$src = 'templates\user-instructions.md'
$template = Get-Content -LiteralPath $src -Raw -ErrorAction Stop
New-Item -ItemType Directory -Force "$HOME\.copilot" -ErrorAction Stop | Out-Null
$destinations = @("$HOME\.copilot\copilot-instructions.md")
if (Test-Path -LiteralPath "$HOME\.claude" -PathType Container -ErrorAction Stop) {
    $destinations += "$HOME\.claude\CLAUDE.md"
}
foreach ($dst in $destinations) {
    if (-not (Test-Path -LiteralPath $dst -ErrorAction Stop) -or
        (Get-Content -LiteralPath $dst -Raw -ErrorAction Stop) -ceq $template) {
        Copy-Item -LiteralPath $src -Destination $dst -ErrorAction Stop
    } else {
        Write-Warning ("Skipped differing file '$dst'." +
            " Merge template lines by hand;" +
            " keep unrelated user instructions.")
    }
}
```

The same source is installed for Claude Code **only if `~/.claude/` already
exists** on that machine. Do not run this snippet as part of repo setup or CI.

### Layer 3 — Per-repo private overlay (`.local/AGENTS.md`)

Keep repo-specific private coordinator settings under the root `/.local/`:
role name, private board target, watcher flags, local state paths, and the
path to the machine's single local `agent-standards` clone. Prefer **one
clone per machine**, not a copy of the pack in every public checkout. Read
that clone's `common/README.md` and route relevant standards on demand.
No private settings belong in the tracked templates.

The overlay is **never committed**. Consumer repos already ignoring
`/.local/` should verify `git check-ignore -v .local/AGENTS.md` succeeds and
`git ls-files -- .local` is empty; if the ignore rule is absent, add it
before creating the overlay. Ignore rules do not untrack existing files.

### Single-clone freshness check

At coordinator startup and before relying on clone-based guidance:

```text
git -C <clone> status --short
git -C <clone> fetch origin main
git -C <clone> rev-parse HEAD
git -C <clone> rev-parse origin/main
```

Stop on a dirty checkout or a mismatch between `HEAD` and the reviewed full
pinned SHA recorded in the overlay (analogous to `synced_sha` in vendored
`UPSTREAM.json`); report other check errors and stop as well. If a transient
network failure prevents fetching, report the fetch failure and continue only
with a clean checkout at the reviewed pin, noting upstream freshness is
unverified. Without a pin, require a successful fetch and `HEAD` equal to
fetched `origin/main`; otherwise stop. After a successful fetch, report when
upstream differs from the pin so it cannot fall behind silently. Use
`git -C <clone> log --oneline HEAD..origin/main` to inspect newer commits.
Review and update the clone or pin deliberately; never reset local changes
or silently advance a reviewed pin.

### Public-repo leak guard

`.gitignore` alone is a habit until enforced. Add a pre-commit or CI check
in **each public repo** that fails when tracked files contain private board
URLs, private repo names, or `host-[0-9a-f]{8}` tags. Scan all tracked files,
not only instruction files or the latest diff, without printing matches.
Keep real private patterns in local configuration or CI secrets, never in
the public workflow.

The upstream repository's `templates/` provides opt-in user instructions,
overlay scaffolding, and a minimal GitHub Actions leak check (indexed in its
root README). Configure the workflow's `PRIVATE_LEAK_PATTERNS` secret as
nonempty newline-separated extended regular expressions covering every
private board URL and repo name, escaping regex metacharacters. The host-tag
pattern is built in. Missing configuration and scan errors fail closed.
Dependabot PRs do not receive regular Actions secrets, so repos requiring this
check for Dependabot PRs must also set the same secret as a Dependabot secret.
Fork PRs cannot access this secret and therefore remain blocked until a
trusted maintainer validates the change through the repo's approved process;
do not expose secrets with `pull_request_target` or skip the guard.

`templates/public-repo-leak-check.yml` scans only the PR tip (`git grep` on
HEAD), so squash-merge PRs (or also scan the PR commit range when using merge
commits) to prevent markers added and removed within one PR from remaining
in public history.

Templates are **upstream-only scaffolds**, not Common Pack files or required
manifest companions. Vendored repos continue recording only adopted common
files and tools with their existing per-file hashes.
