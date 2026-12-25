"""Headless coordinator supervisor with durable single-owner lease and epoch fencing.

Implements the 1W Option A fast-path contract:

- Durable single-owner lease and strictly monotonic epoch per ``(host, role)``
  in SQLite (WAL mode, ``BEGIN IMMEDIATE`` transactions) paired with a
  per-role non-blocking exclusive file lock so concurrent starts join
  deterministically without ever launching a concurrent ``session.resume``.
- Stale and wedged worker fencing: before a replacement worker can resume
  the session, the supervisor confirms the prior owner PID is dead or
  terminates only its own verified owned PID (matching its durable process
  start token), bumps the monotonic epoch, and records the fencing event.
  Any stale worker checking its epoch receives :class:`StaleEpochError`.
- Readiness and progress states: ``starting``, ``ready-idle``, ``busy``,
  ``waiting-for-user/auth``, ``degraded``, and ``wedged``, with a cheap
  non-model local heartbeat while idle and a unique harmless
  challenge-token verification on startup and recovery.
- Bounded recovery: configurable heartbeat/wedge threshold, exponential
  backoff with jitter, and a hard cap of 3 failed recovery attempts in
  15 minutes (transitioning to ``degraded`` with one sanitized alert).
  Auth, permission, and untrusted-workspace failures transition immediately
  to ``waiting-for-user/auth`` without restart-looping.
- Secret hygiene: prompts, CLI args, logs, and lease records never store
  raw secrets; error and alert text is scrubbed before persistence.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import random
import re
import socket
import sqlite3
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol

from .. import paths
from .hosts import system

# Readiness and progress states
STATE_STARTING = "starting"
STATE_READY_IDLE = "ready-idle"
STATE_BUSY = "busy"
STATE_WAITING_AUTH = "waiting-for-user/auth"
STATE_DEGRADED = "degraded"
STATE_WEDGED = "wedged"

VALID_STATES = frozenset({
    STATE_STARTING,
    STATE_READY_IDLE,
    STATE_BUSY,
    STATE_WAITING_AUTH,
    STATE_DEGRADED,
    STATE_WEDGED,
})
ACTIVE_HEALTHY_STATES = frozenset({
    STATE_STARTING,
    STATE_READY_IDLE,
    STATE_BUSY,
})

# Default bounded-recovery thresholds
DEFAULT_WEDGE_THRESHOLD_S = 60.0
DEFAULT_MAX_FAILURES = 3
DEFAULT_FAILURE_WINDOW_S = 900.0  # 15 minutes
DEFAULT_BASE_BACKOFF_S = 1.0
DEFAULT_MAX_BACKOFF_S = 30.0
DEFAULT_JITTER_RATIO = 0.25
DEFAULT_TERMINATE_GRACE_S = 5.0
DEFAULT_CHALLENGE_TIMEOUT_S = 60.0

_SANITIZE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
     "[REDACTED_PRIVATE_KEY]"),
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._\-+/=]{8,}"),
     r"\1 [REDACTED]"),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{12,}|github_pat_[A-Za-z0-9_]{12,})"),
     "[REDACTED_GH_TOKEN]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
     "[REDACTED_AWS_KEY]"),
    (re.compile(r"(?i)\b(api[_-]?key|apikey|token|secret|password|passwd|authorization)\s*([:=])\s*(['\"]?)[^\s,'\";]{4,}\3"),
     r"\1\2[REDACTED]"),
)

_AUTH_ERROR_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\bnot logged in\b"),
    re.compile(r"(?i)\blogin required\b"),
    re.compile(r"(?i)\bauthentication required\b"),
    re.compile(r"(?i)\bre-?authenticate\b"),
    re.compile(r"(?i)\bdevice login\b"),
    re.compile(r"(?i)\bunauthorized\b"),
    re.compile(r"(?i)\bhttp\s*401\b|\bstatus\s*401\b|\b401\s+unauthorized\b"),
    re.compile(r"(?i)\bhttp\s*403\b|\bstatus\s*403\b|\b403\s+forbidden\b"),
    re.compile(r"(?i)\bpermission denied\b"),
    re.compile(r"(?i)\baccess denied\b"),
    re.compile(r"(?i)\btoken expired\b|\bcredential[s]?\s+(?:expired|missing|invalid)\b"),
    re.compile(r"(?i)\bkeyring\b.*\b(?:locked|denied|unavailable|failed)\b"),
    re.compile(r"(?i)\buntrusted\b|\btrust this (?:folder|directory|workspace|repo)\b"),
    re.compile(r"(?i)\bconsent required\b|\bwaiting for user\b"),
)


class SupervisorError(RuntimeError):
    """Base error for coordinator supervisor operations."""


class StaleEpochError(SupervisorError):
    """Raised when a worker attempts an operation with a fenced epoch."""


class FenceError(SupervisorError):
    """Raised when a prior owner process cannot be confirmed dead."""


def sanitize_text(text: str, *, max_length: int = 400) -> str:
    """Scrub secret-like material and control characters before persistence."""
    if not text:
        return ""
    cleaned = text
    for pattern, replacement in _SANITIZE_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+", " ", cleaned)
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > max_length:
        cleaned = cleaned[: max_length - 3] + "..."
    return cleaned


def classify_failure(text: str) -> str:
    """Classify a worker failure as ``'auth'`` or ``'transient'``."""
    if not text:
        return "transient"
    for pattern in _AUTH_ERROR_PATTERNS:
        if pattern.search(text):
            return "auth"
    return "transient"


def default_host_id() -> str:
    """Return a stable, sanitized local host identifier."""
    raw = socket.gethostname().strip() or "localhost"
    return re.sub(r"[^A-Za-z0-9._-]+", "-", raw).lower()


def default_state_dir() -> Path:
    """Return the default supervisor state directory outside any repo tree."""
    return paths.state_home() / "supervisor"


def generate_challenge_token() -> str:
    """Generate a unique, harmless verification token containing no secrets."""
    return f"chk-{uuid.uuid4().hex[:12]}"


def build_challenge_prompt(
    *,
    role: str,
    epoch: int,
    session_id: str | None,
    challenge_token: str,
) -> str:
    """Build a harmless startup/recovery verification prompt with no secrets."""
    session_label = session_id if session_id else "new"
    expected = (
        f"OK role={role} epoch={epoch} "
        f"session={session_label} token={challenge_token}"
    )
    return (
        "Coordinator readiness verification. Do not run tools or modify files. "
        f"Reply with this exact single line and nothing else:\n{expected}"
    )


def verify_challenge_response(
    response_text: str,
    *,
    role: str,
    epoch: int,
    session_id: str | None,
    challenge_token: str,
) -> bool:
    """Verify that the worker echoed the exact role, epoch, session, and token."""
    if not response_text or not challenge_token:
        return False
    if challenge_token not in response_text:
        return False
    if f"role={role}" not in response_text:
        return False
    if f"epoch={epoch}" not in response_text:
        return False
    return not (session_id and f"session={session_id}" not in response_text)


def compute_backoff_s(
    attempt_index: int,
    *,
    base_s: float = DEFAULT_BASE_BACKOFF_S,
    max_s: float = DEFAULT_MAX_BACKOFF_S,
    jitter_ratio: float = DEFAULT_JITTER_RATIO,
    rng: random.Random | None = None,
) -> float:
    """Compute bounded exponential backoff with symmetric jitter."""
    if attempt_index <= 0:
        return 0.0
    raw = min(max_s, base_s * (2 ** (attempt_index - 1)))
    if jitter_ratio <= 0.0:
        return raw
    generator = rng or random
    spread = raw * jitter_ratio
    return max(0.0, raw + generator.uniform(-spread, spread))


@dataclass(frozen=True)
class LeaseRecord:
    host: str
    role: str
    owner_pid: int | None
    owner_start_token: str
    epoch: int
    session_id: str
    started_at: float | None
    heartbeat_at: float | None
    state: str
    challenge_token: str
    challenge_verified_at: float | None
    last_error: str
    alert_emitted: bool
    alert_message: str
    updated_at: float

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class FencingEvent:
    id: int
    host: str
    role: str
    epoch: int
    prior_pid: int | None
    reason: str
    action: str
    detail: str
    created_at: float

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class SupervisorConfig:
    wedge_threshold_s: float = DEFAULT_WEDGE_THRESHOLD_S
    max_failures: int = DEFAULT_MAX_FAILURES
    failure_window_s: float = DEFAULT_FAILURE_WINDOW_S
    base_backoff_s: float = DEFAULT_BASE_BACKOFF_S
    max_backoff_s: float = DEFAULT_MAX_BACKOFF_S
    jitter_ratio: float = DEFAULT_JITTER_RATIO
    terminate_grace_s: float = DEFAULT_TERMINATE_GRACE_S


@dataclass(frozen=True)
class WorkerHandle:
    pid: int | None
    start_token: str
    session_id: str
    challenge_response: str
    error: str = ""
    auth_error: str = ""


@dataclass(frozen=True)
class EnsureResult:
    action: str  # joined | started | recovered | blocked_auth | blocked_degraded | failed
    lease: LeaseRecord | None
    epoch: int
    resumed: bool
    fenced_pid: int | None = None
    alert_emitted: bool = False
    detail: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "action": self.action,
            "epoch": self.epoch,
            "resumed": self.resumed,
            "fenced_pid": self.fenced_pid,
            "alert_emitted": self.alert_emitted,
            "detail": self.detail,
            "lease": self.lease.to_dict() if self.lease is not None else None,
        }


class ProcessOps(Protocol):
    """Host process inspection and owned-PID termination seam."""

    def is_alive(self, pid: int) -> bool: ...
    def start_token(self, pid: int) -> str: ...
    def matches_owner(self, pid: int, expected_token: str) -> bool: ...
    def terminate_owned(
        self, pid: int, expected_token: str, *, grace_s: float = DEFAULT_TERMINATE_GRACE_S,
    ) -> bool: ...


class HostProcessOps:
    """Real OS process liveness and owned-PID termination via ``hosts.system``."""

    def is_alive(self, pid: int) -> bool:
        if pid <= 0:
            return False
        return system.is_alive(pid, unknown=False)

    def start_token(self, pid: int) -> str:
        if pid <= 0:
            return ""
        token_fn = getattr(system, "process_start_token", None)
        if token_fn is not None:
            token = token_fn(pid)
            if token is not None:
                return f"tok:{token}"
        started = system.process_start_time(pid)
        if started is not None:
            return f"ts:{started:.6f}"
        return ""

    def matches_owner(self, pid: int, expected_token: str) -> bool:
        if not self.is_alive(pid):
            return False
        if not expected_token:
            return True
        actual = self.start_token(pid)
        if not actual:
            return False
        return actual == expected_token

    def terminate_owned(
        self,
        pid: int,
        expected_token: str,
        *,
        grace_s: float = DEFAULT_TERMINATE_GRACE_S,
    ) -> bool:
        if not self.is_alive(pid):
            return True
        if expected_token:
            actual = self.start_token(pid)
            if actual and actual != expected_token:
                # PID was recycled by the OS; our owned worker is already dead.
                return True
        system.terminate(pid, grace_s=grace_s)
        if not self.is_alive(pid):
            return True
        if expected_token:
            actual = self.start_token(pid)
            if actual and actual != expected_token:
                return True
        return False


class WorkerBackend(Protocol):
    """Pluggable worker launch/resume backend for the coordinator supervisor."""

    def start_or_resume(
        self,
        *,
        role: str,
        epoch: int,
        session_id: str | None,
        challenge_prompt: str,
        challenge_token: str,
        cwd: Path,
    ) -> WorkerHandle: ...


@dataclass(frozen=True)
class _ClaimDecision:
    action: str  # joined | blocked_auth | blocked_degraded | claimed
    lease: LeaseRecord
    prior_pid: int | None = None
    prior_start_token: str = ""
    prior_session_id: str = ""
    prior_was_alive: bool = False
    reason: str = ""


class LeaseStore:
    """Durable SQLite store for single-owner leases, epochs, and fencing events."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            isolation_level=None,
        )
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("PRAGMA busy_timeout=5000")
            yield connection
        finally:
            connection.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS leases (
                    host TEXT NOT NULL,
                    role TEXT NOT NULL,
                    owner_pid INTEGER,
                    owner_start_token TEXT NOT NULL DEFAULT '',
                    epoch INTEGER NOT NULL DEFAULT 0,
                    session_id TEXT NOT NULL DEFAULT '',
                    started_at REAL,
                    heartbeat_at REAL,
                    state TEXT NOT NULL,
                    challenge_token TEXT NOT NULL DEFAULT '',
                    challenge_verified_at REAL,
                    last_error TEXT NOT NULL DEFAULT '',
                    alert_emitted INTEGER NOT NULL DEFAULT 0,
                    alert_message TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (host, role)
                );

                CREATE TABLE IF NOT EXISTS fencing_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    host TEXT NOT NULL,
                    role TEXT NOT NULL,
                    epoch INTEGER NOT NULL,
                    prior_pid INTEGER,
                    reason TEXT NOT NULL,
                    action TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS recovery_attempts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    host TEXT NOT NULL,
                    role TEXT NOT NULL,
                    epoch INTEGER NOT NULL,
                    outcome TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT '',
                    attempted_at REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_fencing_host_role
                    ON fencing_events(host, role, id);
                CREATE INDEX IF NOT EXISTS idx_recovery_host_role_time
                    ON recovery_attempts(host, role, attempted_at);
                """
            )

    @staticmethod
    def _row_to_lease(row: sqlite3.Row) -> LeaseRecord:
        return LeaseRecord(
            host=row["host"],
            role=row["role"],
            owner_pid=row["owner_pid"],
            owner_start_token=row["owner_start_token"],
            epoch=int(row["epoch"]),
            session_id=row["session_id"],
            started_at=row["started_at"],
            heartbeat_at=row["heartbeat_at"],
            state=row["state"],
            challenge_token=row["challenge_token"],
            challenge_verified_at=row["challenge_verified_at"],
            last_error=row["last_error"],
            alert_emitted=bool(row["alert_emitted"]),
            alert_message=row["alert_message"],
            updated_at=float(row["updated_at"]),
        )

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> FencingEvent:
        return FencingEvent(
            id=int(row["id"]),
            host=row["host"],
            role=row["role"],
            epoch=int(row["epoch"]),
            prior_pid=row["prior_pid"],
            reason=row["reason"],
            action=row["action"],
            detail=row["detail"],
            created_at=float(row["created_at"]),
        )

    def get_lease(self, host: str, role: str) -> LeaseRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM leases WHERE host = ? AND role = ?",
                (host, role),
            ).fetchone()
            return self._row_to_lease(row) if row is not None else None

    def list_leases(self, host: str | None = None) -> list[LeaseRecord]:
        with self._connect() as conn:
            if host is None:
                rows = conn.execute(
                    "SELECT * FROM leases ORDER BY host, role",
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM leases WHERE host = ? ORDER BY role",
                    (host,),
                ).fetchall()
            return [self._row_to_lease(row) for row in rows]

    def fencing_events(
        self, host: str, role: str, *, limit: int = 50,
    ) -> list[FencingEvent]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM fencing_events
                WHERE host = ? AND role = ?
                ORDER BY id DESC LIMIT ?
                """,
                (host, role, limit),
            ).fetchall()
            return [self._row_to_event(row) for row in reversed(rows)]

    def recent_failure_count(
        self, host: str, role: str, *, now: float, window_s: float,
    ) -> int:
        cutoff = now - window_s
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS count FROM recovery_attempts
                WHERE host = ? AND role = ? AND outcome = 'failed'
                  AND attempted_at >= ?
                """,
                (host, role, cutoff),
            ).fetchone()
            return int(row["count"]) if row is not None else 0

    def assert_epoch(self, host: str, role: str, epoch: int) -> LeaseRecord:
        """Verify that *epoch* is still the current active epoch for ``(host, role)``."""
        lease = self.get_lease(host, role)
        if lease is None or lease.epoch != epoch:
            actual = lease.epoch if lease is not None else None
            raise StaleEpochError(
                f"stale epoch for ({host}, {role}): worker epoch={epoch}, "
                f"current epoch={actual}"
            )
        return lease

    def heartbeat(
        self,
        host: str,
        role: str,
        epoch: int,
        *,
        state: str | None = None,
        now: float | None = None,
    ) -> LeaseRecord:
        """Cheap non-model local heartbeat, fenced by monotonic epoch."""
        if state is not None and state not in VALID_STATES:
            raise ValueError(f"invalid supervisor state: {state!r}")
        ts = time.time() if now is None else now
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if state is None:
                    cursor = conn.execute(
                        """
                        UPDATE leases
                        SET heartbeat_at = ?, updated_at = ?
                        WHERE host = ? AND role = ? AND epoch = ?
                        """,
                        (ts, ts, host, role, epoch),
                    )
                else:
                    cursor = conn.execute(
                        """
                        UPDATE leases
                        SET heartbeat_at = ?, state = ?, updated_at = ?
                        WHERE host = ? AND role = ? AND epoch = ?
                        """,
                        (ts, state, ts, host, role, epoch),
                    )
                if cursor.rowcount != 1:
                    conn.execute("ROLLBACK")
                    raise StaleEpochError(
                        f"heartbeat rejected for ({host}, {role}) at stale epoch={epoch}"
                    )
                row = conn.execute(
                    "SELECT * FROM leases WHERE host = ? AND role = ?",
                    (host, role),
                ).fetchone()
                conn.execute("COMMIT")
                return self._row_to_lease(row)
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def transition_state(
        self,
        host: str,
        role: str,
        epoch: int,
        state: str,
        *,
        detail: str = "",
        now: float | None = None,
    ) -> LeaseRecord:
        """Epoch-fenced state transition."""
        if state not in VALID_STATES:
            raise ValueError(f"invalid supervisor state: {state!r}")
        ts = time.time() if now is None else now
        clean_detail = sanitize_text(detail)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = conn.execute(
                    """
                    UPDATE leases
                    SET state = ?, last_error = ?, heartbeat_at = ?, updated_at = ?
                    WHERE host = ? AND role = ? AND epoch = ?
                    """,
                    (state, clean_detail, ts, ts, host, role, epoch),
                )
                if cursor.rowcount != 1:
                    conn.execute("ROLLBACK")
                    raise StaleEpochError(
                        f"state transition to {state!r} rejected for "
                        f"({host}, {role}) at stale epoch={epoch}"
                    )
                row = conn.execute(
                    "SELECT * FROM leases WHERE host = ? AND role = ?",
                    (host, role),
                ).fetchone()
                conn.execute("COMMIT")
                return self._row_to_lease(row)
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def claim_epoch(
        self,
        host: str,
        role: str,
        *,
        now: float,
        config: SupervisorConfig,
        process_ops: ProcessOps,
        reset: bool = False,
    ) -> _ClaimDecision:
        """Atomically decide whether to join, block, or claim a bumped epoch."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT * FROM leases WHERE host = ? AND role = ?",
                    (host, role),
                ).fetchone()

                if row is None:
                    new_epoch = 1
                    conn.execute(
                        """
                        INSERT INTO leases (
                            host, role, owner_pid, owner_start_token, epoch,
                            session_id, started_at, heartbeat_at, state,
                            challenge_token, challenge_verified_at, last_error,
                            alert_emitted, alert_message, updated_at
                        ) VALUES (?, ?, NULL, '', ?, '', ?, ?, ?, '', NULL, '', 0, '', ?)
                        """,
                        (host, role, new_epoch, now, now, STATE_STARTING, now),
                    )
                    conn.execute(
                        """
                        INSERT INTO fencing_events (
                            host, role, epoch, prior_pid, reason, action, detail, created_at
                        ) VALUES (?, ?, ?, NULL, 'initial_start', 'epoch_bump', '', ?)
                        """,
                        (host, role, new_epoch, now),
                    )
                    created = self._row_to_lease(conn.execute(
                        "SELECT * FROM leases WHERE host = ? AND role = ?",
                        (host, role),
                    ).fetchone())
                    conn.execute("COMMIT")
                    return _ClaimDecision(action="claimed", lease=created, reason="initial_start")

                existing = self._row_to_lease(row)

                if not reset and existing.state == STATE_WAITING_AUTH:
                    conn.execute("COMMIT")
                    return _ClaimDecision(
                        action="blocked_auth",
                        lease=existing,
                        reason="waiting_for_user_auth",
                    )

                if not reset and existing.state == STATE_DEGRADED:
                    cutoff = now - config.failure_window_s
                    fail_row = conn.execute(
                        """
                        SELECT COUNT(*) AS count FROM recovery_attempts
                        WHERE host = ? AND role = ? AND outcome = 'failed'
                          AND attempted_at >= ?
                        """,
                        (host, role, cutoff),
                    ).fetchone()
                    if int(fail_row["count"]) >= config.max_failures:
                        conn.execute("COMMIT")
                        return _ClaimDecision(
                            action="blocked_degraded",
                            lease=existing,
                            reason="recovery_cap_reached",
                        )

                owner_alive = (
                    existing.owner_pid is not None
                    and process_ops.matches_owner(
                        existing.owner_pid, existing.owner_start_token,
                    )
                )
                heartbeat_age = (
                    (now - existing.heartbeat_at)
                    if existing.heartbeat_at is not None
                    else float("inf")
                )
                heartbeat_fresh = heartbeat_age <= config.wedge_threshold_s

                if (
                    existing.state in ACTIVE_HEALTHY_STATES
                    and owner_alive
                    and heartbeat_fresh
                ):
                    conn.execute("COMMIT")
                    return _ClaimDecision(
                        action="joined",
                        lease=existing,
                        reason="healthy_owner",
                    )

                # Owner is dead, wedged, or lease is degraded/resetting -> fence & bump epoch.
                new_epoch = existing.epoch + 1
                if owner_alive:
                    reason = "owner_wedged"
                    event_action = "fence_wedged"
                    detail = f"heartbeat stale ({heartbeat_age:.1f}s > {config.wedge_threshold_s:.1f}s)"
                elif existing.owner_pid is not None:
                    reason = "owner_dead"
                    event_action = "fence_dead"
                    detail = f"prior owner pid {existing.owner_pid} is not alive"
                else:
                    reason = "recovery_retry" if not reset else "manual_reset"
                    event_action = "epoch_bump"
                    detail = f"previous state={existing.state}"

                conn.execute(
                    """
                    UPDATE leases
                    SET owner_pid = NULL,
                        owner_start_token = '',
                        epoch = ?,
                        started_at = ?,
                        heartbeat_at = ?,
                        state = ?,
                        challenge_token = '',
                        updated_at = ?
                    WHERE host = ? AND role = ?
                    """,
                    (new_epoch, now, now, STATE_STARTING, now, host, role),
                )
                conn.execute(
                    """
                    INSERT INTO fencing_events (
                        host, role, epoch, prior_pid, reason, action, detail, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        host, role, new_epoch, existing.owner_pid,
                        reason, event_action, sanitize_text(detail), now,
                    ),
                )
                updated = self._row_to_lease(conn.execute(
                    "SELECT * FROM leases WHERE host = ? AND role = ?",
                    (host, role),
                ).fetchone())
                conn.execute("COMMIT")
                return _ClaimDecision(
                    action="claimed",
                    lease=updated,
                    prior_pid=existing.owner_pid,
                    prior_start_token=existing.owner_start_token,
                    prior_session_id=existing.session_id,
                    prior_was_alive=owner_alive,
                    reason=reason,
                )
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def record_fencing_event(
        self,
        host: str,
        role: str,
        epoch: int,
        *,
        prior_pid: int | None,
        reason: str,
        action: str,
        detail: str = "",
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else now
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO fencing_events (
                        host, role, epoch, prior_pid, reason, action, detail, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        host, role, epoch, prior_pid, reason, action,
                        sanitize_text(detail), ts,
                    ),
                )
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def complete_startup(
        self,
        host: str,
        role: str,
        epoch: int,
        *,
        owner_pid: int | None,
        owner_start_token: str,
        session_id: str,
        challenge_token: str,
        now: float,
    ) -> LeaseRecord:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = conn.execute(
                    """
                    UPDATE leases
                    SET owner_pid = ?,
                        owner_start_token = ?,
                        session_id = ?,
                        heartbeat_at = ?,
                        state = ?,
                        challenge_token = ?,
                        challenge_verified_at = ?,
                        last_error = '',
                        alert_emitted = 0,
                        alert_message = '',
                        updated_at = ?
                    WHERE host = ? AND role = ? AND epoch = ?
                    """,
                    (
                        owner_pid, owner_start_token, session_id, now,
                        STATE_READY_IDLE, challenge_token, now, now,
                        host, role, epoch,
                    ),
                )
                if cursor.rowcount != 1:
                    conn.execute("ROLLBACK")
                    raise StaleEpochError(
                        f"startup completion rejected for ({host}, {role}) at stale epoch={epoch}"
                    )
                conn.execute(
                    """
                    INSERT INTO recovery_attempts (
                        host, role, epoch, outcome, detail, attempted_at
                    ) VALUES (?, ?, ?, 'succeeded', '', ?)
                    """,
                    (host, role, epoch, now),
                )
                row = conn.execute(
                    "SELECT * FROM leases WHERE host = ? AND role = ?",
                    (host, role),
                ).fetchone()
                conn.execute("COMMIT")
                return self._row_to_lease(row)
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def record_auth_failure(
        self,
        host: str,
        role: str,
        epoch: int,
        *,
        detail: str,
        now: float,
    ) -> tuple[LeaseRecord, bool]:
        clean = sanitize_text(detail) or "authentication or permission required"
        alert_msg = sanitize_text(
            f"Coordinator role '{role}' on '{host}' requires user authentication/permission: {clean}"
        )
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT alert_emitted FROM leases WHERE host = ? AND role = ? AND epoch = ?",
                    (host, role, epoch),
                ).fetchone()
                if existing is None:
                    conn.execute("ROLLBACK")
                    raise StaleEpochError(
                        f"auth failure rejected for ({host}, {role}) at stale epoch={epoch}"
                    )
                newly_alerted = not bool(existing["alert_emitted"])
                conn.execute(
                    """
                    UPDATE leases
                    SET owner_pid = NULL,
                        owner_start_token = '',
                        state = ?,
                        last_error = ?,
                        alert_emitted = 1,
                        alert_message = ?,
                        updated_at = ?
                    WHERE host = ? AND role = ? AND epoch = ?
                    """,
                    (STATE_WAITING_AUTH, clean, alert_msg, now, host, role, epoch),
                )
                conn.execute(
                    """
                    INSERT INTO recovery_attempts (
                        host, role, epoch, outcome, detail, attempted_at
                    ) VALUES (?, ?, ?, 'auth_error', ?, ?)
                    """,
                    (host, role, epoch, clean, now),
                )
                if newly_alerted:
                    conn.execute(
                        """
                        INSERT INTO fencing_events (
                            host, role, epoch, prior_pid, reason, action, detail, created_at
                        ) VALUES (?, ?, ?, NULL, 'auth_error', 'auth_blocked', ?, ?)
                        """,
                        (host, role, epoch, alert_msg, now),
                    )
                row = conn.execute(
                    "SELECT * FROM leases WHERE host = ? AND role = ?",
                    (host, role),
                ).fetchone()
                conn.execute("COMMIT")
                return self._row_to_lease(row), newly_alerted
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def record_recovery_failure(
        self,
        host: str,
        role: str,
        epoch: int,
        *,
        detail: str,
        now: float,
        config: SupervisorConfig,
    ) -> tuple[LeaseRecord, bool]:
        """Record a failed recovery attempt and degrade once the sliding-window cap hits."""
        clean = sanitize_text(detail) or "recovery attempt failed"
        cutoff = now - config.failure_window_s
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT alert_emitted FROM leases WHERE host = ? AND role = ? AND epoch = ?",
                    (host, role, epoch),
                ).fetchone()
                if existing is None:
                    conn.execute("ROLLBACK")
                    raise StaleEpochError(
                        f"recovery failure rejected for ({host}, {role}) at stale epoch={epoch}"
                    )
                conn.execute(
                    """
                    INSERT INTO recovery_attempts (
                        host, role, epoch, outcome, detail, attempted_at
                    ) VALUES (?, ?, ?, 'failed', ?, ?)
                    """,
                    (host, role, epoch, clean, now),
                )
                conn.execute(
                    """
                    INSERT INTO fencing_events (
                        host, role, epoch, prior_pid, reason, action, detail, created_at
                    ) VALUES (?, ?, ?, NULL, 'recovery_failed', 'recovery_failed', ?, ?)
                    """,
                    (host, role, epoch, clean, now),
                )
                fail_count = int(conn.execute(
                    """
                    SELECT COUNT(*) AS count FROM recovery_attempts
                    WHERE host = ? AND role = ? AND outcome = 'failed'
                      AND attempted_at >= ?
                    """,
                    (host, role, cutoff),
                ).fetchone()["count"])

                newly_alerted = False
                if fail_count >= config.max_failures:
                    new_state = STATE_DEGRADED
                    alert_emitted = 1
                    alert_msg = sanitize_text(
                        f"Coordinator role '{role}' on '{host}' entered degraded state after "
                        f"{fail_count} failed recovery attempts in "
                        f"{int(config.failure_window_s // 60)}m; last error: {clean}"
                    )
                    if not bool(existing["alert_emitted"]):
                        newly_alerted = True
                        conn.execute(
                            """
                            INSERT INTO fencing_events (
                                host, role, epoch, prior_pid, reason, action, detail, created_at
                            ) VALUES (?, ?, ?, NULL, 'recovery_cap_reached', 'degraded_alert', ?, ?)
                            """,
                            (host, role, epoch, alert_msg, now),
                        )
                else:
                    new_state = STATE_DEGRADED
                    alert_emitted = int(existing["alert_emitted"])
                    alert_msg = ""

                conn.execute(
                    """
                    UPDATE leases
                    SET owner_pid = NULL,
                        owner_start_token = '',
                        state = ?,
                        last_error = ?,
                        alert_emitted = ?,
                        alert_message = CASE WHEN ? != '' THEN ? ELSE alert_message END,
                        updated_at = ?
                    WHERE host = ? AND role = ? AND epoch = ?
                    """,
                    (
                        new_state, clean, alert_emitted, alert_msg, alert_msg,
                        now, host, role, epoch,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM leases WHERE host = ? AND role = ?",
                    (host, role),
                ).fetchone()
                conn.execute("COMMIT")
                return self._row_to_lease(row), newly_alerted
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def fence_or_stop(
        self,
        host: str,
        role: str,
        *,
        action: str,
        reason: str,
        target_state: str,
        now: float,
        process_ops: ProcessOps,
        grace_s: float = DEFAULT_TERMINATE_GRACE_S,
    ) -> LeaseRecord | None:
        """Manually fence or stop the current owner, bumping the epoch durably."""
        existing = self.get_lease(host, role)
        if existing is None:
            return None
        prior_pid = existing.owner_pid
        prior_token = existing.owner_start_token
        if prior_pid is not None and process_ops.matches_owner(prior_pid, prior_token):
            killed = process_ops.terminate_owned(prior_pid, prior_token, grace_s=grace_s)
            if not killed:
                raise FenceError(
                    f"failed to confirm termination of owned pid {prior_pid} for ({host}, {role})"
                )
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT * FROM leases WHERE host = ? AND role = ?",
                    (host, role),
                ).fetchone()
                if row is None:
                    conn.execute("COMMIT")
                    return None
                current = self._row_to_lease(row)
                new_epoch = current.epoch + 1
                conn.execute(
                    """
                    UPDATE leases
                    SET owner_pid = NULL,
                        owner_start_token = '',
                        epoch = ?,
                        state = ?,
                        last_error = ?,
                        updated_at = ?
                    WHERE host = ? AND role = ?
                    """,
                    (new_epoch, target_state, sanitize_text(reason), now, host, role),
                )
                conn.execute(
                    """
                    INSERT INTO fencing_events (
                        host, role, epoch, prior_pid, reason, action, detail, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        host, role, new_epoch, prior_pid,
                        sanitize_text(reason), action,
                        sanitize_text(f"manual {action} of pid={prior_pid}"), now,
                    ),
                )
                updated = self._row_to_lease(conn.execute(
                    "SELECT * FROM leases WHERE host = ? AND role = ?",
                    (host, role),
                ).fetchone())
                conn.execute("COMMIT")
                return updated
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise


class RoleSupervisor:
    """Single-owner coordinator supervisor for ``(host, role)`` leases."""

    def __init__(
        self,
        state_dir: Path | None = None,
        *,
        config: SupervisorConfig | None = None,
        process_ops: ProcessOps | None = None,
        clock: Callable[[], float] | None = None,
        sleeper: Callable[[float], None] | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self.state_dir = Path(state_dir) if state_dir is not None else default_state_dir()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.store = LeaseStore(self.state_dir / "leases.db")
        self.config = config or SupervisorConfig()
        self.process_ops: ProcessOps = process_ops or HostProcessOps()
        self._clock = clock or time.time
        self._sleep = sleeper or time.sleep
        self._rng = rng

    def _lock_path(self, host: str, role: str) -> Path:
        digest = hashlib.sha256(f"{host}\0{role}".encode()).hexdigest()[:16]
        safe_role = re.sub(r"[^A-Za-z0-9._-]+", "_", role)[:32]
        return self.state_dir / "locks" / f"{safe_role}-{digest}.lock"

    def ensure_role(
        self,
        role: str,
        *,
        backend: WorkerBackend,
        host: str | None = None,
        cwd: Path | None = None,
        reset: bool = False,
        max_attempts: int = 1,
    ) -> EnsureResult:
        """Ensure exactly one healthy worker owns ``(host, role)``."""
        resolved_host = host or default_host_id()
        resolved_cwd = (cwd or Path.cwd()).resolve()
        lock_path = self._lock_path(resolved_host, role)

        try:
            lock_ctx = system.exclusive_lock(
                lock_path,
                blocking=False,
                kind="supervisor-role-lock",
                operation=f"ensure-role:{role}",
            )
            with lock_ctx:
                return self._ensure_role_locked(
                    resolved_host,
                    role,
                    backend=backend,
                    cwd=resolved_cwd,
                    reset=reset,
                    max_attempts=max(1, max_attempts),
                )
        except system.LockBusy:
            lease = self.store.get_lease(resolved_host, role)
            return EnsureResult(
                action="joined",
                lease=lease,
                epoch=lease.epoch if lease is not None else 0,
                resumed=False,
                detail="another ensure-role invocation holds the role lock",
            )

    def _ensure_role_locked(
        self,
        host: str,
        role: str,
        *,
        backend: WorkerBackend,
        cwd: Path,
        reset: bool,
        max_attempts: int,
    ) -> EnsureResult:
        last_result: EnsureResult | None = None
        for attempt in range(max_attempts):
            if attempt > 0:
                delay = compute_backoff_s(
                    attempt,
                    base_s=self.config.base_backoff_s,
                    max_s=self.config.max_backoff_s,
                    jitter_ratio=self.config.jitter_ratio,
                    rng=self._rng,
                )
                if delay > 0:
                    self._sleep(delay)

            now = self._clock()
            claim = self.store.claim_epoch(
                host,
                role,
                now=now,
                config=self.config,
                process_ops=self.process_ops,
                reset=reset and attempt == 0,
            )

            if claim.action == "joined":
                return EnsureResult(
                    action="joined",
                    lease=claim.lease,
                    epoch=claim.lease.epoch,
                    resumed=False,
                    detail="existing owner is alive and heartbeat is fresh",
                )

            if claim.action == "blocked_auth":
                return EnsureResult(
                    action="blocked_auth",
                    lease=claim.lease,
                    epoch=claim.lease.epoch,
                    resumed=False,
                    alert_emitted=False,
                    detail=claim.lease.last_error or "waiting for user authentication",
                )

            if claim.action == "blocked_degraded":
                return EnsureResult(
                    action="blocked_degraded",
                    lease=claim.lease,
                    epoch=claim.lease.epoch,
                    resumed=False,
                    alert_emitted=False,
                    detail=claim.lease.alert_message or "recovery cap reached",
                )

            # Claimed a new epoch. Fence any live prior owner BEFORE resuming.
            fenced_pid: int | None = None
            if claim.prior_was_alive and claim.prior_pid is not None:
                confirmed_dead = self.process_ops.terminate_owned(
                    claim.prior_pid,
                    claim.prior_start_token,
                    grace_s=self.config.terminate_grace_s,
                )
                if not confirmed_dead:
                    fail_detail = (
                        f"could not confirm termination of prior owner pid "
                        f"{claim.prior_pid}; refusing concurrent session.resume"
                    )
                    lease, newly_alerted = self.store.record_recovery_failure(
                        host,
                        role,
                        claim.lease.epoch,
                        detail=fail_detail,
                        now=self._clock(),
                        config=self.config,
                    )
                    last_result = EnsureResult(
                        action="blocked_degraded" if newly_alerted else "failed",
                        lease=lease,
                        epoch=lease.epoch,
                        resumed=False,
                        alert_emitted=newly_alerted,
                        detail=fail_detail,
                    )
                    if self._recovery_cap_reached(host, role):
                        return last_result
                    continue
                fenced_pid = claim.prior_pid
                self.store.record_fencing_event(
                    host,
                    role,
                    claim.lease.epoch,
                    prior_pid=claim.prior_pid,
                    reason=claim.reason,
                    action="fence_killed",
                    detail=f"terminated owned prior worker pid {claim.prior_pid}",
                    now=self._clock(),
                )

            prior_session = claim.prior_session_id or None
            challenge_token = generate_challenge_token()
            challenge_prompt = build_challenge_prompt(
                role=role,
                epoch=claim.lease.epoch,
                session_id=prior_session,
                challenge_token=challenge_token,
            )

            try:
                handle = backend.start_or_resume(
                    role=role,
                    epoch=claim.lease.epoch,
                    session_id=prior_session,
                    challenge_prompt=challenge_prompt,
                    challenge_token=challenge_token,
                    cwd=cwd,
                )
            except Exception as exc:  # noqa: BLE001 - worker launch boundary
                handle = WorkerHandle(
                    pid=None,
                    start_token="",
                    session_id=prior_session or "",
                    challenge_response="",
                    error=str(exc),
                )

            failure_text = handle.auth_error or handle.error
            if handle.auth_error or (failure_text and classify_failure(failure_text) == "auth"):
                lease, newly_alerted = self.store.record_auth_failure(
                    host,
                    role,
                    claim.lease.epoch,
                    detail=failure_text,
                    now=self._clock(),
                )
                return EnsureResult(
                    action="blocked_auth",
                    lease=lease,
                    epoch=lease.epoch,
                    resumed=False,
                    fenced_pid=fenced_pid,
                    alert_emitted=newly_alerted,
                    detail=lease.last_error,
                )

            if failure_text:
                lease, newly_alerted = self.store.record_recovery_failure(
                    host,
                    role,
                    claim.lease.epoch,
                    detail=failure_text,
                    now=self._clock(),
                    config=self.config,
                )
                last_result = EnsureResult(
                    action="blocked_degraded" if newly_alerted else "failed",
                    lease=lease,
                    epoch=lease.epoch,
                    resumed=False,
                    fenced_pid=fenced_pid,
                    alert_emitted=newly_alerted,
                    detail=lease.last_error,
                )
                if self._recovery_cap_reached(host, role):
                    return last_result
                continue

            if not verify_challenge_response(
                handle.challenge_response,
                role=role,
                epoch=claim.lease.epoch,
                session_id=prior_session,
                challenge_token=challenge_token,
            ):
                if handle.pid is not None:
                    self.process_ops.terminate_owned(
                        handle.pid,
                        handle.start_token,
                        grace_s=self.config.terminate_grace_s,
                    )
                mismatch_detail = (
                    f"challenge token verification failed for epoch={claim.lease.epoch}"
                )
                lease, newly_alerted = self.store.record_recovery_failure(
                    host,
                    role,
                    claim.lease.epoch,
                    detail=mismatch_detail,
                    now=self._clock(),
                    config=self.config,
                )
                last_result = EnsureResult(
                    action="blocked_degraded" if newly_alerted else "failed",
                    lease=lease,
                    epoch=lease.epoch,
                    resumed=False,
                    fenced_pid=fenced_pid,
                    alert_emitted=newly_alerted,
                    detail=mismatch_detail,
                )
                if self._recovery_cap_reached(host, role):
                    return last_result
                continue

            effective_session = handle.session_id or prior_session or ""
            lease = self.store.complete_startup(
                host,
                role,
                claim.lease.epoch,
                owner_pid=handle.pid,
                owner_start_token=handle.start_token,
                session_id=effective_session,
                challenge_token=challenge_token,
                now=self._clock(),
            )
            return EnsureResult(
                action="recovered" if prior_session else "started",
                lease=lease,
                epoch=lease.epoch,
                resumed=bool(prior_session),
                fenced_pid=fenced_pid,
                detail="challenge verified",
            )

        assert last_result is not None
        return last_result

    def _recovery_cap_reached(self, host: str, role: str) -> bool:
        count = self.store.recent_failure_count(
            host,
            role,
            now=self._clock(),
            window_s=self.config.failure_window_s,
        )
        return count >= self.config.max_failures

    def status(
        self,
        role: str | None = None,
        *,
        host: str | None = None,
    ) -> list[dict[str, object]]:
        resolved_host = host or default_host_id()
        now = self._clock()
        if role is not None:
            lease = self.store.get_lease(resolved_host, role)
            leases = [lease] if lease is not None else []
        else:
            leases = self.store.list_leases(host=resolved_host)

        results: list[dict[str, object]] = []
        for lease in leases:
            alive = (
                lease.owner_pid is not None
                and self.process_ops.matches_owner(
                    lease.owner_pid, lease.owner_start_token,
                )
            )
            heartbeat_age = (
                round(now - lease.heartbeat_at, 3)
                if lease.heartbeat_at is not None
                else None
            )
            effective_state = lease.state
            if (
                lease.state in ACTIVE_HEALTHY_STATES
                and alive
                and heartbeat_age is not None
                and heartbeat_age > self.config.wedge_threshold_s
            ):
                effective_state = STATE_WEDGED
            results.append({
                **lease.to_dict(),
                "owner_alive": alive,
                "heartbeat_age_s": heartbeat_age,
                "effective_state": effective_state,
                "recent_failures": self.store.recent_failure_count(
                    lease.host,
                    lease.role,
                    now=now,
                    window_s=self.config.failure_window_s,
                ),
            })
        return results

    def fence(
        self,
        role: str,
        *,
        host: str | None = None,
        reason: str = "manual_fence",
    ) -> LeaseRecord | None:
        resolved_host = host or default_host_id()
        return self.store.fence_or_stop(
            resolved_host,
            role,
            action="fence_manual",
            reason=reason,
            target_state=STATE_WEDGED,
            now=self._clock(),
            process_ops=self.process_ops,
            grace_s=self.config.terminate_grace_s,
        )

    def stop(
        self,
        role: str,
        *,
        host: str | None = None,
        reason: str = "stopped",
    ) -> LeaseRecord | None:
        resolved_host = host or default_host_id()
        return self.store.fence_or_stop(
            resolved_host,
            role,
            action="stopped",
            reason=reason,
            target_state=STATE_DEGRADED,
            now=self._clock(),
            process_ops=self.process_ops,
            grace_s=self.config.terminate_grace_s,
        )


def _extract_copilot_json_response(stdout: str) -> tuple[str, str]:
    """Extract ``(session_id, response_text)`` from ``copilot --output-format json``."""
    session_id = ""
    parts: list[str] = []
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            parts.append(line)
            continue
        if not isinstance(event, dict):
            continue
        if not session_id:
            for key in ("sessionId", "session_id"):
                val = event.get(key)
                if isinstance(val, str) and val:
                    session_id = val
                    break
            data = event.get("data")
            if not session_id and isinstance(data, dict):
                for key in ("sessionId", "session_id"):
                    val = data.get(key)
                    if isinstance(val, str) and val:
                        session_id = val
                        break
        event_type = str(event.get("type", ""))
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        if event_type in ("assistant.message", "assistant.message_delta", "message"):
            content = data.get("content") or data.get("deltaContent") or event.get("content")
            if isinstance(content, str) and content:
                parts.append(content)
        elif "content" in event and isinstance(event["content"], str):
            parts.append(event["content"])
    return session_id, "\n".join(parts).strip() if parts else stdout.strip()


class CopilotCliBackend:
    """Real headless GitHub Copilot CLI backend (``copilot -p`` / ``--resume``).

    Executes a single non-interactive startup/recovery challenge turn via
    ``copilot -p`` with ``--output-format json`` and ``--no-ask-user``.
    No secrets are placed in prompts or CLI arguments.
    """

    def __init__(
        self,
        *,
        executable: str | None = None,
        model: str | None = None,
        timeout_s: float = DEFAULT_CHALLENGE_TIMEOUT_S,
        copilot_home: Path | None = None,
        owner_pid: int | None = None,
        process_ops: ProcessOps | None = None,
    ) -> None:
        self.executable = executable
        self.model = model
        self.timeout_s = timeout_s
        self.copilot_home = copilot_home
        self.owner_pid = owner_pid
        self._process_ops = process_ops or HostProcessOps()

    def _resolve_executable(self) -> str:
        if self.executable:
            return self.executable
        return system.pin_executable("copilot")

    def start_or_resume(
        self,
        *,
        role: str,
        epoch: int,
        session_id: str | None,
        challenge_prompt: str,
        challenge_token: str,
        cwd: Path,
    ) -> WorkerHandle:
        try:
            exe = self._resolve_executable()
        except system.ExecutableNotFound as exc:
            return WorkerHandle(
                pid=None,
                start_token="",
                session_id=session_id or "",
                challenge_response="",
                error=str(exc),
            )

        argv = [
            exe,
            "-p", challenge_prompt,
            "--output-format", "json",
            "--no-ask-user",
            "--no-custom-instructions",
            "--deny-tool", "shell",
            "--deny-tool", "write",
        ]
        if session_id:
            argv.extend(["--resume", session_id])
        if self.model:
            argv.extend(["--model", self.model])

        env = dict(os.environ)
        env["COPILOT_ALLOW_ALL"] = "false"
        if self.copilot_home is not None:
            self.copilot_home.mkdir(parents=True, exist_ok=True)
            env["COPILOT_HOME"] = str(self.copilot_home)

        try:
            completed = subprocess.run(
                argv,
                cwd=str(cwd),
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=self.timeout_s,
                check=False,
                **system.CHILD_TEXT,
            )
        except subprocess.TimeoutExpired:
            return WorkerHandle(
                pid=None,
                start_token="",
                session_id=session_id or "",
                challenge_response="",
                error=f"copilot challenge timed out after {self.timeout_s}s",
            )
        except OSError as exc:
            return WorkerHandle(
                pid=None,
                start_token="",
                session_id=session_id or "",
                challenge_response="",
                error=f"failed to execute copilot: {exc}",
            )

        parsed_session, response_text = _extract_copilot_json_response(completed.stdout)
        combined_err = (completed.stderr or "").strip()
        if completed.returncode != 0:
            err_detail = combined_err or response_text or f"copilot exited with code {completed.returncode}"
            if classify_failure(err_detail) == "auth":
                return WorkerHandle(
                    pid=None,
                    start_token="",
                    session_id=session_id or "",
                    challenge_response="",
                    auth_error=err_detail,
                )
            return WorkerHandle(
                pid=None,
                start_token="",
                session_id=session_id or "",
                challenge_response="",
                error=err_detail,
            )

        start_token = (
            self._process_ops.start_token(self.owner_pid)
            if self.owner_pid is not None
            else ""
        )
        return WorkerHandle(
            pid=self.owner_pid,
            start_token=start_token,
            session_id=parsed_session or session_id or "",
            challenge_response=response_text,
        )
