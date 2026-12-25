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
import sys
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
DEFAULT_WORKER_HEARTBEAT_S = 5.0
DEFAULT_WORKER_ACK_TIMEOUT_S = 5.0

# Owner process identity states (fail-closed on unknown)
OWNER_ALIVE = "alive"
OWNER_DEAD = "dead"
OWNER_UNKNOWN = "unknown"

# Allowlisted error codes persisted in lease, alert, and audit rows.
# Raw CLI stdout/stderr is never persisted.
ERROR_AUTH_REQUIRED = "auth_required"
ERROR_PERMISSION_DENIED = "permission_denied"
ERROR_UNTRUSTED_WORKSPACE = "untrusted_workspace"
ERROR_RECOVERY_CAP_REACHED = "recovery_cap_reached"
ERROR_BACKOFF_ACTIVE = "backoff_active"
ERROR_LOCK_CONTENTION = "lock_contention"
ERROR_FENCE_PENDING = "fence_pending"
ERROR_FENCE_TERMINATION_UNCONFIRMED = "fence_termination_unconfirmed"
ERROR_UNKNOWN_PROCESS_IDENTITY = "unknown_process_identity"
ERROR_CHALLENGE_MISMATCH = "challenge_mismatch"
ERROR_RESUME_SESSION_MISMATCH = "resume_session_mismatch"
ERROR_SESSION_ID_CONFLICT = "session_id_conflict"
ERROR_MISSING_SESSION_ID = "missing_session_id"
ERROR_INVALID_WORKER_OWNER = "invalid_worker_owner"
ERROR_WORKER_ACK_TIMEOUT = "worker_ack_timeout"
ERROR_WORKER_LAUNCH_FAILED = "worker_launch_failed"
ERROR_WORKER_TIMEOUT = "worker_timeout"
ERROR_EXECUTABLE_NOT_FOUND = "executable_not_found"
ERROR_MANUAL_FENCE = "manual_fence"
ERROR_STOPPED = "stopped"
ERROR_RECOVERY_FAILED = "recovery_failed"

ALLOWED_ERROR_CODES = frozenset({
    "",
    ERROR_AUTH_REQUIRED,
    ERROR_PERMISSION_DENIED,
    ERROR_UNTRUSTED_WORKSPACE,
    ERROR_RECOVERY_CAP_REACHED,
    ERROR_BACKOFF_ACTIVE,
    ERROR_LOCK_CONTENTION,
    ERROR_FENCE_PENDING,
    ERROR_FENCE_TERMINATION_UNCONFIRMED,
    ERROR_UNKNOWN_PROCESS_IDENTITY,
    ERROR_CHALLENGE_MISMATCH,
    ERROR_RESUME_SESSION_MISMATCH,
    ERROR_SESSION_ID_CONFLICT,
    ERROR_MISSING_SESSION_ID,
    ERROR_INVALID_WORKER_OWNER,
    ERROR_WORKER_ACK_TIMEOUT,
    ERROR_WORKER_LAUNCH_FAILED,
    ERROR_WORKER_TIMEOUT,
    ERROR_EXECUTABLE_NOT_FOUND,
    ERROR_MANUAL_FENCE,
    ERROR_STOPPED,
    ERROR_RECOVERY_FAILED,
})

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

_UNTRUSTED_ERROR_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\buntrusted\b|\btrust this (?:folder|directory|workspace|repo)\b"),
    re.compile(r"(?i)\bconsent required\b|\bwaiting for user\b"),
)

_PERMISSION_ERROR_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\bhttp\s*403\b|\bstatus\s*403\b|\b403\s+forbidden\b"),
    re.compile(r"(?i)\bpermission denied\b"),
    re.compile(r"(?i)\baccess denied\b"),
)

_AUTH_ERROR_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\bnot logged in\b"),
    re.compile(r"(?i)\blogin required\b"),
    re.compile(r"(?i)\bplease (?:log in|sign in|authenticate)\b"),
    re.compile(r"(?i)\bauthentication required\b"),
    re.compile(r"(?i)\bre-?authenticate\b"),
    re.compile(r"(?i)\bdevice login\b"),
    re.compile(r"(?i)\bunauthorized\b"),
    re.compile(r"(?i)\bhttp\s*401\b|\bstatus\s*401\b|\b401\s+unauthorized\b"),
    re.compile(r"(?i)\btoken expired\b|\bcredential[s]?\s+(?:expired|missing|invalid)\b"),
    re.compile(r"(?i)\bkeyring\b.*\b(?:locked|denied|unavailable|failed)\b"),
    *_PERMISSION_ERROR_PATTERNS,
    *_UNTRUSTED_ERROR_PATTERNS,
)


class SupervisorError(RuntimeError):
    """Base error for coordinator supervisor operations."""


class StaleEpochError(SupervisorError):
    """Raised when a worker attempts an operation with a fenced epoch."""


class FenceError(SupervisorError):
    """Raised when a prior owner process cannot be confirmed dead or verified."""


class LockContentionError(SupervisorError):
    """Raised when another supervisor operation holds the per-role lock."""


def normalize_error_code(code: str, *, default: str = ERROR_RECOVERY_FAILED) -> str:
    """Return *code* if allowlisted, otherwise *default*."""
    if code in ALLOWED_ERROR_CODES:
        return code
    return default


def classify_auth_code(text: str) -> str | None:
    """Return an allowlisted auth/permission error code if *text* matches, else None."""
    if not text:
        return None
    for pattern in _UNTRUSTED_ERROR_PATTERNS:
        if pattern.search(text):
            return ERROR_UNTRUSTED_WORKSPACE
    for pattern in _PERMISSION_ERROR_PATTERNS:
        if pattern.search(text):
            return ERROR_PERMISSION_DENIED
    for pattern in _AUTH_ERROR_PATTERNS:
        if pattern.search(text):
            return ERROR_AUTH_REQUIRED
    return None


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
    return "auth" if classify_auth_code(text) is not None else "transient"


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


def expected_challenge_line(
    *,
    role: str,
    epoch: int,
    session_id: str | None,
    challenge_token: str,
) -> str:
    """Return the exact single-line reply expected for a startup/recovery challenge."""
    session_label = session_id if session_id else "new"
    return (
        f"OK role={role} epoch={epoch} "
        f"session={session_label} token={challenge_token}"
    )


def build_challenge_prompt(
    *,
    role: str,
    epoch: int,
    session_id: str | None,
    challenge_token: str,
) -> str:
    """Build a harmless startup/recovery verification prompt with no secrets."""
    expected = expected_challenge_line(
        role=role,
        epoch=epoch,
        session_id=session_id,
        challenge_token=challenge_token,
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
    """Verify exact single-line match on the assistant response (rejecting echoed prompts)."""
    if not response_text or not challenge_token:
        return False
    expected = expected_challenge_line(
        role=role,
        epoch=epoch,
        session_id=session_id,
        challenge_token=challenge_token,
    )
    return response_text.strip() == expected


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
    next_retry_at: float | None
    updated_at: float

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class PendingFence:
    host: str
    role: str
    prior_pid: int
    prior_start_token: str
    prior_epoch: int
    fence_epoch: int
    reason: str
    created_at: float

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
    worker_ack_timeout_s: float = DEFAULT_WORKER_ACK_TIMEOUT_S


@dataclass(frozen=True)
class WorkerHandle:
    pid: int | None
    start_token: str
    session_id: str
    challenge_response: str
    error: str = ""
    auth_error: str = ""
    requires_worker_ack: bool = True


@dataclass(frozen=True)
class EnsureResult:
    action: str  # joined | started | recovered | blocked_auth | blocked_degraded | backoff | lock_contention | failed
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
    def owner_status(self, pid: int, expected_token: str) -> str: ...
    def matches_owner(self, pid: int, expected_token: str) -> bool: ...
    def terminate_owned(
        self, pid: int, expected_token: str, *, grace_s: float = DEFAULT_TERMINATE_GRACE_S,
    ) -> bool: ...


def check_owner_status(
    process_ops: ProcessOps, pid: int, expected_token: str,
) -> str:
    """Return ``OWNER_ALIVE``, ``OWNER_DEAD``, or ``OWNER_UNKNOWN`` (fail-closed)."""
    status_fn = getattr(process_ops, "owner_status", None)
    if callable(status_fn):
        status = status_fn(pid, expected_token)
        if status in (OWNER_ALIVE, OWNER_DEAD, OWNER_UNKNOWN):
            return status
        return OWNER_UNKNOWN
    if not process_ops.is_alive(pid):
        return OWNER_DEAD
    if not expected_token:
        return OWNER_UNKNOWN
    actual = process_ops.start_token(pid)
    if not actual:
        return OWNER_UNKNOWN
    return OWNER_ALIVE if actual == expected_token else OWNER_DEAD


class HostProcessOps:
    """Real OS process liveness and owned-PID termination via ``hosts.system``."""

    def liveness(self, pid: int) -> bool | None:
        if pid <= 0:
            return False
        liveness_fn = getattr(system, "liveness", None)
        if liveness_fn is not None:
            return liveness_fn(pid)
        return system.is_alive(pid)

    def is_alive(self, pid: int) -> bool:
        if pid <= 0:
            return False
        return system.is_alive(pid)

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

    def owner_status(self, pid: int, expected_token: str) -> str:
        """Fail-closed owner identity check.

        Uses tri-state liveness so OS access/query failures (such as Windows
        ``ERROR_ACCESS_DENIED``) map to ``OWNER_UNKNOWN`` rather than
        ``OWNER_DEAD``. Returns ``OWNER_DEAD`` only when the PID is confirmed
        exited or confirmed recycled with a different non-empty start token.
        """
        if pid <= 0:
            return OWNER_DEAD
        alive = self.liveness(pid)
        if alive is None:
            return OWNER_UNKNOWN
        if not alive:
            return OWNER_DEAD
        if not expected_token:
            return OWNER_UNKNOWN
        actual = self.start_token(pid)
        if not actual:
            return OWNER_UNKNOWN
        return OWNER_ALIVE if actual == expected_token else OWNER_DEAD

    def matches_owner(self, pid: int, expected_token: str) -> bool:
        return self.owner_status(pid, expected_token) == OWNER_ALIVE

    def terminate_owned(
        self,
        pid: int,
        expected_token: str,
        *,
        grace_s: float = DEFAULT_TERMINATE_GRACE_S,
    ) -> bool:
        status = self.owner_status(pid, expected_token)
        if status == OWNER_DEAD:
            return True
        if status == OWNER_UNKNOWN:
            raise FenceError(
                f"refusing to terminate pid {pid}: process identity is unknown"
            )
        system.terminate(pid, grace_s=grace_s)
        post_status = self.owner_status(pid, expected_token)
        if post_status == OWNER_DEAD:
            return True
        if post_status == OWNER_UNKNOWN:
            raise FenceError(
                f"could not verify process identity for pid {pid} after terminate"
            )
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
    action: str  # joined | blocked_auth | blocked_degraded | backoff | pending_fence | claimed
    lease: LeaseRecord
    pending_fence: PendingFence | None = None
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
                    next_retry_at REAL,
                    worker_ack_at REAL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (host, role)
                );

                CREATE TABLE IF NOT EXISTS pending_fences (
                    host TEXT NOT NULL,
                    role TEXT NOT NULL,
                    prior_pid INTEGER NOT NULL,
                    prior_start_token TEXT NOT NULL DEFAULT '',
                    prior_epoch INTEGER NOT NULL,
                    fence_epoch INTEGER NOT NULL,
                    reason TEXT NOT NULL,
                    created_at REAL NOT NULL,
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
            columns = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(leases)").fetchall()
            }
            if "next_retry_at" not in columns:
                conn.execute("ALTER TABLE leases ADD COLUMN next_retry_at REAL")
            if "worker_ack_at" not in columns:
                conn.execute("ALTER TABLE leases ADD COLUMN worker_ack_at REAL")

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
            next_retry_at=row["next_retry_at"],
            updated_at=float(row["updated_at"]),
        )

    @staticmethod
    def _row_to_pending_fence(row: sqlite3.Row) -> PendingFence:
        return PendingFence(
            host=row["host"],
            role=row["role"],
            prior_pid=int(row["prior_pid"]),
            prior_start_token=row["prior_start_token"],
            prior_epoch=int(row["prior_epoch"]),
            fence_epoch=int(row["fence_epoch"]),
            reason=row["reason"],
            created_at=float(row["created_at"]),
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

    def get_pending_fence(self, host: str, role: str) -> PendingFence | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM pending_fences WHERE host = ? AND role = ?",
                (host, role),
            ).fetchone()
            return self._row_to_pending_fence(row) if row is not None else None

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

    def has_worker_ack(self, host: str, role: str, epoch: int) -> bool:
        """Return whether the spawned worker has written an epoch-matched heartbeat."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT worker_ack_at FROM leases
                WHERE host = ? AND role = ? AND epoch = ?
                """,
                (host, role, epoch),
            ).fetchone()
            return row is not None and row["worker_ack_at"] is not None

    def record_pending_fence(
        self,
        host: str,
        role: str,
        *,
        prior_pid: int,
        prior_start_token: str,
        prior_epoch: int,
        fence_epoch: int,
        reason: str,
        now: float | None = None,
    ) -> PendingFence:
        """Persist a durable pending fence for an active child process (e.g. challenge CLI)."""
        ts = time.time() if now is None else now
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO pending_fences (
                        host, role, prior_pid, prior_start_token,
                        prior_epoch, fence_epoch, reason, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        host, role, prior_pid, prior_start_token,
                        prior_epoch, fence_epoch, reason, ts,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM pending_fences WHERE host = ? AND role = ?",
                    (host, role),
                ).fetchone()
                conn.execute("COMMIT")
                return self._row_to_pending_fence(row)
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def clear_pending_fence_if_pid(
        self, host: str, role: str, prior_pid: int,
    ) -> bool:
        """Remove a pending fence only when it matches *prior_pid*."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = conn.execute(
                    "DELETE FROM pending_fences WHERE host = ? AND role = ? AND prior_pid = ?",
                    (host, role, prior_pid),
                )
                conn.execute("COMMIT")
                return cursor.rowcount > 0
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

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
                        SET heartbeat_at = ?, worker_ack_at = ?, updated_at = ?
                        WHERE host = ? AND role = ? AND epoch = ?
                        """,
                        (ts, ts, ts, host, role, epoch),
                    )
                else:
                    cursor = conn.execute(
                        """
                        UPDATE leases
                        SET heartbeat_at = ?, worker_ack_at = ?, state = ?, updated_at = ?
                        WHERE host = ? AND role = ? AND epoch = ?
                        """,
                        (ts, ts, state, ts, host, role, epoch),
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
        error_code = normalize_error_code(detail, default=ERROR_RECOVERY_FAILED) if detail else ""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = conn.execute(
                    """
                    UPDATE leases
                    SET state = ?, last_error = ?, heartbeat_at = ?, updated_at = ?
                    WHERE host = ? AND role = ? AND epoch = ?
                    """,
                    (state, error_code, ts, ts, host, role, epoch),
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
        """Atomically decide whether to join, block, resolve pending fence, or claim an epoch."""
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
                            alert_emitted, alert_message, next_retry_at, updated_at
                        ) VALUES (?, ?, NULL, '', ?, '', ?, ?, ?, '', NULL, '', 0, '', NULL, ?)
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

                # Never launch or resume while a prior fence is unresolved.
                # Still enforce the failure cap and persisted backoff without dropping the fence.
                pf_row = conn.execute(
                    "SELECT * FROM pending_fences WHERE host = ? AND role = ?",
                    (host, role),
                ).fetchone()
                if pf_row is not None:
                    pending = self._row_to_pending_fence(pf_row)
                    if not reset:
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
                                pending_fence=pending,
                                reason=ERROR_RECOVERY_CAP_REACHED,
                            )
                        if existing.next_retry_at is not None and now < existing.next_retry_at:
                            conn.execute("COMMIT")
                            return _ClaimDecision(
                                action="backoff",
                                lease=existing,
                                pending_fence=pending,
                                reason=ERROR_BACKOFF_ACTIVE,
                            )
                    conn.execute("COMMIT")
                    return _ClaimDecision(
                        action="pending_fence",
                        lease=existing,
                        pending_fence=pending,
                        prior_pid=pending.prior_pid,
                        prior_start_token=pending.prior_start_token,
                        prior_session_id=existing.session_id,
                        prior_was_alive=True,
                        reason=pending.reason,
                    )

                if not reset and existing.state == STATE_WAITING_AUTH:
                    conn.execute("COMMIT")
                    return _ClaimDecision(
                        action="blocked_auth",
                        lease=existing,
                        reason=existing.last_error or ERROR_AUTH_REQUIRED,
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
                            reason=ERROR_RECOVERY_CAP_REACHED,
                        )
                    if existing.next_retry_at is not None and now < existing.next_retry_at:
                        conn.execute("COMMIT")
                        return _ClaimDecision(
                            action="backoff",
                            lease=existing,
                            reason=ERROR_BACKOFF_ACTIVE,
                        )

                if existing.owner_pid is not None:
                    owner_state = check_owner_status(
                        process_ops, existing.owner_pid, existing.owner_start_token,
                    )
                else:
                    owner_state = OWNER_DEAD

                if owner_state == OWNER_UNKNOWN:
                    # Fail closed: unknown identity is never confirmed-dead and never killed.
                    new_epoch = existing.epoch + 1
                    alert_msg = (
                        f"Coordinator role '{role}' on '{host}' entered degraded state: "
                        f"{ERROR_UNKNOWN_PROCESS_IDENTITY}"
                    )
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO pending_fences (
                            host, role, prior_pid, prior_start_token,
                            prior_epoch, fence_epoch, reason, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            host, role, existing.owner_pid, existing.owner_start_token,
                            existing.epoch, new_epoch, ERROR_UNKNOWN_PROCESS_IDENTITY, now,
                        ),
                    )
                    conn.execute(
                        """
                        UPDATE leases
                        SET epoch = ?,
                            state = ?,
                            last_error = ?,
                            alert_emitted = 1,
                            alert_message = CASE WHEN alert_emitted = 0 THEN ? ELSE alert_message END,
                            updated_at = ?
                        WHERE host = ? AND role = ?
                        """,
                        (
                            new_epoch, STATE_DEGRADED, ERROR_UNKNOWN_PROCESS_IDENTITY,
                            alert_msg, now, host, role,
                        ),
                    )
                    conn.execute(
                        """
                        INSERT INTO fencing_events (
                            host, role, epoch, prior_pid, reason, action, detail, created_at
                        ) VALUES (?, ?, ?, ?, ?, 'fence_unknown_identity', ?, ?)
                        """,
                        (
                            host, role, new_epoch, existing.owner_pid,
                            ERROR_UNKNOWN_PROCESS_IDENTITY, ERROR_UNKNOWN_PROCESS_IDENTITY, now,
                        ),
                    )
                    updated = self._row_to_lease(conn.execute(
                        "SELECT * FROM leases WHERE host = ? AND role = ?",
                        (host, role),
                    ).fetchone())
                    conn.execute("COMMIT")
                    return _ClaimDecision(
                        action="blocked_degraded",
                        lease=updated,
                        reason=ERROR_UNKNOWN_PROCESS_IDENTITY,
                    )

                owner_alive = owner_state == OWNER_ALIVE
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

                # Owner is live and wedged (or in non-healthy state): persist durable
                # pending_fence BEFORE attempting termination, keeping owner_pid intact.
                new_epoch = existing.epoch + 1
                if owner_alive and existing.owner_pid is not None:
                    reason = "owner_wedged"
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO pending_fences (
                            host, role, prior_pid, prior_start_token,
                            prior_epoch, fence_epoch, reason, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            host, role, existing.owner_pid, existing.owner_start_token,
                            existing.epoch, new_epoch, reason, now,
                        ),
                    )
                    conn.execute(
                        """
                        UPDATE leases
                        SET epoch = ?,
                            state = ?,
                            challenge_token = '',
                            next_retry_at = NULL,
                            updated_at = ?
                        WHERE host = ? AND role = ?
                        """,
                        (new_epoch, STATE_WEDGED, now, host, role),
                    )
                    conn.execute(
                        """
                        INSERT INTO fencing_events (
                            host, role, epoch, prior_pid, reason, action, detail, created_at
                        ) VALUES (?, ?, ?, ?, ?, 'fence_pending', ?, ?)
                        """,
                        (
                            host, role, new_epoch, existing.owner_pid,
                            reason, ERROR_FENCE_PENDING, now,
                        ),
                    )
                    updated = self._row_to_lease(conn.execute(
                        "SELECT * FROM leases WHERE host = ? AND role = ?",
                        (host, role),
                    ).fetchone())
                    pending = self._row_to_pending_fence(conn.execute(
                        "SELECT * FROM pending_fences WHERE host = ? AND role = ?",
                        (host, role),
                    ).fetchone())
                    conn.execute("COMMIT")
                    return _ClaimDecision(
                        action="pending_fence",
                        lease=updated,
                        pending_fence=pending,
                        prior_pid=existing.owner_pid,
                        prior_start_token=existing.owner_start_token,
                        prior_session_id=existing.session_id,
                        prior_was_alive=True,
                        reason=reason,
                    )

                # Owner is confirmed dead (or no prior PID) -> safe to clear owner and claim.
                if existing.owner_pid is not None:
                    reason = "owner_dead"
                    event_action = "fence_dead"
                else:
                    reason = "recovery_retry" if not reset else "manual_reset"
                    event_action = "epoch_bump"

                conn.execute(
                    """
                    UPDATE leases
                    SET owner_pid = NULL,
                        owner_start_token = '',
                        epoch = ?,
                        started_at = ?,
                        heartbeat_at = ?,
                        worker_ack_at = NULL,
                        state = ?,
                        challenge_token = '',
                        next_retry_at = NULL,
                        updated_at = ?
                    WHERE host = ? AND role = ?
                    """,
                    (new_epoch, now, now, STATE_STARTING, now, host, role),
                )
                conn.execute(
                    """
                    INSERT INTO fencing_events (
                        host, role, epoch, prior_pid, reason, action, detail, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, '', ?)
                    """,
                    (
                        host, role, new_epoch, existing.owner_pid,
                        reason, event_action, now,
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
                    prior_was_alive=False,
                    reason=reason,
                )
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def resolve_pending_fence(
        self,
        host: str,
        role: str,
        fence_epoch: int,
        *,
        action: str,
        reason: str,
        target_state: str = STATE_STARTING,
        error_code: str = "",
        now: float,
    ) -> LeaseRecord:
        """Clear a durable pending fence only after the prior owner is confirmed dead."""
        safe_code = normalize_error_code(error_code, default="") if error_code else ""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                pf_row = conn.execute(
                    "SELECT * FROM pending_fences WHERE host = ? AND role = ?",
                    (host, role),
                ).fetchone()
                if pf_row is None or int(pf_row["fence_epoch"]) != fence_epoch:
                    conn.execute("ROLLBACK")
                    raise StaleEpochError(
                        f"pending fence mismatch for ({host}, {role}) at epoch={fence_epoch}"
                    )
                prior_pid = int(pf_row["prior_pid"])
                cursor = conn.execute(
                    """
                    UPDATE leases
                    SET owner_pid = NULL,
                        owner_start_token = '',
                        started_at = ?,
                        heartbeat_at = ?,
                        worker_ack_at = NULL,
                        state = ?,
                        last_error = ?,
                        next_retry_at = NULL,
                        updated_at = ?
                    WHERE host = ? AND role = ? AND epoch = ?
                    """,
                    (now, now, target_state, safe_code, now, host, role, fence_epoch),
                )
                if cursor.rowcount != 1:
                    conn.execute("ROLLBACK")
                    raise StaleEpochError(
                        f"fence resolution rejected for ({host}, {role}) at stale epoch={fence_epoch}"
                    )
                conn.execute(
                    "DELETE FROM pending_fences WHERE host = ? AND role = ?",
                    (host, role),
                )
                conn.execute(
                    """
                    INSERT INTO fencing_events (
                        host, role, epoch, prior_pid, reason, action, detail, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (host, role, fence_epoch, prior_pid, reason, action, safe_code, now),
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
        safe_detail = normalize_error_code(detail, default="") if detail else ""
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
                        safe_detail, ts,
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
        owner_pid: int,
        owner_start_token: str,
        session_id: str,
        challenge_token: str,
        now: float,
        require_worker_ack: bool = True,
    ) -> LeaseRecord:
        if owner_pid <= 0 or not owner_start_token:
            raise SupervisorError(
                "cannot mark lease ready without a live owned worker pid and start token"
            )
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                pf = conn.execute(
                    "SELECT 1 FROM pending_fences WHERE host = ? AND role = ?",
                    (host, role),
                ).fetchone()
                if pf is not None:
                    conn.execute("ROLLBACK")
                    raise FenceError(
                        f"cannot complete startup for ({host}, {role}) while pending fence is unresolved"
                    )
                if require_worker_ack:
                    ack_row = conn.execute(
                        "SELECT worker_ack_at FROM leases WHERE host = ? AND role = ? AND epoch = ?",
                        (host, role, epoch),
                    ).fetchone()
                    if ack_row is None:
                        conn.execute("ROLLBACK")
                        raise StaleEpochError(
                            f"startup completion rejected for ({host}, {role}) at stale epoch={epoch}"
                        )
                    if ack_row["worker_ack_at"] is None:
                        conn.execute("ROLLBACK")
                        raise SupervisorError(
                            f"cannot mark ({host}, {role}) ready-idle without epoch-matched worker heartbeat ack"
                        )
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
                        next_retry_at = NULL,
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
        error_code: str,
        now: float,
    ) -> tuple[LeaseRecord, bool]:
        safe_code = normalize_error_code(error_code, default=ERROR_AUTH_REQUIRED)
        alert_msg = (
            f"Coordinator role '{role}' on '{host}' requires user action: {safe_code}"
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
                has_pf = conn.execute(
                    "SELECT 1 FROM pending_fences WHERE host = ? AND role = ?",
                    (host, role),
                ).fetchone() is not None
                newly_alerted = not bool(existing["alert_emitted"])
                if has_pf:
                    conn.execute(
                        """
                        UPDATE leases
                        SET state = ?,
                            last_error = ?,
                            alert_emitted = 1,
                            alert_message = ?,
                            next_retry_at = NULL,
                            updated_at = ?
                        WHERE host = ? AND role = ? AND epoch = ?
                        """,
                        (STATE_WAITING_AUTH, safe_code, alert_msg, now, host, role, epoch),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE leases
                        SET owner_pid = NULL,
                            owner_start_token = '',
                            state = ?,
                            last_error = ?,
                            alert_emitted = 1,
                            alert_message = ?,
                            next_retry_at = NULL,
                            updated_at = ?
                        WHERE host = ? AND role = ? AND epoch = ?
                        """,
                        (STATE_WAITING_AUTH, safe_code, alert_msg, now, host, role, epoch),
                    )
                conn.execute(
                    """
                    INSERT INTO recovery_attempts (
                        host, role, epoch, outcome, detail, attempted_at
                    ) VALUES (?, ?, ?, 'auth_error', ?, ?)
                    """,
                    (host, role, epoch, safe_code, now),
                )
                if newly_alerted:
                    conn.execute(
                        """
                        INSERT INTO fencing_events (
                            host, role, epoch, prior_pid, reason, action, detail, created_at
                        ) VALUES (?, ?, ?, NULL, 'auth_error', 'auth_blocked', ?, ?)
                        """,
                        (host, role, epoch, safe_code, now),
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
        error_code: str,
        now: float,
        config: SupervisorConfig,
        rng: random.Random | None = None,
    ) -> tuple[LeaseRecord, bool]:
        """Record a failed recovery attempt, persist backoff, and degrade at cap."""
        safe_code = normalize_error_code(error_code, default=ERROR_RECOVERY_FAILED)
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
                has_pf = conn.execute(
                    "SELECT 1 FROM pending_fences WHERE host = ? AND role = ?",
                    (host, role),
                ).fetchone() is not None
                conn.execute(
                    """
                    INSERT INTO recovery_attempts (
                        host, role, epoch, outcome, detail, attempted_at
                    ) VALUES (?, ?, ?, 'failed', ?, ?)
                    """,
                    (host, role, epoch, safe_code, now),
                )
                conn.execute(
                    """
                    INSERT INTO fencing_events (
                        host, role, epoch, prior_pid, reason, action, detail, created_at
                    ) VALUES (?, ?, ?, NULL, 'recovery_failed', 'recovery_failed', ?, ?)
                    """,
                    (host, role, epoch, safe_code, now),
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
                    next_retry_at: float | None = None
                    alert_msg = (
                        f"Coordinator role '{role}' on '{host}' entered degraded state after "
                        f"{fail_count} failed recovery attempts in "
                        f"{int(config.failure_window_s // 60)}m; error_code={safe_code}"
                    )
                    if not bool(existing["alert_emitted"]):
                        newly_alerted = True
                        conn.execute(
                            """
                            INSERT INTO fencing_events (
                                host, role, epoch, prior_pid, reason, action, detail, created_at
                            ) VALUES (?, ?, ?, NULL, 'recovery_cap_reached', 'degraded_alert', ?, ?)
                            """,
                            (host, role, epoch, safe_code, now),
                        )
                else:
                    new_state = STATE_DEGRADED
                    alert_emitted = int(existing["alert_emitted"])
                    alert_msg = ""
                    delay = compute_backoff_s(
                        fail_count,
                        base_s=config.base_backoff_s,
                        max_s=config.max_backoff_s,
                        jitter_ratio=config.jitter_ratio,
                        rng=rng,
                    )
                    next_retry_at = now + delay if delay > 0 else None

                if has_pf:
                    # Preserve prior owner_pid / owner_start_token while pending_fence exists.
                    conn.execute(
                        """
                        UPDATE leases
                        SET state = ?,
                            last_error = ?,
                            alert_emitted = ?,
                            alert_message = CASE WHEN ? != '' THEN ? ELSE alert_message END,
                            next_retry_at = ?,
                            updated_at = ?
                        WHERE host = ? AND role = ? AND epoch = ?
                        """,
                        (
                            new_state, safe_code, alert_emitted, alert_msg, alert_msg,
                            next_retry_at, now, host, role, epoch,
                        ),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE leases
                        SET owner_pid = NULL,
                            owner_start_token = '',
                            state = ?,
                            last_error = ?,
                            alert_emitted = ?,
                            alert_message = CASE WHEN ? != '' THEN ? ELSE alert_message END,
                            next_retry_at = ?,
                            updated_at = ?
                        WHERE host = ? AND role = ? AND epoch = ?
                        """,
                        (
                            new_state, safe_code, alert_emitted, alert_msg, alert_msg,
                            next_retry_at, now, host, role, epoch,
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
        expected_epoch: int | None = None,
    ) -> LeaseRecord | None:
        """Manually fence or stop the current owner, persisting pending_fence before kill."""
        safe_reason = normalize_error_code(reason, default=ERROR_MANUAL_FENCE)
        prior_pid: int | None = None
        prior_token = ""
        fence_epoch: int | None = None
        needs_kill = False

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
                existing = self._row_to_lease(row)
                if expected_epoch is not None and existing.epoch != expected_epoch:
                    conn.execute("ROLLBACK")
                    raise StaleEpochError(
                        f"{action} rejected for ({host}, {role}): "
                        f"expected epoch={expected_epoch}, current epoch={existing.epoch}"
                    )

                pf_row = conn.execute(
                    "SELECT * FROM pending_fences WHERE host = ? AND role = ?",
                    (host, role),
                ).fetchone()
                if pf_row is not None:
                    pf = self._row_to_pending_fence(pf_row)
                    prior_pid = pf.prior_pid
                    prior_token = pf.prior_start_token
                    fence_epoch = pf.fence_epoch
                    needs_kill = True
                    conn.execute("COMMIT")
                else:
                    prior_pid = existing.owner_pid
                    prior_token = existing.owner_start_token
                    owner_state = (
                        check_owner_status(process_ops, prior_pid, prior_token)
                        if prior_pid is not None
                        else OWNER_DEAD
                    )
                    new_epoch = existing.epoch + 1
                    fence_epoch = new_epoch

                    if owner_state == OWNER_UNKNOWN:
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO pending_fences (
                                host, role, prior_pid, prior_start_token,
                                prior_epoch, fence_epoch, reason, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                host, role, prior_pid, prior_token,
                                existing.epoch, new_epoch, ERROR_UNKNOWN_PROCESS_IDENTITY, now,
                            ),
                        )
                        conn.execute(
                            """
                            UPDATE leases
                            SET epoch = ?,
                                state = ?,
                                last_error = ?,
                                updated_at = ?
                            WHERE host = ? AND role = ? AND epoch = ?
                            """,
                            (
                                new_epoch, STATE_DEGRADED, ERROR_UNKNOWN_PROCESS_IDENTITY,
                                now, host, role, existing.epoch,
                            ),
                        )
                        conn.execute("COMMIT")
                        raise FenceError(
                            f"refusing to {action} pid {prior_pid}: process identity is unknown"
                        )

                    if owner_state == OWNER_ALIVE and prior_pid is not None:
                        # Persist pending_fence and bump epoch BEFORE killing; preserve owner_pid.
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO pending_fences (
                                host, role, prior_pid, prior_start_token,
                                prior_epoch, fence_epoch, reason, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                host, role, prior_pid, prior_token,
                                existing.epoch, new_epoch, safe_reason, now,
                            ),
                        )
                        conn.execute(
                            """
                            UPDATE leases
                            SET epoch = ?,
                                state = ?,
                                last_error = ?,
                                next_retry_at = NULL,
                                updated_at = ?
                            WHERE host = ? AND role = ? AND epoch = ?
                            """,
                            (
                                new_epoch, STATE_WEDGED, ERROR_FENCE_PENDING,
                                now, host, role, existing.epoch,
                            ),
                        )
                        conn.execute(
                            """
                            INSERT INTO fencing_events (
                                host, role, epoch, prior_pid, reason, action, detail, created_at
                            ) VALUES (?, ?, ?, ?, ?, 'fence_pending', ?, ?)
                            """,
                            (host, role, new_epoch, prior_pid, safe_reason, ERROR_FENCE_PENDING, now),
                        )
                        conn.execute("COMMIT")
                        needs_kill = True
                    else:
                        # Owner already confirmed dead (or no owner) -> safe to clear immediately.
                        cursor = conn.execute(
                            """
                            UPDATE leases
                            SET owner_pid = NULL,
                                owner_start_token = '',
                                epoch = ?,
                                state = ?,
                                last_error = ?,
                                next_retry_at = NULL,
                                updated_at = ?
                            WHERE host = ? AND role = ? AND epoch = ?
                            """,
                            (
                                new_epoch, target_state, safe_reason,
                                now, host, role, existing.epoch,
                            ),
                        )
                        if cursor.rowcount != 1:
                            conn.execute("ROLLBACK")
                            raise StaleEpochError(
                                f"{action} rejected for ({host}, {role}) at stale epoch={existing.epoch}"
                            )
                        conn.execute(
                            """
                            INSERT INTO fencing_events (
                                host, role, epoch, prior_pid, reason, action, detail, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (host, role, new_epoch, prior_pid, safe_reason, action, safe_reason, now),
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

        if needs_kill and prior_pid is not None and fence_epoch is not None:
            killed = process_ops.terminate_owned(prior_pid, prior_token, grace_s=grace_s)
            if not killed:
                raise FenceError(
                    f"failed to confirm termination of owned pid {prior_pid} for ({host}, {role})"
                )
            return self.resolve_pending_fence(
                host,
                role,
                fence_epoch,
                action=action,
                reason=safe_reason,
                target_state=target_state,
                error_code=safe_reason,
                now=now,
            )
        return self.get_lease(host, role)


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
            pending = self.store.get_pending_fence(resolved_host, role)
            now = self._clock()
            if (
                lease is not None
                and pending is None
                and lease.state in ACTIVE_HEALTHY_STATES
                and lease.owner_pid is not None
                and check_owner_status(
                    self.process_ops, lease.owner_pid, lease.owner_start_token,
                ) == OWNER_ALIVE
                and lease.heartbeat_at is not None
                and (now - lease.heartbeat_at) <= self.config.wedge_threshold_s
            ):
                return EnsureResult(
                    action="joined",
                    lease=lease,
                    epoch=lease.epoch,
                    resumed=False,
                    detail="healthy_owner",
                )
            return EnsureResult(
                action="lock_contention",
                lease=lease,
                epoch=lease.epoch if lease is not None else 0,
                resumed=False,
                detail=ERROR_LOCK_CONTENTION,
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
                    detail="healthy_owner",
                )

            if claim.action == "blocked_auth":
                return EnsureResult(
                    action="blocked_auth",
                    lease=claim.lease,
                    epoch=claim.lease.epoch,
                    resumed=False,
                    alert_emitted=False,
                    detail=claim.lease.last_error or ERROR_AUTH_REQUIRED,
                )

            if claim.action == "blocked_degraded":
                return EnsureResult(
                    action="blocked_degraded",
                    lease=claim.lease,
                    epoch=claim.lease.epoch,
                    resumed=False,
                    alert_emitted=False,
                    detail=claim.lease.last_error or ERROR_RECOVERY_CAP_REACHED,
                )

            if claim.action == "backoff":
                if attempt + 1 < max_attempts and claim.lease.next_retry_at is not None:
                    wait_s = max(0.0, claim.lease.next_retry_at - now)
                    if wait_s > 0:
                        self._sleep(wait_s)
                    if self._clock() >= claim.lease.next_retry_at:
                        claim = self.store.claim_epoch(
                            host,
                            role,
                            now=self._clock(),
                            config=self.config,
                            process_ops=self.process_ops,
                            reset=False,
                        )
                if claim.action == "backoff":
                    return EnsureResult(
                        action="backoff",
                        lease=claim.lease,
                        epoch=claim.lease.epoch,
                        resumed=False,
                        alert_emitted=False,
                        detail=ERROR_BACKOFF_ACTIVE,
                    )

            # Resolve any durable pending fence BEFORE launching or resuming a worker.
            fenced_pid: int | None = None
            active_epoch = claim.lease.epoch
            if claim.action == "pending_fence" and claim.pending_fence is not None:
                pf = claim.pending_fence
                active_epoch = pf.fence_epoch
                try:
                    confirmed_dead = self.process_ops.terminate_owned(
                        pf.prior_pid,
                        pf.prior_start_token,
                        grace_s=self.config.terminate_grace_s,
                    )
                except FenceError:
                    lease, newly_alerted = self.store.record_recovery_failure(
                        host,
                        role,
                        active_epoch,
                        error_code=ERROR_UNKNOWN_PROCESS_IDENTITY,
                        now=self._clock(),
                        config=self.config,
                        rng=self._rng,
                    )
                    return EnsureResult(
                        action="blocked_degraded" if newly_alerted else "failed",
                        lease=lease,
                        epoch=lease.epoch,
                        resumed=False,
                        alert_emitted=newly_alerted,
                        detail=ERROR_UNKNOWN_PROCESS_IDENTITY,
                    )

                if not confirmed_dead:
                    lease, newly_alerted = self.store.record_recovery_failure(
                        host,
                        role,
                        active_epoch,
                        error_code=ERROR_FENCE_TERMINATION_UNCONFIRMED,
                        now=self._clock(),
                        config=self.config,
                        rng=self._rng,
                    )
                    last_result = EnsureResult(
                        action="blocked_degraded" if newly_alerted else "failed",
                        lease=lease,
                        epoch=lease.epoch,
                        resumed=False,
                        alert_emitted=newly_alerted,
                        detail=ERROR_FENCE_TERMINATION_UNCONFIRMED,
                    )
                    if self._recovery_cap_reached(host, role):
                        return last_result
                    continue

                fenced_pid = pf.prior_pid
                self.store.resolve_pending_fence(
                    host,
                    role,
                    active_epoch,
                    action="fence_killed",
                    reason=pf.reason,
                    target_state=STATE_STARTING,
                    now=self._clock(),
                )

            prior_session = claim.prior_session_id or None
            challenge_token = generate_challenge_token()
            challenge_prompt = build_challenge_prompt(
                role=role,
                epoch=active_epoch,
                session_id=prior_session,
                challenge_token=challenge_token,
            )

            try:
                handle = backend.start_or_resume(
                    role=role,
                    epoch=active_epoch,
                    session_id=prior_session,
                    challenge_prompt=challenge_prompt,
                    challenge_token=challenge_token,
                    cwd=cwd,
                )
            except Exception as exc:  # noqa: BLE001 - worker launch boundary
                auth_from_exc = classify_auth_code(str(exc))
                handle = WorkerHandle(
                    pid=None,
                    start_token="",
                    session_id=prior_session or "",
                    challenge_response="",
                    error="" if auth_from_exc else ERROR_WORKER_LAUNCH_FAILED,
                    auth_error=auth_from_exc or "",
                )

            # Detect auth/permission prompts on stderr, error, OR exit-0 stdout before challenge check.
            auth_code = (
                normalize_error_code(handle.auth_error, default=ERROR_AUTH_REQUIRED)
                if handle.auth_error
                else (
                    classify_auth_code(handle.error)
                    or classify_auth_code(handle.challenge_response)
                )
            )
            if auth_code:
                self._terminate_spawned_handle(handle)
                lease, newly_alerted = self.store.record_auth_failure(
                    host,
                    role,
                    active_epoch,
                    error_code=auth_code,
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

            if handle.error:
                self._terminate_spawned_handle(handle)
                err_code = normalize_error_code(handle.error, default=ERROR_WORKER_LAUNCH_FAILED)
                lease, newly_alerted = self.store.record_recovery_failure(
                    host,
                    role,
                    active_epoch,
                    error_code=err_code,
                    now=self._clock(),
                    config=self.config,
                    rng=self._rng,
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

            # Strict --resume session ID validation: must be non-empty and match requested session.
            if prior_session is not None:
                if not handle.session_id or handle.session_id != prior_session:
                    self._terminate_spawned_handle(handle)
                    lease, newly_alerted = self.store.record_recovery_failure(
                        host,
                        role,
                        active_epoch,
                        error_code=ERROR_RESUME_SESSION_MISMATCH,
                        now=self._clock(),
                        config=self.config,
                        rng=self._rng,
                    )
                    last_result = EnsureResult(
                        action="blocked_degraded" if newly_alerted else "failed",
                        lease=lease,
                        epoch=lease.epoch,
                        resumed=False,
                        fenced_pid=fenced_pid,
                        alert_emitted=newly_alerted,
                        detail=ERROR_RESUME_SESSION_MISMATCH,
                    )
                    if self._recovery_cap_reached(host, role):
                        return last_result
                    continue
            elif not handle.session_id:
                self._terminate_spawned_handle(handle)
                lease, newly_alerted = self.store.record_recovery_failure(
                    host,
                    role,
                    active_epoch,
                    error_code=ERROR_MISSING_SESSION_ID,
                    now=self._clock(),
                    config=self.config,
                    rng=self._rng,
                )
                last_result = EnsureResult(
                    action="blocked_degraded" if newly_alerted else "failed",
                    lease=lease,
                    epoch=lease.epoch,
                    resumed=False,
                    fenced_pid=fenced_pid,
                    alert_emitted=newly_alerted,
                    detail=ERROR_MISSING_SESSION_ID,
                )
                if self._recovery_cap_reached(host, role):
                    return last_result
                continue

            if not verify_challenge_response(
                handle.challenge_response,
                role=role,
                epoch=active_epoch,
                session_id=prior_session,
                challenge_token=challenge_token,
            ):
                self._terminate_spawned_handle(handle)
                lease, newly_alerted = self.store.record_recovery_failure(
                    host,
                    role,
                    active_epoch,
                    error_code=ERROR_CHALLENGE_MISMATCH,
                    now=self._clock(),
                    config=self.config,
                    rng=self._rng,
                )
                last_result = EnsureResult(
                    action="blocked_degraded" if newly_alerted else "failed",
                    lease=lease,
                    epoch=lease.epoch,
                    resumed=False,
                    fenced_pid=fenced_pid,
                    alert_emitted=newly_alerted,
                    detail=ERROR_CHALLENGE_MISMATCH,
                )
                if self._recovery_cap_reached(host, role):
                    return last_result
                continue

            # Require a proven, live, owned worker PID + start token before marking ready-idle.
            if (
                handle.pid is None
                or handle.pid <= 0
                or not handle.start_token
                or check_owner_status(
                    self.process_ops, handle.pid, handle.start_token,
                ) != OWNER_ALIVE
            ):
                lease, newly_alerted = self.store.record_recovery_failure(
                    host,
                    role,
                    active_epoch,
                    error_code=ERROR_INVALID_WORKER_OWNER,
                    now=self._clock(),
                    config=self.config,
                    rng=self._rng,
                )
                last_result = EnsureResult(
                    action="blocked_degraded" if newly_alerted else "failed",
                    lease=lease,
                    epoch=lease.epoch,
                    resumed=False,
                    fenced_pid=fenced_pid,
                    alert_emitted=newly_alerted,
                    detail=ERROR_INVALID_WORKER_OWNER,
                )
                if self._recovery_cap_reached(host, role):
                    return last_result
                continue

            # Wait for the spawned worker's first epoch-matched heartbeat ack in SQLite.
            if handle.requires_worker_ack:
                acked = self._await_worker_ack(
                    host, role, active_epoch,
                    pid=handle.pid,
                    start_token=handle.start_token,
                )
                if not acked:
                    self._terminate_spawned_handle(handle)
                    lease, newly_alerted = self.store.record_recovery_failure(
                        host,
                        role,
                        active_epoch,
                        error_code=ERROR_WORKER_ACK_TIMEOUT,
                        now=self._clock(),
                        config=self.config,
                        rng=self._rng,
                    )
                    last_result = EnsureResult(
                        action="blocked_degraded" if newly_alerted else "failed",
                        lease=lease,
                        epoch=lease.epoch,
                        resumed=False,
                        fenced_pid=fenced_pid,
                        alert_emitted=newly_alerted,
                        detail=ERROR_WORKER_ACK_TIMEOUT,
                    )
                    if self._recovery_cap_reached(host, role):
                        return last_result
                    continue

            lease = self.store.complete_startup(
                host,
                role,
                active_epoch,
                owner_pid=handle.pid,
                owner_start_token=handle.start_token,
                session_id=handle.session_id,
                challenge_token=challenge_token,
                now=self._clock(),
                require_worker_ack=handle.requires_worker_ack,
            )
            return EnsureResult(
                action="recovered" if prior_session else "started",
                lease=lease,
                epoch=lease.epoch,
                resumed=bool(prior_session),
                fenced_pid=fenced_pid,
                detail="challenge_verified",
            )

        assert last_result is not None
        return last_result

    def _await_worker_ack(
        self,
        host: str,
        role: str,
        epoch: int,
        *,
        pid: int,
        start_token: str,
    ) -> bool:
        deadline = time.monotonic() + max(0.0, self.config.worker_ack_timeout_s)
        while True:
            if self.store.has_worker_ack(host, role, epoch):
                return check_owner_status(self.process_ops, pid, start_token) == OWNER_ALIVE
            if check_owner_status(self.process_ops, pid, start_token) != OWNER_ALIVE:
                return False
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

    def _terminate_spawned_handle(self, handle: WorkerHandle) -> None:
        if handle.pid is None or handle.pid <= 0 or not handle.start_token:
            return
        try:
            self.process_ops.terminate_owned(
                handle.pid,
                handle.start_token,
                grace_s=self.config.terminate_grace_s,
            )
        except FenceError:
            pass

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
            owner_state = (
                check_owner_status(
                    self.process_ops, lease.owner_pid, lease.owner_start_token,
                )
                if lease.owner_pid is not None
                else OWNER_DEAD
            )
            alive = owner_state == OWNER_ALIVE
            pending = self.store.get_pending_fence(lease.host, lease.role)
            heartbeat_age = (
                round(now - lease.heartbeat_at, 3)
                if lease.heartbeat_at is not None
                else None
            )
            effective_state = lease.state
            if owner_state == OWNER_UNKNOWN:
                effective_state = STATE_DEGRADED
            elif (
                lease.state in ACTIVE_HEALTHY_STATES
                and alive
                and heartbeat_age is not None
                and heartbeat_age > self.config.wedge_threshold_s
            ):
                effective_state = STATE_WEDGED
            results.append({
                **lease.to_dict(),
                "owner_alive": alive,
                "owner_status": owner_state,
                "pending_fence": pending.to_dict() if pending is not None else None,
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
        reason: str = ERROR_MANUAL_FENCE,
        expected_epoch: int | None = None,
    ) -> LeaseRecord | None:
        resolved_host = host or default_host_id()
        lock_path = self._lock_path(resolved_host, role)
        try:
            lock_ctx = system.exclusive_lock(
                lock_path,
                blocking=False,
                kind="supervisor-role-lock",
                operation=f"fence:{role}",
            )
            with lock_ctx:
                return self.store.fence_or_stop(
                    resolved_host,
                    role,
                    action="fence_manual",
                    reason=reason,
                    target_state=STATE_WEDGED,
                    now=self._clock(),
                    process_ops=self.process_ops,
                    grace_s=self.config.terminate_grace_s,
                    expected_epoch=expected_epoch,
                )
        except system.LockBusy as exc:
            raise LockContentionError(
                f"role lock busy while fencing ({resolved_host}, {role})"
            ) from exc

    def stop(
        self,
        role: str,
        *,
        host: str | None = None,
        reason: str = ERROR_STOPPED,
        expected_epoch: int | None = None,
    ) -> LeaseRecord | None:
        resolved_host = host or default_host_id()
        lock_path = self._lock_path(resolved_host, role)
        try:
            lock_ctx = system.exclusive_lock(
                lock_path,
                blocking=False,
                kind="supervisor-role-lock",
                operation=f"stop:{role}",
            )
            with lock_ctx:
                return self.store.fence_or_stop(
                    resolved_host,
                    role,
                    action="stopped",
                    reason=reason,
                    target_state=STATE_DEGRADED,
                    now=self._clock(),
                    process_ops=self.process_ops,
                    grace_s=self.config.terminate_grace_s,
                    expected_epoch=expected_epoch,
                )
        except system.LockBusy as exc:
            raise LockContentionError(
                f"role lock busy while stopping ({resolved_host}, {role})"
            ) from exc


_AUTHORITATIVE_SESSION_EVENT_TYPES = frozenset({
    "session.start",
    "session.resume",
    "session.info",
    "result",
})


def _parse_copilot_json_stream(stdout: str) -> tuple[str, str, bool]:
    """Parse ``copilot --output-format json`` JSONL events strictly.

    Returns ``(session_id, final_assistant_message, session_conflict)``.
    ``sessionId`` is read ONLY from authoritative session lifecycle metadata
    events (``session.start``, ``session.resume``, ``session.info``, ``result``),
    and conflicting authoritative session IDs are rejected.
    """
    authoritative_session_ids: set[str] = set()
    final_assistant_message = ""
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        event_type = str(event.get("type", ""))
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        if event_type in _AUTHORITATIVE_SESSION_EVENT_TYPES:
            for container in (data, event):
                for key in ("sessionId", "session_id"):
                    val = container.get(key)
                    if isinstance(val, str) and val.strip():
                        authoritative_session_ids.add(val.strip())
        if event_type == "assistant.message":
            content = data.get("content")
            if not isinstance(content, str):
                content = event.get("content")
            if isinstance(content, str):
                final_assistant_message = content.strip()
    if len(authoritative_session_ids) > 1:
        return "", final_assistant_message, True
    session_id = next(iter(authoritative_session_ids), "")
    return session_id, final_assistant_message, False


def _extract_copilot_json_response(stdout: str) -> tuple[str, str]:
    """Extract ``(session_id, final_assistant_message)`` from ``copilot --output-format json``.

    Only structured JSONL events are inspected: authoritative session lifecycle
    metadata for ``sessionId`` (rejecting conflicts) and the final
    ``assistant.message`` event's ``data.content``.
    """
    session_id, message, conflict = _parse_copilot_json_stream(stdout)
    if conflict:
        return "", message
    return session_id, message


class SupervisedWorker:
    """Epoch-fenced worker handle for heartbeats and guarded actions."""

    def __init__(
        self,
        store: LeaseStore,
        *,
        host: str,
        role: str,
        epoch: int,
    ) -> None:
        self.store = store
        self.host = host
        self.role = role
        self.epoch = epoch

    def heartbeat(
        self, *, state: str | None = None, now: float | None = None,
    ) -> LeaseRecord:
        return self.store.heartbeat(
            self.host, self.role, self.epoch, state=state, now=now,
        )

    def run_fenced_action(self, action: Callable[[], object]) -> object:
        """Verify epoch before and after *action*; raises ``StaleEpochError`` if fenced."""
        self.store.assert_epoch(self.host, self.role, self.epoch)
        result = action()
        self.store.assert_epoch(self.host, self.role, self.epoch)
        return result


def run_worker_loop(
    db_path: Path,
    *,
    host: str,
    role: str,
    epoch: int,
    heartbeat_interval_s: float = DEFAULT_WORKER_HEARTBEAT_S,
    max_ticks: int | None = None,
) -> int:
    """Run the owned supervisor worker heartbeat loop until fenced."""
    store = LeaseStore(db_path)
    worker = SupervisedWorker(store, host=host, role=role, epoch=epoch)
    interval = max(0.1, heartbeat_interval_s)
    ticks = 0
    while max_ticks is None or ticks < max_ticks:
        try:
            worker.heartbeat()
        except StaleEpochError:
            return 0
        ticks += 1
        if max_ticks is not None and ticks >= max_ticks:
            return 0
        time.sleep(interval)
    return 0


class CopilotCliBackend:
    """Real headless GitHub Copilot CLI backend (``copilot -p`` / ``--resume``).

    Executes a single non-interactive startup/recovery challenge turn via
    ``copilot -p`` with ``--output-format json`` and ``--no-ask-user``, then
    spawns a genuinely owned supervisor worker process that maintains the
    epoch-fenced local heartbeat while idle.
    No secrets are placed in prompts or CLI arguments.
    """

    def __init__(
        self,
        *,
        executable: str | None = None,
        model: str | None = None,
        timeout_s: float = DEFAULT_CHALLENGE_TIMEOUT_S,
        copilot_home: Path | None = None,
        state_dir: Path | None = None,
        host: str | None = None,
        heartbeat_interval_s: float = DEFAULT_WORKER_HEARTBEAT_S,
        process_ops: ProcessOps | None = None,
    ) -> None:
        self.executable = executable
        self.model = model
        self.timeout_s = timeout_s
        self.copilot_home = copilot_home
        self.state_dir = (
            Path(state_dir) if state_dir is not None else default_state_dir()
        ).resolve()
        self.host = host or default_host_id()
        self.heartbeat_interval_s = heartbeat_interval_s
        self._process_ops = process_ops or HostProcessOps()

    def _resolve_executable(self) -> str:
        if self.executable:
            return self.executable
        return system.pin_executable("copilot")

    def _db_path(self) -> Path:
        return (self.state_dir / "leases.db").resolve()

    def _spawn_owned_worker(
        self, *, role: str, epoch: int, cwd: Path,
    ) -> tuple[int, str]:
        db_path = self._db_path()
        argv = [
            sys.executable,
            "-m", "agents_live.runtime.supervisor",
            "--worker",
            "--db", str(db_path),
            "--host", self.host,
            "--role", role,
            "--epoch", str(epoch),
            "--heartbeat-interval", str(self.heartbeat_interval_s),
        ]
        proc = system.spawn_detached(
            argv,
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        token = self._process_ops.start_token(proc.pid)
        return proc.pid, token

    @staticmethod
    def _abort_unreleased_gate(proc: subprocess.Popen[bytes]) -> None:
        """Close stdin without sending GO, wait/kill the gate wrapper, and close pipes."""
        if proc.stdin is not None:
            with contextlib.suppress(OSError):
                proc.stdin.close()
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                proc.wait(timeout=2.0)
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                with contextlib.suppress(OSError):
                    pipe.close()

    def _run_journaled_challenge(
        self,
        argv: list[str],
        *,
        role: str,
        epoch: int,
        cwd: Path,
        env: dict[str, str],
    ) -> tuple[int | None, str, str, str]:
        """Spawn a gated wrapper, journal its PID/token BEFORE releasing it to exec the CLI.

        The wrapper blocks on stdin waiting for ``GO\\n`` and exits without ever
        launching ``argv`` on EOF or mismatch. Thus a supervisor crash or
        ``pending_fences`` commit failure before ``GO\\n`` can never leave an
        untracked ``copilot --resume`` running.

        Returns ``(returncode, stdout, stderr, error_code)``.
        """
        store = LeaseStore(self._db_path())
        gate_argv = [
            sys.executable,
            "-m",
            "agents_live.runtime.supervisor",
            "--challenge-gate",
            "--",
            *argv,
        ]
        try:
            proc = system.spawn_detached(
                gate_argv,
                cwd=str(cwd),
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except OSError:
            return None, "", "", ERROR_WORKER_LAUNCH_FAILED

        child_pid = proc.pid
        child_token = ""
        journaled = False
        try:
            child_token = self._process_ops.start_token(child_pid)
            if not child_token:
                self._abort_unreleased_gate(proc)
                return None, "", "", ERROR_WORKER_LAUNCH_FAILED
            store.record_pending_fence(
                self.host,
                role,
                prior_pid=child_pid,
                prior_start_token=child_token,
                prior_epoch=epoch,
                fence_epoch=epoch,
                reason="challenge_in_flight",
            )
            journaled = True
            raw_out, raw_err = proc.communicate(
                input=CHALLENGE_GATE_RELEASE_TOKEN,
                timeout=self.timeout_s,
            )
            stdout = raw_out.decode("utf-8", errors="replace") if isinstance(raw_out, bytes) else (raw_out or "")
            stderr = raw_err.decode("utf-8", errors="replace") if isinstance(raw_err, bytes) else (raw_err or "")
            return proc.returncode, stdout, stderr, ""
        except subprocess.TimeoutExpired:
            with contextlib.suppress(FenceError):
                self._process_ops.terminate_owned(
                    child_pid, child_token, grace_s=DEFAULT_TERMINATE_GRACE_S,
                )
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                proc.wait(timeout=2.0)
            return None, "", "", ERROR_WORKER_TIMEOUT
        except BaseException:
            if not journaled:
                self._abort_unreleased_gate(proc)
            else:
                with contextlib.suppress(FenceError):
                    self._process_ops.terminate_owned(
                        child_pid, child_token, grace_s=DEFAULT_TERMINATE_GRACE_S,
                    )
                with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                    proc.wait(timeout=2.0)
            raise
        finally:
            if journaled and check_owner_status(self._process_ops, child_pid, child_token) == OWNER_DEAD:
                store.clear_pending_fence_if_pid(self.host, role, child_pid)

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
        except system.ExecutableNotFound:
            return WorkerHandle(
                pid=None,
                start_token="",
                session_id="",
                challenge_response="",
                error=ERROR_EXECUTABLE_NOT_FOUND,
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

        returncode, stdout, stderr, launch_error = self._run_journaled_challenge(
            argv, role=role, epoch=epoch, cwd=cwd, env=env,
        )
        if launch_error:
            return WorkerHandle(
                pid=None,
                start_token="",
                session_id="",
                challenge_response="",
                error=launch_error,
            )

        parsed_session, response_text, session_conflict = _parse_copilot_json_stream(stdout)

        # Detect auth/permission/untrusted prompts on stderr OR stdout even when exit code is 0.
        auth_code = (
            classify_auth_code(stderr)
            or classify_auth_code(response_text)
            or classify_auth_code(stdout)
        )
        if auth_code is not None:
            return WorkerHandle(
                pid=None,
                start_token="",
                session_id="",
                challenge_response="",
                auth_error=auth_code,
            )

        if returncode != 0:
            return WorkerHandle(
                pid=None,
                start_token="",
                session_id="",
                challenge_response="",
                error=ERROR_WORKER_LAUNCH_FAILED,
            )

        if session_conflict:
            return WorkerHandle(
                pid=None,
                start_token="",
                session_id="",
                challenge_response=response_text,
                error=ERROR_SESSION_ID_CONFLICT,
            )

        if session_id is not None:
            if not parsed_session or parsed_session != session_id:
                return WorkerHandle(
                    pid=None,
                    start_token="",
                    session_id=parsed_session,
                    challenge_response=response_text,
                    error=ERROR_RESUME_SESSION_MISMATCH,
                )
        elif not parsed_session:
            return WorkerHandle(
                pid=None,
                start_token="",
                session_id="",
                challenge_response=response_text,
                error=ERROR_MISSING_SESSION_ID,
            )

        if not verify_challenge_response(
            response_text,
            role=role,
            epoch=epoch,
            session_id=session_id,
            challenge_token=challenge_token,
        ):
            return WorkerHandle(
                pid=None,
                start_token="",
                session_id=parsed_session,
                challenge_response=response_text,
                error=ERROR_CHALLENGE_MISMATCH,
            )

        worker_pid, start_token = self._spawn_owned_worker(
            role=role, epoch=epoch, cwd=cwd,
        )
        return WorkerHandle(
            pid=worker_pid,
            start_token=start_token,
            session_id=parsed_session,
            challenge_response=response_text,
            requires_worker_ack=True,
        )


CHALLENGE_GATE_RELEASE_TOKEN = b"GO\n"


def _run_challenge_gate(child_argv: list[str]) -> int:
    """Block until the supervisor writes ``GO\\n`` on stdin after committing pending_fences.

    Any EOF (parent crash/close) or non-matching line exits immediately without
    ever executing ``child_argv``.
    """
    if not child_argv:
        return 2
    try:
        line = sys.stdin.buffer.readline()
    except OSError:
        return 2
    if line != CHALLENGE_GATE_RELEASE_TOKEN:
        return 2
    return system.exec_or_run_bound_child(child_argv)


def _worker_cli_main(argv: list[str] | None = None) -> int:
    import argparse

    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0] == "--challenge-gate":
        rest = raw[1:]
        if rest and rest[0] == "--":
            rest = rest[1:]
        return _run_challenge_gate(rest)

    parser = argparse.ArgumentParser(prog="agents_live.runtime.supervisor")
    parser.add_argument("--worker", action="store_true", required=True)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--host", required=True)
    parser.add_argument("--role", required=True)
    parser.add_argument("--epoch", type=int, required=True)
    parser.add_argument(
        "--heartbeat-interval", type=float, default=DEFAULT_WORKER_HEARTBEAT_S,
    )
    args = parser.parse_args(raw)
    return run_worker_loop(
        args.db,
        host=args.host,
        role=args.role,
        epoch=args.epoch,
        heartbeat_interval_s=args.heartbeat_interval,
    )


if __name__ == "__main__":
    raise SystemExit(_worker_cli_main())
