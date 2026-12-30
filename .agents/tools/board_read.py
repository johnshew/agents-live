#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Deterministic CLI for ad-hoc collaboration-board reads and reply waits.

Usage:
  python .agents/tools/board_read.py
      [--repo owner/repo] [--issue 1] [--gh-user username]
      [--tail 10] [--since-id ID] [--since ISO8601]
      [--from ROLE]... [--to RECIPIENT]... [--re MSG_ID]...
      [--wait-for MSG_ID [--timeout 300] [--interval 15]]
      [--full | --json]

Design:
  - Never relies on GitHub REST issue-comment ``sort`` / ``direction`` query
    parameters (which GitHub silently ignores, returning the oldest comments).
  - Uses GitHub GraphQL backward pagination (``comments(last: N, before: ...)``)
    for ``--tail`` and ``--since-id`` so reading the newest comments on a board
    with hundreds of posts takes a single request in the common case.
  - Uses GitHub REST ``?since=<ISO8601>&per_page=100`` with ``Link`` pagination
    when ``--since`` is supplied, then filters strictly by ``created_at > since``
    and sorts ascending by numeric comment ID.
  - Supports board header filtering (``[role @ ...]``, ``(TO: ...)``,
    ``RE: <msg_id>``) and ``--wait-for <msg_id>`` polling.
  - Zero external dependencies beyond Python stdlib and ``gh`` CLI auth.

Exit codes:
  0  Comments fetched (or ``--wait-for`` reply matched).
  1  ``--wait-for`` timed out without a matching reply.
  2  Invalid arguments, authentication error, or GitHub API failure.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Callable

DEFAULT_REPO = os.environ.get("AGENT_BOARD_REPO", "")
DEFAULT_ISSUE = int(os.environ.get("AGENT_BOARD_ISSUE", "0") or 0)
DEFAULT_GH_USER = os.environ.get("AGENT_GH_USER", "")
DEFAULT_TAIL = 10
DEFAULT_WAIT_TIMEOUT = 300.0
DEFAULT_WAIT_INTERVAL = 15.0
REQUEST_TIMEOUT_SECONDS = 20
GRAPHQL_PAGE_SIZE = 100
REST_PAGE_SIZE = 100

TLS_REMEDIATION = (
    "set SSL_CERT_FILE to a trusted CA bundle (python -m certifi), or make "
    "certifi importable in this interpreter. TLS verification remains enabled."
)

_ABS_PATH_RE = re.compile(
    r"""(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s'"`<>]*|(?<!:)\\\\[^\s'"`<>]+"""
)
_HEADER_ROLE_RE = re.compile(
    r"^`?\s*\[(?P<role>[a-z0-9][a-z0-9_-]*)(?:\s+@|\s+|\])", re.IGNORECASE
)
_HEADER_TYPE_RE = re.compile(r"^`?\s*\[[^\]]+\]\s+([A-Z]+)\b")
_HEADER_LABEL_RE = re.compile(
    r"^`?\s*\[[^\]]+\]\s+(?:[A-Z]+\s+)?([a-z][a-z0-9_-]*-\d+)\b", re.IGNORECASE
)
_TO_GROUP_RE = re.compile(r"\(\s*TO:\s*([^)]*)\)", re.IGNORECASE)
_TO_SPLIT_RE = re.compile(r"[,&/]|(?<!\S)and(?!\S)", re.IGNORECASE)
_ADDR_PREFIX_RE = re.compile(r"^(?:to|cc|fyi):\s*", re.IGNORECASE)
_HOST_QUALIFIED_ADDR_RE = re.compile(
    r"^([a-z0-9][a-z0-9_-]*)@([a-z0-9][a-z0-9_-]*)$", re.IGNORECASE
)
_RE_FIELD_RE = re.compile(r"\bRE:\s*([^);:]+)", re.IGNORECASE)
_RE_TOKEN_SPLIT_RE = re.compile(r"[,&/\s]+")
_BODY_RE_LINE_RE = re.compile(r"^\s*(?:[-*]\s+)?RE:\s*(.+)$", re.IGNORECASE)

_GRAPHQL_COMMENTS_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $last: Int!, $before: String) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      comments(last: $last, before: $before) {
        pageInfo {
          hasPreviousPage
          startCursor
        }
        nodes {
          databaseId
          createdAt
          updatedAt
          body
          url
          author {
            login
          }
        }
      }
    }
  }
}
""".strip()


@dataclass(frozen=True)
class ParsedHeader:
    from_role: str | None
    post_type: str | None
    label: str | None
    to_recipients: tuple[str, ...]
    re_ids: tuple[str, ...]


def parse_iso_utc(raw: str) -> datetime:
    """Parse an ISO-8601 timestamp into an aware UTC datetime."""
    text = raw.strip()
    if not text:
        raise ValueError("Empty timestamp")
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def format_iso_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def sanitize_first_line(body: str, limit: int = 200) -> str:
    first = body.splitlines()[0] if body else ""
    cleaned = "".join(ch for ch in first if ch.isprintable()).strip()
    cleaned = _ABS_PATH_RE.sub("[path]", cleaned)
    return cleaned[:limit]


def _header_routing_block(first_line: str) -> str | None:
    match = _TO_GROUP_RE.search(first_line)
    if match is None:
        return None
    if ": " in first_line[: match.start()]:
        return None
    return match.group(1)


def _parse_address_token(token: str) -> tuple[str, str | None]:
    match = _HOST_QUALIFIED_ADDR_RE.match(token)
    if match:
        return match.group(1), match.group(2)
    return token, None


def address_matches(addr: str, wanted: str) -> bool:
    addr_norm = addr.strip("` ").lower()
    want_norm = wanted.strip("` ").lower()
    if not addr_norm or not want_norm:
        return False
    if addr_norm == want_norm:
        return True
    addr_role, addr_host = _parse_address_token(addr_norm)
    want_role, want_host = _parse_address_token(want_norm)
    if addr_role != want_role:
        return False
    return addr_host is None or want_host is None or addr_host == want_host


def _extract_re_tokens(text: str) -> list[str]:
    out: list[str] = []
    for raw_tok in _RE_TOKEN_SPLIT_RE.split(text.strip()):
        tok = raw_tok.strip("`.,;:()[] ")
        if tok:
            out.append(tok)
    return out


def parse_board_header(body: str) -> ParsedHeader:
    """Parse board header fields from a comment body."""
    lines = body.splitlines() if body else []
    first_line = lines[0].strip() if lines else ""

    role_match = _HEADER_ROLE_RE.match(first_line)
    from_role = role_match.group("role").lower() if role_match else None

    type_match = _HEADER_TYPE_RE.match(first_line)
    post_type = type_match.group(1) if type_match else None

    label_match = _HEADER_LABEL_RE.match(first_line)
    label = label_match.group(1).lower() if label_match else None

    to_list: list[str] = []
    routing_block = _header_routing_block(first_line)
    if routing_block is not None:
        for raw_clause in routing_block.split(";"):
            clause = raw_clause.strip("` ")
            if not clause or clause.lower().startswith("re:"):
                continue
            clause = _ADDR_PREFIX_RE.sub("", clause)
            for raw_part in _TO_SPLIT_RE.split(clause):
                part = raw_part.strip("` ")
                if not part or part.lower().startswith("re:"):
                    continue
                part = _ADDR_PREFIX_RE.sub("", part).strip("` ")
                if part and part.lower() not in {t.lower() for t in to_list}:
                    to_list.append(part.lower())

    re_list: list[str] = []
    seen_re: set[str] = set()
    # Extract RE: references from line 1 (e.g. `(TO: cos; RE: cos-31)` or `RE:cos-31`)
    for match in _RE_FIELD_RE.finditer(first_line):
        for tok in _extract_re_tokens(match.group(1)):
            low = tok.lower()
            if low not in seen_re:
                seen_re.add(low)
                re_list.append(low)
    # Also accept standalone `RE: <msg_id>` lines in the comment body
    for line in lines[1:]:
        body_match = _BODY_RE_LINE_RE.match(line)
        if body_match:
            for tok in _extract_re_tokens(body_match.group(1)):
                low = tok.lower()
                if low not in seen_re:
                    seen_re.add(low)
                    re_list.append(low)

    return ParsedHeader(
        from_role=from_role,
        post_type=post_type,
        label=label,
        to_recipients=tuple(to_list),
        re_ids=tuple(re_list),
    )


def matches_filters(
    comment: dict[str, Any],
    *,
    from_roles: tuple[str, ...] = (),
    to_recipients: tuple[str, ...] = (),
    re_ids: tuple[str, ...] = (),
    since_id: int | None = None,
    since_dt: datetime | None = None,
) -> bool:
    """Return True if a normalized comment satisfies all supplied filters."""
    cid = comment.get("id")
    if not isinstance(cid, int):
        return False
    if since_id is not None and cid <= since_id:
        return False
    if since_dt is not None:
        created_raw = comment.get("created_at")
        if not isinstance(created_raw, str):
            return False
        try:
            if parse_iso_utc(created_raw) <= since_dt:
                return False
        except ValueError:
            return False

    if not (from_roles or to_recipients or re_ids):
        return True

    parsed = parse_board_header(str(comment.get("body") or ""))
    if from_roles:
        wanted_from = {r.strip().lower() for r in from_roles if r.strip()}
        if not parsed.from_role or parsed.from_role not in wanted_from:
            return False
    if to_recipients:
        wanted_to = [r.strip().lower() for r in to_recipients if r.strip()]
        if not any(
            address_matches(addr, want)
            for addr in parsed.to_recipients
            for want in wanted_to
        ):
            return False
    if re_ids:
        wanted_re = {r.strip().lower() for r in re_ids if r.strip()}
        if not any(ref in wanted_re for ref in parsed.re_ids):
            return False

    return True


def create_ssl_context() -> ssl.SSLContext:
    """Keep TLS verification enabled, honoring explicit OpenSSL trust settings."""
    cafile = os.environ.get("SSL_CERT_FILE", "").strip() or None
    capath = os.environ.get("SSL_CERT_DIR", "").strip() or None
    if cafile or capath:
        if capath:
            try:
                for directory in capath.split(os.pathsep):
                    with os.scandir(directory) as entries:
                        next(entries, None)
            except OSError:
                raise RuntimeError(
                    "GitHub TLS SSL_CERT_DIR is not a readable directory"
                ) from None
        return ssl.create_default_context(cafile=cafile, capath=capath)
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
        return ssl.create_default_context()
    return context


def _copilot_account_env_var(gh_user: str) -> str:
    return f"COPILOT_GH_ACCOUNT_github_2E_com_{gh_user}"


def resolve_gh_token(gh_user: str = DEFAULT_GH_USER) -> str:
    """Resolve a GitHub token for ``gh_user`` via ``gh`` CLI or environment."""
    options = dict(
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    if gh_user:
        clean_env = os.environ.copy()
        for key in (
            "GH_TOKEN",
            "GITHUB_TOKEN",
            "GH_ENTERPRISE_TOKEN",
            "GITHUB_ENTERPRISE_TOKEN",
        ):
            clean_env.pop(key, None)
        try:
            proc = subprocess.run(
                [
                    "gh",
                    "auth",
                    "token",
                    "--hostname",
                    "github.com",
                    "--user",
                    gh_user,
                ],
                env=clean_env,
                **options,
            )
        except (OSError, subprocess.SubprocessError):
            proc = None

        if proc is not None and proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()

        # Fallback to Copilot account token, GH_TOKEN, or GITHUB_TOKEN
        for env_key in (_copilot_account_env_var(gh_user), "GH_TOKEN", "GITHUB_TOKEN"):
            val = os.environ.get(env_key, "").strip()
            if val:
                return val

        raise RuntimeError(
            f"Unable to resolve GitHub token for account '{gh_user}' via gh auth token or environment."
        )

    for env_key in ("GH_TOKEN", "GITHUB_TOKEN"):
        val = os.environ.get(env_key, "").strip()
        if val:
            return val

    try:
        proc = subprocess.run(
            ["gh", "auth", "token", "--hostname", "github.com"],
            **options,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"gh auth token failed: {type(exc).__name__}") from None
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    raise RuntimeError("Unable to resolve GitHub token via environment or gh auth token.")


def _split_repo(repo: str) -> tuple[str, str]:
    parts = repo.strip().split("/")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ValueError(f"Invalid --repo '{repo}': expected '<owner>/<name>'")
    return parts[0], parts[1]


def _normalize_graphql_node(node: dict[str, Any]) -> dict[str, Any] | None:
    db_id = node.get("databaseId")
    if not isinstance(db_id, int):
        return None
    author = node.get("author")
    login = author.get("login") if isinstance(author, dict) else ""
    return {
        "id": db_id,
        "created_at": str(node.get("createdAt") or ""),
        "updated_at": str(node.get("updatedAt") or ""),
        "body": str(node.get("body") or ""),
        "html_url": str(node.get("url") or ""),
        "user": {"login": str(login or "")},
    }


def _graphql_request(
    token: str,
    query: str,
    variables: dict[str, Any],
    *,
    timeout: int = REQUEST_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    try:
        context = create_ssl_context()
    except FileNotFoundError:
        raise RuntimeError(f"GitHub TLS CA bundle missing; {TLS_REMEDIATION}") from None

    payload = json.dumps({"query": query, "variables": variables}).encode("utf-8")
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "agent-standards-board-read/1.0",
    }
    req = urllib.request.Request(
        "https://api.github.com/graphql",
        data=payload,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=context) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"GitHub GraphQL HTTP {exc.code}") from None
    except (ssl.SSLCertVerificationError, urllib.error.URLError) as exc:
        reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        if isinstance(reason, ssl.SSLCertVerificationError):
            raise RuntimeError(
                f"GitHub TLS certificate verification failed; {TLS_REMEDIATION}"
            ) from None
        raise RuntimeError(
            f"GitHub GraphQL request failed: {type(exc).__name__}"
        ) from None
    except (TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"GitHub GraphQL request failed: {type(exc).__name__}"
        ) from None

    if not isinstance(data, dict):
        raise RuntimeError("GitHub GraphQL returned non-object response")
    if data.get("errors"):
        messages = [
            str(err.get("message", "unknown error"))
            for err in data["errors"]
            if isinstance(err, dict)
        ]
        raise RuntimeError(f"GitHub GraphQL error: {'; '.join(messages) or 'unknown'}")
    return data


def _next_link(link_header: str | None) -> str | None:
    if not link_header:
        return None
    for part in link_header.split(","):
        match = re.match(r'\s*<([^>]+)>;\s*rel="next"', part.strip())
        if match:
            return match.group(1)
    return None


def fetch_comments_rest_since(
    repo: str,
    issue: int,
    token: str,
    *,
    since_iso: str,
    timeout: int = REQUEST_TIMEOUT_SECONDS,
) -> list[dict[str, Any]]:
    """Fetch comments updated at or after ``since_iso`` via REST pagination."""
    params = {"per_page": REST_PAGE_SIZE, "since": since_iso}
    url: str | None = (
        f"https://api.github.com/repos/{repo}/issues/{issue}/comments"
        f"?{urllib.parse.urlencode(params)}"
    )
    try:
        context = create_ssl_context()
    except FileNotFoundError:
        raise RuntimeError(f"GitHub TLS CA bundle missing; {TLS_REMEDIATION}") from None

    all_comments: list[dict[str, Any]] = []
    while url:
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "agent-standards-board-read/1.0",
        }
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=context) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
                if not isinstance(payload, list):
                    raise RuntimeError("GitHub REST returned non-list comment payload")
                all_comments.extend(c for c in payload if isinstance(c, dict))
                url = _next_link(resp.headers.get("Link"))
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"GitHub REST HTTP {exc.code}") from None
        except (ssl.SSLCertVerificationError, urllib.error.URLError) as exc:
            reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            if isinstance(reason, ssl.SSLCertVerificationError):
                raise RuntimeError(
                    f"GitHub TLS certificate verification failed; {TLS_REMEDIATION}"
                ) from None
            raise RuntimeError(
                f"GitHub REST request failed: {type(exc).__name__}"
            ) from None
        except (TimeoutError, json.JSONDecodeError) as exc:
            raise RuntimeError(
                f"GitHub REST request failed: {type(exc).__name__}"
            ) from None

    all_comments.sort(key=lambda c: int(c.get("id", 0)))
    return all_comments


def fetch_comments_graphql_backward(
    repo: str,
    issue: int,
    token: str,
    *,
    need_count: int | None = None,
    since_id: int | None = None,
    predicate: Callable[[dict[str, Any]], bool] | None = None,
    timeout: int = REQUEST_TIMEOUT_SECONDS,
    page_size: int = GRAPHQL_PAGE_SIZE,
) -> list[dict[str, Any]]:
    """Fetch newest comments backward via GraphQL ``comments(last:, before:)``.

    Stops as soon as:
      - ``hasPreviousPage`` is False, OR
      - ``since_id`` is set and the page contains a comment with ``id <= since_id``, OR
      - ``since_id`` is None and ``need_count`` matching comments have been collected.

    Returns comments sorted ascending by numeric ``id``.
    """
    owner, name = _split_repo(repo)
    if need_count == 0:
        return []
    collected: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    before: str | None = None

    while True:
        if (
            since_id is None
            and predicate is None
            and need_count is not None
            and need_count > 0
        ):
            remaining = need_count - len(collected)
            if remaining <= 0:
                break
            batch = min(page_size, remaining)
        else:
            batch = page_size

        data = _graphql_request(
            token,
            _GRAPHQL_COMMENTS_QUERY,
            {
                "owner": owner,
                "name": name,
                "number": issue,
                "last": batch,
                "before": before,
            },
            timeout=timeout,
        )
        repo_data = (data.get("data") or {}).get("repository")
        issue_data = (repo_data or {}).get("issue") if isinstance(repo_data, dict) else None
        comments_conn = (
            issue_data.get("comments") if isinstance(issue_data, dict) else None
        )
        if not isinstance(comments_conn, dict):
            raise RuntimeError(f"Issue {repo}#{issue} not found or inaccessible")

        raw_nodes = comments_conn.get("nodes") or []
        page_comments: list[dict[str, Any]] = []
        for raw in raw_nodes:
            if isinstance(raw, dict):
                norm = _normalize_graphql_node(raw)
                if norm is not None:
                    page_comments.append(norm)

        reached_since_id = False
        for comment in page_comments:
            cid = comment["id"]
            if since_id is not None and cid <= since_id:
                reached_since_id = True
                continue
            if cid in seen_ids:
                continue
            seen_ids.add(cid)
            if predicate is None or predicate(comment):
                collected.append(comment)

        page_info = comments_conn.get("pageInfo") or {}
        has_prev = bool(page_info.get("hasPreviousPage"))
        start_cursor = page_info.get("startCursor")

        if reached_since_id or not has_prev or not start_cursor:
            break
        if since_id is None and need_count is not None and len(collected) >= need_count:
            break
        before = str(start_cursor)

    collected.sort(key=lambda c: int(c["id"]))
    if need_count is not None and need_count >= 0:
        return collected[-need_count:] if need_count > 0 else []
    return collected


def read_board_comments(
    repo: str,
    issue: int,
    token: str,
    *,
    tail: int | None = None,
    since_id: int | None = None,
    since_dt: datetime | None = None,
    from_roles: tuple[str, ...] = (),
    to_recipients: tuple[str, ...] = (),
    re_ids: tuple[str, ...] = (),
    timeout: int = REQUEST_TIMEOUT_SECONDS,
) -> list[dict[str, Any]]:
    """Fetch and filter board comments deterministically in ascending ID order."""
    has_filters = bool(from_roles or to_recipients or re_ids)

    def _pred(c: dict[str, Any]) -> bool:
        return matches_filters(
            c,
            from_roles=from_roles,
            to_recipients=to_recipients,
            re_ids=re_ids,
            since_id=since_id,
            since_dt=since_dt,
        )

    if since_dt is not None:
        raw = fetch_comments_rest_since(
            repo,
            issue,
            token,
            since_iso=format_iso_utc(since_dt),
            timeout=timeout,
        )
        matched = [c for c in raw if _pred(c)]
        matched.sort(key=lambda c: int(c["id"]))
        if tail is not None:
            return matched[-tail:] if tail > 0 else []
        return matched

    effective_tail = tail
    if effective_tail is None and since_id is None:
        effective_tail = DEFAULT_TAIL

    return fetch_comments_graphql_backward(
        repo,
        issue,
        token,
        need_count=effective_tail,
        since_id=since_id,
        predicate=_pred if (has_filters or since_id is not None) else None,
        timeout=timeout,
    )


def wait_for_reply(
    repo: str,
    issue: int,
    token: str,
    *,
    msg_id: str,
    timeout_sec: float = DEFAULT_WAIT_TIMEOUT,
    interval_sec: float = DEFAULT_WAIT_INTERVAL,
    since_id: int | None = None,
    since_dt: datetime | None = None,
    from_roles: tuple[str, ...] = (),
    to_recipients: tuple[str, ...] = (),
    extra_re_ids: tuple[str, ...] = (),
    request_timeout: int = REQUEST_TIMEOUT_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    sleeper: Callable[[float], None] = time.sleep,
) -> list[dict[str, Any]]:
    """Poll until a comment referencing ``RE: <msg_id>`` (and filters) appears.

    Returns the matching comment(s) in ascending ID order, or an empty list on
    timeout.
    """
    all_re = tuple(dict.fromkeys([msg_id, *extra_re_ids]))
    deadline = clock() + max(0.0, timeout_sec)
    poll_since_id = since_id

    while True:
        # On the first poll without a watermark, inspect the latest page of
        # comments so an already-posted reply is found immediately.
        if poll_since_id is None and since_dt is None:
            page = fetch_comments_graphql_backward(
                repo,
                issue,
                token,
                need_count=GRAPHQL_PAGE_SIZE,
                timeout=request_timeout,
            )
            matched = [
                c
                for c in page
                if matches_filters(
                    c,
                    from_roles=from_roles,
                    to_recipients=to_recipients,
                    re_ids=all_re,
                )
            ]
            if matched:
                return matched
            if page:
                poll_since_id = int(page[-1]["id"])
        else:
            matched = read_board_comments(
                repo,
                issue,
                token,
                tail=None,
                since_id=poll_since_id,
                since_dt=since_dt,
                from_roles=from_roles,
                to_recipients=to_recipients,
                re_ids=all_re,
                timeout=request_timeout,
            )
            if matched:
                return matched

        remaining = deadline - clock()
        if remaining <= 0:
            return []
        sleeper(min(max(0.0, interval_sec), remaining))


def format_comment_record(comment: dict[str, Any]) -> dict[str, Any]:
    body = str(comment.get("body") or "")
    parsed = parse_board_header(body)
    user = comment.get("user")
    author = user.get("login") if isinstance(user, dict) else ""
    return {
        "id": int(comment["id"]),
        "created_at": str(comment.get("created_at") or ""),
        "updated_at": str(comment.get("updated_at") or ""),
        "author": str(author or ""),
        "url": str(comment.get("html_url") or ""),
        "first_line": sanitize_first_line(body),
        "from": parsed.from_role,
        "type": parsed.post_type,
        "label": parsed.label,
        "to": list(parsed.to_recipients),
        "re": list(parsed.re_ids),
        "body": body,
    }


def render_output(
    comments: list[dict[str, Any]],
    *,
    full: bool = False,
    as_json: bool = False,
) -> str:
    if as_json:
        records = [format_comment_record(c) for c in comments]
        return json.dumps(records, indent=2)

    lines: list[str] = []
    if full:
        for comment in comments:
            cid = comment["id"]
            created = comment.get("created_at") or ""
            user = comment.get("user")
            author = user.get("login") if isinstance(user, dict) else ""
            body = str(comment.get("body") or "").rstrip()
            lines.append(f"--- #{cid} | {created} | @{author} ---")
            lines.append(body)
        return "\n".join(lines)

    for comment in comments:
        cid = comment["id"]
        created = comment.get("created_at") or ""
        first_line = sanitize_first_line(str(comment.get("body") or ""))
        lines.append(f"{cid} {created} {first_line}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Deterministic CLI for ad-hoc collaboration-board reads and reply waits."
    )
    parser.add_argument("--repo", default=DEFAULT_REPO, help=f"GitHub repo (default: {DEFAULT_REPO})")
    parser.add_argument("--issue", type=int, default=DEFAULT_ISSUE, help=f"Issue number (default: {DEFAULT_ISSUE})")
    parser.add_argument(
        "--gh-user",
        default=DEFAULT_GH_USER,
        help=f"GitHub account for token lookup (default: {DEFAULT_GH_USER}; pass '' for default env/gh auth)",
    )
    parser.add_argument(
        "--tail",
        type=int,
        default=None,
        help=f"Return the latest N comments (default: {DEFAULT_TAIL} when --since/--since-id/--wait-for are unset)",
    )
    parser.add_argument(
        "--since-id",
        type=int,
        default=None,
        help="Return comments strictly newer than this numeric comment ID",
    )
    parser.add_argument(
        "--since",
        default=None,
        help="Return comments strictly newer than this ISO-8601 timestamp",
    )
    parser.add_argument(
        "--from",
        dest="from_roles",
        action="append",
        default=[],
        help="Filter by sender role in board header `[role @ ...]` (repeatable)",
    )
    parser.add_argument(
        "--to",
        dest="to_recipients",
        action="append",
        default=[],
        help="Filter by recipient in board header `(TO: ...)` (repeatable)",
    )
    parser.add_argument(
        "--re",
        dest="re_ids",
        action="append",
        default=[],
        help="Filter by referenced message ID in `RE: <msg_id>` (repeatable)",
    )
    parser.add_argument(
        "--wait-for",
        dest="wait_for",
        default=None,
        help="Poll until a reply referencing `RE: <msg_id>` appears (exit 1 on timeout)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_WAIT_TIMEOUT,
        help=f"Timeout in seconds for --wait-for (default: {int(DEFAULT_WAIT_TIMEOUT)})",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_WAIT_INTERVAL,
        help=f"Polling interval in seconds for --wait-for (default: {int(DEFAULT_WAIT_INTERVAL)})",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--full", action="store_true", help="Print full comment bodies")
    mode.add_argument("--json", dest="as_json", action="store_true", help="Print machine-readable JSON")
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

    if args.issue <= 0:
        print("Error: --issue must be a positive integer", file=sys.stderr)
        return 2
    if args.tail is not None and args.tail < 0:
        print("Error: --tail must be >= 0", file=sys.stderr)
        return 2
    if args.timeout < 0:
        print("Error: --timeout must be >= 0", file=sys.stderr)
        return 2
    if args.interval <= 0:
        print("Error: --interval must be > 0", file=sys.stderr)
        return 2

    try:
        _split_repo(args.repo)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    since_dt: datetime | None = None
    if args.since:
        try:
            since_dt = parse_iso_utc(args.since)
        except ValueError:
            print(f"Error: invalid ISO-8601 timestamp for --since: {args.since}", file=sys.stderr)
            return 2

    try:
        token = resolve_gh_token(args.gh_user)
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    try:
        if args.wait_for:
            comments = wait_for_reply(
                args.repo,
                args.issue,
                token,
                msg_id=args.wait_for,
                timeout_sec=args.timeout,
                interval_sec=args.interval,
                since_id=args.since_id,
                since_dt=since_dt,
                from_roles=tuple(args.from_roles),
                to_recipients=tuple(args.to_recipients),
                extra_re_ids=tuple(args.re_ids),
            )
            if not comments:
                print(
                    f"Timed out after {args.timeout:g}s waiting for RE: {args.wait_for}",
                    file=sys.stderr,
                )
                return 1
        else:
            comments = read_board_comments(
                args.repo,
                args.issue,
                token,
                tail=args.tail,
                since_id=args.since_id,
                since_dt=since_dt,
                from_roles=tuple(args.from_roles),
                to_recipients=tuple(args.to_recipients),
                re_ids=tuple(args.re_ids),
            )
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    output = render_output(comments, full=args.full, as_json=args.as_json)
    if output:
        print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
