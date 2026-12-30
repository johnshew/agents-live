#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# dependencies = [
#   "cryptography",
# ]
# ///
"""Single-command collaboration-board publisher with lint, label claim, wake, and STATE patch.

Usage:
  uv run tools/board_post.py --body-file draft.md [options]
  cat draft.md | uv run tools/board_post.py --stdin [options]
  uv run tools/board_post.py --retry-comment-id 123456789 [--state-comment-id 987654 --state-body-file state.md]

Design:
  - Reads post bodies strictly as UTF-8 from ``--body-file`` or ``--stdin``
    (never shell-interpolated arguments, avoiding PowerShell backtick/quoting
    corruption).
  - Fails fast (exit 2) on any ``board_post_check.py`` lint violation, duplicate
    label, or authentication error before posting anything to GitHub.
  - Posts directly to the GitHub REST API with per-process verified ``GH_TOKEN``
    (via ``board_watch.resolve_gh_token``) and immediately publishes a Plane 1
    bus wake in the same invocation (falling back to Windows ``HKCU\\Environment``
    User env vars when ``AGENT_BUS_*`` are missing from ``os.environ``).
  - Optionally patches the caller's living ``STATE`` comment in the same command.
  - Partial-success safety: once GitHub returns a comment ID, if Plane 1 wake
    publishing or ``STATE`` patching fails, prints structured JSON containing
    that exact ``comment_id`` and exits ``1``. Re-running with
    ``--retry-comment-id <id>`` retries only the wake and/or ``STATE`` step and
    never reposts a duplicate comment.

Exit codes:
  0  All requested steps succeeded (comment posted, wake published unless
     ``--no-wake``, and ``STATE`` patched if requested).
  1  Partial success: comment was posted (or ``--retry-comment-id`` was used),
     but Plane 1 wake publishing and/or ``STATE`` patching failed. Inspect the
     printed JSON for ``comment_id`` and retry with ``--retry-comment-id``.
  2  Pre-post failure (invalid arguments, lint/label violation, unreadable file,
     auth error, or GitHub comment POST failure — no comment was posted).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

_TOOLS_DIR = str(Path(__file__).resolve().parent)
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

try:
    from tools import board_post_check as bpc
    from tools import board_watch as bw
except ImportError:
    import board_post_check as bpc  # type: ignore[no-redef]
    import board_watch as bw  # type: ignore[no-redef]

DEFAULT_REPO = bw.DEFAULT_REPO
DEFAULT_ISSUE = bw.DEFAULT_ISSUE
DEFAULT_GH_USER = bw.DEFAULT_GH_USER
REQUEST_TIMEOUT_SECONDS = 20
MAX_WAKE_BODY_BYTES = 2800

BUS_ENV_KEYS: tuple[str, ...] = (
    "AGENT_BUS_API_URL",
    "AGENT_BUS_TOKEN",
    "AGENT_BUS_KEY",
    "AGENT_BUS_KEY_FILE",
    "AGENT_BUS_TOPIC",
    "AGENT_BUS_AUTH_MODE",
)


def load_windows_user_env(keys: tuple[str, ...] = BUS_ENV_KEYS) -> dict[str, str]:
    """Read missing environment variables from Windows ``HKCU\\Environment``.

    Returns an empty dict on non-Windows platforms or if the registry key is
    unavailable. Never logs or prints values.
    """
    if sys.platform != "win32":
        return {}
    try:
        import winreg
    except ImportError:
        return {}
    found: dict[str, str] = {}
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            "Environment",
            0,
            winreg.KEY_READ,
        ) as reg_key:
            for name in keys:
                try:
                    value, _reg_type = winreg.QueryValueEx(reg_key, name)
                except FileNotFoundError:
                    continue
                if isinstance(value, str) and value.strip():
                    found[name] = value.strip()
    except OSError:
        return {}
    return found


def resolve_bus_env(
    env: dict[str, str] | None = None,
    *,
    win_env_loader: Callable[[], dict[str, str]] | None = None,
) -> dict[str, str]:
    """Return a merged dict of ``AGENT_BUS_*`` values from ``env`` + Windows User env."""
    source = os.environ if env is None else env
    merged: dict[str, str] = {}
    for key in BUS_ENV_KEYS:
        val = (source.get(key) or "").strip()
        if val:
            merged[key] = val
    missing = tuple(k for k in BUS_ENV_KEYS if k not in merged)
    if missing:
        loader = win_env_loader if win_env_loader is not None else load_windows_user_env
        for key, val in loader().items():
            if key in missing and val.strip():
                merged[key] = val.strip()
    return merged


def _truncate_utf8(text: str, max_bytes: int) -> tuple[str, bool]:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    truncated = encoded[:max_bytes].decode("utf-8", errors="ignore")
    return truncated, True


def _github_json_request(
    method: str,
    url: str,
    token: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout: int = REQUEST_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "agent-standards-board-post/1",
    }
    data: bytes | None = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    ctx = bw.create_ssl_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            raw = resp.read().decode("utf-8")
            parsed = json.loads(raw) if raw.strip() else {}
            if not isinstance(parsed, dict):
                raise RuntimeError(f"Unexpected GitHub API response type for {method} {url}")
            return parsed
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            body_text = exc.read().decode("utf-8", errors="replace").strip()
            if body_text:
                err_obj = json.loads(body_text)
                if isinstance(err_obj, dict) and err_obj.get("message"):
                    detail = f": {err_obj['message']}"
        except Exception:
            pass
        raise RuntimeError(f"GitHub HTTP {exc.code}{detail}") from None
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        raise RuntimeError(f"GitHub network error ({type(reason).__name__})") from None


def post_issue_comment(repo: str, issue: int, body: str, token: str) -> dict[str, Any]:
    """Post a new comment to ``repo#issue`` and return the GitHub comment object."""
    url = f"https://api.github.com/repos/{repo}/issues/{issue}/comments"
    result = _github_json_request("POST", url, token, {"body": body})
    if not isinstance(result.get("id"), int):
        raise RuntimeError("GitHub POST comment response missing integer 'id'")
    return result


def fetch_issue_comment(repo: str, comment_id: int, token: str) -> dict[str, Any]:
    """Fetch an existing issue comment by ID (used by ``--retry-comment-id``)."""
    url = f"https://api.github.com/repos/{repo}/issues/comments/{comment_id}"
    return _github_json_request("GET", url, token)


def patch_issue_comment(repo: str, comment_id: int, body: str, token: str) -> dict[str, Any]:
    """Patch an existing issue comment (e.g., living ``STATE``) by comment ID."""
    url = f"https://api.github.com/repos/{repo}/issues/comments/{comment_id}"
    return _github_json_request("PATCH", url, token, {"body": body})


def publish_wake_strict(
    *,
    repo: str,
    issue: int,
    comment_id: int,
    created_at: str,
    body: str,
    sender: str = "board-post",
    topic: str | None = None,
    bus_env: dict[str, str] | None = None,
    bus_factory: Callable[[], Any] | None = None,
) -> tuple[bool, str | None]:
    """Publish a Plane 1 bus wake carrying header + bounded body; return ``(ok, error)``."""
    resolved_env = resolve_bus_env() if bus_env is None else bus_env
    if bus_factory is None and not bw.is_bus_configured(resolved_env):
        return False, "bus_not_configured"

    resolved_topic = bw.resolve_bus_topic(
        repo, issue, explicit_topic=topic, env=resolved_env
    )
    first_line = bw.sanitize_first_line(body, limit=4000)
    wake_body, body_truncated = _truncate_utf8(body, MAX_WAKE_BODY_BYTES)
    payload: dict[str, Any] = {
        "repo": repo,
        "issue": issue,
        "comment_id": int(comment_id),
        "created_at": created_at,
        "first_line": first_line,
        "kind": "BOARD",
    }
    if wake_body:
        payload["body"] = wake_body
    if body_truncated:
        payload["body_truncated"] = True

    bus = None
    prior_env: dict[str, str | None] = {}
    try:
        if bus_factory is None:
            for key, val in resolved_env.items():
                if not (os.environ.get(key) or "").strip():
                    prior_env[key] = os.environ.get(key)
                    os.environ[key] = val
            bus = bw._build_default_agent_bus()
        else:
            bus = bus_factory()
        if bus is None:
            return False, "bus_unavailable"
        bus.publish(resolved_topic, payload, kind="wake", sender=sender)
        return True, None
    except Exception as exc:
        return False, bw.sanitize_bus_error(exc)
    finally:
        for key, prev in prior_env.items():
            if prev is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev
        if bus is not None:
            try:
                bus.close()
            except Exception:
                pass


def _build_retry_hint(args: argparse.Namespace, comment_id: int, *, wake_failed: bool, state_failed: bool) -> str:
    parts = [
        "uv run tools/board_post.py",
        f"--repo {args.repo}",
        f"--issue {args.issue}",
        f"--retry-comment-id {comment_id}",
    ]
    if not wake_failed:
        parts.append("--no-wake")
    if state_failed and args.state_comment_id is not None and args.state_body_file is not None:
        parts.append(f"--state-comment-id {args.state_comment_id}")
        parts.append(f"--state-body-file {args.state_body_file}")
    return " ".join(parts)


def run_board_post(
    args: argparse.Namespace,
    *,
    body_text: str | None = None,
    state_body_text: str | None = None,
    token_provider: Callable[[str], str] | None = None,
    post_fn: Callable[[str, int, str, str], dict[str, Any]] | None = None,
    fetch_fn: Callable[[str, int, str], dict[str, Any]] | None = None,
    patch_fn: Callable[[str, int, str, str], dict[str, Any]] | None = None,
    wake_fn: Callable[..., tuple[bool, str | None]] | None = None,
    live_dup_fetcher: Callable[[str], set[str]] | None = None,
    out: Any = None,
    err: Any = None,
) -> int:
    """Execute board_post workflow and return process exit code (0, 1, or 2)."""
    stdout = sys.stdout if out is None else out
    stderr = sys.stderr if err is None else err
    resolve_token = token_provider or bw.resolve_gh_token
    do_post = post_fn or post_issue_comment
    do_fetch = fetch_fn or fetch_issue_comment
    do_patch = patch_fn or patch_issue_comment
    do_wake = wake_fn or publish_wake_strict

    is_retry = args.retry_comment_id is not None
    want_state = args.state_comment_id is not None
    t_total_start = time.monotonic()
    started_utc = bw.utc_now_ms()
    t_lint_start = time.monotonic()

    # Validate STATE body (content-free, allowing arbitrary bullet count for living STATE).
    if want_state:
        if state_body_text is None:
            print("BLOCKED: --state-comment-id requires --state-body-file.", file=stderr)
            return 2
        state_violations = bpc.check_post(
            state_body_text,
            max_bullets=-1,
            max_quote_chars=args.max_quote_chars,
            require_header=not args.no_header_check,
            require_session=args.require_session,
            allow_host_mismatch=args.allow_host_mismatch,
        )
        if state_violations:
            for item in state_violations:
                print(f"BLOCKED (STATE): {item}", file=stderr)
            return 2

    if not is_retry:
        if body_text is None:
            print("BLOCKED: provide --body-file or --stdin (or --retry-comment-id).", file=stderr)
            return 2
        violations = bpc.check_post(
            body_text,
            max_bullets=args.max_bullets,
            max_quote_chars=args.max_quote_chars,
            require_header=not args.no_header_check,
            require_session=args.require_session,
            allow_host_mismatch=args.allow_host_mismatch,
        )
        if args.label is not None:
            extracted = bpc.extract_label(body_text)
            extracted_tag = f"{extracted[0]}-{extracted[1]}" if extracted else None
            if extracted_tag != args.label.strip().lower():
                violations.append(
                    f"Label mismatch: --label '{args.label}' does not match header label '{extracted_tag or 'none'}'."
                )
        first_line = body_text.strip().splitlines()[0] if body_text.strip() else ""
        if bpc.HEADER_RE.match(first_line) and bpc.EMPTY_HEADLINE_RE.match(first_line):
            print(
                "WARN: No summary after the closing colon on line 1; "
                "add a concise headline so board scanners show the update.",
                file=stderr,
            )
        if args.check_live_duplicate and not violations:
            issue_ref = f"{args.repo}#{args.issue}"
            try:
                violations.extend(
                    bpc.check_live_duplicate(
                        body_text,
                        issue_ref,
                        fetcher=live_dup_fetcher,
                        gh_user=args.gh_user,
                    )
                )
            except Exception as exc:
                violations.append(f"Failed live duplicate check on {issue_ref}: {exc}")
        if args.seq_file is not None:
            should_claim = (not args.no_claim) and not violations
            violations.extend(
                bpc.check_and_claim_label(body_text, args.seq_file, claim=should_claim)
            )
        if violations:
            for item in violations:
                print(f"BLOCKED: {item}", file=stderr)
            return 2

    lint_ms = int(round((time.monotonic() - t_lint_start) * 1000))

    # Resolve per-process GitHub token if any GitHub API call is needed.
    needs_github = (not is_retry) or want_state or (not args.no_wake and body_text is None)
    token = ""
    if needs_github:
        try:
            token = resolve_token(args.gh_user)
        except Exception as exc:
            print(f"ERROR board_post auth: {exc}", file=stderr)
            return 2

    comment_id: int
    created_at: str
    comment_url: str | None = None
    wake_body: str
    github_post_ms = 0

    if not is_retry:
        assert body_text is not None
        t_post_start = time.monotonic()
        try:
            posted = do_post(args.repo, args.issue, body_text, token)
        except Exception as exc:
            print(f"ERROR board_post post: {exc}", file=stderr)
            return 2
        github_post_ms = int(round((time.monotonic() - t_post_start) * 1000))
        comment_id = int(posted["id"])
        created_at = str(posted.get("created_at") or bw.utc_now())
        comment_url = posted.get("html_url") if isinstance(posted.get("html_url"), str) else None
        wake_body = body_text
    else:
        comment_id = int(args.retry_comment_id)
        created_at = bw.utc_now()
        if body_text is not None:
            wake_body = body_text
        elif not args.no_wake:
            try:
                existing = do_fetch(args.repo, comment_id, token)
                wake_body = str(existing.get("body") or "")
                created_at = str(existing.get("created_at") or created_at)
                if isinstance(existing.get("html_url"), str):
                    comment_url = existing["html_url"]
            except Exception as exc:
                wake_body = ""
                fetch_error = f"fetch_comment_failed: {exc}"
        else:
            wake_body = ""

    # Step 2: Publish Plane 1 bus wake (unless --no-wake).
    bus_wake_published = False
    bus_wake_skipped = bool(args.no_wake)
    bus_wake_error: str | None = None
    bus_publish_ms = 0
    if not args.no_wake:
        if is_retry and body_text is None and not wake_body and "fetch_error" in locals():
            bus_wake_error = fetch_error
        else:
            t_bus_start = time.monotonic()
            bus_wake_published, bus_wake_error = do_wake(
                repo=args.repo,
                issue=args.issue,
                comment_id=comment_id,
                created_at=created_at,
                body=wake_body,
                sender=args.sender,
                topic=args.bus_topic,
            )
            bus_publish_ms = int(round((time.monotonic() - t_bus_start) * 1000))

    # Step 3: Optionally patch living STATE comment.
    state_patched = False
    state_error: str | None = None
    state_patch_ms: int | None = None
    if want_state:
        assert state_body_text is not None
        t_state_start = time.monotonic()
        try:
            do_patch(args.repo, int(args.state_comment_id), state_body_text, token)
            state_patched = True
        except Exception as exc:
            state_error = str(exc)
        state_patch_ms = int(round((time.monotonic() - t_state_start) * 1000))

    finished_utc = bw.utc_now_ms()
    total_ms = int(round((time.monotonic() - t_total_start) * 1000))

    wake_failed = (not args.no_wake) and (not bus_wake_published)
    state_failed = want_state and (not state_patched)
    all_ok = (not wake_failed) and (not state_failed)

    result: dict[str, Any] = {
        "ok": all_ok,
        "retry_mode": is_retry,
        "comment_posted": not is_retry,
        "comment_id": comment_id,
        "repo": args.repo,
        "issue": args.issue,
        "created_at": created_at,
        "bus_wake_published": bus_wake_published,
        "started_utc": started_utc,
        "finished_utc": finished_utc,
        "lint_ms": lint_ms,
        "github_post_ms": github_post_ms,
        "bus_publish_ms": bus_publish_ms,
        "total_ms": total_ms,
    }
    if state_patch_ms is not None:
        result["state_patch_ms"] = state_patch_ms
    if comment_url:
        result["comment_url"] = comment_url
    if bus_wake_skipped:
        result["bus_wake_skipped"] = True
    if bus_wake_error:
        result["bus_wake_error"] = bus_wake_error
    if want_state:
        result["state_comment_id"] = int(args.state_comment_id)
        result["state_patched"] = state_patched
        if state_error:
            result["state_error"] = state_error
    if not all_ok:
        result["retry_hint"] = _build_retry_hint(
            args,
            comment_id,
            wake_failed=wake_failed,
            state_failed=state_failed,
        )

    timing_log_path = getattr(args, "timing_log", None)
    if timing_log_path is None:
        env_timing = os.environ.get("BOARD_TIMING_LOG", "").strip()
        if env_timing:
            timing_log_path = Path(env_timing)
    if timing_log_path is not None:
        timing_record: dict[str, Any] = {
            "direction": "send",
            "comment_id": comment_id,
            "repo": args.repo,
            "issue": args.issue,
            "sender": args.sender,
            "retry_mode": is_retry,
            "bus_wake_published": bus_wake_published,
            "started_utc": started_utc,
            "finished_utc": finished_utc,
            "lint_ms": lint_ms,
            "github_post_ms": github_post_ms,
            "bus_publish_ms": bus_publish_ms,
            "total_ms": total_ms,
        }
        if state_patch_ms is not None:
            timing_record["state_patch_ms"] = state_patch_ms
        bw.append_timing_log(Path(timing_log_path), timing_record)

    print(json.dumps(result, indent=2), file=stdout)
    return 0 if all_ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Lint, claim label, post to GitHub board, publish Plane 1 bus wake, "
            "and optionally patch STATE in one command."
        )
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument(
        "--body-file",
        type=Path,
        default=None,
        help="Path to UTF-8 Markdown file containing the board post body.",
    )
    source.add_argument(
        "--stdin",
        action="store_true",
        help="Read UTF-8 board post body from standard input.",
    )
    parser.add_argument(
        "--retry-comment-id",
        type=int,
        default=None,
        help=(
            "Partial-success retry mode: never repost a comment; retry only "
            "Plane 1 wake publishing and/or --state-comment-id patching for this comment ID."
        ),
    )
    parser.add_argument("--repo", default=DEFAULT_REPO, help=f"GitHub repo (default: {DEFAULT_REPO}).")
    parser.add_argument("--issue", type=int, default=DEFAULT_ISSUE, help=f"Board issue number (default: {DEFAULT_ISSUE}).")
    parser.add_argument(
        "--gh-user",
        default=DEFAULT_GH_USER,
        help=f"GitHub account for per-process verified token (default: {DEFAULT_GH_USER}).",
    )
    parser.add_argument(
        "--seq-file",
        type=Path,
        default=None,
        help="Local JSON sequence file for atomic duplicate-label validation and claiming.",
    )
    parser.add_argument(
        "--no-claim",
        action="store_true",
        help=(
            "Validate against --seq-file without claiming the label "
            "(omit --seq-file if the label was already reserved via --next-label)."
        ),
    )
    parser.add_argument(
        "--label",
        default=None,
        help="Optional expected `<role>-<N>` label; fails fast if line 1 does not match.",
    )
    parser.add_argument(
        "--check-live-duplicate",
        action="store_true",
        help="Run a live duplicate-label check against the target issue before posting.",
    )
    parser.add_argument("--max-bullets", type=int, default=5, help="Max bullets allowed (default: 5; -1 disables).")
    parser.add_argument("--max-quote-chars", type=int, default=40, help="Max quoted span length (default: 40).")
    parser.add_argument("--no-header-check", action="store_true", help="Skip validating line-1 board header.")
    parser.add_argument("--require-session", action="store_true", help="Require `| s-<8hex>` in line-1 header.")
    parser.add_argument("--allow-host-mismatch", action="store_true", help="Allow header host tag differing from local machine.")
    parser.add_argument("--bus-topic", default=None, help="Override Plane 1 bus topic (default: board.<repo>.<issue>; ignores stale AGENT_BUS_TOPIC).")
    parser.add_argument("--sender", default="board-post", help="Sender identifier for Plane 1 bus wake envelope.")
    parser.add_argument("--no-wake", action="store_true", help="Skip publishing a Plane 1 bus wake.")
    parser.add_argument("--state-comment-id", type=int, default=None, help="Optional living STATE comment ID to PATCH in the same invocation.")
    parser.add_argument("--state-body-file", type=Path, default=None, help="Path to UTF-8 Markdown file for --state-comment-id.")
    parser.add_argument(
        "--timing-log",
        type=Path,
        default=None,
        help="Optional JSONL file path to append content-free send timing metrics (falls back to BOARD_TIMING_LOG env var).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, ValueError, OSError):
                pass

    parser = build_parser()
    args = parser.parse_args(argv)

    if (args.state_comment_id is None) != (args.state_body_file is None):
        parser.error("--state-comment-id and --state-body-file must be provided together.")
    if args.retry_comment_id is None and args.body_file is None and not args.stdin:
        parser.error("Provide --body-file PATH or --stdin (or --retry-comment-id ID).")

    body_text: str | None = None
    if args.body_file is not None:
        try:
            body_text = args.body_file.read_text(encoding="utf-8")
        except OSError as exc:
            print(f"BLOCKED: Cannot read --body-file: {exc}", file=sys.stderr)
            return 2
    elif args.stdin:
        if hasattr(sys.stdin, "reconfigure"):
            try:
                sys.stdin.reconfigure(encoding="utf-8")
            except Exception:
                pass
        body_text = sys.stdin.read()

    state_body_text: str | None = None
    if args.state_body_file is not None:
        try:
            state_body_text = args.state_body_file.read_text(encoding="utf-8")
        except OSError as exc:
            print(f"BLOCKED: Cannot read --state-body-file: {exc}", file=sys.stderr)
            return 2

    return run_board_post(args, body_text=body_text, state_body_text=state_body_text)


if __name__ == "__main__":
    raise SystemExit(main())
