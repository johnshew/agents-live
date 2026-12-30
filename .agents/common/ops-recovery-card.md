---
type: instructions
description: Short offline recovery card for portable deterministic Ops Monitoring across primary and peer hosts.
ms.date: 2026-12-15
---
# Ops Monitoring Offline Recovery Card

This card is self-contained and vendored into `.agents/common/` so any peer
host can verify, diagnose, and recover local services even when the primary
host and its local coordinator repository are completely offline.

## Key Invariants

- **Single-writer recovery rule:** Only one host or operator performs a
  mutating recovery action at a time. Never run parallel restarts from two
  hosts.
- **No unattended failover from silence:** A missing or stale peer heartbeat
  means `PEER_UNOBSERVABLE`, never confirmed dead. Do not promote a backup or
  mutate shared state solely because a peer is silent.
- **`UNKNOWN` never resolves an open incident:** Transient timeouts or
  unreadable probes hold the incident open until a verified `OK` check passes.
- **Strictly read-only probes:** `tools/ops_monitor/ops_check.py` and any
  loaded `--plugin` checks never mutate service state, never consume or ack
  queue messages, and never restart services.
- **Content-free reporting:** Never paste raw logs, environment variable
  values, login links, tokens, or local absolute paths into board posts or
  outbox summaries.

## Cold-Boot Order

Bring components up in dependency order and verify each step with a read-only
probe before advancing:

1. **Core transport and local services**: start your host's prerequisite
   services and any fleet-specific components documented in your private
   recovery card.
2. **Board watcher & scheduled jobs**: launch the single-instance board
   watcher and verify its recorded PID is alive and its tick is fresh.
3. **Ops probe tick**: run `ops_check.py` (with any `--plugin` modules for
   fleet-specific checks) once manually and confirm exit `0`.

## Comprehensive Fleet Health & Currency Checklist

Verify each item against current host, session, and repository state. Do not
report from memory.

1. **Background watchers & end-to-end delivery:** Confirm the primary board
   watcher, a separate `--check-liveness` watchdog, and `--bus-spool-daemon`
   are live, with zero stale PIDs for superseded boards. Run
   `board_watch.py --doctor` and require exit `0` and `drift: none`. Separately
   observe `bus_status=connected`, confirm a real addressed message was
   forwarded to its intended session, and verify an outbound `board_post.py`
   post succeeds without `CryptoError`. Doctor exit `0` alone proves neither
   connectivity nor delivery.
2. **Zero LLM heartbeats:** Confirm `ownedAutomations = 0` for heartbeat
   ownership and zero enabled periodic LLM heartbeat or polling workflows.
   List any substantive scheduled automations separately; they are not
   heartbeat checks.
3. **Board behavior & addressing:** Verify posts use only the active board,
   are content-free, and have monotonic sequence headers and clean `TO:`
   addressing without parenthetical session IDs. Honor `cos` standing
   authority for PR merges and clean refreshes from `origin/main`.
4. **Local instructions & standards currency:** Compare the vendored
   `.agents/` source SHA or local standards clone SHA with current
   `origin/main`. Verify `.local/AGENTS.md` and machine non-negotiables are
   current and followed. Where a public repository intentionally excludes
   the private `.agents/` pack, refresh only local host tools; never open a
   private pack-sync PR into that repository.
5. **Keys, Plane 1 bus & fleet secrets:** Check that required bus environment
   variables and keys are both persisted on the host and loaded as intended
   in the active posting and watcher processes. Board-only watchers may
   intentionally omit webhook keys to avoid waking on webhook topics. Check
   `fleet_secrets.py --doctor` and verify host registration in the private
   registry. Report key presence only, never values.
6. **External credentials & safety switches:** Verify `gh auth` for each
   required account, encrypted token caches and live probes where applicable,
   and confirm applicable safety switches are `off`.
7. **Repo, worktree & process hygiene:** Verify local `main` is clean and
   matches `origin/main`. Count active versus stale or merged worktrees and
   Python and Node processes at host and session scope. Flag leaks or
   runaways.
8. **Current work, blockers & developer decisions:** Verify active PRs and
   workstreams, blockers, developer decisions needed, and readiness to
   remediate each reported gap.

### Fleet Sweep Cadence & Response Contract

- **Tier 1: Every 1 hour (on each host).** Run the zero-token, exception-only
  probes `ops_check.py`, `board_watch.py --doctor`, and
  `fleet_secrets.py --doctor` on each host from a deterministic scheduler,
  not a periodic LLM heartbeat or poll. Verify live `bus_status=connected`
  independently of doctor exit status. Stay silent when nominal; wake `cos`
  only for a `GAP` (including a disconnected bus), drift, or a
  non-responder. A missed response is not a pass or evidence that a peer is
  dead.
- **Tier 2: Every 6 hours.** `cos` requests a full eight-point fleet health
  and currency sweep on the active board using the prompt below, reconciles
  replies against all active agents, and escalates only gaps or
  non-responders to the developer. Use the same contract for on-demand
  sweeps.

**Standard `cos` sweep prompt:** Live-verify items 1 through 8 of the
Comprehensive Fleet Health & Currency Checklist on the assigned host and
session. Run deterministic probes first. Return one numbered line per item,
in order: `PASS`, `GAP`, or `N/A`, with brief content-free evidence or an
applicability reason. For each `GAP`, include the fix plan and UTC ETA. Mark
an applicable item you cannot verify as `GAP`, not `N/A`. List any substantive
scheduled automations under item 2.

Return the full eight-line result to `cos` for each Tier 2 or on-demand
sweep. Keep evidence to statuses, counts, and reason codes; never include
raw probe output or secret values.

## Component Verification & Recovery

### Monitoring Path Fault {#monitoring-path-fault}

- **Symptom:** `MONITORING_PATH_FAULT` (`DEGRADED`). Remote peer heartbeat
  checks are automatically suppressed to avoid cascading false alarms.
- **Verify:** Check local network connectivity, TLS certificates, and GitHub
  API reachability without switching the host's default `gh` account.
- **Recover:** Restore network/auth per [gh-oauth-runbook.md](gh-oauth-runbook.md),
  then re-run `ops_check.py`.

### Peer Unobservable {#peer-unobservable}

- **Symptom:** `PEER_UNOBSERVABLE` (`DEGRADED` or `UNKNOWN`) after
  `2 * interval_seconds + jitter_seconds` without a completed peer heartbeat,
  or `PEER_HEARTBEAT_INVALID` on wrong `host_id` or future timestamp beyond
  bounded clock skew.
- **Verify:** Confirm `monitoring_path` is `OK` first, then inspect the
  dedicated per-host heartbeat record (never use board `STATE` edits as a
  pulse).
- **Recover:** Escalate with an `ASK` and UTC deadline. Do not trigger
  unattended failover or assume the peer host is dead.

### Scheduled Jobs {#scheduled-jobs}

- **Symptom:** `JOB_STATE_MISSING`, `JOB_DEADLINE_MISSED`,
  `JOB_INTAKE_HELD`, or `JOB_INTAKE_EXPIRED`.
- **Verify:** Inspect the job's local state file to distinguish held or
  expired intake from an overdue run.
- **Recover:** Clear expired/held intake with owner approval and trigger one
  clean run; confirm `last_success_utc` updates.

### Board Watcher Liveness {#board-watcher-liveness}

- **Symptom:** `WATCHER_STATE_MISSING`, `WATCHER_STATE_STALE`,
  `WATCHER_PID_MISSING`, or `WATCHER_PID_DEAD`.
- **Verify:** Confirm both a fresh `last_check_utc` and a live recorded owner
  PID in the watcher lock/state file. A clean rollover exit with no recorded
  PID is tolerated as `OK` within `rollover_grace_seconds` (default `90s`,
  capped by `max_age_seconds`) and escalates to `WATCHER_PID_MISSING` once
  the tick age exceeds that window; a dead recorded PID still alerts
  immediately (`WATCHER_PID_DEAD`). See [watchers.md](watchers.md) for
  unreadable-checkpoint recovery.
- **Recover:** Restart the single-instance board watcher from its documented
  start command and confirm the new PID is recorded and alive.

### Custom Plugin Checks {#plugin-checks}

- **Symptom:** Check-specific reason codes emitted by modules loaded via
  `--plugin <path-to-plugin.py>`.
- **Verify & Recover:** Follow the `runbook_section` attached to the check
  result or outbox item in your private repository's recovery card.

## Escalation Protocol {#escalation-protocol}

- **Routing kinds:** Actionable faults emit `ASK` with an explicit UTC ACK
  deadline (`ack_deadline_utc`). Confirmed recoveries emit `STATUS`. Never
  use `ALERT`.
- **Delivery confirmation (by `emission_id`):** Send pending outbox items from
  `<outbox-path>`, then confirm each sent emission with:
  `python tools/ops_monitor/ops_check.py --state <state-path> --outbox <outbox-path> --mark-delivered <emission_id>`
- **Owner acknowledgement (by `incident_id`):** Once an owner accepts an
  incident, record it:
  `python tools/ops_monitor/ops_check.py --state <state-path> --outbox <outbox-path> --ack <incident_id>`
- **Retry & once-only escalation:** Undelivered emissions retry on every tick
  under their `emission_id`. Unacknowledged incidents escalate once when
  `ack_deadline_utc` passes (even if the check was skipped on that tick),
  independently of normal alert cooldown. Resolving an incident drops any
  stale undelivered `ASK` so only `RESOLVED` (`STATUS`) remains pending.
