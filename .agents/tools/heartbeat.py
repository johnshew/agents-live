# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Deterministic coordinator heartbeat & watchdog for standalone repositories.

Runs pluggable, read-only checks on a scheduled cadence, writes a liveness tick
(``last_tick_utc``) to its own state file, and supports an independent
lock-free ``--watchdog`` mode that reads only the tick file.

Usage:
  python .agents/tools/heartbeat.py
      [--config PATH] [--state .local/heartbeat-state.json]
      [--sleep SECONDS] [--repo-root PATH]
      [--board-watch] [--board-state PATH] [--board-repo OWNER/REPO]
      [--board-issue N] [--board-session TAG]... [--board-only-to NAME]...
      [--markers-dir PATH]... [--marker PATH]... [--marker-glob PATTERN]
      [--manifest PATH] [--sync-branch main] [--sync-local-only]
      [--job NAME=PATH:MAX_AGE_SECONDS]...
      [--hook CMD]... [--error-threshold N]

  python .agents/tools/heartbeat.py --watchdog
      [--state .local/heartbeat-state.json]
      [--max-age 600] [--sleep SECONDS]

Exit codes:
  Heartbeat pass:
    0  Nominal (silent), or another heartbeat instance holds the lock.
    1  One or more new findings (one concise, content-free line each).
    2  Check error / fatal failure (one ERROR line each).
  Watchdog (--watchdog):
    0  last_tick_utc is within --max-age seconds (silent).
    1  last_tick_utc is stale, state file is missing, or state is unreadable
       (one STALE heartbeat line).
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import importlib.util
import json
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

DEFAULT_STATE = Path(".local") / "heartbeat-state.json"
DEFAULT_MAX_AGE_SECONDS = 600
DEFAULT_REPEAT_INTERVAL_SECONDS = 3600
DEFAULT_HOOK_TIMEOUT_SECONDS = 30
DEFAULT_BOARD_TIMEOUT_SECONDS = 30
MAX_FUTURE_SKEW_SECONDS = 60
STATE_REPLACE_ATTEMPTS = 5
STATE_REPLACE_BACKOFF_SECONDS = 0.02
DEFAULT_OK_STATUSES: tuple[str, ...] = ("ok", "success", "healthy", "passed", "nominal")
DEFAULT_TIMESTAMP_FIELDS: tuple[str, ...] = (
    "last_success_utc",
    "last_check_utc",
    "last_tick_utc",
    "updated_at",
    "timestamp",
)
MAX_LINE_LENGTH = 200

_LOCK_CONTENTION_ERRNOS = frozenset(
    {errno.EACCES, errno.EAGAIN, getattr(errno, "EWOULDBLOCK", errno.EAGAIN)}
)

_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"
)
_QUOTED_WIN_PATH_RE = re.compile(r"""["'][A-Za-z]:[\\/][^"'`<>|\r\n]+["']""")
_PATH_SEG_CHAR = r"""[^\s"'`<>|/\\:;,\[\]=]"""
_PATH_FINAL_SEG = (
    rf"""(?:{_PATH_SEG_CHAR}+(?:[ ]+{_PATH_SEG_CHAR}+)*\.[A-Za-z0-9]{{1,10}}|[^\s"'`<>|/\\]+)"""
)
_UNQUOTED_WIN_PATH_RE = re.compile(
    rf"""(?<![A-Za-z0-9_])[A-Za-z]:[\\/](?:{_PATH_SEG_CHAR}+(?:[ ]+{_PATH_SEG_CHAR}+)*[\\/])*{_PATH_FINAL_SEG}"""
)
_UNC_PATH_RE = re.compile(r"""(?<!:)\\\\[^\s'"`<>|]+""")
_QUOTED_UNIX_PATH_RE = re.compile(
    r"""["']/(?:[^"'`<>|\r\n/]+/)+[^"'`<>|\r\n/]+["']"""
)
_UNIX_ABS_PATH_RE = re.compile(
    rf"""(?<![\w:/])/(?:{_PATH_SEG_CHAR}+(?:[ ]+{_PATH_SEG_CHAR}+)*/)+{_PATH_FINAL_SEG}"""
)
_GIT_BASH_PATH_RE = re.compile(
    rf"""(?<![\w:/])/[a-zA-Z]/(?:{_PATH_SEG_CHAR}+(?:[ ]+{_PATH_SEG_CHAR}+)*/)*{_PATH_FINAL_SEG}"""
)
_SECRET_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\b(?:sk|pk)_(?:live|test|proj|ant)_[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}\b"),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(
        r"(?i)\b(?:client_secret|api_key|access_token|refresh_token|password)\s*[:=]\s*\S+"
    ),
)


class LockHeldError(RuntimeError):
    """Raised when another heartbeat process already holds the OS lock."""


def _is_lock_contention(exc: OSError) -> bool:
    if sys.platform == "win32" and isinstance(exc, PermissionError):
        return True
    return exc.errno in _LOCK_CONTENTION_ERRNOS


@contextmanager
def exclusive_file_lock(lock_path: Path) -> Iterator[None]:
    """Acquire a non-blocking exclusive OS lock on ``lock_path``."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.touch(exist_ok=True)
    handle = lock_path.open("r+b", buffering=0)
    locked = False
    try:
        if sys.platform == "win32":
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                locked = True
            except OSError as exc:
                if _is_lock_contention(exc):
                    raise LockHeldError("heartbeat lock already held") from exc
                raise
        else:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except OSError as exc:
                if _is_lock_contention(exc):
                    raise LockHeldError("heartbeat lock already held") from exc
                raise
        yield
    finally:
        if locked:
            try:
                if sys.platform == "win32":
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()


def utc_now() -> datetime:
    return datetime.now(UTC)


def format_utc(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_timestamp(value: Any) -> datetime | None:
    """Parse an ISO-8601 string or numeric epoch seconds into UTC datetime."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _local_host_tokens() -> tuple[str, ...]:
    """Return local host identifiers to scrub from emitted health lines."""
    candidates: list[str] = []
    for raw in (
        socket.gethostname(),
        os.environ.get("COMPUTERNAME", ""),
        os.environ.get("HOSTNAME", ""),
    ):
        value = raw.strip()
        if not value:
            continue
        candidates.append(value)
        if "." in value:
            short = value.split(".", 1)[0].strip()
            if short:
                candidates.append(short)
    seen: set[str] = set()
    ordered: list[str] = []
    for item in sorted(candidates, key=len, reverse=True):
        key = item.lower()
        if len(key) < 3 or key in seen:
            continue
        seen.add(key)
        ordered.append(item)
    return tuple(ordered)


def sanitize_line(text: str, limit: int = MAX_LINE_LENGTH) -> str:
    """Return a single printable, content-free line bounded to ``limit`` chars."""
    first = text.replace("\r", " ").replace("\n", " ")
    cleaned = "".join(ch for ch in first if ch.isprintable()).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    for pattern in _SECRET_RES:
        cleaned = pattern.sub("[redacted]", cleaned)
    cleaned = _EMAIL_RE.sub("[email]", cleaned)
    cleaned = _QUOTED_WIN_PATH_RE.sub("[path]", cleaned)
    cleaned = _UNQUOTED_WIN_PATH_RE.sub("[path]", cleaned)
    cleaned = _UNC_PATH_RE.sub("[path]", cleaned)
    cleaned = _QUOTED_UNIX_PATH_RE.sub("[path]", cleaned)
    cleaned = _UNIX_ABS_PATH_RE.sub("[path]", cleaned)
    cleaned = _GIT_BASH_PATH_RE.sub("[path]", cleaned)
    for host in _local_host_tokens():
        cleaned = re.sub(
            rf"(?<![A-Za-z0-9_-]){re.escape(host)}(?![A-Za-z0-9_-])",
            "[host]",
            cleaned,
            flags=re.IGNORECASE,
        )
    return cleaned[:limit]


def load_state(state_path: Path) -> dict[str, Any]:
    if not state_path.exists():
        return {}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}


def _split_command(raw: str, *, posix: bool | None = None) -> tuple[str, ...]:
    """Split a command string cross-platform, stripping matched quotes on Windows."""
    use_posix = (os.name != "nt") if posix is None else posix
    tokens = shlex.split(raw, posix=use_posix)
    if not use_posix:
        cleaned: list[str] = []
        for token in tokens:
            if len(token) >= 2 and token[0] == token[-1] and token[0] in ("'", '"'):
                token = token[1:-1]
            cleaned.append(token)
        tokens = cleaned
    return tuple(tokens)


def save_state(
    state_path: Path,
    state: dict[str, Any],
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(state_path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    for attempt in range(STATE_REPLACE_ATTEMPTS):
        try:
            tmp.replace(state_path)
            return
        except PermissionError:
            if attempt + 1 >= STATE_REPLACE_ATTEMPTS:
                raise
            sleep_fn(STATE_REPLACE_BACKOFF_SECONDS * (attempt + 1))


def _load_sync_common_module() -> Any:
    """Load sibling ``sync_common.py`` without requiring package installation."""
    try:
        import sync_common  # type: ignore[import-not-found]

        return sync_common
    except ImportError:
        sibling = Path(__file__).resolve().with_name("sync_common.py")
        if not sibling.exists():
            raise RuntimeError("sync_common.py not found alongside heartbeat.py")
        spec = importlib.util.spec_from_file_location("sync_common", sibling)
        if spec is None or spec.loader is None:
            raise RuntimeError("unable to load sync_common.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module


class MaxRuntimeExpiredError(RuntimeError):
    """Raised when a heartbeat pass exceeds ``--max-runtime`` during subprocess launch."""


_ACTIVE_CHILDREN_LOCK = threading.Lock()
_ACTIVE_CHILDREN: dict[int, tuple[subprocess.Popen[str], int | None]] = {}
_SHUTTING_DOWN = False


def _reset_shutdown_state() -> None:
    global _SHUTTING_DOWN
    with _ACTIVE_CHILDREN_LOCK:
        _SHUTTING_DOWN = False


def _is_shutting_down() -> bool:
    with _ACTIVE_CHILDREN_LOCK:
        return _SHUTTING_DOWN


def _win32_create_job_for_pid(pid: int) -> int | None:
    """Create a Windows Job Object and assign ``pid`` so the whole child tree can be terminated."""
    if sys.platform != "win32" or pid <= 0:
        return None
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        kernel32.CreateJobObjectW.restype = ctypes.c_void_p
        kernel32.OpenProcess.restype = ctypes.c_void_p
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        proc_handle = kernel32.OpenProcess(0x0101, False, int(pid))
        if not proc_handle:
            kernel32.CloseHandle(ctypes.c_void_p(job))
            return None
        try:
            ok = kernel32.AssignProcessToJobObject(
                ctypes.c_void_p(job), ctypes.c_void_p(proc_handle)
            )
        finally:
            kernel32.CloseHandle(ctypes.c_void_p(proc_handle))
        if not ok:
            kernel32.CloseHandle(ctypes.c_void_p(job))
            return None
        return int(job)
    except Exception:
        return None


def _win32_terminate_and_close_job(job_handle: int | None) -> bool:
    if sys.platform != "win32" or not job_handle:
        return False
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        ok = bool(kernel32.TerminateJobObject(ctypes.c_void_p(job_handle), 9))
        kernel32.CloseHandle(ctypes.c_void_p(job_handle))
        return ok
    except Exception:
        return False


def _win32_close_job(job_handle: int | None) -> None:
    if sys.platform != "win32" or not job_handle:
        return
    try:
        import ctypes

        ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(job_handle))
    except Exception:
        pass


def _terminate_child_tree(proc: subprocess.Popen[str], job_handle: int | None) -> None:
    """Terminate ``proc`` and its entire descendant process tree."""
    pid = getattr(proc, "pid", None)
    if sys.platform == "win32":
        if job_handle:
            _win32_terminate_and_close_job(job_handle)
        if isinstance(pid, int) and pid > 0 and proc.poll() is None:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                    check=False,
                    creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW", 0)),
                )
            except Exception:
                pass
    else:
        if isinstance(pid, int) and pid > 0:
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                pass
    try:
        if proc.poll() is None:
            proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=2)
    except Exception:
        pass


def _begin_shutdown_and_terminate_children() -> None:
    """Mark shutdown under the active-child lock and terminate all tracked descendants."""
    global _SHUTTING_DOWN
    while True:
        with _ACTIVE_CHILDREN_LOCK:
            _SHUTTING_DOWN = True
            if not _ACTIVE_CHILDREN:
                return
            entries = list(_ACTIVE_CHILDREN.values())
            _ACTIVE_CHILDREN.clear()
        for proc, job_handle in entries:
            _terminate_child_tree(proc, job_handle)


def _terminate_all_active_children() -> None:
    """Terminate all tracked child subprocesses and their descendants."""
    _begin_shutdown_and_terminate_children()


def _run_subprocess(
    cmd: Sequence[str],
    *,
    cwd: Path | None = None,
    timeout: int = DEFAULT_HOOK_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    popen_kwargs: dict[str, Any] = {
        "cwd": str(cwd) if cwd is not None else None,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
    else:
        popen_kwargs["start_new_session"] = True
    with _ACTIVE_CHILDREN_LOCK:
        if _SHUTTING_DOWN:
            raise MaxRuntimeExpiredError("max runtime expired")
        proc = subprocess.Popen(list(cmd), **popen_kwargs)
        job_handle = _win32_create_job_for_pid(proc.pid) if sys.platform == "win32" else None
        _ACTIVE_CHILDREN[proc.pid] = (proc, job_handle)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        if _is_shutting_down():
            raise MaxRuntimeExpiredError("max runtime expired")
        return subprocess.CompletedProcess(list(cmd), proc.returncode, stdout, stderr)
    except subprocess.TimeoutExpired:
        with _ACTIVE_CHILDREN_LOCK:
            owned = _ACTIVE_CHILDREN.pop(proc.pid, None)
        if owned is not None:
            _terminate_child_tree(owned[0], owned[1])
        raise
    finally:
        with _ACTIVE_CHILDREN_LOCK:
            owned = _ACTIVE_CHILDREN.pop(proc.pid, None)
        if owned is not None and owned[1] is not None:
            _win32_close_job(owned[1])


@dataclass(frozen=True)
class BoardConfig:
    enabled: bool = False
    script: Path | None = None
    repo: str | None = None
    issue: int | None = None
    state: Path | None = None
    gh_user: str | None = None
    sessions: tuple[str, ...] = ()
    only_to: tuple[str, ...] = ()
    ignore_prefixes: tuple[str, ...] = ()
    extra_args: tuple[str, ...] = ()
    timeout: int = DEFAULT_BOARD_TIMEOUT_SECONDS


@dataclass(frozen=True)
class MarkersConfig:
    dirs: tuple[Path, ...] = ()
    files: tuple[Path, ...] = ()
    glob: str = "*"


@dataclass(frozen=True)
class PackDriftConfig:
    manifest: Path | None = None
    repo_root: Path | None = None
    branch: str = "main"
    local_only: bool = False
    gh_user: str | None = None
    alert_owner: str | None = None
    role_id: str | None = None
    lease_path: Path | None = None
    lease_ttl_seconds: int = 0
    remote_error_threshold: int = 3
    remote_timeout: float = 8.0


@dataclass(frozen=True)
class JobSpec:
    name: str
    path: Path
    max_age_seconds: int
    timestamp_field: str | None = None
    status_field: str | None = None
    ok_values: tuple[str, ...] = DEFAULT_OK_STATUSES


@dataclass(frozen=True)
class HookSpec:
    name: str
    command: tuple[str, ...]
    cwd: Path | None = None
    timeout: int = DEFAULT_HOOK_TIMEOUT_SECONDS
    content_free: bool = False


@dataclass
class HeartbeatConfig:
    state: Path = DEFAULT_STATE
    repo_root: Path | None = None
    board: BoardConfig = field(default_factory=BoardConfig)
    markers: MarkersConfig = field(default_factory=MarkersConfig)
    pack_drift: PackDriftConfig = field(default_factory=PackDriftConfig)
    jobs: tuple[JobSpec, ...] = ()
    hooks: tuple[HookSpec, ...] = ()
    error_threshold: int = 1
    gap_seconds: int | None = None
    write_tick: bool = True
    repeat_interval: int = DEFAULT_REPEAT_INTERVAL_SECONDS
    typed_health: bool = False
    emit_recovery: bool = False
    outbox: Path | None = None
    max_runtime: float | None = None


@dataclass
class CheckOutcome:
    name: str
    findings: list[str] = field(default_factory=list)
    active: dict[str, tuple[str, str]] = field(default_factory=dict)
    error: str | None = None
    skipped: bool = False
    fingerprints: dict[str, dict[str, str]] = field(default_factory=dict)
    health_details: dict[str, str] = field(default_factory=dict)
    remote_error: str | None = None


SubprocessRunner = Callable[..., subprocess.CompletedProcess[str]]
SyncChecker = Callable[..., tuple[int, list[str]]]


def _resolve_path(raw: str | Path, base: Path | None) -> Path:
    path = Path(raw)
    if path.is_absolute() or base is None:
        return path
    return base / path


def check_board(
    cfg: BoardConfig,
    *,
    runner: SubprocessRunner = _run_subprocess,
    repo_root: Path | None = None,
) -> CheckOutcome:
    """Invoke ``board_watch.py --once`` and relay findings or errors."""
    if not cfg.enabled:
        return CheckOutcome("board")
    script = cfg.script or Path(__file__).resolve().with_name("board_watch.py")
    if not script.exists():
        return CheckOutcome("board", error="board_watch.py not found")
    cmd: list[str] = [sys.executable, str(script), "--once"]
    if cfg.repo:
        cmd.extend(["--repo", cfg.repo])
    if cfg.issue is not None:
        cmd.extend(["--issue", str(cfg.issue)])
    if cfg.state is not None:
        cmd.extend(["--state", str(cfg.state)])
    if cfg.gh_user:
        cmd.extend(["--gh-user", cfg.gh_user])
    for session in cfg.sessions:
        cmd.extend(["--session", session])
    for target in cfg.only_to:
        cmd.extend(["--only-to", target])
    for prefix in cfg.ignore_prefixes:
        cmd.extend(["--ignore-prefix", prefix])
    cmd.extend(cfg.extra_args)

    try:
        proc = runner(cmd, cwd=repo_root, timeout=cfg.timeout)
    except subprocess.TimeoutExpired:
        return CheckOutcome("board", error=f"board_watch timed out after {cfg.timeout}s")
    except OSError as exc:
        return CheckOutcome("board", error=f"board_watch failed to start: {type(exc).__name__}")

    lines = [sanitize_line(line) for line in proc.stdout.splitlines() if line.strip()]
    if proc.returncode == 0:
        return CheckOutcome("board")
    if proc.returncode == 1:
        if not lines:
            return CheckOutcome("board", findings=["BOARD new activity detected"])
        return CheckOutcome("board", findings=lines)
    # Never forward raw stderr in alerts; use a fixed reason code.
    return CheckOutcome(
        "board",
        error=f"board_watch_exit_{proc.returncode}",
    )


def check_markers(
    cfg: MarkersConfig,
    *,
    repo_root: Path | None = None,
) -> CheckOutcome:
    """Discover completed worker done-markers as active findings."""
    if not cfg.dirs and not cfg.files:
        return CheckOutcome("markers")

    discovered: dict[str, Path] = {}
    for directory in cfg.dirs:
        if not directory.exists() or not directory.is_dir():
            continue
        for candidate in sorted(directory.glob(cfg.glob)):
            if not candidate.is_file():
                continue
            if candidate.name.startswith(".") or candidate.name.endswith(".tmp"):
                continue
            key = _marker_key(candidate, repo_root)
            discovered[key] = candidate

    for marker_file in cfg.files:
        if marker_file.exists() and marker_file.is_file():
            key = _marker_key(marker_file, repo_root)
            discovered[key] = marker_file

    active: dict[str, tuple[str, str]] = {}
    for key in sorted(discovered):
        path = discovered[key]
        try:
            stat = path.stat()
        except OSError:
            continue
        signature = f"{stat.st_mtime_ns}:{stat.st_size}"
        completed = format_utc(datetime.fromtimestamp(stat.st_mtime, tz=UTC))
        active[f"marker:{key}"] = (
            signature,
            f"MARKER {sanitize_line(key)} completed={completed}",
        )

    return CheckOutcome("markers", active=active)


def _marker_key(path: Path, repo_root: Path | None) -> str:
    if repo_root is not None:
        try:
            return path.resolve().relative_to(repo_root.resolve()).as_posix()
        except ValueError:
            pass
    return path.name


def _resolve_pack_lease_path(cfg: PackDriftConfig) -> Path | None:
    if cfg.lease_path is not None:
        return cfg.lease_path
    if cfg.lease_ttl_seconds > 0 and cfg.manifest is not None:
        root = cfg.repo_root or cfg.manifest.resolve().parent.parent.parent
        return root / ".local" / "sync-common-lease.json"
    return None


def _classify_manifest_error_reason(raw_error: str) -> str:
    lowered = raw_error.lower()
    if "not found" in lowered:
        return "manifest_not_found"
    if "upstream_repo" in lowered:
        return "manifest_missing_upstream_repo"
    return "manifest_unreadable"


def _pack_drift_outcome_from_detailed(
    result: Any,
    *,
    local_only: bool,
    typed_health: bool = False,
) -> CheckOutcome:
    if getattr(result, "manifest_error", None) is not None:
        raw_err = str(result.manifest_error)
        err_msg = (
            _classify_manifest_error_reason(raw_err)
            if typed_health
            else sanitize_line(raw_err)
        )
        return CheckOutcome(
            "pack_drift",
            error=err_msg,
        )

    fingerprints: dict[str, dict[str, str]] = {}
    health_details: dict[str, str] = {}
    active: dict[str, tuple[str, str]] = {}

    local_msgs = [sanitize_line(m) for m in getattr(result, "local_messages", ()) if str(m).strip()]
    local_hash = str(getattr(result, "local_drift_hash", "") or "")
    if local_msgs:
        n_mod = sum(1 for m in local_msgs if "MODIFIED" in m.upper())
        n_miss = sum(1 for m in local_msgs if "MISSING" in m.upper())
        n_misplaced = sum(1 for m in local_msgs if "MISPLACED" in m.upper())
        fingerprints["pack_drift.local"] = {
            "check_key": "pack_drift.local",
            "status": "DRIFT",
            "upstream_sha": "",
            "local_drift_hash": local_hash,
        }
        detail_parts = [
            f"count={len(local_msgs)}",
            f"modified={n_mod}",
            f"missing={n_miss}",
            f"misplaced={n_misplaced}",
        ]
        if local_hash:
            detail_parts.append(f"hash={local_hash[:8]}")
        health_details["pack_drift.local"] = " ".join(detail_parts)
        for msg in local_msgs:
            active[f"drift:{msg}"] = (msg, f"PACK_DRIFT {msg}")
    else:
        fingerprints["pack_drift.local"] = {
            "check_key": "pack_drift.local",
            "status": "NOMINAL",
            "upstream_sha": "",
            "local_drift_hash": "",
        }
        health_details["pack_drift.local"] = "nominal"

    remote_error = getattr(result, "remote_error", None)
    if not local_only:
        if remote_error is None:
            remote_msgs = [
                sanitize_line(m)
                for m in getattr(result, "remote_messages", ())
                if str(m).strip()
            ]
            upstream_sha = str(getattr(result, "upstream_sha", "") or "")
            if remote_msgs:
                fingerprints["pack_drift.remote"] = {
                    "check_key": "pack_drift.remote",
                    "status": "UPSTREAM_AHEAD",
                    "upstream_sha": upstream_sha,
                    "local_drift_hash": "",
                }
                remote_parts = [f"count={len(remote_msgs)}"]
                if upstream_sha:
                    remote_parts.append(f"upstream={upstream_sha[:12]}")
                health_details["pack_drift.remote"] = " ".join(remote_parts)
                for msg in remote_msgs:
                    active[f"drift:{msg}"] = (msg, f"PACK_DRIFT {msg}")
            else:
                fingerprints["pack_drift.remote"] = {
                    "check_key": "pack_drift.remote",
                    "status": "NOMINAL",
                    "upstream_sha": upstream_sha,
                    "local_drift_hash": "",
                }
                health_details["pack_drift.remote"] = "nominal"

    return CheckOutcome(
        "pack_drift",
        active=active,
        fingerprints=fingerprints,
        health_details=health_details,
        remote_error=sanitize_line(str(remote_error)) if remote_error is not None else None,
    )


def check_pack_drift(
    cfg: PackDriftConfig,
    *,
    sync_checker: SyncChecker | None = None,
    now: datetime | None = None,
    typed_health: bool = False,
) -> CheckOutcome:
    """Run ``sync_common`` and return active drift findings (with optional checkout lease)."""
    if cfg.manifest is None:
        return CheckOutcome("pack_drift")

    if (
        cfg.alert_owner
        and cfg.role_id
        and cfg.alert_owner.strip().lower() != cfg.role_id.strip().lower()
    ):
        return CheckOutcome("pack_drift", skipped=True)

    current = now or utc_now()
    lease_path = _resolve_pack_lease_path(cfg)
    lease_cm = None
    if lease_path is not None:
        lease_lock = lease_path.with_suffix(".lock")
        try:
            lease_cm = exclusive_file_lock(lease_lock)
            lease_cm.__enter__()
        except LockHeldError:
            return CheckOutcome("pack_drift", skipped=True)
        except OSError as exc:
            return CheckOutcome("pack_drift", error=sanitize_line(str(exc)))

    try:
        if lease_path is not None and cfg.lease_ttl_seconds > 0:
            lease_state = load_state(lease_path)
            last_checked = parse_timestamp(lease_state.get("last_checked_utc"))
            lease_owner = str(lease_state.get("owner") or "")
            my_owner = cfg.role_id or "default"
            if (
                last_checked is not None
                and lease_owner
                and lease_owner != my_owner
                and (current - last_checked).total_seconds() < cfg.lease_ttl_seconds
            ):
                return CheckOutcome("pack_drift", skipped=True)

        if sync_checker is None and typed_health:
            try:
                sync_mod = _load_sync_common_module()
                result = sync_mod.check_sync_detailed(
                    cfg.manifest,
                    repo_root=cfg.repo_root,
                    branch=cfg.branch,
                    check_remote=not cfg.local_only,
                    gh_user=cfg.gh_user,
                    remote_timeout=cfg.remote_timeout,
                )
            except Exception as exc:  # noqa: BLE001
                err_code = f"sync_check_{type(exc).__name__.lower()}" if typed_health else sanitize_line(str(exc))
                return CheckOutcome("pack_drift", error=err_code)
            outcome = _pack_drift_outcome_from_detailed(
                result, local_only=cfg.local_only, typed_health=typed_health
            )
        else:
            checker = sync_checker
            if checker is None:
                try:
                    sync_mod = _load_sync_common_module()
                    if cfg.gh_user:
                        checker = lambda m, **kw: sync_mod.check_sync(  # noqa: E731
                            m, gh_user=cfg.gh_user, **kw
                        )
                    else:
                        checker = sync_mod.check_sync
                except Exception as exc:  # noqa: BLE001
                    return CheckOutcome("pack_drift", error=sanitize_line(str(exc)))

            try:
                raw_result = checker(
                    cfg.manifest,
                    repo_root=cfg.repo_root,
                    branch=cfg.branch,
                    check_remote=not cfg.local_only,
                )
            except Exception as exc:  # noqa: BLE001
                return CheckOutcome("pack_drift", error=sanitize_line(str(exc)))

            if hasattr(raw_result, "local_messages"):
                outcome = _pack_drift_outcome_from_detailed(
                    raw_result, local_only=cfg.local_only, typed_health=typed_health
                )
            else:
                code, messages = raw_result
                sanitized = [sanitize_line(msg) for msg in messages if msg.strip()]
                if code == 2:
                    detail = "; ".join(sanitized) if sanitized else "sync_common error"
                    outcome = CheckOutcome("pack_drift", error=detail)
                elif code == 0:
                    outcome = CheckOutcome("pack_drift")
                else:
                    active = {f"drift:{msg}": (msg, f"PACK_DRIFT {msg}") for msg in sanitized}
                    outcome = CheckOutcome("pack_drift", active=active)

        if lease_path is not None:
            try:
                save_state(
                    lease_path,
                    {
                        "owner": cfg.role_id or "default",
                        "last_checked_utc": format_utc(current),
                    },
                )
            except OSError:
                pass

        return outcome
    finally:
        if lease_cm is not None:
            lease_cm.__exit__(None, None, None)


def check_jobs(
    jobs: Sequence[JobSpec],
    *,
    now: datetime,
) -> CheckOutcome:
    """Check scheduled-job status/timestamp files against per-job max age."""
    if not jobs:
        return CheckOutcome("jobs")

    active: dict[str, tuple[str, str]] = {}
    for job in jobs:
        finding, sig = _evaluate_job(job, now)
        if sig is not None and finding:
            active[f"job:{job.name}"] = (sig, finding)

    return CheckOutcome("jobs", active=active)


def _evaluate_job(job: JobSpec, now: datetime) -> tuple[str | None, str | None]:
    name = sanitize_line(job.name, limit=80)
    if not job.path.exists():
        return f"JOB_MISSING {name}: status file missing", "missing"
    try:
        raw_text = job.path.read_text(encoding="utf-8")
        stat = job.path.stat()
    except (OSError, UnicodeDecodeError):
        return f"JOB_UNREADABLE {name}: status file unreadable", "unreadable"

    parsed_json: dict[str, Any] | None = None
    stripped = raw_text.strip()
    if stripped.startswith("{"):
        try:
            loaded = json.loads(stripped)
            if isinstance(loaded, dict):
                parsed_json = loaded
        except json.JSONDecodeError:
            return f"JOB_UNREADABLE {name}: invalid JSON status", "invalid_json"

    if parsed_json is not None:
        status_key = job.status_field or ("status" if "status" in parsed_json else None)
        if status_key and status_key in parsed_json:
            raw_status = parsed_json[status_key]
            if not _status_is_ok(raw_status, job.ok_values):
                safe_status = sanitize_line(str(raw_status), limit=40)
                return (
                    f"JOB_FAIL {name}: status={safe_status}",
                    f"fail:{safe_status}",
                )

    stamp = _extract_job_timestamp(job, parsed_json, stripped, stat.st_mtime)
    if stamp is None:
        return f"JOB_UNREADABLE {name}: no readable timestamp", "no_timestamp"

    age = int((now - stamp).total_seconds())
    if age < -MAX_FUTURE_SKEW_SECONDS:
        return (
            f"JOB_STALE {name}: clock skew (last={format_utc(stamp)} is {-age}s in the future)",
            "future_skew",
        )
    if age > job.max_age_seconds:
        return (
            f"JOB_STALE {name}: age={age}s limit={job.max_age_seconds}s last={format_utc(stamp)}",
            "stale",
        )
    return None, None


def _status_is_ok(value: Any, ok_values: tuple[str, ...]) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    lowered = str(value).strip().lower()
    return lowered in {item.lower() for item in ok_values}


def _extract_job_timestamp(
    job: JobSpec,
    parsed_json: dict[str, Any] | None,
    stripped_text: str,
    mtime: float,
) -> datetime | None:
    if parsed_json is not None:
        if job.timestamp_field:
            return parse_timestamp(parsed_json.get(job.timestamp_field))
        for field_name in DEFAULT_TIMESTAMP_FIELDS:
            if field_name in parsed_json:
                parsed = parse_timestamp(parsed_json[field_name])
                if parsed is not None:
                    return parsed
        return datetime.fromtimestamp(mtime, tz=UTC)

    if stripped_text:
        first_line = stripped_text.splitlines()[0].strip()
        parsed = parse_timestamp(first_line)
        if parsed is not None:
            return parsed
    return datetime.fromtimestamp(mtime, tz=UTC)


def check_hooks(
    hooks: Sequence[HookSpec],
    *,
    runner: SubprocessRunner = _run_subprocess,
    repo_root: Path | None = None,
    stop_event: threading.Event | None = None,
) -> list[CheckOutcome]:
    """Run optional repo-local read-only check commands safely.

    Relays sanitized stdout lines only when ``hook.content_free`` is True;
    otherwise emits a concise content-free summary. Never relays raw stderr.
    """
    outcomes: list[CheckOutcome] = []
    for hook in hooks:
        if _is_shutting_down() or (stop_event is not None and stop_event.is_set()):
            raise MaxRuntimeExpiredError("max runtime expired")
        safe_name = sanitize_line(hook.name, 60)
        cwd = hook.cwd or repo_root
        try:
            proc = runner(hook.command, cwd=cwd, timeout=hook.timeout)
        except MaxRuntimeExpiredError:
            raise
        except subprocess.TimeoutExpired:
            outcomes.append(
                CheckOutcome(
                    f"hook:{hook.name}",
                    error=f"hook {safe_name} timed out after {hook.timeout}s",
                )
            )
            continue
        except OSError as exc:
            outcomes.append(
                CheckOutcome(
                    f"hook:{hook.name}",
                    error=f"hook {safe_name} failed to start: {type(exc).__name__}",
                )
            )
            continue

        lines = [sanitize_line(line) for line in proc.stdout.splitlines() if line.strip()]
        if proc.returncode == 0 and not lines:
            outcomes.append(CheckOutcome(f"hook:{hook.name}"))
            continue
        if proc.returncode in (0, 1):
            if hook.content_free:
                if lines:
                    active = {
                        f"hook:{hook.name}:{line}": (line, line) for line in lines
                    }
                else:
                    summary = f"HOOK {safe_name}: exit={proc.returncode} lines=0"
                    active = {f"hook:{hook.name}": (summary, summary)}
            else:
                summary = f"HOOK {safe_name}: exit={proc.returncode} lines={len(lines)}"
                active = {
                    f"hook:{hook.name}": (
                        f"exit={proc.returncode}:lines={len(lines)}",
                        summary,
                    )
                }
            outcomes.append(CheckOutcome(f"hook:{hook.name}", active=active))
        else:
            outcomes.append(
                CheckOutcome(
                    f"hook:{hook.name}",
                    error=f"hook {safe_name} exited {proc.returncode}",
                )
            )
    return outcomes


def check_watchdog(
    state_path: Path,
    max_age: int,
    *,
    now: datetime | None = None,
    out: Any = None,
) -> int:
    """Lock-free, read-only liveness check against ``last_tick_utc`` in ``state_path``.

    Exit 0 silently when fresh; print one ``STALE heartbeat: ...`` line and
    exit 1 when stale, missing, or unreadable.
    """
    stream = sys.stdout if out is None else out
    current = now or utc_now()
    if not state_path.exists():
        print(
            "STALE heartbeat: state missing (no readable last_tick_utc)",
            file=stream,
            flush=True,
        )
        return 1
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        print(
            "STALE heartbeat: state unreadable (no readable last_tick_utc)",
            file=stream,
            flush=True,
        )
        return 1
    if not isinstance(raw, dict):
        print(
            "STALE heartbeat: state unreadable (no readable last_tick_utc)",
            file=stream,
            flush=True,
        )
        return 1
    stamp_raw = raw.get("last_tick_utc")
    last = parse_timestamp(stamp_raw)
    if last is None:
        print(
            "STALE heartbeat: state unreadable (no readable last_tick_utc)",
            file=stream,
            flush=True,
        )
        return 1
    age = int((current - last).total_seconds())
    if age < -MAX_FUTURE_SKEW_SECONDS:
        print(
            f"STALE heartbeat: clock skew (last_tick_utc={format_utc(last)} is {-age}s in the future)",
            file=stream,
            flush=True,
        )
        return 1
    if age > max_age:
        print(
            f"STALE heartbeat: last_tick_utc={format_utc(last)} age={age}s limit={max_age}s",
            file=stream,
            flush=True,
        )
        return 1
    return 0


def _apply_change_only(
    previous: dict[str, dict[str, str]],
    active: dict[str, tuple[str, str]],
    *,
    now: datetime,
    repeat_interval: int,
) -> tuple[list[str], dict[str, dict[str, str]]]:
    """Emit new, changed, or repeat-due findings; drop resolved keys.

    ``repeat_interval == 0`` disables timed repeats so unchanged findings are
    never re-emitted until their signature changes or they recover and recur.
    """
    emitted: list[str] = []
    next_map: dict[str, dict[str, str]] = {}
    now_iso = format_utc(now)
    for key, (sig, line) in active.items():
        prev = previous.get(key)
        due = False
        if prev is None or prev.get("sig") != sig:
            due = True
        elif repeat_interval > 0:
            prev_ts = parse_timestamp(prev.get("reported_at"))
            if prev_ts is None or (now - prev_ts).total_seconds() >= repeat_interval:
                due = True
        if due:
            emitted.append(line)
            next_map[key] = {"sig": sig, "reported_at": now_iso}
        else:
            next_map[key] = prev  # type: ignore[assignment]
    return emitted, next_map


def _fingerprint_tuple(fp: dict[str, str] | None) -> tuple[str, str, str, str] | None:
    if not isinstance(fp, dict):
        return None
    return (
        str(fp.get("check_key", "")),
        str(fp.get("status", "")),
        str(fp.get("upstream_sha", "")),
        str(fp.get("local_drift_hash", "")),
    )


_SAFE_HEALTH_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]{1,48}$")
_SAFE_HEALTH_STATUS_RE = re.compile(r"^[A-Z0-9_-]{1,32}$")
_SAFE_HEALTH_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]+(?:=[A-Za-z0-9_.:+-]+)?$")


def _structured_health_detail(detail: str, *, fallback_reason: str) -> str:
    """Allow only structured ASCII reason codes and ``key=value`` tokens in HEALTH lines.

    Any free-form or path-bearing text is replaced with a fixed structured reason code
    rather than attempting regex redaction.
    """
    text = detail.strip()
    if not text:
        return "nominal"
    tokens = text.split()
    if tokens and all(_SAFE_HEALTH_TOKEN_RE.fullmatch(tok) for tok in tokens):
        joined = " ".join(tokens)
        if len(joined) <= 140:
            return joined
    clean_fallback = re.sub(r"[^a-z0-9_-]+", "_", fallback_reason.lower()).strip("_") or "alert"
    return f"reason={clean_fallback}"


def _format_health_line(check_key: str, status: str, detail: str) -> str:
    raw_key = check_key.strip().replace(" ", "_")
    safe_key = raw_key if _SAFE_HEALTH_KEY_RE.fullmatch(raw_key) else "heartbeat.check"
    raw_status = status.strip().replace(" ", "_").upper()
    safe_status = raw_status if _SAFE_HEALTH_STATUS_RE.fullmatch(raw_status) else "ALERT"
    safe_detail = _structured_health_detail(detail, fallback_reason=safe_status)
    return f"HEALTH {safe_key} {safe_status} {safe_detail}"


def _apply_fingerprint_dedup(
    previous_fps: dict[str, dict[str, str]],
    current_fps: dict[str, dict[str, str]],
    details: dict[str, str],
    *,
    now: datetime,
    repeat_interval: int,
    emit_recovery: bool,
) -> tuple[list[str], dict[str, dict[str, str]]]:
    """Apply structured fingerprint dedup (check_key, status, upstream_sha, local_drift_hash).

    Alerts once per state/SHA/drift-hash change and once on confirmed recovery.
    Silent when nominal.
    """
    emitted: list[str] = []
    next_fps: dict[str, dict[str, str]] = dict(previous_fps)
    now_iso = format_utc(now)

    for check_key, fp in current_fps.items():
        status = str(fp.get("status", "NOMINAL"))
        prev = previous_fps.get(check_key)
        prev_status = str(prev.get("status", "NOMINAL")) if isinstance(prev, dict) else "NOMINAL"

        if status == "NOMINAL":
            if emit_recovery and prev is not None and prev_status != "NOMINAL":
                emitted.append(_format_health_line(check_key, "RECOVERED", "nominal"))
            next_fps.pop(check_key, None)
            continue

        cur_tuple = _fingerprint_tuple(fp)
        prev_tuple = _fingerprint_tuple(prev)
        due = False
        if prev_tuple != cur_tuple:
            due = True
        elif repeat_interval > 0 and isinstance(prev, dict):
            prev_ts = parse_timestamp(prev.get("reported_at"))
            if prev_ts is None or (now - prev_ts).total_seconds() >= repeat_interval:
                due = True

        if due:
            detail = details.get(check_key, status.lower())
            emitted.append(_format_health_line(check_key, status, detail))
            stored = dict(fp)
            stored["reported_at"] = now_iso
            next_fps[check_key] = stored
        elif isinstance(prev, dict):
            next_fps[check_key] = prev

    return emitted, next_fps


def _outcome_to_typed_fingerprints(
    outcome: CheckOutcome,
) -> tuple[dict[str, dict[str, str]], dict[str, str]]:
    """Build structured fingerprints for non-pack_drift checks in typed_health mode."""
    if outcome.fingerprints:
        return outcome.fingerprints, outcome.health_details

    if not outcome.active:
        return (
            {
                outcome.name: {
                    "check_key": outcome.name,
                    "status": "NOMINAL",
                    "upstream_sha": "",
                    "local_drift_hash": "",
                }
            },
            {outcome.name: "nominal"},
        )

    ordered = sorted(outcome.active.items())
    sig_blob = "\n".join(f"{k}={sig}" for k, (sig, _line) in ordered)
    drift_hash = hashlib.sha256(sig_blob.encode("utf-8")).hexdigest()[:16]
    return (
        {
            outcome.name: {
                "check_key": outcome.name,
                "status": "ALERT",
                "upstream_sha": "",
                "local_drift_hash": drift_hash,
            }
        },
        {outcome.name: f"count={len(ordered)} hash={drift_hash[:8]}"},
    )


def _write_outbox_event(outbox_dir: Path, lines: Sequence[str], *, now: datetime) -> Path | None:
    """Atomically write an immutable per-event JSON file inside ``outbox_dir``."""
    clean_lines = [str(line) for line in lines if isinstance(line, str) and line.strip()]
    if not clean_lines:
        return None
    outbox_dir.mkdir(parents=True, exist_ok=True)
    event_name = f"{time.time_ns():020d}-{os.getpid()}-{uuid.uuid4().hex[:8]}.json"
    event_path = outbox_dir / event_name
    tmp_path = outbox_dir / f".{event_name}.tmp"
    payload = json.dumps(
        {"lines": clean_lines, "created_utc": format_utc(now)},
        indent=2,
        sort_keys=True,
    ) + "\n"
    tmp_path.write_text(payload, encoding="utf-8")
    os.replace(tmp_path, event_path)
    return event_path


def run_heartbeat(
    cfg: HeartbeatConfig,
    *,
    now_fn: Callable[[], datetime] = utc_now,
    sleep_seconds: int = 0,
    sleep_fn: Callable[[float], None] = time.sleep,
    runner: SubprocessRunner = _run_subprocess,
    sync_checker: SyncChecker | None = None,
    out: Any = None,
) -> int:
    """Execute one heartbeat pass, emit concise lines, and persist tick + state."""
    stream = sys.stdout if out is None else out
    lock_path = cfg.state.with_suffix(".lock")
    try:
        lock_cm = exclusive_file_lock(lock_path)
        lock_cm.__enter__()
    except LockHeldError:
        print(
            "HEARTBEAT-DUPLICATE another heartbeat holds the lock",
            file=stream,
            flush=True,
        )
        return 0
    except OSError as exc:
        print(
            f"ERROR heartbeat lock: {sanitize_line(str(exc) or type(exc).__name__)}",
            file=stream,
            flush=True,
        )
        return 2

    _reset_shutdown_state()
    runtime_timer: threading.Timer | None = None
    max_runtime_expired = threading.Event()
    timeout_done = threading.Event()
    lock_released = threading.Event()

    def _release_lock_once() -> None:
        if not lock_released.is_set():
            lock_released.set()
            try:
                lock_cm.__exit__(None, None, None)
            except Exception:
                pass

    if cfg.max_runtime is not None and cfg.max_runtime > 0:
        max_rt = float(cfg.max_runtime)

        def _on_max_runtime_expired() -> None:
            max_runtime_expired.set()
            try:
                _begin_shutdown_and_terminate_children()
                _release_lock_once()
                if cfg.outbox is not None:
                    try:
                        _write_outbox_event(
                            cfg.outbox,
                            [f"HEALTH heartbeat.subprocess TIMEOUT timeout={int(round(max_rt))}s"],
                            now=utc_now(),
                        )
                    except OSError:
                        pass
            finally:
                timeout_done.set()
            os._exit(2)

        runtime_timer = threading.Timer(max_rt, _on_max_runtime_expired)
        runtime_timer.daemon = True
        runtime_timer.start()

    try:
        if sleep_seconds:
            sleep_fn(sleep_seconds)

        current = now_fn()
        state = load_state(cfg.state)
        next_state: dict[str, Any] = dict(state)

        outcomes: list[CheckOutcome] = []
        if cfg.gap_seconds is not None:
            prev_tick = parse_timestamp(state.get("last_tick_utc"))
            if prev_tick is not None:
                elapsed = int((current - prev_tick).total_seconds())
                if elapsed > cfg.gap_seconds:
                    outcomes.append(
                        CheckOutcome(
                            "gap",
                            findings=[
                                f"HEARTBEAT-GAP elapsed={elapsed}s limit={cfg.gap_seconds}s "
                                f"last_tick_utc={format_utc(prev_tick)}"
                            ],
                        )
                    )

        if max_runtime_expired.is_set():
            timeout_done.wait(timeout=5.0)
            return 2

        outcomes.append(check_board(cfg.board, runner=runner, repo_root=cfg.repo_root))
        if max_runtime_expired.is_set():
            timeout_done.wait(timeout=5.0)
            return 2
        outcomes.append(check_markers(cfg.markers, repo_root=cfg.repo_root))
        outcomes.append(
            check_pack_drift(
                cfg.pack_drift,
                sync_checker=sync_checker,
                now=current,
                typed_health=cfg.typed_health,
            )
        )
        if max_runtime_expired.is_set():
            timeout_done.wait(timeout=5.0)
            return 2
        outcomes.append(check_jobs(cfg.jobs, now=current))
        outcomes.extend(
            check_hooks(
                cfg.hooks,
                runner=runner,
                repo_root=cfg.repo_root,
                stop_event=max_runtime_expired,
            )
        )
        if max_runtime_expired.is_set():
            timeout_done.wait(timeout=5.0)
            return 2

        raw_prev_findings = state.get("reported_findings")
        prev_by_scope: dict[str, dict[str, dict[str, str]]] = {}
        if isinstance(raw_prev_findings, dict):
            for scope, entries in raw_prev_findings.items():
                if isinstance(entries, dict):
                    prev_by_scope[str(scope)] = {
                        str(k): {
                            "sig": str(v.get("sig", "")),
                            "reported_at": str(v.get("reported_at", "")),
                        }
                        for k, v in entries.items()
                        if isinstance(v, dict)
                    }

        raw_prev_fps = state.get("fingerprints")
        next_fps: dict[str, dict[str, str]] = {}
        if isinstance(raw_prev_fps, dict):
            for k, v in raw_prev_fps.items():
                if isinstance(v, dict):
                    next_fps[str(k)] = {str(fk): str(fv) for fk, fv in v.items()}

        raw_errors = state.get("consecutive_errors")
        error_counts: dict[str, int] = (
            {str(k): int(v) for k, v in raw_errors.items() if isinstance(v, int)}
            if isinstance(raw_errors, dict)
            else {}
        )
        remote_error_alerted = bool(state.get("remote_error_alerted", False))
        findings: list[str] = []
        fatal_errors: list[str] = []
        next_reported: dict[str, dict[str, dict[str, str]]] = {}

        for outcome in outcomes:
            if outcome.skipped:
                if outcome.name in prev_by_scope:
                    next_reported[outcome.name] = prev_by_scope[outcome.name]
                continue

            if outcome.error is not None:
                count = error_counts.get(outcome.name, 0) + 1
                error_counts[outcome.name] = count
                if outcome.name in prev_by_scope:
                    next_reported[outcome.name] = prev_by_scope[outcome.name]
                if count >= cfg.error_threshold:
                    if cfg.typed_health:
                        err_key = f"{outcome.name}.error"
                        err_reason = sanitize_line(outcome.error, 120)
                        err_fp = {
                            err_key: {
                                "check_key": err_key,
                                "status": "ERROR",
                                "upstream_sha": "",
                                "local_drift_hash": err_reason,
                            }
                        }
                        emitted_err, next_fps = _apply_fingerprint_dedup(
                            next_fps,
                            err_fp,
                            {err_key: err_reason},
                            now=current,
                            repeat_interval=cfg.repeat_interval,
                            emit_recovery=cfg.emit_recovery,
                        )
                        findings.extend(emitted_err)
                    else:
                        fatal_errors.append(
                            f"ERROR {sanitize_line(outcome.name, 60)}: {sanitize_line(outcome.error)}"
                        )
                continue

            error_counts.pop(outcome.name, None)

            if cfg.typed_health:
                err_key = f"{outcome.name}.error"
                if err_key in next_fps:
                    emitted_rec, next_fps = _apply_fingerprint_dedup(
                        next_fps,
                        {
                            err_key: {
                                "check_key": err_key,
                                "status": "NOMINAL",
                                "upstream_sha": "",
                                "local_drift_hash": "",
                            }
                        },
                        {err_key: "error_cleared"},
                        now=current,
                        repeat_interval=cfg.repeat_interval,
                        emit_recovery=cfg.emit_recovery,
                    )
                    findings.extend(emitted_rec)
                if outcome.name == "gap":
                    for line in outcome.findings:
                        findings.append(_format_health_line("heartbeat.gap", "GAP", line))
                    continue
                if outcome.name == "board":
                    findings.extend(outcome.findings)
                    continue

                if outcome.name == "pack_drift":
                    if outcome.remote_error is not None:
                        rcount = error_counts.get("pack_drift.remote", 0) + 1
                        error_counts["pack_drift.remote"] = rcount
                        if (
                            rcount >= cfg.pack_drift.remote_error_threshold
                            and not remote_error_alerted
                        ):
                            findings.append(
                                _format_health_line(
                                    "pack_drift.remote",
                                    "REMOTE_UNAVAILABLE",
                                    f"upstream_lookup_failed count={rcount}",
                                )
                            )
                            remote_error_alerted = True
                    elif "pack_drift.remote" in outcome.fingerprints:
                        error_counts.pop("pack_drift.remote", None)
                        if remote_error_alerted:
                            remote_error_alerted = False
                            if cfg.emit_recovery:
                                findings.append(
                                    _format_health_line(
                                        "pack_drift.remote",
                                        "RECOVERED",
                                        "upstream_lookup_restored",
                                    )
                                )

                cur_fps, cur_details = _outcome_to_typed_fingerprints(outcome)
                emitted_fps, next_fps = _apply_fingerprint_dedup(
                    next_fps,
                    cur_fps,
                    cur_details,
                    now=current,
                    repeat_interval=cfg.repeat_interval,
                    emit_recovery=cfg.emit_recovery,
                )
                findings.extend(emitted_fps)
            else:
                findings.extend(outcome.findings)
                if outcome.name != "board" and outcome.name != "gap":
                    emitted, updated_scope = _apply_change_only(
                        prev_by_scope.get(outcome.name, {}),
                        outcome.active,
                        now=current,
                        repeat_interval=cfg.repeat_interval,
                    )
                    findings.extend(emitted)
                    if updated_scope:
                        next_reported[outcome.name] = updated_scope

        # Persist pending alerts as an immutable event file in the outbox directory
        # BEFORE committing dedup state so concurrent reads/acks or parent wakes
        # can never lose an alert whose fingerprint was committed.
        if cfg.outbox is not None and findings:
            _write_outbox_event(cfg.outbox, findings, now=current)

        for line in findings:
            print(line, file=stream, flush=True)
        for line in fatal_errors:
            print(line, file=stream, flush=True)

        # Persist tick and deduplication watermarks only after outbox/output is flushed.
        if cfg.write_tick:
            next_state["reported_findings"] = next_reported
            next_state["fingerprints"] = next_fps
            next_state["remote_error_alerted"] = remote_error_alerted
            next_state["consecutive_errors"] = error_counts
            next_state["last_tick_utc"] = format_utc(current)
            save_state(cfg.state, next_state)

        if fatal_errors:
            return 2
        if findings:
            return 1
        return 0
    except MaxRuntimeExpiredError:
        timeout_done.wait(timeout=5.0)
        return 2
    finally:
        if runtime_timer is not None:
            runtime_timer.cancel()
        _release_lock_once()
        if not max_runtime_expired.is_set():
            _reset_shutdown_state()


def parse_job_arg(raw: str, *, base: Path | None = None) -> JobSpec:
    """Parse ``NAME=PATH:MAX_AGE_SECONDS`` into a ``JobSpec``."""
    name, sep, rest = raw.partition("=")
    if not sep or not name.strip():
        raise argparse.ArgumentTypeError("expected NAME=PATH:MAX_AGE_SECONDS")
    path_str, colon, age_str = rest.rpartition(":")
    if not colon or not path_str.strip():
        raise argparse.ArgumentTypeError("expected NAME=PATH:MAX_AGE_SECONDS")
    try:
        max_age = int(age_str)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("MAX_AGE_SECONDS must be an integer") from exc
    if max_age < 0:
        raise argparse.ArgumentTypeError("MAX_AGE_SECONDS must be non-negative")
    return JobSpec(
        name=name.strip(),
        path=_resolve_path(path_str.strip(), base),
        max_age_seconds=max_age,
    )


def load_config_file(config_path: Path, *, base: Path | None = None) -> HeartbeatConfig:
    """Load a JSON configuration file into a ``HeartbeatConfig``."""
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("heartbeat config must be a JSON object")

    repo_root = (
        _resolve_path(raw["repo_root"], base)
        if raw.get("repo_root")
        else base
    )
    state = (
        _resolve_path(raw["state"], repo_root)
        if raw.get("state")
        else DEFAULT_STATE
    )

    board_raw = raw.get("board") or {}
    board = BoardConfig(
        enabled=bool(board_raw.get("enabled", False)),
        script=_resolve_path(board_raw["script"], repo_root) if board_raw.get("script") else None,
        repo=board_raw.get("repo"),
        issue=int(board_raw["issue"]) if board_raw.get("issue") is not None else None,
        state=_resolve_path(board_raw["state"], repo_root) if board_raw.get("state") else None,
        gh_user=board_raw.get("gh_user"),
        sessions=tuple(str(s) for s in board_raw.get("sessions") or ()),
        only_to=tuple(str(t) for t in board_raw.get("only_to") or ()),
        ignore_prefixes=tuple(str(p) for p in board_raw.get("ignore_prefixes") or ()),
        extra_args=tuple(str(a) for a in board_raw.get("extra_args") or ()),
        timeout=int(board_raw.get("timeout", DEFAULT_BOARD_TIMEOUT_SECONDS)),
    )

    markers_raw = raw.get("markers") or {}
    markers = MarkersConfig(
        dirs=tuple(_resolve_path(d, repo_root) for d in markers_raw.get("dirs") or ()),
        files=tuple(_resolve_path(f, repo_root) for f in markers_raw.get("files") or ()),
        glob=str(markers_raw.get("glob", "*")),
    )

    drift_raw = raw.get("pack_drift") or {}
    manifest_cfg_path = (
        _resolve_path(drift_raw["manifest"], repo_root)
        if drift_raw.get("manifest")
        else None
    )
    if repo_root is None and manifest_cfg_path is not None:
        repo_root = manifest_cfg_path.resolve().parent.parent.parent
    pack_drift = PackDriftConfig(
        manifest=manifest_cfg_path,
        repo_root=(
            _resolve_path(drift_raw["repo_root"], repo_root)
            if drift_raw.get("repo_root")
            else repo_root
        ),
        branch=str(drift_raw.get("branch", "main")),
        local_only=bool(drift_raw.get("local_only", False)),
        gh_user=drift_raw.get("gh_user"),
        alert_owner=drift_raw.get("alert_owner"),
        role_id=drift_raw.get("role_id"),
        lease_path=(
            _resolve_path(drift_raw["lease_path"], repo_root)
            if drift_raw.get("lease_path")
            else None
        ),
        lease_ttl_seconds=max(0, int(drift_raw.get("lease_ttl_seconds", 0))),
        remote_error_threshold=max(1, int(drift_raw.get("remote_error_threshold", 3))),
        remote_timeout=max(0.5, float(drift_raw.get("remote_timeout", 8.0))),
    )

    jobs_list: list[JobSpec] = []
    for entry in raw.get("jobs") or ():
        if not isinstance(entry, dict):
            raise ValueError("each jobs entry must be a JSON object")
        jobs_list.append(
            JobSpec(
                name=str(entry["name"]),
                path=_resolve_path(entry["path"], repo_root),
                max_age_seconds=int(entry["max_age_seconds"]),
                timestamp_field=entry.get("timestamp_field"),
                status_field=entry.get("status_field"),
                ok_values=tuple(str(v) for v in entry.get("ok_values") or DEFAULT_OK_STATUSES),
            )
        )

    hooks_list: list[HookSpec] = []
    for idx, entry in enumerate(raw.get("hooks") or ()):
        if isinstance(entry, str):
            cmd = _split_command(entry)
            hooks_list.append(HookSpec(name=f"hook-{idx + 1}", command=cmd))
        elif isinstance(entry, list):
            hooks_list.append(
                HookSpec(name=f"hook-{idx + 1}", command=tuple(str(x) for x in entry))
            )
        elif isinstance(entry, dict):
            raw_cmd = entry["command"]
            cmd = (
                _split_command(raw_cmd)
                if isinstance(raw_cmd, str)
                else tuple(str(x) for x in raw_cmd)
            )
            hooks_list.append(
                HookSpec(
                    name=str(entry.get("name") or f"hook-{idx + 1}"),
                    command=cmd,
                    cwd=_resolve_path(entry["cwd"], repo_root) if entry.get("cwd") else None,
                    timeout=int(entry.get("timeout", DEFAULT_HOOK_TIMEOUT_SECONDS)),
                    content_free=bool(entry.get("content_free", False)),
                )
            )
        else:
            raise ValueError("each hooks entry must be a string, list, or object")

    return HeartbeatConfig(
        state=state,
        repo_root=repo_root,
        board=board,
        markers=markers,
        pack_drift=pack_drift,
        jobs=tuple(jobs_list),
        hooks=tuple(hooks_list),
        error_threshold=max(1, int(raw.get("error_threshold", 1))),
        gap_seconds=(
            int(raw["gap_seconds"]) if raw.get("gap_seconds") is not None else None
        ),
        repeat_interval=max(
            0, int(raw.get("repeat_interval", DEFAULT_REPEAT_INTERVAL_SECONDS))
        ),
        typed_health=bool(raw.get("typed_health", False)),
        emit_recovery=bool(raw.get("emit_recovery", False)),
    )


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Deterministic coordinator heartbeat & lock-free watchdog."
    )
    parser.add_argument("--config", type=Path, default=None, help="JSON config file path.")
    parser.add_argument(
        "--state",
        type=Path,
        default=None,
        help=f"Heartbeat state/tick file (default: {DEFAULT_STATE.as_posix()}).",
    )
    parser.add_argument("--repo-root", type=Path, default=None, help="Repository root path.")
    parser.add_argument(
        "--sleep",
        type=int,
        default=0,
        help="Sleep SECONDS before running (single-command loop friendly).",
    )
    parser.add_argument(
        "--watchdog",
        action="store_true",
        help="Read-only, lock-free check of last_tick_utc against --max-age.",
    )
    parser.add_argument(
        "--max-age",
        type=int,
        default=DEFAULT_MAX_AGE_SECONDS,
        help=f"With --watchdog: max tick age in seconds (default: {DEFAULT_MAX_AGE_SECONDS}).",
    )
    parser.add_argument(
        "--error-threshold",
        type=int,
        default=None,
        help="Consecutive errors before emitting ERROR and exiting 2 (default: 1).",
    )
    parser.add_argument(
        "--gap-seconds",
        type=int,
        default=None,
        help="Emit HEARTBEAT-GAP if elapsed seconds since last_tick_utc exceeds N.",
    )
    parser.add_argument(
        "--no-tick",
        action="store_true",
        help="Do not write to the state file (leaves tick and dedup watermarks untouched for ad-hoc manual runs).",
    )
    parser.add_argument(
        "--repeat-interval",
        type=int,
        default=None,
        help=(
            "Seconds before repeating an unchanged active finding "
            f"(default: {DEFAULT_REPEAT_INTERVAL_SECONDS})."
        ),
    )

    # Check 1: Board check
    parser.add_argument(
        "--board-watch",
        action="store_true",
        help="Invoke sibling board_watch.py --once.",
    )
    parser.add_argument("--board-script", type=Path, default=None)
    parser.add_argument("--board-repo", default=None)
    parser.add_argument("--board-issue", type=int, default=None)
    parser.add_argument("--board-state", type=Path, default=None)
    parser.add_argument("--board-gh-user", default=None)
    parser.add_argument("--board-session", action="append", dest="board_sessions", default=None)
    parser.add_argument("--board-only-to", action="append", dest="board_only_to", default=None)
    parser.add_argument(
        "--board-ignore-prefix", action="append", dest="board_ignore_prefixes", default=None
    )

    # Check 2: Worker done-markers
    parser.add_argument(
        "--markers-dir", action="append", type=Path, dest="markers_dirs", default=None
    )
    parser.add_argument("--marker", action="append", type=Path, dest="marker_files", default=None)
    parser.add_argument("--marker-glob", default=None)

    # Check 3: Pack drift
    parser.add_argument("--manifest", type=Path, default=None, help="Path to UPSTREAM.json.")
    parser.add_argument("--sync-branch", default=None)
    parser.add_argument("--sync-local-only", action="store_true")
    parser.add_argument(
        "--sync-gh-user",
        default=None,
        help="GitHub.com username to bind GH_TOKEN per subprocess for sync_common.",
    )
    parser.add_argument(
        "--alert-owner",
        default=None,
        help="Designated role ID that owns pack-drift alerts in a shared checkout.",
    )
    parser.add_argument(
        "--role-id",
        default=None,
        help="Current role ID for shared-checkout lease and alert ownership.",
    )
    parser.add_argument(
        "--pack-lease-path",
        type=Path,
        default=None,
        help="Checkout-level sync_common lease file path.",
    )
    parser.add_argument(
        "--pack-lease-ttl",
        type=int,
        default=None,
        help="Seconds another role's checkout lease remains fresh before re-checking.",
    )
    parser.add_argument(
        "--remote-error-threshold",
        type=int,
        default=None,
        help="Consecutive remote GitHub lookup failures before emitting REMOTE_UNAVAILABLE (default: 3).",
    )
    parser.add_argument(
        "--remote-timeout",
        type=float,
        default=None,
        help="Timeout in seconds for remote GitHub API lookup in sync_common (default: 8.0).",
    )
    parser.add_argument(
        "--outbox",
        type=Path,
        default=None,
        help="Durable outbox directory for immutable per-event HEALTH files persisted before dedup commit.",
    )
    parser.add_argument(
        "--max-runtime",
        type=float,
        default=None,
        help="Self-enforcing wall-clock runtime limit in seconds (writes TIMEOUT to --outbox and exits on expiry).",
    )
    parser.add_argument(
        "--typed-health",
        action="store_true",
        help="Emit typed 'HEALTH <check_key> <status> <detail>' lines with structured fingerprint dedup.",
    )
    parser.add_argument(
        "--emit-recovery",
        action="store_true",
        help="With --typed-health, emit a single RECOVERED line when a drifted check returns to nominal.",
    )

    # Check 4: Scheduled jobs
    parser.add_argument(
        "--job",
        action="append",
        dest="jobs",
        default=None,
        help="Scheduled job check as NAME=PATH:MAX_AGE_SECONDS (repeatable).",
    )

    # Check 5: Local hooks
    parser.add_argument(
        "--hook",
        action="append",
        dest="hooks",
        default=None,
        help="Read-only repo-local check command (repeatable).",
    )
    parser.add_argument(
        "--hook-content-free",
        action="store_true",
        help="Relay sanitized stdout lines from CLI --hook commands (opt-in; default is summary-only).",
    )

    args = parser.parse_args(argv)
    if args.sleep < 0:
        parser.error("--sleep must be non-negative")
    if args.max_age < 0:
        parser.error("--max-age must be non-negative")
    if args.error_threshold is not None and args.error_threshold < 1:
        parser.error("--error-threshold must be at least 1")
    if args.gap_seconds is not None and args.gap_seconds < 0:
        parser.error("--gap-seconds must be non-negative")
    if args.repeat_interval is not None and args.repeat_interval < 0:
        parser.error("--repeat-interval must be non-negative")
    return args


def build_config(args: argparse.Namespace) -> HeartbeatConfig:
    """Merge optional JSON ``--config`` with CLI flags."""
    if args.config is not None:
        cfg = load_config_file(args.config, base=args.repo_root)
    else:
        cfg = HeartbeatConfig(repo_root=args.repo_root)

    manifest = args.manifest or cfg.pack_drift.manifest
    repo_root = args.repo_root or cfg.repo_root
    if repo_root is None and manifest is not None:
        repo_root = manifest.resolve().parent.parent.parent
    state = args.state if args.state is not None else cfg.state

    board = BoardConfig(
        enabled=cfg.board.enabled or bool(args.board_watch),
        script=args.board_script or cfg.board.script,
        repo=args.board_repo or cfg.board.repo,
        issue=args.board_issue if args.board_issue is not None else cfg.board.issue,
        state=args.board_state or cfg.board.state,
        gh_user=args.board_gh_user or cfg.board.gh_user,
        sessions=cfg.board.sessions + tuple(args.board_sessions or ()),
        only_to=cfg.board.only_to + tuple(args.board_only_to or ()),
        ignore_prefixes=cfg.board.ignore_prefixes + tuple(args.board_ignore_prefixes or ()),
        extra_args=cfg.board.extra_args,
        timeout=cfg.board.timeout,
    )

    markers = MarkersConfig(
        dirs=cfg.markers.dirs + tuple(args.markers_dirs or ()),
        files=cfg.markers.files + tuple(args.marker_files or ()),
        glob=args.marker_glob or cfg.markers.glob,
    )

    pack_drift = PackDriftConfig(
        manifest=manifest,
        repo_root=repo_root or cfg.pack_drift.repo_root,
        branch=args.sync_branch or cfg.pack_drift.branch,
        local_only=cfg.pack_drift.local_only or bool(args.sync_local_only),
        gh_user=args.sync_gh_user or cfg.pack_drift.gh_user,
        alert_owner=args.alert_owner or cfg.pack_drift.alert_owner,
        role_id=args.role_id or cfg.pack_drift.role_id,
        lease_path=args.pack_lease_path or cfg.pack_drift.lease_path,
        lease_ttl_seconds=(
            args.pack_lease_ttl
            if args.pack_lease_ttl is not None
            else cfg.pack_drift.lease_ttl_seconds
        ),
        remote_error_threshold=(
            args.remote_error_threshold
            if args.remote_error_threshold is not None
            else cfg.pack_drift.remote_error_threshold
        ),
        remote_timeout=(
            args.remote_timeout
            if args.remote_timeout is not None
            else cfg.pack_drift.remote_timeout
        ),
    )

    cli_jobs = tuple(parse_job_arg(raw, base=repo_root) for raw in (args.jobs or ()))
    cli_hooks = tuple(
        HookSpec(
            name=f"cli-hook-{idx + 1}",
            command=_split_command(raw),
            content_free=bool(args.hook_content_free),
        )
        for idx, raw in enumerate(args.hooks or ())
    )

    return HeartbeatConfig(
        state=state,
        repo_root=repo_root,
        board=board,
        markers=markers,
        pack_drift=pack_drift,
        jobs=cfg.jobs + cli_jobs,
        hooks=cfg.hooks + cli_hooks,
        error_threshold=args.error_threshold
        if args.error_threshold is not None
        else cfg.error_threshold,
        gap_seconds=args.gap_seconds if args.gap_seconds is not None else cfg.gap_seconds,
        write_tick=not args.no_tick,
        repeat_interval=(
            args.repeat_interval
            if args.repeat_interval is not None
            else cfg.repeat_interval
        ),
        typed_health=cfg.typed_health or bool(args.typed_health),
        emit_recovery=cfg.emit_recovery or bool(args.emit_recovery),
        outbox=args.outbox or cfg.outbox,
        max_runtime=args.max_runtime if args.max_runtime is not None else cfg.max_runtime,
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    now_fn: Callable[[], datetime] = utc_now,
    sleep_fn: Callable[[float], None] = time.sleep,
    runner: SubprocessRunner = _run_subprocess,
    sync_checker: SyncChecker | None = None,
    out: Any = None,
) -> int:
    args = parse_args(argv)
    stream = sys.stdout if out is None else out

    try:
        if args.watchdog:
            state_path = args.state
            if state_path is None:
                if args.config is not None:
                    try:
                        state_path = load_config_file(args.config, base=args.repo_root).state
                    except (OSError, UnicodeDecodeError, ValueError, KeyError) as exc:
                        print(
                            f"STALE heartbeat: config unreadable ({sanitize_line(str(exc), 80)})",
                            file=stream,
                            flush=True,
                        )
                        return 1
                else:
                    state_path = DEFAULT_STATE
            if args.sleep:
                sleep_fn(args.sleep)
            return check_watchdog(state_path, args.max_age, now=now_fn(), out=stream)

        try:
            cfg = build_config(args)
        except (OSError, UnicodeDecodeError, ValueError, KeyError, argparse.ArgumentTypeError) as exc:
            print(f"ERROR config: {sanitize_line(str(exc))}", file=stream, flush=True)
            return 2

        return run_heartbeat(
            cfg,
            now_fn=now_fn,
            sleep_seconds=args.sleep,
            sleep_fn=sleep_fn,
            runner=runner,
            sync_checker=sync_checker,
            out=stream,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR heartbeat: {type(exc).__name__}", file=stream, flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
