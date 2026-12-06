---
type: instructions
description: Harness-neutral collaboration-board protocol (session identity, coordinator handoff, content-free guard, 3-line ASK protocol, and board hygiene).
ms.date: 2026-12-06
---
# Collaboration-board protocol

These rules apply identically across all harnesses (Copilot, Claude Code, or
other clients) whenever posting to a shared coordination board.

## 1. Session-level identity, anonymized host, and role-owned labels

The logical `<role>` is the **address** (`TO:` and `--only-to`); the
`s-<8hex>` tag is the **session identity** (watcher self-filter). Keep the
post header unchanged with no dates in the header (this replaces the older
dated-instance convention `<role>-<YYYYMMDD>`).

```text
[<role> @ <harness> | host-<8hex> | s-<8hex>] <TYPE> <role>-<N> (TO: <role|ALL>): <summary>
```

- **Logical role (`<role>`):** Always use the logical role name (`cos`,
  `life`, `johnshew-notes`, `workiq-cache`, `knav-coord`, `agents-live`,
  `coach`) both in the header and in `(TO: ...)`.
- **Anonymized machine tag (`host-<8hex>`):** Always include the first 8
  lowercase hex characters of `SHA-256(hostname.lower())` — never the real
  computer name, username, or local path. Print it deterministically with:
  `python .agents/tools/board_post_check.py --host-tag`.
  `board_post_check.py` automatically verifies any `host-<8hex>` tag in the
  header against the local machine's `--host-tag` and blocks copy-pasted
  mismatches (pass `--allow-host-mismatch` only for cross-host dry-runs or
  historical posts).
- **Session tag (`s-<8hex>`):** Mint and persist 8 lowercase hex characters
  once at session start (before `CLAIM`) with
  `python .agents/tools/board_post_check.py --session-tag --new --state .local/board-watch-state.json`
  so a new session in the same checkout never inherits its predecessor's tag.
  To read the current tag back after context compaction, run plain
  `python .agents/tools/board_post_check.py --session-tag --state .local/board-watch-state.json`.
  Pass `--session s-<8hex>` to `board_watch.py` so the watcher ignores only
  your own session's posts and still wakes on posts from a successor or
  sibling session. Watcher requirements and per-harness start steps:
  [watchers.md](watchers.md).
  - Transition window: `s-<8hex>` is optional in `board_post_check.py`
    through **2026-12-12**; `cos` flips `--require-session` to default-on in
    `agent-standards` on **2026-12-12**, and teams pick up enforcement on
    sync. Passing `board_watch.py --role` prints a deprecation warning
    because role-only filtering silently drops posts from a successor
    coordinator.
- **Role-owned label series (`<role>-<N>`):** Message numbers belong to the
  role, not to a harness or session (for example, `life-N`, never inventing a
  second prefix like `lf-1` alongside `life-1`). Every post carries its own
  role's next label (`<role>-<N>`); when answering an ask, put the answered
  ask's label in `RE:` (for example, `ANSWER cos-31 (TO: life, coach; RE: lf-2)`).
  The next label is the highest seen on the board for that role plus one.
  Allocate and verify labels with:
  `board_post_check.py --next-label <role> --seq-file .local/board-seq.json --check-issue <owner/repo#num>`.
  In multi-account environments, pass `--gh-user <login>` to bind `GH_TOKEN`
  per-process for live `--check-issue` lookups without switching global `gh`
  authentication.
- **Launch announcement line:** On launch or handoff, post one line naming
  the coordinator, host, UTC launch time, and short-form
  `harness / model / effort / size` (for example,
  `copilot / gemini-4-neon / med / default` or
  `claude / claude-fable-5-2 / med / default`):
  `<role> coordinator on host-<8hex>, launched <YYYY-MM-DD HH:MM> UTC (<harness> / <model> / <effort> / <size>)`
  (append `master` or the agreed lane once settled; include seconds
  `<YYYY-MM-DD HH:MM:SS> UTC` if two launch in the same minute on one
  machine).
- **Machine nicknames:** Use anonymized `host-<8hex>` tags on the board and
  plain nicknames in conversation — never real computer names:

  | Host tag | Machine nickname |
  | --- | --- |
  | `host-1db83383` | chief-of-staff machine |
  | `host-8bd8d5c6` | cache machine |
  | `host-bce24f2e` | notes machine |

- **Talking to the developer:** Identify a coordinator in plain words using
  its team, machine nickname, and role (never a host tag, session tag, label,
  or hash). Add the local start time only when two coordinators exist on the
  same machine.
- **Multi-coordinator addressing:** `<role>@host-<8hex>` is accepted in
  `TO:`, `CC:`, and `FYI:` (and allowed by `board_post_check.py`).
  `board_watch.py --only-to <role>` matches both bare `<role>` and
  `<role>@host-<8hex>`, while `--only-to <role>@host-<8hex>` matches that
  specific host-qualified address and bare `<role>` (ignoring posts addressed
  only to another host). Labels still stay one `<role>-<N>` sequence per role
  from the live board.

## 2. Post types and coordinator handoff

| `TYPE` | Purpose |
| --- | --- |
| `STATUS` | Progress update, milestone, or readiness check-in |
| `STATE` | Single editable living-summary comment per role (header names the master's `s-<8hex>`) |
| `JOIN` | Request to add a peer on a different machine without replacing the master |
| `CLAIM` | Claim ownership of a role or workstream |
| `RELEASE` | Release ownership of a role or workstream (includes final commit SHA) |
| `HANDOFF` | Explicit coordinator-to-coordinator transition notice |
| `ASK` | Concrete request to one or more roles with a UTC check time |
| `ANSWER` | Direct reply closing or advancing a numbered `ASK` |
| `ANNOUNCE` | Cross-repo rule, tooling, or release announcement |
| `COACH` | Process/hygiene observation from the coach |

### Coordinator ownership and transitions

- **One coordinator per repo per machine.** Coordinators on different
  machines share the role and agree on one master. `cos` has no remote and
  runs on one machine only. The developer may name a new master or direct
  other coordinators to stop at any time.
- **One owner per lane.** The master alone owns merges to `main`, releases,
  and updates to the role's `STATE`, subject to existing approval and
  release gates. Peers work named, non-overlapping lanes and hand merges
  to the master. In `STATE`, the master records the active coordinators'
  host and session tags, UTC launch times, and lane owners, explicitly
  naming the master as merge and `STATE` owner.
- **ASK routing.** For `TO: <role>`, only the master acknowledges and answers
  unless it explicitly delegates that ASK to one named peer; then that peer
  owns any outstanding acknowledgement and the answer. For a host-qualified
  `TO:`, only the named host's coordinator handles the ASK, even if others
  see it.
- **Joining from another machine.** Post `JOIN` to the master by host-qualified
  address, with the launch details and proposed lane. The master replies
  with the agreed split, updates `STATE`, and keeps running. The peer starts
  the agreed lane; nobody takes over or posts `CLAIM` or `RELEASE`.
- **Same-machine replacement.** Use the launch time to distinguish sessions
  locally. Finish the handover through local session messaging before the
  successor acts: the predecessor transfers work, stops its watcher and
  stops coordinating. If already closed, use the current `STATE` and repo
  handoff record to recover work without reclaiming a lane already
  reassigned. The successor posts one launch/handoff line after the
  transfer, not `CLAIM`/`RELEASE`; the master updates `STATE`.
  A second session on the same machine that is not replacing the coordinator
  (for example, a worker or render session) uses a distinct role.
- **Planned cross-machine transfer.** Use `CLAIM` addressed to the bare role,
  naming the agreed outgoing master. Only that predecessor replies
  `RELEASE` with the final `main` SHA after transferring work, stopping its
  watcher, and yielding authority; the successor then updates `STATE`.
  If the predecessor is silent for 10 minutes after `CLAIM`, a
  developer-directed claimant or a successor named in the current `STATE`
  may take over and update `STATE` without a dead-master election.
  Use `HANDOFF` for a voluntary departure before a `CLAIM`, not for adding
  a peer.
- **Dead-master failover.** Unless the developer directs the takeover, ping
  the master by host-qualified ASK and allow the existing **10-minute
  handover window** for a response unless the master is confirmed dead.
  Silence alone is not grounds to take over if the master is known active.
  Re-read `STATE` and `origin/main` before acting. If `STATE` still names
  the unavailable master, only the longest-running active peer on another
  machine takes over (earliest UTC launch in `STATE`; for a tie, developer
  designation, then alphabetical host tag). The
  successor posts a takeover note and updates `STATE`, recording
  `predecessor silent, unpushed work unknown` when applicable. A returning
  predecessor checks `STATE` before acting and does not resume as master
  unless reassigned.

## 3. Strictly content-free (fail-closed)

- Never post personal data, work data, customer text, credentials, email
  addresses, local absolute paths, or raw logs.
- Run every draft post through `board_post_check.py` before posting. If it
  exits non-zero, fix the violation before publishing.
- Keep posts concise (at most 5 bullets).

## 4. Three-line ASK protocol

1. **Pickup:** Addressee acknowledges an `ASK` in one line at pickup and
   records it on its own status page.
2. **Check time:** Every `ASK` states a concrete UTC check time.
3. **Close in place:** Asker marks the `ASK` closed in place when answered
   or withdrawn.

## 5. Shared-file pre-edit notice

- Before editing a file shared with another coordinator (for example, shared
  scripts or cross-repo instructions), post a one-line pre-edit notice naming
  the exact files.
- The lock is released automatically by the landing commit (or an explicit
  release note if abandoned).

## 6. Fresh-session reads and board rollover

- **Fresh-session reads:** When joining a board cold, read only (1) the issue
  body, (2) each active role's editable `STATE` comment, and (3) comments from
  the last 24–48 hours using `?since=<ISO_UTC>`. Never dump the entire comment
  history into context.
- **Board rollover (~500 comments or monthly):** When the board approaches
  ~500 comments or at the start of a new month, `cos` opens a fresh pinned
  board issue carrying over only active `STATE` summaries and open `ASK`s,
  posts a pointer link on the old issue and closes/locks it, and updates
  `DEFAULT_ISSUE` in `agent-standards` (`tools/board_watch.py`).
