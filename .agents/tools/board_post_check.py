#!/usr/bin/env python3
"""Fail-closed content-free linter for collaboration-board posts.

Checks a draft post before publication so local paths, email addresses,
credentials/tokens, long quoted source text (>40 chars), or oversized bullet
lists cannot accidentally leak onto the shared board. Only cos posts may carry
developer-directive marker lines; their instructions may contain long quotes
but remain subject to all content-free checks.

Usage:
    python board_post_check.py --file draft.md
    python board_post_check.py --host-tag
    python board_post_check.py --text "[cos @ copilot | devbox-main] ..."
    cat draft.md | python board_post_check.py

Exit codes:
    0  Post passed all blocking checks (may print non-blocking WARN messages).
    2  One or more violations found (fail closed — do not post).
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import secrets
import socket
import subprocess
import sys
from pathlib import Path
from typing import Callable, Iterator

# Keep host- reserved so a mistyped legacy hash cannot become an alias.
HOST_ALIAS_PATTERN = r"(?!(?:cpc|host)-)[a-z][a-z0-9-]{1,31}"
HOST_TAG_PATTERN = rf"(?:host-[a-f0-9]{{8}}|{HOST_ALIAS_PATTERN})"
_HEADER_PREFIX = (
    r"^\[(?P<role>[a-z0-9][a-z0-9_-]*)\s+@\s+[a-z0-9][a-z0-9_.-]*\s+\|\s+"
    rf"(?P<host>{HOST_TAG_PATTERN})"
)
HEADER_RE = re.compile(_HEADER_PREFIX + r"(?:\s+\|\s+s-[a-f0-9]{8})?\]")
SESSION_HEADER_RE = re.compile(_HEADER_PREFIX + r"\s+\|\s+s-[a-f0-9]{8}\]")
HEADER_HOST_TAG_RE = re.compile(_HEADER_PREFIX + r"\s*[\]|]")
ASSET_ADDRESS_RE = re.compile(r"@cpc-", re.IGNORECASE)
LABEL_RE = re.compile(
    r"^\[[^\]]+\]\s+(?:[A-Z]+\s+)?([a-z][a-z0-9_-]*)-(\d+)\b"
)
POST_TYPE_RE = re.compile(r"^\[[^\]]+\]\s+([A-Z]+)\b")
KNOWN_POST_TYPES = frozenset(
    {
        "STATUS",
        "STATE",
        "JOIN",
        "CLAIM",
        "RELEASE",
        "HANDOFF",
        "ASK",
        "ANSWER",
        "ANNOUNCE",
        "COACH",
        "PING",
        "PONG",
        "ROLLOVER",
    }
)
AUTOMATIC_POST_TYPES = frozenset({"PONG"})
EMPTY_HEADLINE_RE = re.compile(
    r"^\[[^\]]+\]\s+[A-Z]+(?:\s+[a-z][a-z0-9_-]*-\d+)?\s+\([^)]*\):\s*$"
)
WINDOWS_ABS_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:\\[^\s`\"'<>|]+")
UNIX_ABS_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_:/])/(?:Users|home|var|etc|tmp|mnt|opt|root)/[^\s`\"'<>|]+"
)
EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"
)
SECRET_PATTERNS = [
    ("GitHub token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("GitHub PAT", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("API key prefix", re.compile(r"\b(?:sk|pk)_(?:live|test|proj|ant)_[A-Za-z0-9_-]{16,}\b")),
    ("Bearer token", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}\b")),
    ("Private key block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    (
        "Credential assignment",
        re.compile(
            r"(?i)\b(?:client_secret|api_key|access_token|refresh_token|password)\s*[:=]\s*\S+"
        ),
    ),
]
DOUBLE_QUOTED_RE = re.compile(r'"([^"\n]{41,})"')
BULLET_RE = re.compile(r"^\s*[-*]\s+\S")
DIRECTIVE_RE = re.compile(r"^\s*(?:[-*]\s+)?DEVELOPER DIRECTIVE:[ \t]*(.*)$")
DIRECTIVE_CANDIDATE_RE = re.compile(r"\bdeveloper directive[ \t]*:", re.IGNORECASE)
DIRECTIVE_START_RE = re.compile(
    r"^\s*(?:[-*]\s+)?`*developer directive[ \t]*:", re.IGNORECASE
)
INLINE_CODE_RE = re.compile(r"(?<!`)(`+)(?!`)(.*?)\1(?!`)")


def check_post(
    text: str,
    *,
    max_bullets: int = 5,
    max_quote_chars: int = 40,
    require_header: bool = True,
    require_session: bool = False,
    allow_host_mismatch: bool = False,
    expected_host_tag: str | None = None,
) -> list[str]:
    """Return a list of violation descriptions; empty list means clean."""
    violations: list[str] = []
    stripped = text.strip()
    if not stripped:
        return ["Empty post body."]

    lines = stripped.splitlines()
    first_line = lines[0].strip()
    if require_header:
        header_re = SESSION_HEADER_RE if require_session else HEADER_RE
        if not header_re.match(first_line):
            expected = (
                "`[<role> @ <harness> | <host> | s-<8hex>] ...`"
                if require_session
                else "`[<role> @ <harness> | <host> (| s-<8hex>)] ...`"
            )
            violations.append(
                f"Missing or malformed board header on line 1 (expected {expected})."
            )

    host_match = HEADER_HOST_TAG_RE.match(first_line)
    if host_match and not allow_host_mismatch:
        header_host = host_match.group("host")
        try:
            local_host = expected_host_tag if expected_host_tag is not None else compute_host_tag()
        except ValueError as exc:
            violations.append(str(exc))
        else:
            if header_host != local_host and not (
                expected_host_tag is None and header_host == _legacy_host_tag()
            ):
                violations.append(
                    f"Host tag mismatch on line 1: header has '{header_host}', "
                    f"but this machine's --host-tag is '{local_host}'. "
                    "Run `python .agents/tools/board_post_check.py --host-tag` "
                    "instead of copying a host tag from another post."
                )

    header_match = HEADER_RE.match(first_line)
    post_type = extract_post_type(stripped)
    is_auto = post_type in AUTOMATIC_POST_TYPES
    is_cos = header_match is not None and header_match.group("role") == "cos"
    for idx, line in enumerate(lines, start=1):
        directive = DIRECTIVE_RE.match(line)
        if DIRECTIVE_START_RE.match(line) or (
            DIRECTIVE_CANDIDATE_RE.search(INLINE_CODE_RE.sub("", line))
            and (require_header or header_match)
        ):
            if is_auto:
                violations.append(
                    f"Line {idx}: DEVELOPER DIRECTIVE: is forbidden in automatic {post_type} posts."
                )
            elif not is_cos:
                violations.append(
                    f"Line {idx}: DEVELOPER DIRECTIVE: requires a valid cos header."
                )
            if not directive:
                violations.append(
                    f"Line {idx}: DEVELOPER DIRECTIVE: must start its own line "
                    "(optionally as a bullet) using the exact DEVELOPER DIRECTIVE: marker."
                )
            elif not directive.group(1).strip():
                violations.append(
                    f"Line {idx}: DEVELOPER DIRECTIVE: requires a non-empty "
                    "instruction on the same line."
                )
        if WINDOWS_ABS_PATH_RE.search(line):
            violations.append(f"Line {idx}: contains Windows absolute local path.")
        if UNIX_ABS_PATH_RE.search(line):
            violations.append(f"Line {idx}: contains Unix absolute local path.")
        if EMAIL_RE.search(line):
            violations.append(f"Line {idx}: contains an email address.")
        if ASSET_ADDRESS_RE.search(line):
            violations.append(f"Line {idx}: use a board host tag, not a corporate asset name.")
        for label, pattern in SECRET_PATTERNS:
            if pattern.search(line):
                violations.append(f"Line {idx}: possible secret detected ({label}).")
        if line.lstrip().startswith(">"):
            quoted = line.lstrip()[1:].strip()
            if len(quoted) > max_quote_chars:
                violations.append(
                    f"Line {idx}: blockquote exceeds {max_quote_chars} chars "
                    f"({len(quoted)} chars; do not quote raw source text)."
                )
        for match in DOUBLE_QUOTED_RE.finditer(line):
            if len(match.group(1)) > max_quote_chars and not (directive and is_cos):
                violations.append(
                    f"Line {idx}: quoted string exceeds {max_quote_chars} chars "
                    f"({len(match.group(1))} chars; do not quote raw source text)."
                )

    bullet_count = sum(1 for line in lines if BULLET_RE.match(line))
    if max_bullets >= 0 and bullet_count > max_bullets:
        violations.append(
            f"Too many bullets: {bullet_count} (board limit is {max_bullets})."
        )

    return violations


def extract_post_type(text: str) -> str | None:
    """Extract the uppercase post TYPE token from line 1, e.g. `PING` or `PONG`."""
    stripped = text.strip()
    if not stripped:
        return None
    first_line = stripped.splitlines()[0].strip()
    match = POST_TYPE_RE.match(first_line)
    return match.group(1) if match else None


def is_automatic_post(text: str) -> bool:
    """Return True if the post uses an automatic post type (e.g. `PONG`)."""
    return extract_post_type(text) in AUTOMATIC_POST_TYPES


def extract_label(text: str) -> tuple[str, int] | None:
    """Extract `(role, number)` from line 1, e.g. `cos-14` -> `('cos', 14)`."""
    stripped = text.strip()
    if not stripped:
        return None
    first_line = stripped.splitlines()[0].strip()
    match = LABEL_RE.match(first_line)
    if not match:
        return None
    return match.group(1), int(match.group(2))


@contextlib.contextmanager
def _seq_lock(seq_file: Path) -> Iterator[None]:
    """Acquire an exclusive OS file lock beside `seq_file`."""
    seq_file.parent.mkdir(parents=True, exist_ok=True)
    lock_path = seq_file.with_suffix(seq_file.suffix + ".lock")
    fh = open(lock_path, "a+b")
    try:
        fh.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            fh.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


def _load_seq(seq_file: Path) -> dict[str, int]:
    if not seq_file.exists():
        return {}
    data = json.loads(seq_file.read_text(encoding="utf-8"))
    return {str(k): int(v) for k, v in data.items()}


def _save_seq(seq_file: Path, data: dict[str, int]) -> None:
    tmp = seq_file.with_suffix(seq_file.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(seq_file)


def allocate_next_label(role: str, seq_file: Path, *, min_next: int = 1) -> str:
    """Atomically reserve and return the next free `<role>-<N>` label."""
    with _seq_lock(seq_file):
        data = _load_seq(seq_file)
        next_num = max(data.get(role, 0) + 1, min_next)
        data[role] = next_num
        _save_seq(seq_file, data)
        return f"{role}-{next_num}"


def check_and_claim_label(
    text: str,
    seq_file: Path,
    *,
    claim: bool = False,
) -> list[str]:
    """Fail closed if the post's `<role>-<N>` label was already used locally."""
    label = extract_label(text)
    if label is None:
        return []
    role, num = label
    with _seq_lock(seq_file):
        data = _load_seq(seq_file)
        last = data.get(role, 0)
        if num <= last:
            return [
                f"Duplicate or already-allocated label '{role}-{num}' "
                f"(last used is '{role}-{last}'; next free is '{role}-{last + 1}')."
            ]
        if claim:
            data[role] = num
            _save_seq(seq_file, data)
        return []


DEFAULT_GH_USER = os.environ.get("AGENT_GH_USER", "")


def _resolve_gh_token(gh_user: str | None) -> str | None:
    """Resolve a per-process token without changing global GitHub authentication."""
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        return token.strip()
    if not gh_user:
        return None
    proc = subprocess.run(
        ["gh", "auth", "token", "--hostname", "github.com", "--user", gh_user],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        detail = (proc.stderr or proc.stdout).strip().splitlines()
        message = detail[-1] if detail else f"exit {proc.returncode}"
        raise RuntimeError(f"gh auth token failed for {gh_user}: {message}")
    return proc.stdout.strip()


def fetch_issue_labels(issue_ref: str, *, gh_user: str | None = DEFAULT_GH_USER) -> set[str]:
    """Fetch existing `<role>-<N>` labels from a GitHub issue (`owner/repo#num`)."""
    repo_part, num_part = issue_ref.split("#", 1)
    token = _resolve_gh_token(gh_user)
    env = {**os.environ, "GH_TOKEN": token} if token else None
    proc = subprocess.run(
        [
            "gh",
            "api",
            f"repos/{repo_part}/issues/{num_part}/comments?per_page=100",
            "--paginate",
            "--jq",
            ".[].body",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"gh api failed ({proc.returncode})")
    found: set[str] = set()
    for line in proc.stdout.splitlines():
        label = extract_label(line)
        if label is not None:
            found.add(f"{label[0]}-{label[1]}")
    return found


def check_live_duplicate(
    text: str,
    issue_ref: str,
    *,
    fetcher: Callable[[str], set[str]] | None = None,
    gh_user: str | None = DEFAULT_GH_USER,
) -> list[str]:
    """Fail closed if the post's `<role>-<N>` label already exists on `issue_ref`."""
    label = extract_label(text)
    if label is None:
        return []
    tag = f"{label[0]}-{label[1]}"
    existing = (
        fetcher(issue_ref)
        if fetcher is not None
        else fetch_issue_labels(issue_ref, gh_user=gh_user)
    )
    if tag in existing:
        return [f"Duplicate label '{tag}' already exists on {issue_ref}."]
    return []


def _legacy_host_tag(hostname: str | None = None) -> str:
    raw = (hostname if hostname is not None else socket.gethostname()).strip().lower()
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
    return f"host-{digest}"


def compute_host_tag(hostname: str | None = None) -> str:
    """Return the local alias or OS hostname hash. An explicit hostname always hashes."""
    if hostname is not None:
        return _legacy_host_tag(hostname)
    alias = os.environ.get("FLEET_HOST_ALIAS")
    if alias is None:
        try:
            alias = (Path.home() / ".config" / "agent-standards" / "host-alias").read_text(
                encoding="utf-8"
            ).strip()
        except FileNotFoundError:
            return _legacy_host_tag()
        except (OSError, UnicodeError) as exc:
            raise ValueError("Cannot read the local host-alias file as UTF-8.") from exc
    if not re.fullmatch(HOST_ALIAS_PATTERN, alias):
        raise ValueError(
            "Invalid host alias: use 2-32 lowercase letters, digits or hyphens, "
            "starting with a letter (not cpc- or host-)."
        )
    return alias


SESSION_TAG_RE = re.compile(r"^s-[a-f0-9]{8}$", re.IGNORECASE)


def generate_session_tag() -> str:
    """Return a fresh random session tag (`s-<8hex>`)."""
    return f"s-{secrets.token_hex(4)}"


def get_or_create_session_tag(
    state_file: Path | None = None, force_new: bool = False
) -> str:
    """Return `session_tag` from `state_file` if present, else generate and persist one.

    When `force_new` is True, always mint a fresh tag different from any stored
    value and persist it to `state_file`. Unreadable existing state is never
    replaced.
    """
    if state_file is None:
        return generate_session_tag()
    with _seq_lock(state_file):
        try:
            data = json.loads(state_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            if state_file.is_symlink():
                raise ValueError("state unreadable") from None
            data = {}
        if not isinstance(data, dict):
            raise ValueError("state unreadable")
        existing = data.get("session_tag")
        prior = (
            existing.strip().lower()
            if isinstance(existing, str) and SESSION_TAG_RE.match(existing.strip())
            else None
        )
        if not force_new and prior is not None:
            return prior
        tag = generate_session_tag()
        while tag == prior:
            tag = generate_session_tag()
        data["session_tag"] = tag
        state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_file.with_suffix(state_file.suffix + ".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(state_file)
        return tag


def highest_role_label_on_issue(
    role: str,
    issue_ref: str,
    *,
    fetcher: Callable[[str], set[str]] | None = None,
    gh_user: str | None = DEFAULT_GH_USER,
) -> int:
    """Return the highest `<role>-<N>` number seen on `issue_ref` (or 0)."""
    prefix = f"{role}-"
    highest = 0
    existing = (
        fetcher(issue_ref)
        if fetcher is not None
        else fetch_issue_labels(issue_ref, gh_user=gh_user)
    )
    for tag in existing:
        if tag.startswith(prefix):
            tail = tag[len(prefix) :]
            if tail.isdigit():
                highest = max(highest, int(tail))
    return highest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fail-closed content-free & duplicate-label linter for collaboration-board posts."
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--file", type=Path, help="Path to draft Markdown file.")
    source.add_argument("--text", type=str, help="Draft post text directly.")
    source.add_argument(
        "--next-label",
        type=str,
        help="Atomically allocate and print the next `<role>-<N>` label using --seq-file.",
    )
    source.add_argument(
        "--host-tag",
        action="store_true",
        help="Print FLEET_HOST_ALIAS, then ~/.config/agent-standards/host-alias if unset, "
        "otherwise host-<8hex> from SHA-256 of socket.gethostname().lower() (not a portal name).",
    )
    source.add_argument(
        "--session-tag",
        action="store_true",
        help="Print a `s-<8hex>` session tag (reusing/persisting via --state if given) and exit.",
    )
    parser.add_argument(
        "--state",
        type=Path,
        default=None,
        help="Optional state JSON file for --session-tag to read or persist `session_tag`.",
    )
    parser.add_argument(
        "--new",
        action="store_true",
        help="With --session-tag, always mint and persist a fresh `s-<8hex>` even if --state already has one.",
    )
    parser.add_argument(
        "--min-next",
        type=int,
        default=1,
        help="Minimum number when allocating via --next-label (default: 1).",
    )
    parser.add_argument(
        "--seq-file",
        type=Path,
        default=None,
        help="Local JSON sequence file for atomic duplicate-label prevention.",
    )
    parser.add_argument(
        "--claim",
        action="store_true",
        help="When linting with --seq-file, atomically claim the post's label if all checks pass.",
    )
    parser.add_argument(
        "--check-issue",
        type=str,
        default=None,
        help="Optional GitHub issue (`owner/repo#num`) to check for duplicate labels live.",
    )
    parser.add_argument(
        "--gh-user",
        default=DEFAULT_GH_USER,
        help="GitHub account for a per-process token (or set AGENT_GH_USER); never switches global auth.",
    )
    parser.add_argument(
        "--max-bullets",
        type=int,
        default=5,
        help="Maximum allowed top-level/indented bullets (default: 5; -1 disables).",
    )
    parser.add_argument(
        "--max-quote-chars",
        type=int,
        default=40,
        help="Maximum allowed quoted span length in chars (default: 40).",
    )
    parser.add_argument(
        "--no-header-check",
        action="store_true",
        help="Skip validating the `[<role> @ <harness> | <host> | s-<8hex>]` header.",
    )
    parser.add_argument(
        "--require-session",
        action="store_true",
        help="Require the `| s-<8hex>` session tag in the line-1 header.",
    )
    parser.add_argument(
        "--allow-host-mismatch",
        action="store_true",
        help="Allow a non-local alias or host-<8hex> tag for cross-host dry-runs or historical posts.",
    )
    args = parser.parse_args(argv)

    if args.host_tag:
        try:
            print(compute_host_tag())
        except ValueError as exc:
            print(f"BLOCKED: {exc}", file=sys.stderr)
            return 2
        return 0

    if args.session_tag:
        try:
            tag = get_or_create_session_tag(args.state, force_new=args.new)
        except (OSError, ValueError, RecursionError) as exc:
            print(
                f"BLOCKED: Session state unavailable ({type(exc).__name__}).",
                file=sys.stderr,
            )
            return 2
        print(tag)
        return 0

    if args.next_label is not None:
        if args.seq_file is None:
            print("BLOCKED: --next-label requires --seq-file.", file=sys.stderr)
            return 2
        min_next = args.min_next
        if args.check_issue is not None:
            try:
                highest = highest_role_label_on_issue(
                    args.next_label, args.check_issue, gh_user=args.gh_user
                )
            except Exception as exc:  # noqa: BLE001
                print(
                    f"BLOCKED: Failed live label check on {args.check_issue}: {exc}",
                    file=sys.stderr,
                )
                return 2
            min_next = max(min_next, highest + 1)
        print(allocate_next_label(args.next_label, args.seq_file, min_next=min_next))
        return 0

    if args.file is not None:
        text = args.file.read_text(encoding="utf-8")
    elif args.text is not None:
        text = args.text
    else:
        text = sys.stdin.read()

    violations = check_post(
        text,
        max_bullets=args.max_bullets,
        max_quote_chars=args.max_quote_chars,
        require_header=not args.no_header_check,
        require_session=args.require_session,
        allow_host_mismatch=args.allow_host_mismatch,
    )
    first_line = text.strip().splitlines()[0] if text.strip() else ""
    if HEADER_RE.match(first_line) and EMPTY_HEADLINE_RE.match(first_line):
        print(
            "WARN: No summary after the closing colon on line 1; "
            "add a concise headline so board scanners show the update.",
            file=sys.stderr,
        )
    if args.check_issue is not None:
        try:
            violations.extend(
                check_live_duplicate(text, args.check_issue, gh_user=args.gh_user)
            )
        except Exception as exc:  # noqa: BLE001
            violations.append(f"Failed live duplicate check on {args.check_issue}: {exc}")
    if args.seq_file is not None:
        # Only claim the label if content and live checks already passed.
        violations.extend(
            check_and_claim_label(text, args.seq_file, claim=args.claim and not violations)
        )
    if violations:
        for item in violations:
            print(f"BLOCKED: {item}", file=sys.stderr)
        return 2
    print("OK: post passed content-free checks.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
