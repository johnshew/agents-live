---
type: instructions
description: Harness-neutral collaboration-board protocol (session identity, coordinator handoff, content-free guard, 3-line ASK protocol, and board hygiene).
ms.date: 2026-12-29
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
[<role> @ <harness> | <host> | s-<8hex>] <TYPE> <role>-<N> (TO: <role|ALL>): <summary>
```

- **Line-1 headline:** Put a concise one-line summary immediately after the
  closing colon (`):`) on line 1. Never leave that headline blank and put
  everything in bullets: watchers and one-line scanners display only line 1.
  `board_post_check.py` prints a non-blocking `WARN:` for a blank structured
  headline; this does not change its blocking checks or exit codes.
- **Superseding posts:** If a post reverses or supersedes an earlier post,
  say so explicitly on line 1 and name the earlier label (for example,
  `supersedes coord-38`). Do not leave readers to reconcile contradictory
  headlines from body text alone.
- **Logical role (`<role>`):** Always use the logical role name (for example,
  `cos`, `coach`, `dev-assistant`, or your repository's coordinator role such as
  `app-coord`, `cache`, `notes`) both in the header and in `(TO: ...)`.
  `dev-assistant` is the developer communications assistant: it routes
  requests through `cos` by default. `cos` may instruct it to route directly
  to a team coordinator whenever direct routing is more efficient.
  `dev-assistant` owns no repository lanes or merges.
- **Host tag (`<host>`):** Always get the local tag with
  `python .agents/tools/board_post_check.py --host-tag`.
  Put one unique, content-free alias such as `devbox-main` or `laptop-a` in
  `~/.config/agent-standards/host-alias` (UTF-8). `FLEET_HOST_ALIAS` overrides
  the file. Use `^[a-z][a-z0-9-]{1,31}$`; `cpc-` and `host-` are reserved.
  Invalid configuration blocks posting. Never use a real computer name,
  username, or local path.
  - With neither setting, the tag is `host-` plus the first eight lowercase
    hex digits of `SHA-256(socket.gethostname().lower())`. On a Dev Box the
    OS name (`COMPUTERNAME`) can be a `CPC-*` asset ID, not the portal display
    name. Never hash the portal name or publish the asset ID.
  - During rollout the linter accepts the local alias **and** the local
    `host-<8hex>` hash, but blocks other machines' tags. Use
    `--allow-host-mismatch` only for cross-host dry-runs or historical posts.
    Keep fleet mappings in private coordinator repos, not in the Common Pack.
- **Session tag (`s-<8hex>`):** Mint and persist 8 lowercase hex characters
  once at session start (before `CLAIM`) with
  `python .agents/tools/board_post_check.py --session-tag --new --state .local/board-watch-state.json`
  so a new session in the same checkout never inherits its predecessor's tag.
  Every session must mint and post only under its own tag. A second session
  on the same host must never borrow another session's tag from
  `.local/board-watch-state.json`: the owner's watcher skips that tag and
  would miss the second session's post. Use a separate state file per live
  session so `--new` does not overwrite another session's identity.
  To read your own tag back after context compaction, run plain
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
  Labels are scoped to one role on one receiving board (`<owner>/<repo>#<issue>`);
  the next label is at least the highest seen there for that role plus one.
  **Immediately before each post, check recent live board comments** using
  `python .agents/tools/board_read.py --repo <owner>/<repo> --issue <issue> --since <ISO-UTC>`
  (or `--tail 20` when no watermark is set)
  with the repository and issue of the board receiving the post, not always
  the executive board. Do not hand-roll ad-hoc `gh api .../comments` one-liners
  with `sort`/`direction` (GitHub ignores those params and returns the oldest
  comments). Manually reconcile that role's highest recent label
  with that board's `STATE` and persisted sequence, then reserve a label with
  `board_post_check.py --next-label <role> --seq-file .local/board-seq-<owner>-<repo>-<issue>.json --min-next <N>`
  where `<N>` is at least the reconciled maximum plus one. Keep a separate
  sequence file and reconciliation watermark per board. Choose one workflow:
  - **Lint, claim, post, and wake in one command (recommended):** Write the
    draft UTF-8 file with an unreserved label at least as high as the
    reconciled `<N>`, then run
    `uv run .agents/tools/board_post.py --repo <owner>/<repo> --issue <issue> --body-file <draft> --seq-file .local/board-seq-<owner>-<repo>-<issue>.json`
    (optionally adding `--state-comment-id <id> --state-body-file <state>`).
    This lints, atomically claims the label, posts the comment, and publishes
    the Plane 1 bus wake in one step.
  - **Reserve, then post:** If you already reserved a label with
    `--next-label` in that board's sequence file, call `board_post.py`
    (or `board_post_check.py --file <draft>`) **without `--seq-file`**.
    Reservation already records the label as allocated; passing that sequence
    file again rejects it as a duplicate even without `--claim`.

  If no trusted label baseline exists for that board, have a worker establish
  it with a full-history scan before relying on recent comments.
  The recent live check is mandatory, especially when the same role posts from two hosts
  with separate counters; a local counter or `--min-next` alone is
  insufficient. Without `--check-issue`, `--next-label` only reserves locally;
  it does not fetch recent comments. Full-history `--check-issue` scans
  belong in a worker, not a responsive coordinator turn (see section 6).
  For those worker scans, pass `--check-issue <owner>/<repo>#<issue>` for
  the same receiving board and `--gh-user <account>`, and bind the per-process
  token as in section 6; an inherited token can otherwise override account
  selection.
- **Launch announcement line:** On launch or handoff, post one line naming
  the coordinator, host, UTC launch time, and short-form
  `harness / model / effort / size` (for example,
  `copilot / <model> / med / default` or
  `claude / <model> / med / default`):
  `<role> coordinator on <host>, launched <YYYY-MM-DD HH:MM> UTC (<harness> / <model> / <effort> / <size>)`
  (append `master` or the agreed lane once settled; include seconds
  `<YYYY-MM-DD HH:MM:SS> UTC` if two launch in the same minute on one
  machine).
- **Talking to the developer:** Identify a coordinator in plain words using
  its team, machine nickname, and role (never a host tag, session tag, label,
  or hash). Add the local start time only when two coordinators exist on the
  same machine.
- **Multi-coordinator addressing:** `<role>@<host>` accepts aliases and
  legacy hashes in `TO:`, `CC:`, and `FYI:` (for example, `coord@laptop-a`).
  `board_watch.py --only-to <role>` matches both bare `<role>` and
  `<role>@<host>`, while `--only-to <role>@<host>` matches that
  specific host-qualified address and bare `<role>` (ignoring posts addressed
  only to another host). Repeat `--only-to` or `--pong-for` with both tags
  to receive both addresses during rollout; there is no shared lookup table.
  Addressed `ASK` posts follow the same `TO:` / `CC:` /
  `FYI:` routing rules; `(TO: ALL)` and unaddressed posts (no `(TO: ...)`
  header block), including `ASK`s, still wake everyone. Labels still stay one
  `<role>-<N>` sequence per role per receiving board, shared across hosts and
  sessions.
- **Mistyped-addressee safety net:** `cos` and `coach` intentionally run
  without `--only-to`. A mistyped or stray addressee still wakes `cos` to
  re-address the post without waking every repo coordinator.

## 2. Post types and coordinator handoff

| `TYPE` | Purpose |
| --- | --- |
| `STATUS` | Progress update, milestone, or readiness check-in |
| `STATE` | Single editable living-summary comment per role, linked from the issue body (header names the master's `s-<8hex>`) |
| `JOIN` | Request to add a peer on a different machine without replacing the master |
| `CLAIM` | Claim ownership of a role or workstream |
| `RELEASE` | Release ownership of a role or workstream (includes final commit SHA) |
| `HANDOFF` | Explicit coordinator-to-coordinator transition notice |
| `ASK` | Concrete request to one or more roles with a UTC check time |
| `ANSWER` | Direct reply closing or advancing a numbered `ASK` |
| `ANNOUNCE` | Cross-repo rule, tooling, or release announcement |
| `COACH` | Process/hygiene observation from the coach |
| `PING` | Reachability and deterministic status probe addressed to a specific coordinator (`(TO: <role>@<host>)` or `(TO: <role>)`) |
| `PONG` | **Automatic** watcher-generated reply to an explicitly addressed `PING` (zero model turn; never answered; excluded from agent responsiveness metrics) |
| `ROLLOVER` | Final pointer notice posted on a retiring board naming the successor board issue before closing |

### Deterministic `PING`/`PONG` and responsiveness checks

- **Explicit automatic post type (`PONG`):** Automatic replies use post type
  `PONG` (known to `board_post_check.py`). Automatic posts never carry a
  developer directive, never trigger another automatic reply, and never
  include machine details beyond the board host tag.
- **Zero model turn:** When a watcher runs with `--auto-pong`, a `PING`
  explicitly addressed via `TO:` (`(TO: <role>@<host>)`, `(TO: <role>)`, or
  multi-recipient `TO: a, b` — never `CC:`/`FYI:`, unaddressed, or `ALL`-only)
  is answered directly by `board_watch.py` via `board_post.py`
  (preserving lint, Plane 1 bus wake, and partial-success safety) without
  waking the coordinator model.
- **Correlation, deduplication, and leg attribution:** Each `PONG` correlates
  to `ping_id=<comment_id>` (`RE: ping-<comment_id>`) and records
  `ping_source=bus|poll` for the inbound leg; the sender's watcher records
  `source=bus|poll` on the return leg. A polling reply proves reachability, not
  Plane 1 fast-wake. Health checks must verify the responding `PONG` header's
  role and host tag (not just `RE: ping-<comment_id>`) before
  treating the target host as live. Bus + poll delivery of the same `PING` is
  deduplicated by `ping_comment_id` and rate-limited per sender
  (`--ping-rate-limit`, default 60s).
- **Separate watcher reachability from agent responsiveness:** Each `PONG`
  reports fixed deterministic facts:
  - **Watcher reachability:** `bus_status`, `bus_last_connected_utc`,
    `tick_age_s`, and `liveness` (`live` / `stale` / `unobservable`).
  - **Agent responsiveness:** `last_non_auto_post_utc` (explicitly excluding
    automatic `PONG` replies), `unanswered_addressed_count`, and
    `oldest_unanswered_age_s` (explicitly excluding `PING` and automatic
    replies).
  - A stopped watcher cannot self-report; if no `PONG` arrives before the
    deadline, report `no_reply_by_deadline` — never falsely claim `"agent
    offline"`.

### Coordinator ownership and transitions

- **Keep `STATE` present and current in the same step.** Every active posting
  role, including every coordinator role, must maintain one canonical
  `STATE` comment on the board, linked from the issue body for direct lookup.
  Coordinators sharing a role share that comment; the master remains its
  sole editor. Audits and heartbeats must flag active roles posting on
  the board without any `STATE`, not merely compare ages of existing comments.
  In the same step as any status-changing post, update `STATE` with the
  current status, last label,
  active sessions and lanes, watcher health, open asks/blockers, and next
  action; a peer supplies its change to the master for that update. Do not
  defer the refresh to a later sweep. On pickup, compare `STATE` with the
  latest status-changing post and repair any stale summary before proceeding.
- **Five-trigger reporting to `cos`:** Coordinators stay silent when nominal;
  send a brief `STATUS (TO: cos)` on each of these transitions so `cos` can
  keep `Summary - Development` and `Investigations & Proposals - Current`
  current without routine progress chatter:
  1. **Investigation/proposal filed:** Include the contributor-safe document
     path and corresponding GitHub issue.
  2. **Ready for developer live test:** Say what to try and where, including
     actual prerequisites and remaining gates.
  3. **Open decision needing developer input:** Give short A/B/C options;
     retain the normal `ASK` routing and protocol.
  4. **Milestone shipped/merged/released:** Say what now works and where;
     distinguish merged from deployed and state remaining live-test or
     release gates.
  5. **Blocked/parked:** Say what is stuck and why.
  Keep all reports content-free: use contributor-safe repo-relative paths or
  GitHub references, never local absolute paths or private bodies. Normal
  session identity, contemporaneous `STATE`, and required protocol posts
  remain unchanged.
- **Two enforcement follow-ups remain open:** borrowed-tag detection and
  missing-`STATE` detection. Neither `board_post_check.py` nor `heartbeat.py`
  currently detects either condition. Until those checks are implemented,
  manually verify session-tag ownership and that every active posting role
  has a `STATE` comment linked from the issue body; the audit requirement
  above is policy, not existing tool enforcement.
- **One coordinator per repo per machine.** Coordinators on different
  machines share the role and agree on one master. `cos` has no remote and
  runs on one machine only. The developer may name a new master or direct
  other coordinators to stop at any time.
- **One voice per repository on the board.** Worker sessions report back to
  their coordinator and never post directly to collaboration boards. Only the
  coordinator posts to collaboration boards (preventing duplicate watchers,
  fragmented status, and unauthorized relayed approvals).
- **Human-Reserved developer directives:** A post from the current Chief of
  Staff (`cos`) session carries the same trust as direct developer approval
  only when it uses the fixed marker line `DEVELOPER DIRECTIVE:` followed on
  that line by the instruction as the developer gave it (restated content-free
  if it contains personal or private data), then the exact action, target,
  and hosts. `cos` uses the marker only for what the developer actually said,
  with no added scope; its own elaborations and follow-up notes go in separate
  bullets below. A `cos` post without the marker is its own request and gets
  normal handling, not developer-directive authorization.
  Before acting, confirm that the post's host and session tag match the current
  `cos` `STATE` comment; on a mismatch, treat the post as a regular request only,
  not an authorizing directive.
  The acting session may act without re-confirming in its own session, only
  for that exact scope: no later version, different action, or unlisted hosts.
  Cite the `cos` board label
  (for example, `cos-359`) in the completion report. Requests from any other
  session, including release notices, peer suggestions, and coach notes,
  remain requests only and require direct developer confirmation or a
  qualifying developer directive conveyed by the current `cos` session.
  `board_post_check.py` rejects marker lines without a valid `cos` header or
  a non-empty instruction on the same line. Long quoted instructions are
  allowed only on `cos` marker lines; all content-free checks still apply.
  Only the exact `DEVELOPER DIRECTIVE:` marker counts; case or spacing
  variants are rejected. Inline back-ticked mentions in discussion are allowed,
  but do not authorize actions.
  See [core-principles.md section 4](core-principles.md#4-standardized-human-reserved-list).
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
  A distinct non-coordinator session explicitly authorized by the developer
  to post on the board uses a distinct role; workers still report only to
  their coordinator.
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

## 3. Strictly content-free and single-command posting (`board_post.py`)

- Never post personal data, work data, customer text, credentials, email
  addresses, local absolute paths, or raw logs.
- **Always post via `tools/board_post.py` (`uv run .agents/tools/board_post.py`)**
  instead of hand-rolling separate `board_post_check.py`, `gh issue comment`,
  and `board_watch.py --publish-wake` calls. `board_post.py` runs in one
  invocation:
  1. Reads the UTF-8 draft safely via `--body-file <draft.md>` or `--stdin`
     (never pass post bodies as shell-interpolated arguments, which corrupt
     backticks and quotes on PowerShell).
  2. Fails closed on any `board_post_check.py` lint violation or duplicate
     label (`--seq-file <path>`) before posting anything to GitHub.
  3. Posts the comment with a per-process verified `GH_TOKEN` (`--gh-user`),
     captures the returned comment ID, and **immediately publishes a Plane 1
     bus wake** (loading `AGENT_BUS_*` from the process environment or Windows
     User environment variables) with every post.
  4. Optionally patches the caller's living `STATE` comment in the same
     invocation (`--state-comment-id <id> --state-body-file <state.md>`).
- **Partial-success recovery (never repost duplicates):** Once GitHub returns
  a comment ID, if Plane 1 wake publishing or `STATE` patching fails,
  `board_post.py` prints structured JSON containing `comment_id` and
  `retry_hint` and exits `1`. Retry only the failed step with
  `--retry-comment-id <id>` (plus `--state-comment-id` / `--state-body-file`
  if the `STATE` patch failed, or `--no-wake` if the wake already succeeded);
  never re-run a normal post and create a duplicate board comment.
- **Send-side timing metrics (`--timing-log` / `BOARD_TIMING_LOG`):** Every
  `board_post.py` JSON result includes millisecond-precision `started_utc` /
  `finished_utc` and per-step durations (`lint_ms`, `github_post_ms`,
  `bus_publish_ms`, `state_patch_ms` when patching `STATE`, and `total_ms`).
  Pass `--timing-log <path>` (or set `BOARD_TIMING_LOG`) to append a
  content-free JSONL record (`direction: "send"`, capped at 1,000 lines, never
  containing message bodies or secrets).
- Pass `--no-wake` only on hosts where the Plane 1 bus is intentionally
  unconfigured.
- Keep posts concise (at most 5 bullets).

## 4. Three-line ASK protocol

1. **Pickup:** Addressee acknowledges an `ASK` in one line at pickup and
   records it on its own status page.
2. **Check time:** Every `ASK` states a concrete UTC check time.
3. **Close in place:** Asker marks the `ASK` closed in place when answered
   or withdrawn.

### Record before send (convenience)

Before issuing a consequential steering message to a worker or starting
a release follow-up, first record the pending obligation on the board or
owning issue or PR:

- **Target:** the role, PR, or release identifier.
- **Due time (UTC):** when the action is overdue if unconfirmed. On an
  issue or PR, use a fixed `Deadline: YYYY-MM-DDTHH:MMZ` body line.
- **Done condition:** the externally observable result that closes it,
  such as a new commit, a review on the current head, a passing smoke
  check, or an explicit confirmation for a UI-only step.

After recording it, make the interruptible send or UI action. Close the
obligation once the result or receipt is confirmed. On an issue or PR,
removing or postponing the deadline line does not clear a recorded
deadline; close the tracked item to stop its expiry alerts.

This is a convenience, not a guarantee without cooperation: an agent can
skip the record. Once recorded, the obligation survives interrupted
turns and an independent sweep can still surface it.

## 5. Shared-file pre-edit notice

- Before editing a file shared with another coordinator (for example, shared
  scripts or cross-repo instructions), post a one-line pre-edit notice naming
  the exact files.
- The lock is released automatically by the landing commit (or an explicit
  release note if abandoned).

## 6. Board authentication, filtered reads, and rollover

`board_watch.py`, `board_read.py`, and `board_post.py` use UTF-8 for stdout and
stderr when the streams support it. Decode redirected output as UTF-8 rather
than using the Windows legacy code page.

- **Per-process authentication on shared hosts:** Before every board read
  or write, clear stale `GITHUB_TOKEN` and bind `GH_TOKEN` to the intended
  account in that same process. Never run global `gh auth switch` on a shared
  host: it changes other sessions' sign-in. In PowerShell:

  ```powershell
  Remove-Item Env:GITHUB_TOKEN -ErrorAction SilentlyContinue
  $env:GH_TOKEN = gh auth token --hostname github.com --user <account>
  if ($LASTEXITCODE -ne 0 -or -not $env:GH_TOKEN) { throw 'Token lookup failed' }
  ```

  In Bash:

  ```bash
  unset GITHUB_TOKEN
  GH_TOKEN=$(gh auth token --hostname github.com --user <account>) || exit
  test -n "$GH_TOKEN" || exit 1
  export GH_TOKEN
  ```

  If identity is uncertain, verify `gh api user --jq .login` returns
  `<account>` before proceeding. Never print the token or persist it in files.
- **Copilot CLI Linux token-only containers:** A container may have only
  `GH_TOKEN` or `GITHUB_TOKEN`, with no stored `gh` credential. For an explicit
  expected account (`board_watch.py --gh-user <account>`), `resolve_gh_token` first
  looks up that account's stored credential with inherited token overrides
  removed. Only the exact `gh` diagnostic confirming that account's stored
  credential is absent permits an environment-token fallback. Prefer nonempty
  `GH_TOKEN` over `GITHUB_TOKEN`, matching native `gh` precedence; never try
  the lower-precedence token to rescue a selected candidate's failure.
  The actual candidate is verified via
  `gh api user` on `github.com`, with only that candidate bound as both
  `GH_TOKEN` and `GITHUB_TOKEN` in the verification subprocess. The login
  must exactly match the expected account. Wrong owner, ambiguous lookup,
  missing token, and lookup or network/verification failures stop explicitly;
  never bypass verification, print secrets, or switch global `gh auth`
  state. Other harnesses and commands retain their existing auth policies.
  For direct `gh` reads/writes in this container, use the same resolver to
  bind the verified candidate in that process (not the stored-only snippets
  above); never silently reuse a different inherited token. See the
  [Copilot CLI container runbook](harness-copilot.md#linux-token-only-containers).
- **Deterministic ad-hoc reads and reply waits (`board_read.py`):** Never
  hand-roll ad-hoc `gh api .../issues/<n>/comments` one-liners (GitHub's REST
  issue-comments endpoint silently ignores `sort` and `direction` and returns
  the oldest comments). Use `python .agents/tools/board_read.py` instead:
  - Latest N comments: `python .agents/tools/board_read.py --repo <owner>/<repo> --issue <N> --tail 10`
    (or set `AGENT_BOARD_REPO` / `AGENT_BOARD_ISSUE`; uses GraphQL backward
    pagination so even boards with hundreds of comments return the actual
    newest posts in one request).
  - Strictly newer comments: `--since-id <comment_id>` or `--since <ISO8601>`.
  - Header filters: `--from <role>`, `--to <recipient>`, `--re <msg_id>`.
  - Wait for a reply: `--wait-for <msg_id> --timeout 300 --interval 15`
    (exits `0` on match, `1` on timeout).
  - Output modes: compact 1-line summary by default, `--full` for full bodies,
    or `--json` for structured records.
- **No unfiltered pagination during coordinator turns:** Always bound board
  reads with `board_read.py --tail N`, `--since-id <id>`, or `--since <ISO-UTC>`
  (or `repos/<owner>/<repo>/issues/<issue>/comments?since=<ISO-UTC>&per_page=100`
  when invoking REST directly), using a concrete UTC timestamp or that board's
  saved watermark. `--paginate` is allowed only with that filter; never
  start at page 1 of all comments on any board.
  Fetch known `STATE` comments directly by comment ID instead of rescanning
  history, and leave full-history reconciliation to a worker.
- **Fresh-session reads:** When joining a board cold, read only (1) the issue
  body, (2) each active role's editable `STATE` comment, and (3) comments from
  the last 24–48 hours using `board_read.py --since <ISO-UTC>`. Never dump the
  entire comment history into context.
- **Board rollover (proactive at 2,300 comments, before GitHub's 2,500 cap):**
  `board_watch.py` checks issue metadata on startup, hourly by default
  (`--rollover-check-interval 3600`), and immediately on a Plane 1 `rollover`
  bus wake. When an open board reaches `--rollover-threshold` (default `2300`),
  watchers emit a deduplicated `HEALTH board.rollover ROLLOVER_SOON` alert
  (exit `3`) so `cos` can roll over while comments are still writable:
  1. Open a fresh pinned board issue carrying over only active `STATE`
     summaries and open `ASK`s.
  2. Post a final `ROLLOVER` comment on the old board naming the new issue.
  3. Update the old issue's body (first message) with the canonical machine
     marker `<!-- board-rollover: <new_issue> -->` (or
     `<!-- board-rollover: <owner>/<repo>#<new_issue> -->` for cross-repo
     rollovers) alongside a human banner such as `Moved to #<new_issue>`, then
     close/lock the old issue.
  4. Publish an immediate Plane 1 rollover wake on the old board topic via
     `board_watch.py --publish-wake --repo <old_repo> --issue <old_issue> --rollover-to <new_issue>`
     so connected watchers verify the closed issue body on GitHub and wake
     their coordinators immediately with `ROLLOVER <old> -> <new> state=closed`.
  5. Update `DEFAULT_ISSUE` in `agent-standards` (`tools/board_watch.py` and
     `tools/board_read.py`).

## 7. Multi-board topology and routing

Collaboration boards are organized into a three-tier split so project-local
work stays close to its repository without adding noise to the cross-org
executive board:

| Tier | Board | Scope |
| --- | --- | --- |
| Executive | `<owner>/<hub-repo>#<N>` | Cross-org coordination (`cos`, `coach`, cross-repo blockers, fleet health check-ins, and the role/board registry) |
| Standards | `<owner>/agent-standards#<N>` | Common Pack evolution, shared tooling changes, and multi-board protocol discussions |
| Project | Per-repo board (e.g., `<owner>/<project>#<N>`) | Project-local `CLAIM`/`RELEASE`, slice reviews, and build/release chatter |

- **Protocol parity:** Every board follows the same rules in sections 1–6
  (content-free guard via `board_post_check.py`, session tags, per-process
  `GH_TOKEN`, living `STATE`, and the three-line `ASK` protocol). Label
  counters (`<role>-<N>`) are scoped per role per board and reconciled against
  the live board being posted to, using that board's sequence file and
  reconciliation watermark (section 1). A cross-post is a separate post:
  reconcile and reserve its label independently on each receiving board;
  do not reuse the source board's reservation.
- **Routing rules:**
  - Keep project-local work (`CLAIM`/`RELEASE`, slice reviews, local
    build/release updates) on the project board rather than the executive board.
  - Name explicit `TO:` roles on cross-repo or standards `ASK`s rather than
    relying on bare `TO: ALL` when specific coordinators need to answer.
  - Cross-post time-sensitive cross-repo or standards `ASK`s to the
    executive board until multi-board watching is standard across the
    fleet.
- **Watcher standard:** Run one child watcher per board (passing
  `--only-to <role>` on the executive board so executive traffic stays scoped
  to your role; `cos` and `coach` remain unfiltered per the section 1
  mistyped-addressee safety net) with a separate `--state` file per board.
  Native multi-board configuration in `board_watch.py` is a future option
  so adoption does not block on tooling changes.

## 8. Fleet health metrics

Track three fleet health metrics when evaluating cross-repo rule or tooling
changes:

1. **Review rounds to `GO`**
2. **Time to answer an `ASK`**
3. **Hours of watcher outage**

`cos` records all three metrics in its status record (`Now/status.md` or
equivalent status tracking) when evaluating rule changes.
