# /// script
# requires-python = ">=3.12"
# dependencies = [
#   "cryptography",
#   "websockets",
# ]
# ///
"""Deterministic, conditional-GET watcher for the agent collaboration board.

Usage:
  python .agents/tools/board_watch.py
      [--repo johnshew/life] [--issue 426] [--gh-user johnshew]
      [--state .local/board-watch-state.json]
      [--ignore-prefix "[cos"]... [--role NAME]... [--only-to NAME]...
      [--interval 60] [--max-seconds 3600] [--once] [--seed-id N]
  python .agents/tools/board_watch.py --check-liveness [--state PATH]
      [--max-age 600] [--sleep SECONDS] [--session s-<8hex>]

Design:
  - Acquires a non-blocking exclusive OS file lock (<state>.lock) before any
    sleep so same-session duplicate watchers exit silently (code 0).
    A live different-session owner is reported immediately, then non-once
    watchers sleep up to one interval capped by a positive window (code 2).
  - Polls GitHub REST API directly with ``If-None-Match: <ETag>`` and
    ``since=<ISO_UTC>`` so unchanged polls return ``304 Not Modified`` (zero
    GitHub rate-limit cost, zero payload bytes, zero LLM tokens).
  - Ignores self-authored comments matching any ``--ignore-prefix`` while still
    advancing the persisted watermark.
  - ``--role NAME`` (repeatable) adds the ignore prefixes ``[NAME `` and
    ``[NAME @`` (case-insensitive). Defaults to empty (no comments ignored)
    when neither ``--ignore-prefix`` nor ``--role`` is given, so omitting
    ``--role`` never silently hides another coordinator's posts.
  - ``--only-to NAME`` (repeatable) reports a non-self post only when its first
    line has a ``(TO: ...)`` group naming ALL or one of the NAMEs (including
    ``CC:`` / ``FYI:`` tokens), or has no ``(TO:`` group at all. Addressed
    ``ASK`` posts follow the same routing rules. Bare ``<role>`` matches both
    bare ``<role>`` and host-qualified ``<role>@<host>``; host-qualified
    ``<role>@<host>`` matches that exact host-qualified address and bare
    ``<role>`` (ignoring posts addressed only to a different host). Filtered
    posts still advance the watermark.
  - Comments edited in place are reported as ``EDIT <id> <updated_at> <first_line>``.
    A bounded map of comment id -> updated_at is kept in the state file
    (``seen_updates``); legacy state without it only reports comments whose
    updated_at is strictly newer than the state ``since``.
  - Liveness: every successful poll writes ``last_check_utc``; every poll that
    returned content (not 304) also writes ``last_non_304_utc``. Run
    ``--check-liveness [--max-age 600]`` from the coordinator check: it reads
    the state and lock ownership metadata and prints one ``STALE`` line
    (exit 1) when the watcher has died, hung or was never re-armed.
  - Exits immediately with code 1 and compact content-free lines
    (``BOARD <id> <created_at> <first_line>``) when new external comments
    arrive; exits 0 with empty stdout on quiet completion; exits 2 after 3
    consecutive lookup failures without advancing the comment watermark.
"""

from __future__ import annotations

import argparse
import errno
import json
import os
import re
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterator, TypedDict

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_REPO = "johnshew/life"
DEFAULT_ISSUE = 426
DEFAULT_GH_USER = "johnshew"
DEFAULT_STATE = ROOT / ".local" / "board-watch-state.json"
DEFAULT_IGNORE_PREFIXES: tuple[str, ...] = ()
MIN_INTERVAL_SECONDS = 15
MAX_WINDOW_SECONDS = 7200
REQUEST_TIMEOUT_SECONDS = 20
MAX_CONSECUTIVE_ERRORS = 3
MAX_SEEN_UPDATES = 300
TLS_REMEDIATION = (
    "set SSL_CERT_FILE to a trusted CA bundle (python -m certifi), or make "
    "certifi importable in the watcher interpreter. TLS verification remains enabled."
)

_ABS_PATH_RE = re.compile(
    r"""(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s'"`<>]*|(?<!:)\\\\[^\s'"`<>]+"""
)


@dataclass(frozen=True)
class FetchResult:
    status: int
    etag: str | None
    comments: list[dict[str, Any]]


@dataclass(frozen=True)
class BoardPost:
    comment_id: int
    created_at: str  # for kind == "EDIT" this holds updated_at
    first_line: str
    kind: str = "BOARD"


def utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def sanitize_first_line(body: str, limit: int = 200) -> str:
    first = body.splitlines()[0] if body else ""
    cleaned = "".join(ch for ch in first if ch.isprintable()).strip()
    cleaned = _ABS_PATH_RE.sub("[path]", cleaned)
    return cleaned[:limit]


def is_ignored(first_line: str, prefixes: tuple[str, ...]) -> bool:
    lowered = first_line.lstrip("` ").lower()
    return any(lowered.startswith(prefix.lower()) for prefix in prefixes)


_HEADER_SESSION_RE = re.compile(r"^`?\s*\[[^\]]*\|\s*(s-[a-f0-9]{8})\s*\]", re.IGNORECASE)


def normalize_sessions(sessions: list[str] | None) -> tuple[str, ...]:
    out: list[str] = []
    for raw in sessions or []:
        tag = raw.strip().lower()
        if not tag:
            continue
        if not tag.startswith("s-"):
            tag = f"s-{tag}"
        out.append(tag)
    return tuple(out)


def is_ignored_session(first_line: str, sessions: tuple[str, ...]) -> bool:
    if not sessions:
        return False
    match = _HEADER_SESSION_RE.match(first_line)
    if not match:
        return False
    return match.group(1).lower() in sessions


def build_ignore_prefixes(
    ignore_prefixes: list[str] | None, roles: list[str] | None
) -> tuple[str, ...]:
    if not ignore_prefixes and not roles:
        return DEFAULT_IGNORE_PREFIXES
    out: list[str] = list(ignore_prefixes or [])
    for role in roles or []:
        name = role.strip()
        if name:
            out.extend([f"[{name} ", f"[{name} @"])
    return tuple(out)


_HEADER_TYPE_RE = re.compile(r"^`?\s*\[[^\]]+\]\s+([A-Z]+)\b")
_TO_GROUP_RE = re.compile(r"\(\s*TO:\s*([^)]*)\)", re.IGNORECASE)
_TO_SPLIT_RE = re.compile(r"[,&/]|\band\b", re.IGNORECASE)
_ADDR_PREFIX_RE = re.compile(r"^(?:to|cc|fyi):\s*", re.IGNORECASE)
_HOST_QUALIFIED_ADDR_RE = re.compile(
    r"^([a-z0-9][a-z0-9_-]*)@([a-z0-9][a-z0-9_-]*)$", re.IGNORECASE
)


def _header_post_type(first_line: str) -> str | None:
    """Return the uppercase post type token immediately after ``[...]``."""
    match = _HEADER_TYPE_RE.match(first_line)
    return match.group(1) if match else None


def _header_routing_block(first_line: str) -> str | None:
    """Return the contents of the header's parenthesized ``(TO: ...)`` block."""
    match = _TO_GROUP_RE.search(first_line)
    if match is None:
        return None
    # Ignore ``(TO: ...)`` that only appears inside summary text after ``: ``.
    if ": " in first_line[: match.start()]:
        return None
    return match.group(1)


def _parse_address_token(token: str) -> tuple[str, str | None]:
    """Return ``(role, host_tag_or_None)`` for a normalized addressee token."""
    match = _HOST_QUALIFIED_ADDR_RE.match(token)
    if match:
        return match.group(1), match.group(2)
    return token, None


def _address_matches(addr: str, wanted: str) -> bool:
    if addr == wanted:
        return True
    addr_role, addr_host = _parse_address_token(addr)
    want_role, want_host = _parse_address_token(wanted)
    if addr_role != want_role:
        return False
    # Bare <role> matches <role>@<host>, and <role>@<host> matches
    # bare <role> (while rejecting a different explicit host tag).
    return addr_host is None or want_host is None or addr_host == want_host


def passes_addressee_filter(first_line: str, only_to: tuple[str, ...]) -> bool:
    if not only_to:
        return True
    routing_block = _header_routing_block(first_line)
    if routing_block is None:
        return True  # unaddressed posts still wake
    wanted = {n.strip("` ").lower() for n in only_to if n.strip("` ")}
    names: set[str] = set()
    for raw_clause in routing_block.split(";"):
        clause = raw_clause.strip("` ").lower()
        if not clause or clause.startswith("re:"):
            continue
        clause = _ADDR_PREFIX_RE.sub("", clause)
        for raw_part in _TO_SPLIT_RE.split(clause):
            part = raw_part.strip("` ")
            if not part or part.startswith("re:"):
                continue
            part = _ADDR_PREFIX_RE.sub("", part).strip("` ")
            if part:
                names.add(part)
    if "all" in names:
        return True
    return any(_address_matches(addr, w) for addr in names for w in wanted)


class LockHeldError(RuntimeError):
    """Raised when another board_watch process already holds the lock."""


@contextmanager
def exclusive_file_lock(lock_path: Path) -> Iterator[BinaryIO]:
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
                if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise LockHeldError("board_watch lock already held") from exc
                raise
        else:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EAGAIN):
                    raise LockHeldError("board_watch lock already held") from exc
                raise
        # The OS lock is authoritative: never unlink a lock file to reclaim it.
        # Byte zero is reserved for Windows locking; readers use the JSON after it.
        yield handle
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


def write_lock_owner(
    handle: BinaryIO, session_tag: str | None, *, clean_exit: bool = False,
) -> None:
    owner = {"pid": None if clean_exit else os.getpid(), "session_tag": session_tag}
    payload = json.dumps(owner).encode("utf-8")
    previous_size = handle.seek(0, os.SEEK_END)
    handle.seek(1)
    # A shorter replacement must not leave old JSON visible before truncation.
    record = payload.ljust(max(len(payload), previous_size - 1), b" ")
    if handle.write(record) != len(record):
        raise OSError(errno.EIO, "incomplete lock owner write")
    handle.truncate()
    handle.flush()


def read_lock_owner(lock_path: Path) -> dict[str, Any]:
    try:
        handle = lock_path.open("rb", buffering=0)
    except FileNotFoundError:
        return {}
    with handle:
        for attempt in range(2):
            handle.seek(1)
            payload = handle.read()
            if not payload and attempt == 0:
                return {}  # Legacy locks have no owner payload.
            try:
                owner = json.loads(payload.decode("utf-8"))
            except (ValueError, RecursionError):
                owner = None
            if (
                isinstance(owner, dict)
                and "pid" in owner and (owner["pid"] is None or type(owner["pid"]) is int)
                and "session_tag" in owner
                and (owner["session_tag"] is None or isinstance(owner["session_tag"], str))
            ):
                return owner
            if attempt == 0:
                # A lock-free reader may catch the writer between bytes.
                time.sleep(0.01)
    raise OSError(errno.EINVAL, "invalid lock owner record")


def owner_diagnostics(owner: dict[str, Any]) -> str:
    pid = owner.get("pid")
    safe_pid = str(pid) if type(pid) is int else "null" if pid is None else "invalid"
    session = owner.get("session_tag")
    safe_session = re.sub(r"[^A-Za-z0-9_-]", "_", session)[:64] if isinstance(session, str) else "none"
    return f"owner_pid={safe_pid} owner_session={safe_session or 'none'}"


def process_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        if pid > 0xFFFFFFFF:
            return False
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE, not terminate.
        if not handle:
            error = ctypes.get_last_error()
            if error == 87:  # ERROR_INVALID_PARAMETER: PID no longer exists.
                return False
            if error == 5:  # Access denied cannot prove a process is dead.
                return True
            raise ctypes.WinError(error)
        try:
            result = kernel.WaitForSingleObject(handle, 0)
            if result == 0xFFFFFFFF:
                raise ctypes.WinError(ctypes.get_last_error())
            return result == 0x00000102  # WAIT_TIMEOUT: process has not exited.
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, ValueError, OverflowError):
        return False
    return True


def create_ssl_context() -> ssl.SSLContext:
    """Keep verification enabled, honoring explicit OpenSSL trust settings first."""
    cafile = os.environ.get("SSL_CERT_FILE", "").strip() or None
    capath = os.environ.get("SSL_CERT_DIR", "").strip() or None
    if cafile or capath:
        if capath:
            # OpenSSL loads directory certificates lazily, even with a valid cafile.
            try:
                for directory in capath.split(os.pathsep):
                    with os.scandir(directory) as entries:
                        next(entries, None)
            except OSError:
                raise RuntimeError("GitHub TLS SSL_CERT_DIR is not a readable directory") from None
        return ssl.create_default_context(
            cafile=cafile,
            capath=capath,
        )
    context = ssl.create_default_context()
    try:
        import certifi
    except ModuleNotFoundError as exc:
        if exc.name != "certifi":
            raise
        return context
    try:
        context.load_verify_locations(cafile=certifi.where())
    except OSError:
        # A failed load may have partially populated the store.
        return ssl.create_default_context()
    return context


def resolve_gh_token(gh_user: str) -> str:
    if gh_user:
        env = os.environ.copy()
        for key in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"):
            env.pop(key, None)
        options = dict(
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            proc = subprocess.run(
                ["gh", "auth", "token", "--hostname", "github.com", "--user", gh_user],
                env=env,
                **options,
            )
        except (OSError, subprocess.SubprocessError):
            raise RuntimeError("Stored GitHub credential lookup failed") from None
        if proc.returncode == 0 and proc.stdout.strip():
            candidate = proc.stdout.strip()
        elif (
            proc.returncode == 1
            and not proc.stdout.strip()
            and proc.stderr.strip() == f"no oauth token found for github.com account {gh_user}"
        ):
            candidate = (
                os.environ.get("GH_TOKEN", "").strip()
                or os.environ.get("GITHUB_TOKEN", "").strip()
            )
            if not candidate:
                raise RuntimeError("Stored GitHub credential absent and GH_TOKEN/GITHUB_TOKEN missing")
        else:
            raise RuntimeError("Stored GitHub credential lookup failed or was ambiguous")
        verification_env = {**env, "GH_TOKEN": candidate, "GITHUB_TOKEN": candidate}
        try:
            verified = subprocess.run(
                ["gh", "api", "--hostname", "github.com", "user", "--jq", ".login"],
                env=verification_env,
                **options,
            )
        except (OSError, subprocess.SubprocessError):
            raise RuntimeError("GitHub candidate token verification failed") from None
        if verified.returncode != 0:
            raise RuntimeError("GitHub candidate token verification failed")
        if verified.stdout.strip() != gh_user:
            raise RuntimeError("GitHub candidate token owner does not exactly match expected account")
        return candidate

    env_token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if env_token:
        return env_token.strip()
    cmd = ["gh", "auth", "token"]
    if gh_user:
        cmd.extend(["--user", gh_user])
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        detail = (proc.stderr or proc.stdout).strip().splitlines()
        msg = detail[-1] if detail else f"exit {proc.returncode}"
        raise RuntimeError(f"gh auth token failed: {msg}")
    return proc.stdout.strip()


def fetch_comments_http(
    repo: str,
    issue: int,
    token: str,
    *,
    since: str | None = None,
    etag: str | None = None,
    timeout: int = REQUEST_TIMEOUT_SECONDS,
) -> FetchResult:
    """Fetch issue comments with conditional GET (ETag) and optional since."""
    params: dict[str, Any] = {"per_page": 100}
    if since:
        params["since"] = since
    query = urllib.parse.urlencode(params)
    url: str | None = f"https://api.github.com/repos/{repo}/issues/{issue}/comments?{query}"

    all_comments: list[dict[str, Any]] = []
    first_etag: str | None = etag
    page_index = 0
    try:
        context = create_ssl_context()
    except FileNotFoundError:
        raise RuntimeError(f"GitHub TLS CA bundle missing; {TLS_REMEDIATION}") from None

    while url:
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "cos-board-watch/1.0",
        }
        if page_index == 0 and etag:
            headers["If-None-Match"] = etag
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=context) as resp:
                if page_index == 0:
                    first_etag = resp.headers.get("ETag")
                payload = json.loads(resp.read().decode("utf-8"))
                if not isinstance(payload, list):
                    raise ValueError("GitHub returned non-list comment payload")
                all_comments.extend(payload)
                url = _next_link(resp.headers.get("Link"))
                page_index += 1
        except urllib.error.HTTPError as exc:
            if exc.code == 304 and page_index == 0:
                return FetchResult(status=304, etag=etag, comments=[])
            raise RuntimeError(f"GitHub HTTP {exc.code}") from None
        except (ssl.SSLCertVerificationError, urllib.error.URLError) as exc:
            reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            if isinstance(reason, ssl.SSLCertVerificationError):
                raise RuntimeError(
                    f"GitHub TLS certificate verification failed; {TLS_REMEDIATION}"
                ) from None
            raise RuntimeError(f"GitHub request failed: {type(exc).__name__}") from None
        except (TimeoutError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"GitHub request failed: {type(exc).__name__}") from None

    return FetchResult(status=200, etag=first_etag, comments=all_comments)


def _next_link(link_header: str | None) -> str | None:
    if not link_header:
        return None
    for part in link_header.split(","):
        match = re.match(r'\s*<([^>]+)>;\s*rel="next"', part.strip())
        if match:
            return match.group(1)
    return None


class StateReadError(ValueError):
    """An existing watcher checkpoint cannot be read safely."""


def load_state(state_path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if not state_path.is_symlink():
            return None
        raise StateReadError("state unreadable") from None
    except (OSError, ValueError, RecursionError):
        raise StateReadError("state unreadable") from None
    if not isinstance(data, dict):
        raise StateReadError("state unreadable")
    return data


def save_state(state_path: Path, state: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(state_path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(state_path)


def evaluate_poll(
    result: FetchResult,
    state: dict[str, Any],
    *,
    ignore_prefixes: tuple[str, ...],
    now_iso: str,
    seed_id: int | None = None,
    only_to: tuple[str, ...] = (),
    ignore_sessions: tuple[str, ...] = (),
) -> tuple[list[BoardPost], dict[str, Any]]:
    """Process one poll result and return (external_posts, next_state)."""
    next_state = dict(state)
    next_state["last_check_utc"] = now_iso
    if result.status != 304:
        # Proof the watcher can still see content, not only "not modified".
        next_state["last_non_304_utc"] = now_iso

    if result.status == 304:
        return [], next_state

    comments = sorted(
        (c for c in result.comments if isinstance(c, dict) and isinstance(c.get("id"), int)),
        key=lambda c: c["id"],
    )
    prev_id = seed_id if seed_id is not None else state.get("last_comment_id")
    raw_seen = state.get("seen_updates")
    seen: dict[str, str] = (
        {str(k): str(v) for k, v in raw_seen.items()} if isinstance(raw_seen, dict) else {}
    )

    def stamp(c: dict[str, Any]) -> tuple[str, str]:
        created = str(c.get("created_at") or "")
        return created, str(c.get("updated_at") or created)

    # First-ever run with no watermark: seed at the newest comment silently.
    if prev_id is None:
        if comments:
            newest = comments[-1]
            newest_since = newest.get("created_at") or now_iso
            for c in comments:
                _created, updated = stamp(c)
                if updated:
                    seen[str(c["id"])] = updated
                    newest_since = max(newest_since, updated)
            next_state["last_comment_id"] = newest["id"]
            next_state["since"] = newest_since
            next_state["seen_updates"] = _prune_seen(seen)
            next_state["etag"] = None
        else:
            next_state["last_comment_id"] = 0
            next_state["since"] = now_iso
            next_state["etag"] = result.etag
        return [], next_state

    posts: list[BoardPost] = []
    highest_id = int(prev_id)
    old_since = state.get("since")
    newest_since = old_since
    raw_bus_seen = state.get("bus_seen_ids")
    bus_seen: dict[str, str] = (
        {str(k): str(v) for k, v in raw_bus_seen.items()} if isinstance(raw_bus_seen, dict) else {}
    )

    for comment in comments:
        cid = comment["id"]
        created_at, updated_at = stamp(comment)
        is_new = cid > int(prev_id)
        edited = False
        if is_new:
            highest_id = max(highest_id, cid)
        else:
            recorded = seen.get(str(cid))
            if recorded is not None:
                edited = bool(updated_at) and updated_at > recorded
            else:
                edited = bool(old_since and updated_at and updated_at > old_since)
        for ts in (created_at, updated_at):
            if ts and (not newest_since or ts > newest_since):
                newest_since = ts
        if updated_at:
            seen[str(cid)] = max(updated_at, seen.get(str(cid), ""))
        if not (is_new or edited):
            continue
        bus_ts = bus_seen.get(str(cid))
        emit_as_edit = not is_new
        if bus_ts is not None:
            if is_new:
                if updated_at and bus_ts and updated_at > bus_ts:
                    emit_as_edit = True
                else:
                    continue
            elif not updated_at or updated_at <= bus_ts:
                continue
        first_line = sanitize_first_line(str(comment.get("body") or ""))
        if is_ignored(first_line, ignore_prefixes) or is_ignored_session(
            first_line, ignore_sessions
        ):
            continue
        # Route on the whole header: the 200-character display copy can cut a
        # long (TO: ...; CC: ...; RE: ...) block before its closing bracket,
        # which made an addressed post look unaddressed and wake everyone.
        routing_line = sanitize_first_line(str(comment.get("body") or ""), limit=4000)
        if not passes_addressee_filter(routing_line, only_to):
            continue
        # A living STATE comment is rewritten in place many times a day and
        # is addressed to nobody; under --only-to its edits are noise. A new
        # STATE post still wakes, and unfiltered watchers still see edits.
        if only_to and emit_as_edit and _header_post_type(first_line) == "STATE":
            continue
        if not emit_as_edit:
            posts.append(BoardPost(comment_id=cid, created_at=created_at, first_line=first_line))
        else:
            posts.append(
                BoardPost(comment_id=cid, created_at=updated_at, first_line=first_line, kind="EDIT")
            )

    # Never persist an ETag for an unbounded (no since=) query: page 1 of a
    # long thread does not change when comments are appended, so the watcher
    # would see 304 forever (seen with --seed-id on an empty state file).
    if not newest_since:
        newest_since = now_iso
    since_changed = newest_since != old_since
    next_state["last_comment_id"] = highest_id
    if newest_since:
        next_state["since"] = newest_since
    next_state["seen_updates"] = _prune_seen(seen)
    if bus_seen:
        next_state["bus_seen_ids"] = _prune_seen(bus_seen)
    # Keep ETag only when the query URL (since=) did not change.
    next_state["etag"] = None if since_changed else result.etag
    return posts, next_state


def _prune_seen(seen: dict[str, str]) -> dict[str, str]:
    if len(seen) <= MAX_SEEN_UPDATES:
        return seen
    keep = sorted(seen.items(), key=lambda kv: (kv[1], int(kv[0]) if kv[0].isdigit() else 0))
    return dict(keep[-MAX_SEEN_UPDATES:])


class BusFallbackError(RuntimeError):
    """Raised when the Plane 1 bus listener disconnects or errors and polling must take over."""


def default_bus_topic(repo: str, issue: int) -> str:
    """Return a valid Plane 1 bus topic name for ``repo`` and ``issue``."""
    safe_repo = re.sub(r"[^A-Za-z0-9._:-]+", ".", repo.strip().replace("/", ".")).strip(".")
    return f"board.{safe_repo or 'default'}.{issue}"


def is_bus_configured(env: Mapping[str, str] | None = None) -> bool:
    """Return True when Plane 1 Azure Web PubSub bus env vars are configured."""
    source = os.environ if env is None else env
    has_api = bool(source.get("AGENT_BUS_API_URL", "").strip())
    has_token = bool(source.get("AGENT_BUS_TOKEN", "").strip())
    has_key = bool(
        source.get("AGENT_BUS_KEY", "").strip()
        or source.get("AGENT_BUS_KEY_FILE", "").strip()
    )
    return has_api and has_token and has_key


def _import_bus_components() -> tuple[Any, Any, Any, Any] | None:
    """Lazily import Plane 1 bus modules; returns None if optional deps are absent."""
    tools_dir = str(Path(__file__).resolve().parent)
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    try:
        from bus.azure_webpubsub import AzureWebPubSubConfig, AzureWebPubSubTransport
        from bus.bus import AgentBus
        from bus.crypto import load_key

        return AgentBus, AzureWebPubSubConfig, AzureWebPubSubTransport, load_key
    except Exception:
        try:
            from tools.bus.azure_webpubsub import AzureWebPubSubConfig, AzureWebPubSubTransport
            from tools.bus.bus import AgentBus
            from tools.bus.crypto import load_key

            return AgentBus, AzureWebPubSubConfig, AzureWebPubSubTransport, load_key
        except Exception:
            return None


def _build_default_agent_bus(state_path: Path | None = None) -> Any | None:
    components = _import_bus_components()
    if components is None:
        return None
    AgentBus, AzureWebPubSubConfig, AzureWebPubSubTransport, load_key = components
    config = AzureWebPubSubConfig.from_env()
    key_file = os.environ.get("AGENT_BUS_KEY_FILE", "").strip() or None
    key = load_key(key_file=key_file)
    transport = AzureWebPubSubTransport(config)
    bus_state = (
        state_path.with_suffix(".bus-state.json") if state_path is not None else None
    )
    return AgentBus(transport, key, state_path=bus_state)


class AzureBusWakeListener:
    """Background Plane 1 bus subscriber that wakes ``run_watcher`` between polls."""

    def __init__(
        self,
        *,
        topic: str,
        state_path: Path | None = None,
        bus_factory: Callable[[], Any] | None = None,
    ) -> None:
        self.topic = topic
        self._state_path = state_path
        self._bus_factory = bus_factory
        self._cond = threading.Condition()
        self._events: deque[dict[str, Any]] = deque()
        self._stop_event = threading.Event()
        self._failed = False
        self.last_error: str | None = None
        self._bus: Any = None
        self._thread: threading.Thread | None = None

    def start(self) -> bool:
        try:
            bus = (
                self._bus_factory()
                if self._bus_factory is not None
                else _build_default_agent_bus(self._state_path)
            )
        except Exception as exc:
            self.last_error = type(exc).__name__
            return False
        if bus is None:
            self.last_error = "bus_unavailable"
            return False
        self._bus = bus
        self._thread = threading.Thread(
            target=self._run,
            name=f"board-watch-bus-{self.topic}",
            daemon=True,
        )
        self._thread.start()
        return True

    def _on_envelope(self, envelope: Any) -> None:
        payload = dict(envelope.payload) if isinstance(getattr(envelope, "payload", None), dict) else {}
        payload.setdefault("envelope_ts", getattr(envelope, "ts", ""))
        payload.setdefault("envelope_sender", getattr(envelope, "sender", ""))
        payload.setdefault("envelope_kind", getattr(envelope, "kind", "wake"))
        with self._cond:
            self._events.append(payload)
            self._cond.notify_all()

    def _run(self) -> None:
        try:
            self._bus.subscribe(
                [self.topic],
                self._on_envelope,
                catch_up=True,
                stop_event=self._stop_event,
            )
        except Exception as exc:
            with self._cond:
                self.last_error = type(exc).__name__
                self._failed = True
                self._cond.notify_all()

    def wait(self, timeout: float) -> list[dict[str, Any]]:
        deadline = time.monotonic() + max(0.0, timeout)
        with self._cond:
            while not self._events and not self._failed and not self._stop_event.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(timeout=remaining)
            if self._events:
                batch = list(self._events)
                self._events.clear()
                return batch
            if self._failed:
                raise BusFallbackError(self.last_error or "bus disconnected")
            return []

    def close(self) -> None:
        self._stop_event.set()
        with self._cond:
            self._cond.notify_all()
        if self._bus is not None:
            try:
                self._bus.close()
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.0)


def evaluate_bus_wake(
    event: dict[str, Any],
    state: dict[str, Any],
    *,
    repo: str,
    issue: int,
    ignore_prefixes: tuple[str, ...],
    now_iso: str,
    only_to: tuple[str, ...] = (),
    ignore_sessions: tuple[str, ...] = (),
) -> tuple[list[BoardPost], bool, dict[str, Any]]:
    """Process one Plane 1 bus wake payload.

    Returns ``(posts, trigger_poll, next_state)``:
    - Structured wake with ``comment_id`` + ``first_line`` returns ``posts`` (if
      not already seen or filtered) and records ``bus_seen_ids`` so the next
      GitHub fallback poll does not re-emit it.
    - Bare wake trigger (without ``comment_id`` + ``first_line``) returns
      ``trigger_poll=True`` so ``run_watcher`` performs an immediate GitHub poll.
    """
    next_state = dict(state)
    ev_repo = event.get("repo")
    if isinstance(ev_repo, str) and ev_repo.strip() and ev_repo.strip().lower() != repo.lower():
        return [], False, next_state
    ev_issue = event.get("issue")
    if ev_issue is not None:
        try:
            if int(ev_issue) != issue:
                return [], False, next_state
        except (TypeError, ValueError):
            return [], False, next_state

    raw_cid = event.get("comment_id")
    raw_line = event.get("first_line")
    if not isinstance(raw_cid, int) or isinstance(raw_cid, bool) or not isinstance(raw_line, str) or not raw_line.strip():
        return [], True, next_state

    cid = raw_cid
    kind = str(event.get("kind") or "BOARD").upper()
    if kind not in ("BOARD", "EDIT"):
        kind = "BOARD"
    ts = str(
        event.get("created_at")
        or event.get("updated_at")
        or event.get("envelope_ts")
        or now_iso
    )

    prev_id = state.get("last_comment_id")
    raw_seen = state.get("seen_updates")
    seen: dict[str, str] = (
        {str(k): str(v) for k, v in raw_seen.items()} if isinstance(raw_seen, dict) else {}
    )
    raw_bus_seen = state.get("bus_seen_ids")
    bus_seen: dict[str, str] = (
        {str(k): str(v) for k, v in raw_bus_seen.items()} if isinstance(raw_bus_seen, dict) else {}
    )

    if kind == "BOARD":
        if prev_id is not None and cid <= int(prev_id):
            return [], False, next_state
        if str(cid) in bus_seen:
            return [], False, next_state
    else:
        recorded = max(seen.get(str(cid), ""), bus_seen.get(str(cid), ""))
        if recorded and ts <= recorded:
            return [], False, next_state

    bus_seen[str(cid)] = max(ts, bus_seen.get(str(cid), ""))
    next_state["bus_seen_ids"] = _prune_seen(bus_seen)
    next_state["last_check_utc"] = now_iso
    next_state["last_bus_wake_utc"] = now_iso

    first_line = sanitize_first_line(raw_line)
    if is_ignored(first_line, ignore_prefixes) or is_ignored_session(first_line, ignore_sessions):
        return [], False, next_state
    routing_line = sanitize_first_line(raw_line, limit=4000)
    if not passes_addressee_filter(routing_line, only_to):
        return [], False, next_state
    if only_to and kind == "EDIT" and _header_post_type(first_line) == "STATE":
        return [], False, next_state

    return [BoardPost(comment_id=cid, created_at=ts, first_line=first_line, kind=kind)], False, next_state


def publish_board_wake(
    *,
    repo: str = DEFAULT_REPO,
    issue: int = DEFAULT_ISSUE,
    sender: str = "board-watch",
    comment_id: int | None = None,
    created_at: str | None = None,
    first_line: str | None = None,
    kind: str = "BOARD",
    topic: str | None = None,
    bus_factory: Callable[[], Any] | None = None,
) -> bool:
    """Best-effort publish of a content-free wake event to the Plane 1 bus.

    Returns True if published, False if bus is unconfigured or unreachable
    (never raises so callers posting to GitHub #426 are unaffected).
    """
    if bus_factory is None and not is_bus_configured():
        return False
    resolved_topic = (
        topic
        or os.environ.get("AGENT_BUS_TOPIC", "").strip()
        or default_bus_topic(repo, issue)
    )
    payload: dict[str, Any] = {"repo": repo, "issue": issue}
    if comment_id is not None:
        payload["comment_id"] = int(comment_id)
    if created_at:
        payload["created_at"] = created_at
    if first_line:
        payload["first_line"] = sanitize_first_line(first_line, limit=400)
    if kind in ("BOARD", "EDIT"):
        payload["kind"] = kind
    bus = None
    try:
        bus = bus_factory() if bus_factory is not None else _build_default_agent_bus()
        if bus is None:
            return False
        bus.publish(resolved_topic, payload, kind="wake", sender=sender)
        return True
    except Exception:
        return False
    finally:
        if bus is not None:
            try:
                bus.close()
            except Exception:
                pass


def run_watcher(
    *,
    repo: str,
    issue: int,
    state_path: Path,
    ignore_prefixes: tuple[str, ...],
    interval: int,
    max_seconds: int,
    once: bool,
    seed_id: int | None,
    fetcher: Callable[..., FetchResult],
    token_provider: Callable[[], str],
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
    now_fn: Callable[[], str] = utc_now,
    out: Any = None,
    only_to: tuple[str, ...] = (),
    ignore_sessions: tuple[str, ...] = (),
    session_provided: bool = True,
    bus_listener: Any = None,
    bus_topic: str | None = None,
    bus_enabled: bool = False,
) -> int:
    stream = sys.stdout if out is None else out
    lock_path = state_path.with_suffix(".lock")
    try:
        lock_cm = exclusive_file_lock(lock_path)
        lock_handle = lock_cm.__enter__()
    except LockHeldError:
        try:
            owner = read_lock_owner(lock_path)
            pid = owner.get("pid")
            session = owner.get("session_tag")
            if (
                session_provided and ignore_sessions
                and isinstance(session, str) and session.strip()
                and session not in ignore_sessions
                and type(pid) is int and process_is_alive(pid)
            ):
                print(
                    f"ERROR board_watch: watcher session mismatch {owner_diagnostics(owner)}",
                    file=stream, flush=True,
                )
                if not once and interval > 0:
                    pause = min(interval, max_seconds) if max_seconds > 0 else interval
                    if pause > 0:
                        sleep_fn(pause)
                return 2
        except OSError as exc:
            print(
                f"ERROR board_watch ownership: {type(exc).__name__} errno={exc.errno}",
                file=stream, flush=True,
            )
            return 2
        return 0
    except OSError as exc:
        print(f"ERROR board_watch lock: {type(exc).__name__} errno={exc.errno}", file=stream, flush=True)
        return 2

    effective_sessions = ignore_sessions
    owner_written = False
    active_bus: Any = None
    try:
        try:
            state = load_state(state_path) or {}
        except StateReadError as exc:
            print(f"ERROR board_watch: {exc}", file=stream, flush=True)
            return 2
        if not effective_sessions:
            stored_session = state.get("session_tag")
            if isinstance(stored_session, str) and stored_session.strip():
                effective_sessions = normalize_sessions([stored_session])
        owner_session = effective_sessions[0] if effective_sessions else None
        try:
            write_lock_owner(lock_handle, owner_session)
        except OSError as exc:
            print(
                f"ERROR board_watch ownership write: {type(exc).__name__} errno={exc.errno}",
                file=stream, flush=True,
            )
            return 2
        owner_written = True
        try:
            token = token_provider()
        except Exception as exc:
            print(f"ERROR board_watch token: {type(exc).__name__}", file=stream, flush=True)
            return 2
        if not once:
            if bus_listener is not None:
                try:
                    if bus_listener.start():
                        active_bus = bus_listener
                except Exception:
                    active_bus = None
            elif bus_enabled and is_bus_configured():
                resolved_topic = (
                    bus_topic
                    or os.environ.get("AGENT_BUS_TOPIC", "").strip()
                    or default_bus_topic(repo, issue)
                )
                candidate = AzureBusWakeListener(topic=resolved_topic, state_path=state_path)
                if candidate.start():
                    active_bus = candidate
        deadline = clock_fn() + max_seconds
        consecutive_errors = 0

        while True:
            try:
                result = fetcher(
                    repo,
                    issue,
                    token,
                    since=state.get("since"),
                    etag=state.get("etag"),
                )
                consecutive_errors = 0
                posts, next_state = evaluate_poll(
                    result,
                    state,
                    ignore_prefixes=ignore_prefixes,
                    now_iso=now_fn(),
                    seed_id=seed_id,
                    only_to=only_to,
                    ignore_sessions=effective_sessions,
                )
                if effective_sessions:
                    next_state["session_tag"] = effective_sessions[0]
                seed_id = None  # Only apply explicit seed on first poll.
                if posts:
                    for post in posts:
                        print(
                            f"{post.kind} {post.comment_id} {post.created_at} {post.first_line}",
                            file=stream,
                            flush=True,
                        )
                    save_state(state_path, next_state)
                    return 1
                state = next_state
                save_state(state_path, state)
            except Exception as exc:
                consecutive_errors += 1
                if once or consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                    error = type(exc).__name__ if isinstance(exc, OSError) else str(exc)
                    print(
                        f"ERROR board_watch {repo}#{issue}: {error}",
                        file=stream,
                        flush=True,
                    )
                    return 2

            if once:
                return 0
            remaining = deadline - clock_fn()
            if remaining <= 0:
                return 0
            wait_budget = min(interval, remaining)
            if active_bus is not None:
                wait_until = clock_fn() + wait_budget
                while True:
                    slice_wait = wait_until - clock_fn()
                    if slice_wait <= 0:
                        break
                    try:
                        events = active_bus.wait(slice_wait)
                    except Exception:
                        # Seamless automatic fallback to GitHub polling.
                        try:
                            active_bus.close()
                        except Exception:
                            pass
                        active_bus = None
                        rem = wait_until - clock_fn()
                        if rem > 0:
                            sleep_fn(rem)
                        break
                    if not events:
                        break
                    bus_posts: list[BoardPost] = []
                    trigger_poll = False
                    state_dirty = False
                    for ev in events:
                        ev_posts, ev_trigger, next_state = evaluate_bus_wake(
                            ev,
                            state,
                            repo=repo,
                            issue=issue,
                            ignore_prefixes=ignore_prefixes,
                            now_iso=now_fn(),
                            only_to=only_to,
                            ignore_sessions=effective_sessions,
                        )
                        if effective_sessions and next_state != state:
                            next_state["session_tag"] = effective_sessions[0]
                        if next_state != state:
                            state = next_state
                            state_dirty = True
                        bus_posts.extend(ev_posts)
                        if ev_trigger:
                            trigger_poll = True
                    if bus_posts:
                        for post in bus_posts:
                            print(
                                f"{post.kind} {post.comment_id} {post.created_at} {post.first_line}",
                                file=stream,
                                flush=True,
                            )
                        save_state(state_path, state)
                        return 1
                    if state_dirty:
                        save_state(state_path, state)
                    if trigger_poll:
                        break
            else:
                sleep_fn(wait_budget)
    finally:
        if active_bus is not None:
            try:
                active_bus.close()
            except Exception:
                pass
        try:
            if owner_written:
                write_lock_owner(lock_handle, owner_session, clean_exit=True)
        except OSError as exc:
            print(
                f"ERROR board_watch ownership cleanup: {type(exc).__name__} errno={exc.errno}",
                file=stream, flush=True,
            )
        finally:
            lock_cm.__exit__(None, None, None)


def check_liveness(
    state_path: Path, max_age: int, *, now: datetime | None = None, out: Any = None,
    sessions: tuple[str, ...] = (),
) -> int:
    """Report dead/mismatched owners or missing, unreadable or stale state.

    Read-only and lock-free. Legacy locks without ownership metadata retain
    timestamp-only checks, even when an explicit session is supplied.
    A null PID marks a clean exit and retains freshness and session checks.
    """
    stream = sys.stdout if out is None else out
    current = now or datetime.now(UTC)
    try:
        state = load_state(state_path)
    except StateReadError:
        print("STALE board_watch: state unreadable", file=stream, flush=True)
        return 1
    owner: dict[str, Any] = {}
    try:
        owner = read_lock_owner(state_path.with_suffix(".lock"))
        pid = owner.get("pid")
        reason = None
        if pid is not None and (type(pid) is not int or not process_is_alive(pid)):
            reason = "watcher PID dead or invalid"
        elif owner and sessions and owner.get("session_tag") not in sessions:
            reason = "watcher session mismatch or missing"
    except OSError as exc:
        reason = f"ownership unreadable ({type(exc).__name__})"
    if reason:
        details = f" {owner_diagnostics(owner)}" if owner else ""
        print(f"STALE board_watch: {reason}{details}", file=stream, flush=True)
        return 1
    stamp = state.get("last_check_utc") if state is not None else None
    try:
        last = datetime.strptime(str(stamp), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        reason = "state unreadable" if state is not None else "state missing"
        details = f" {owner_diagnostics(owner)}" if owner else ""
        print(
            f"STALE board_watch: {reason} (no readable last_check_utc){details}",
            file=stream, flush=True,
        )
        return 1
    age = int((current - last).total_seconds())
    if age > max_age:
        last_change = state.get("last_non_304_utc") if state is not None else None
        print(
            f"STALE board_watch: last_check_utc={stamp} age={age}s limit={max_age}s "
            f"last_non_304_utc={last_change or 'never'}"
            f"{' ' + owner_diagnostics(owner) if owner else ''}",
            file=stream,
            flush=True,
        )
        return 1
    return 0


class ChildPrompts(TypedDict):
    primary: dict[str, str]
    watchdog: dict[str, str]
    notes: list[str]


def build_child_prompts(
    *,
    state_path: Path,
    session_tag: str,
    parent_uri: str,
    repo: str = DEFAULT_REPO,
    issue: int = DEFAULT_ISSUE,
    gh_user: str = DEFAULT_GH_USER,
    only_to: tuple[str, ...] = (),
) -> ChildPrompts:
    """Build ready-to-use Copilot create_session payloads for watcher children."""
    state_arg = state_path.as_posix()
    primary_parts = [
        "python .agents/tools/board_watch.py",
        f"--state {state_arg}",
        f"--session {session_tag}",
    ]
    if repo != DEFAULT_REPO:
        primary_parts.append(f"--repo {repo}")
    if issue != DEFAULT_ISSUE:
        primary_parts.append(f"--issue {issue}")
    if gh_user != DEFAULT_GH_USER:
        primary_parts.append(f"--gh-user {gh_user}")
    for addr in only_to:
        primary_parts.append(f"--only-to {addr}")
    primary_parts.append("--interval 60 --max-seconds 1200")
    primary_cmd = " ".join(primary_parts)

    watchdog_cmd = (
        f"python .agents/tools/board_watch.py --check-liveness "
        f"--state {state_arg} --session {session_tag} --max-age 2700 --sleep 900"
    )

    primary_prompt = (
        "You are a deterministic board watcher child session. "
        f"In a loop, run ONLY this command (no gh, no ad-hoc checks):\n\n"
        f"{primary_cmd}\n\n"
        "If stdout is empty, send nothing and run the command again. "
        "If stdout is non-empty, forward it verbatim to the parent session "
        f"({parent_uri}) via send_message (delivery: 'steer' if the parent is "
        "mid-turn or 'queue' if waiting), then run the command again. "
        "If stdout starts with ERROR, forward it once and pause before retrying; "
        "never tight-loop on errors."
    )
    watchdog_prompt = (
        "You are a deterministic board watcher watchdog child session. "
        f"In a loop, run ONLY this command (no gh, no ad-hoc checks):\n\n"
        f"{watchdog_cmd}\n\n"
        "If stdout is empty, send nothing and run the command again. "
        "If stdout is non-empty, forward it verbatim to the parent session "
        f"({parent_uri}) via send_message (delivery: 'steer' if the parent is "
        "mid-turn or 'queue' if waiting). After forwarding a stale line, run "
        "the command again (it sleeps 900s via --sleep 900 before re-checking) "
        "and never restart the primary watcher."
    )
    # create_session has no effort parameter; child-session effort stays at default.
    # Omit worktree because create_session rejects worktree when workspace is omitted.
    from delegation_models import load_policy

    model = load_policy()["copilot"]["watcher"]["models"][0]
    return {
        "primary": {
            "relationship": "currentSession",
            "model": model,
            "title": "Board watcher primary",
            "prompt": primary_prompt,
        },
        "watchdog": {
            "relationship": "currentSession",
            "model": model,
            "title": "Board watcher watchdog",
            "prompt": watchdog_prompt,
        },
        "notes": [
            "worktree is omitted because create_session requires workspace when worktree is set; pass workspace explicitly if setting worktree.",
            "Responsive coordinators must keep 0 running attached shells and 0 running background task agents at turn end so queued send_message deliveries drain immediately.",
        ],
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Deterministic conditional-GET watcher for johnshew/life#426."
    )
    parser.add_argument("--repo", default=DEFAULT_REPO)
    parser.add_argument("--issue", type=int, default=DEFAULT_ISSUE)
    parser.add_argument("--gh-user", default=DEFAULT_GH_USER)
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE)
    parser.add_argument(
        "--ignore-prefix",
        action="append",
        dest="ignore_prefixes",
        default=None,
        help="Comment first-line prefix to ignore (repeatable).",
    )
    parser.add_argument(
        "--session",
        action="append",
        dest="sessions",
        default=None,
        help="Ignore posts whose header carries '| s-<8hex>]' (repeatable; preferred over --role). "
        "With --check-liveness, require the lock owner's session to match.",
    )
    parser.add_argument(
        "--role",
        action="append",
        dest="roles",
        default=None,
        help=(
            "Deprecated for self-filtering (drops successor posts). "
            "Prefer --session s-<8hex> --only-to NAME."
        ),
    )
    parser.add_argument(
        "--only-to",
        action="append",
        dest="only_to",
        default=None,
        help="Report non-self posts (including ASK) only if the (TO: ...) block "
        "names ALL or NAME via TO/CC/FYI, or if unaddressed (repeatable).",
    )
    parser.add_argument("--interval", type=int, default=60)
    parser.add_argument("--max-seconds", type=int, default=3600)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--seed-id", type=int, default=None)
    parser.add_argument(
        "--check-liveness",
        action="store_true",
        help="Do not poll. Exit 1 with one STALE line if the state file's last "
        "successful poll is older than --max-age seconds, its recorded PID is dead, "
        "or its session differs from --session; else exit 0 silently.",
    )
    parser.add_argument("--max-age", type=int, default=600)
    parser.add_argument(
        "--sleep",
        type=int,
        default=0,
        help="With --check-liveness: sleep this many seconds first (for a timer loop).",
    )
    parser.add_argument(
        "--print-child-prompts",
        action="store_true",
        help=(
            "Print ready-to-use Copilot create_session payloads for the primary "
            "watcher and watchdog child sessions (effort stays at default because "
            "create_session has no effort parameter; worktree is omitted because "
            "worktree requires workspace; responsive coordinators must keep 0 "
            "running attached shells and 0 running background task agents), then exit 0."
        ),
    )
    parser.add_argument(
        "--parent",
        default=None,
        help="Parent session URI for --print-child-prompts.",
    )
    parser.add_argument(
        "--bus-topic",
        default=None,
        help="Override Plane 1 Azure Web PubSub bus topic (defaults to AGENT_BUS_TOPIC or board.<repo>.<issue>).",
    )
    parser.add_argument(
        "--no-bus",
        action="store_true",
        help="Disable Plane 1 Azure Web PubSub fast-wake even when AGENT_BUS_* env vars are set.",
    )
    parser.add_argument(
        "--publish-wake",
        action="store_true",
        help="Best-effort publish a content-free wake event to the Plane 1 bus and exit 0.",
    )
    parser.add_argument(
        "--comment-id",
        type=int,
        default=None,
        help="Optional GitHub comment ID to attach to --publish-wake.",
    )
    parser.add_argument(
        "--first-line",
        default=None,
        help="Optional sanitized board header line to attach to --publish-wake.",
    )
    parser.add_argument(
        "--sender",
        default="board-watch",
        help="Sender tag for --publish-wake envelopes.",
    )
    args = parser.parse_args(argv)
    if args.interval < MIN_INTERVAL_SECONDS:
        parser.error(f"--interval must be at least {MIN_INTERVAL_SECONDS} seconds")
    if not 1 <= args.max_seconds <= MAX_WINDOW_SECONDS:
        parser.error(f"--max-seconds must be between 1 and {MAX_WINDOW_SECONDS}")
    if args.sleep < 0:
        parser.error("--sleep must not be negative")
    if args.print_child_prompts and not args.parent:
        parser.error("--print-child-prompts requires --parent <session-uri>")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    sessions = normalize_sessions(args.sessions)
    if not sessions and (args.print_child_prompts or (args.roles and not args.check_liveness)):
        try:
            state = load_state(args.state) or {}
        except StateReadError as exc:
            stream = sys.stderr if args.print_child_prompts else sys.stdout
            print(f"ERROR board_watch: {exc}", file=stream, flush=True)
            return 2
        stored_session = state.get("session_tag")
        if isinstance(stored_session, str) and stored_session.strip():
            sessions = normalize_sessions([stored_session])
    if args.print_child_prompts:
        if not sessions:
            print(
                "ERROR board_watch: --print-child-prompts requires --session s-<8hex> "
                "(or a stored session_tag in --state).",
                file=sys.stderr,
                flush=True,
            )
            return 2
        try:
            payloads = build_child_prompts(
                state_path=args.state,
                session_tag=sessions[0],
                parent_uri=args.parent,
                repo=args.repo,
                issue=args.issue,
                gh_user=args.gh_user,
                only_to=tuple(args.only_to or ()),
            )
        except (ImportError, OSError, ValueError) as exc:
            print(f"ERROR board_watch: cannot generate child prompts: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(payloads, indent=2), flush=True)
        return 0
    if args.publish_wake:
        publish_board_wake(
            repo=args.repo,
            issue=args.issue,
            sender=args.sender,
            comment_id=args.comment_id,
            created_at=utc_now(),
            first_line=args.first_line,
            topic=args.bus_topic,
        )
        return 0
    if args.check_liveness:
        if args.sleep:
            time.sleep(args.sleep)
        return check_liveness(args.state, args.max_age, sessions=sessions)
    if args.roles:
        print(
            "WARNING board_watch: --role is deprecated for self-filtering (drops posts from "
            "successor coordinators); prefer --session s-<8hex> --only-to <role>.",
            file=sys.stderr,
            flush=True,
        )
    prefixes = build_ignore_prefixes(args.ignore_prefixes, None if sessions else args.roles)
    return run_watcher(
        repo=args.repo,
        issue=args.issue,
        state_path=args.state,
        ignore_prefixes=prefixes,
        interval=args.interval,
        max_seconds=args.max_seconds,
        once=args.once,
        seed_id=args.seed_id,
        fetcher=fetch_comments_http,
        token_provider=lambda: resolve_gh_token(args.gh_user),
        only_to=tuple(args.only_to or ()),
        ignore_sessions=sessions,
        session_provided=bool(args.sessions),
        bus_topic=args.bus_topic,
        bus_enabled=not args.no_bus,
    )


if __name__ == "__main__":
    raise SystemExit(main())
