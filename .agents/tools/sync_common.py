#!/usr/bin/env python3
"""Deterministic upstream check for vendored `.agents/common/` packs.

Compares local `.agents/common/UPSTREAM.json` against the upstream repository's
default branch head via `gh api` (zero LLM tokens when unchanged) and also
checks local vendored files against their recorded SHA-256 hashes.

Exit codes:
    0  Local manifest matches upstream head and local file hashes (silent).
    1  Upstream has newer commits or local drift detected (prints summary).
    2  Error reading manifest or querying GitHub.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Callable

WAVE1_CORE_FILES: tuple[str, ...] = (
    "core-principles.md",
    "decisions.md",
    "board.md",
)
HARNESS_RUNBOOK_FILES: tuple[str, ...] = (
    "harness-copilot.md",
    "harness-claude-code.md",
)
FILE_COMPANION_FILES: dict[str, tuple[str, ...]] = {
    "common/core-principles.md": ("common/messaging.md",),
    "common/actionable-summaries.md": ("tools/actionable_summary_check.py",),
    "tools/board_watch.py": (
        "tools/delegation_models.py",
        "tools/run_hidden.py",
        "tools/heartbeat.py",
    ),
    "tools/heartbeat.py": ("tools/sync_common.py",),
    "tools/delegation_models.py": ("common/delegation-models.json",),
    "tools/rotate_claude.py": ("tools/rotation_bootstrap_claude.txt",),
}
AGENTS_MD_LINE_BUDGET = 150
KNOWLEDGE_VALIDATOR_TOOLS = ("tools/check_topics.py", "tools/test_check_topics.py")
KNOWLEDGE_TOOLS = (*KNOWLEDGE_VALIDATOR_TOOLS, "tools/sources_check.py")
FIXTURE_MANIFEST = "knowledge/fixtures/manifest.json"
KNOWLEDGE_REQUIRED = ("knowledge/topics.md", FIXTURE_MANIFEST, *KNOWLEDGE_TOOLS)


def _knowledge_file(key: str) -> bool:
    return key.startswith("knowledge/") or key in KNOWLEDGE_VALIDATOR_TOOLS


def _knowledge_destination(key: str) -> str:
    source = PurePosixPath(key)
    if (
        source.as_posix() != key or ".." in source.parts
        or any(not re.fullmatch(r"[A-Za-z0-9_.-]+", part) for part in source.parts)
        or not (_knowledge_file(key) or key in KNOWLEDGE_TOOLS)
    ):
        raise ValueError("invalid knowledge pack path")
    return f".agents/{key}"


def _knowledge_target(root: Path, key: str) -> Path:
    path = root
    for part in PurePosixPath(_knowledge_destination(key)).parts:
        path = path / part
        if path.is_symlink() or path.is_junction():
            raise ValueError(f"linked knowledge pack path: {path}")
    return path


def _fixture_files(data: bytes) -> set[str]:
    manifest = json.loads(data)
    cases = [case["file"] for case in manifest["cases"]]
    if not cases or not all(isinstance(name, str) and re.fullmatch(r"[\w.-]+\.md", name, re.ASCII) for name in cases):
        raise ValueError("expected Markdown filenames in the knowledge fixture manifest")
    if len(set(cases)) != len(cases):
        raise ValueError("duplicate Markdown filenames in the knowledge fixture manifest")
    return {f"knowledge/fixtures/{name}" for name in cases}


def check_knowledge(root: Path, manifest: dict) -> list[str]:
    files = manifest.get("files", {})
    required = set(KNOWLEDGE_REQUIRED)
    fixture_manifest = _knowledge_target(root, FIXTURE_MANIFEST)
    if fixture_manifest.is_file():
        required.update(_fixture_files(fixture_manifest.read_bytes()))
    keys = required | {key for key in files if _knowledge_file(key)}
    drifted = []
    for key in sorted(keys):
        path = _knowledge_target(root, key)
        meta = files.get(key, {})
        local = _knowledge_destination(key)
        if meta.get("local_path") != local or not meta.get("sha256") or not path.is_file():
            drifted.append(f"MISSING or MISPLACED {local} ({key})")
        elif normalized_sha256(path.read_bytes()) != meta["sha256"]:
            drifted.append(f"MODIFIED {local} ({key})")
    return drifted


def sync_knowledge(root: Path, manifest_path: Path, manifest: dict, upstream: Path) -> str:
    """Install reviewed knowledge files from the upstream checkout's committed HEAD."""
    def git(*args: str) -> bytes:
        proc = subprocess.run(["git", "-C", str(upstream), *args], capture_output=True, check=False)
        if proc.returncode:
            raise ValueError(f"cannot read upstream Git snapshot: {proc.stderr.decode(errors='replace').strip()}")
        return proc.stdout

    sha = git("rev-parse", "--verify", "HEAD").decode("ascii").strip()
    if root.resolve() == upstream.resolve() or git("rev-parse", "--show-prefix").strip():
        raise ValueError("provide a separate upstream checkout root")
    listing = git("ls-tree", "-rz", sha, "--", "knowledge", *KNOWLEDGE_TOOLS)
    payloads: dict[str, bytes] = {}
    for entry in listing.decode("utf-8").rstrip("\0").split("\0") if listing else ():
        info, key = entry.split("\t", 1)
        mode = info.split()[0]
        if mode not in ("100644", "100755"):
            raise ValueError(f"upstream knowledge path is not a regular file: {key}")
        _knowledge_destination(key)
        payloads[key] = git("show", f"{sha}:{key}")
    if not set(KNOWLEDGE_REQUIRED) <= payloads.keys() or not _fixture_files(
        payloads[FIXTURE_MANIFEST]
    ) <= payloads.keys():
        raise ValueError("upstream snapshot is missing knowledge pack files")

    files = manifest.get("files", {})
    if any(_knowledge_file(key) and key not in payloads for key in files):
        raise ValueError("upstream removed knowledge files; reconcile the old manifest entries first")
    targets = {}
    for key, data in payloads.items():
        local = _knowledge_destination(key)
        target = _knowledge_target(root, key)
        if target.exists():
            if not target.is_file():
                raise ValueError(f"knowledge destination is not a file: {local}")
            actual = normalized_sha256(target.read_bytes())
            tracked = files.get(key, {})
            if actual != normalized_sha256(data) and (
                tracked.get("local_path") != local or actual != tracked.get("sha256")
            ):
                raise ValueError(f"refusing to overwrite local changes: {local}")
        elif any(parent.exists() and not parent.is_dir() for parent in target.parents):
            raise ValueError(f"knowledge destination parent is not a directory: {local}")
        targets[key] = target

    for key, target in targets.items():
        data = payloads[key]
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.is_file() or normalized_sha256(target.read_bytes()) != normalized_sha256(data):
            target.write_bytes(data)
        files[key] = {"local_path": _knowledge_destination(key), "sha256": normalized_sha256(data)}
    manifest.update(files=files, include_knowledge=True, knowledge_synced_sha=sha)
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return sha


@dataclass(frozen=True)
class SyncCheckResult:
    """Structured result separating local drift from remote upstream lookup."""

    local_messages: tuple[str, ...] = ()
    local_drift_hash: str = ""
    remote_messages: tuple[str, ...] = ()
    upstream_sha: str | None = None
    remote_error: str | None = None
    manifest_error: str | None = None


def _resolve_gh_user_env(gh_user: str) -> dict[str, str]:
    """Build a per-subprocess env with GH_TOKEN bound to ``gh_user`` on github.com."""
    base_env = os.environ.copy()
    for key in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"):
        base_env.pop(key, None)

    # Prefer Copilot account-scoped env var when present for this exact github.com user.
    copilot_key = f"COPILOT_GH_ACCOUNT_github_2E_com_{gh_user}"
    token = os.environ.get(copilot_key, "").strip()

    if not token:
        proc = subprocess.run(
            ["gh", "auth", "token", "--hostname", "github.com", "--user", gh_user],
            env=base_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode == 0 and proc.stdout.strip():
            token = proc.stdout.strip()
        elif (
            proc.returncode == 1
            and not proc.stdout.strip()
            and proc.stderr.strip() == f"no oauth token found for github.com account {gh_user}"
        ):
            token = (
                os.environ.get("GH_TOKEN", "").strip()
                or os.environ.get("GITHUB_TOKEN", "").strip()
            )
            if not token:
                raise RuntimeError(
                    f"no GitHub token available for account {gh_user}"
                )
        else:
            raise RuntimeError(f"gh auth token lookup failed for account {gh_user}")

    bound_env = dict(base_env)
    bound_env["GH_HOST"] = "github.com"
    bound_env["GH_TOKEN"] = token
    bound_env["GITHUB_TOKEN"] = token
    return bound_env


DEFAULT_REMOTE_TIMEOUT_SECONDS = 8.0


def fetch_upstream_head(
    repo: str,
    branch: str = "main",
    *,
    gh_user: str | None = None,
    timeout: float = DEFAULT_REMOTE_TIMEOUT_SECONDS,
) -> str:
    """Return the latest commit SHA on `repo`'s branch using `gh api`."""
    effective_timeout = max(0.5, float(timeout))
    run_kwargs: dict[str, object] = {
        "capture_output": True,
        "text": True,
        "check": False,
        "timeout": effective_timeout,
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
    }
    if gh_user:
        run_kwargs["env"] = _resolve_gh_user_env(gh_user)
    try:
        proc = subprocess.run(
            ["gh", "api", f"repos/{repo}/commits/{branch}", "--jq", ".sha"],
            **run_kwargs,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"gh api timed out after {effective_timeout:g}s") from exc
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"gh api failed ({proc.returncode})")
    sha = proc.stdout.strip()
    if not sha:
        raise RuntimeError("Empty SHA returned from GitHub API")
    return sha


def normalized_sha256(data: bytes) -> str:
    """Return SHA-256 hex digest with CRLF normalized to LF."""
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def check_local_hashes(repo_root: Path, manifest: dict) -> list[str]:
    """Verify each vendored file's SHA-256 matches the manifest."""
    drifted: list[str] = []
    files = {key: meta for key, meta in manifest.get("files", {}).items() if not _knowledge_file(key)}
    for rel_key, meta in files.items():
        local_rel = meta.get("local_path")
        expected = meta.get("sha256")
        if not local_rel or not expected:
            continue
        target = repo_root / local_rel
        if not target.exists():
            drifted.append(f"MISSING {local_rel} ({rel_key})")
            continue
        actual = normalized_sha256(target.read_bytes())
        if actual != expected:
            drifted.append(f"MODIFIED {local_rel} ({rel_key})")
    for file_key, companions in FILE_COMPANION_FILES.items():
        if file_key not in files:
            continue
        file_local = files[file_key].get("local_path")
        file_parent = Path(file_local).parent if file_local else Path(".agents") / Path(file_key).parent
        for companion_key in companions:
            companion = Path(companion_key)
            parent = file_parent
            if companion.parent != Path(file_key).parent:
                parent = file_parent.parent / companion.parent
            expected_local = (parent / companion.name).as_posix()
            companion_meta = files.get(companion_key)
            if (
                not companion_meta
                or not companion_meta.get("local_path")
                or not companion_meta.get("sha256")
            ):
                drifted.append(
                    f"MISSING {expected_local} ({companion_key}; required alongside {file_key})"
                )
                continue
            actual_local = Path(companion_meta["local_path"])
            if actual_local.as_posix() != expected_local:
                drifted.append(
                    f"MISPLACED {companion_meta['local_path']} "
                    f"(expected {expected_local} alongside {file_key})"
                )
    return drifted


def check_sync_detailed(
    manifest_path: Path,
    *,
    repo_root: Path | None = None,
    branch: str = "main",
    check_remote: bool = True,
    fetch_sha: Callable[[str, str], str] | None = None,
    include_knowledge: bool = False,
    gh_user: str | None = None,
    remote_timeout: float = DEFAULT_REMOTE_TIMEOUT_SECONDS,
) -> SyncCheckResult:
    """Check local drift and remote upstream independently.

    Remote GitHub lookup failures populate ``remote_error`` without discarding
    ``local_messages`` or falsely clearing remote state.
    """
    resolved_manifest = manifest_path.resolve()
    if not resolved_manifest.exists():
        return SyncCheckResult(manifest_error=f"Manifest not found: {manifest_path}")

    root = repo_root.resolve() if repo_root is not None else resolved_manifest.parent.parent.parent
    local_messages: list[str] = []

    try:
        manifest = json.loads(resolved_manifest.read_text(encoding="utf-8"))
        include_knowledge = include_knowledge or manifest.get("include_knowledge") is True
        local_messages.extend(check_local_hashes(root, manifest))
        if include_knowledge:
            local_messages.extend(check_knowledge(root, manifest))
    except (OSError, ValueError, TypeError, AttributeError, KeyError) as exc:
        return SyncCheckResult(manifest_error=f"Cannot check manifest or vendored files: {exc}")

    sorted_local = tuple(sorted(local_messages))
    local_drift_hash = (
        hashlib.sha256("\n".join(sorted_local).encode("utf-8")).hexdigest()[:16]
        if sorted_local
        else ""
    )

    remote_messages: list[str] = []
    upstream_sha: str | None = None
    remote_error: str | None = None
    if check_remote:
        upstream_repo = manifest.get("upstream_repo")
        synced_sha = manifest.get("synced_sha")
        if not upstream_repo:
            return SyncCheckResult(
                local_messages=sorted_local,
                local_drift_hash=local_drift_hash,
                manifest_error="Manifest missing upstream_repo.",
            )
        try:
            if fetch_sha is not None:
                remote_sha = fetch_sha(upstream_repo, branch)
            else:
                remote_sha = fetch_upstream_head(
                    upstream_repo,
                    branch,
                    gh_user=gh_user,
                    timeout=remote_timeout,
                )
            upstream_sha = remote_sha
        except Exception as exc:  # noqa: BLE001
            remote_error = f"Failed to query {upstream_repo}: {exc}"
        else:
            if synced_sha != remote_sha:
                short_local = (synced_sha or "none")[:8]
                short_remote = remote_sha[:8]
                remote_messages.append(
                    f"UPSTREAM_AHEAD {upstream_repo}@{branch}: "
                    f"local={short_local} remote={short_remote}"
                )
            if include_knowledge and manifest.get("knowledge_synced_sha") != remote_sha:
                short_local = (manifest.get("knowledge_synced_sha") or "none")[:8]
                remote_messages.append(
                    f"KNOWLEDGE_UPSTREAM_AHEAD {upstream_repo}@{branch}: "
                    f"local={short_local} remote={remote_sha[:8]}"
                )

    return SyncCheckResult(
        local_messages=sorted_local,
        local_drift_hash=local_drift_hash,
        remote_messages=tuple(remote_messages),
        upstream_sha=upstream_sha,
        remote_error=remote_error,
    )


def check_sync(
    manifest_path: Path,
    *,
    repo_root: Path | None = None,
    branch: str = "main",
    check_remote: bool = True,
    fetch_sha: Callable[[str, str], str] | None = None,
    include_knowledge: bool = False,
    gh_user: str | None = None,
) -> tuple[int, list[str]]:
    """Return (exit_code, messages)."""
    result = check_sync_detailed(
        manifest_path,
        repo_root=repo_root,
        branch=branch,
        check_remote=check_remote,
        fetch_sha=fetch_sha,
        include_knowledge=include_knowledge,
        gh_user=gh_user,
    )
    if result.manifest_error is not None:
        return 2, [result.manifest_error]
    if result.remote_error is not None:
        return 2, [result.remote_error]
    messages = list(result.local_messages) + list(result.remote_messages)
    return (1 if messages else 0), messages


_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_INLINE_LINK_RE = re.compile(r"\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+[\"'][^\"']*[\"'])?\s*\)")
_REF_LINK_RE = re.compile(r"^\s*\[[^\]]+\]:\s*<?(\S+?)>?(?:\s+|$)", re.MULTILINE)
_BACKGROUND_RE = re.compile(r"\bin\s+the\s+background\b", re.IGNORECASE)
_COORDINATOR_RE = re.compile(r"\b(coordinators?|chief\s+of\s+staff)\b", re.IGNORECASE)
_START_HERE_HEADING_RE = re.compile(r"^#{1,6}\s+start\s+here\b.*$", re.IGNORECASE | re.MULTILINE)
_HEADING_RE = re.compile(r"^#{1,6}\s+", re.MULTILINE)
_FIRST_STARTUP_STEP_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?:1[.)]|[-*])[ \t]+(?P<body>.+?)"
    r"(?=\n(?P=indent)(?:\d+[.)]|[-*])[ \t]+|\n#{1,6}\s|\Z)",
    re.DOTALL | re.MULTILINE,
)
_WATCHER_START_RE = re.compile(
    r"\b(?:arm|start|launch|mint|run)\s+[`*]*"
    r"(?:(?:the|both|dual|two|primary|backup|independent|liveness)\s+)*"
    r"(?:board[- ]watchers?|watchers?|watchdog"
    r"|(?:python\s+)?(?:[\w./\\-]+[/\\])?board_watch\.py)\b",
    re.IGNORECASE,
)
_WATCHER_ACTION_PREFIX_RE = re.compile(
    r"^[\s*_-]*(?:(?:for\s+)?(?:responsive\s+)?"
    r"(?:coordinators?|chief\s+of\s+staff)[\s:*,-]+)?(?:first[\s,:*-]+)?$",
    re.IGNORECASE,
)
_DUAL_WATCHER_RE = re.compile(
    r"\b(?:dual|both|two)\s+(?:board[- ]+)?watchers?\b"
    r"|\bprimary(?:\s+board)?\s*(?:watcher\s*)?(?:\+|and|plus|/)\s*"
    r"(?:the\s+)?(?:independent\s+)?backup\s+(?:liveness\s+)?(?:watchers?|watchdog)\b"
    r"|\b(?:board[- ]watchers?|watchers?|board_watch\.py(?:[^`;\n]*`)?)\s*"
    r"(?:\+|and|plus)\s+(?:the\s+)?(?:independent\s+)?backup\s+"
    r"(?:liveness\s+)?(?:watchers?|watchdog)\b",
    re.IGNORECASE,
)
_WATCHER_DEFERRED_RE = re.compile(
    r"\b(?:not|never|don't|without|avoid|skip|defer|postpone|later|last|after|afterwards?"
    r"|eventually|if|unless|only\s+when|as\s+needed|optional(?:ly)?)\b",
    re.IGNORECASE,
)
_PRIOR_STARTUP_WORK_RE = re.compile(
    r"(?<![\w-])(?:read|review|load|consult|check|checks)(?![\w-])", re.IGNORECASE,
)
_GH_AUTH_SWITCH_RE = re.compile(r"\bgh\s+auth\s+switch\b", re.IGNORECASE)
_GH_AUTH_SWITCH_PROHIBITION_RE = re.compile(
    r"\b(?:never|do\s+not|don't|must\s+not|should\s+not|cannot|avoid)\s+"
    r"(?:(?:run|use|invoke|execute|recommend|running|using)\s+)?"
    r"(?:(?:the|global|host-global|command)\s+)*[`*\"' ]*$",
    re.IGNORECASE,
)
_GH_AUTH_SWITCH_BANNED_RE = re.compile(
    r"^[`*\"' ]*(?:(?:is|are)\s+(?:banned|forbidden|prohibited)"
    r"|(?:is|are)\s+(?:never|not)\s+(?:allowed|permitted)"
    r"|(?:must|should)\s+not\s+be\s+(?:used|run))\b",
    re.IGNORECASE,
)
_PROHIBITION_LABEL_RE = re.compile(
    r"^\s*(?:never\s+(?:use|run)|banned|forbidden|do\s+not(?:\s+(?:use|run))?"
    r"|prohibited|avoid)(?:\s+commands)?\s*:?\s*$",
    re.IGNORECASE,
)
_WATCHER_FIRST_PROSE_RE = re.compile(
    r"\b("
    r"watcher-first"
    r"|first[,:]?\s+(?:arm|start|launch|mint|run)\b.{0,80}?(?:board_watch\.py|watchers?|watchdog)"
    r"|first\s+(?:cold-start\s+)?(?:step|action)[^\n.]{0,80}(?:board_watch\.py|watcher|watchers|watchdog)"
    r"|(?:board_watch\.py|watcher|watchers|watchdog)[^\n.]{0,80}first\s+(?:cold-start\s+)?(?:step|action)"
    r")\b",
    re.IGNORECASE,
)


def _is_coordinator_agents_md(text: str) -> bool:
    """Return True if `AGENTS.md` describes a coordinator role."""
    return bool(_COORDINATOR_RE.search(text))


def _has_watcher_first_guidance(text: str) -> bool:
    """Return True if `AGENTS.md` puts dual watcher startup first on cold start."""
    match = _START_HERE_HEADING_RE.search(text)
    if match:
        rest = text[match.end():]
        next_heading = _HEADING_RE.search(rest)
        section = rest[: next_heading.start()] if next_heading else rest
    else:
        section = re.sub(r"\A\s*#{1,6}\s+[^\n]*(?:\n|$)", "", text)

    step_one = _FIRST_STARTUP_STEP_RE.search(section)
    if step_one and not section[:step_one.start()].strip():
        startup = step_one.group("body")
    else:
        step_one = None
        startup = section
    clauses = re.split(r"[;!?]|\.(?:\s+|$)", " ".join(startup.split()))
    for clause in clauses:
        start = _WATCHER_START_RE.search(clause)
        if start:
            return bool(
                _WATCHER_ACTION_PREFIX_RE.fullmatch(clause[:start.start()])
                and _DUAL_WATCHER_RE.search(clause)
                and not _WATCHER_DEFERRED_RE.search(clause)
                and (step_one is not None or _WATCHER_FIRST_PROSE_RE.search(clause))
            )
        if clause.strip() and (match or step_one or _PRIOR_STARTUP_WORK_RE.search(clause)):
            return False
    return False


def _gh_auth_switch_lines(text: str) -> list[int]:
    """Find host-global auth commands unless the occurrence explicitly forbids them."""
    prohibited_lines: set[int] = set()
    headings: list[tuple[int, bool]] = []
    fence = ""
    for number, line in enumerate(text.splitlines(), 1):
        delimiter = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if delimiter:
            marker = delimiter.group(1)
            if not fence:
                fence = marker
            elif (
                marker[0] == fence[0] and len(marker) >= len(fence)
                and not line[delimiter.end():].strip()
            ):
                fence = ""
            continue
        if not fence:
            heading = re.match(r"^ {0,3}(#{1,6})\s+(.+)", line)
            if heading:
                level = len(heading.group(1))
                while headings and headings[-1][0] >= level:
                    headings.pop()
                headings.append((level, bool(_PROHIBITION_LABEL_RE.search(heading.group(2)))))
            cells = re.split(r"(?<!\\)\|", line)
            if len(cells) > 1 and any(
                _PROHIBITION_LABEL_RE.search(cell) and not _GH_AUTH_SWITCH_RE.search(cell)
                for cell in cells
            ):
                prohibited_lines.add(number)
        if any(prohibited for _, prohibited in headings):
            prohibited_lines.add(number)

    lines: list[int] = []
    for clause in re.finditer(r"[^;.!?]+", text):
        body = clause.group()
        for command in _GH_AUTH_SWITCH_RE.finditer(body):
            line_no = text.count("\n", 0, clause.start() + command.start()) + 1
            prefix = body[:command.start()]
            suffix = body[command.end():]
            if (
                line_no in prohibited_lines
                or _GH_AUTH_SWITCH_PROHIBITION_RE.search(prefix)
                or _GH_AUTH_SWITCH_BANNED_RE.search(suffix)
            ):
                continue
            if line_no not in lines:
                lines.append(line_no)
    return lines


def _extract_local_markdown_links(text: str) -> list[str]:
    """Return normalized local Markdown link targets found in `text`."""
    raw_targets = _INLINE_LINK_RE.findall(text) + _REF_LINK_RE.findall(text)
    targets: list[str] = []
    for raw in raw_targets:
        cleaned = raw.split("#", 1)[0].split("?", 1)[0].strip()
        if not cleaned or _SCHEME_RE.match(cleaned):
            continue
        normalized = cleaned.replace("\\", "/")
        while normalized.startswith("./"):
            normalized = normalized[2:]
        targets.append(normalized)
    return targets


def _has_common_core_link(targets: list[str], filename: str) -> bool:
    """Return True if any local link target points to `common/<filename>`."""
    expected = f"common/{filename}".lower()
    suffix = f"/{expected}"
    for target in targets:
        lowered = target.lower()
        if lowered == expected or lowered.endswith(suffix):
            return True
    return False


def _has_watcher_start_step(text: str) -> bool:
    """Return True if `text` contains both `board_watch.py` and `--session`."""
    lowered = text.lower()
    return "board_watch.py" in lowered and "--session" in lowered


def _iter_linked_agents_files(repo_root: Path, targets: list[str]) -> list[Path]:
    """Return existing repo-owned files under `.agents/` linked from `AGENTS.md`.

    Excludes `.agents/common/`.
    """
    agents_dir = (repo_root / ".agents").resolve()
    common_dir = (agents_dir / "common").resolve()
    linked: list[Path] = []
    seen: set[Path] = set()
    for target in targets:
        if not target.lower().startswith(".agents/"):
            continue
        candidate = (repo_root / target).resolve()
        try:
            candidate.relative_to(agents_dir)
        except ValueError:
            continue
        try:
            candidate.relative_to(common_dir)
            continue
        except ValueError:
            pass
        if candidate not in seen and candidate.is_file():
            seen.add(candidate)
            linked.append(candidate)
    return linked


def audit_agents_md(repo_root: Path) -> tuple[int, list[str], list[str]]:
    """Audit `AGENTS.md` under `repo_root` for Wave 1 compliance.

    Returns (exit_code, errors, warnings).
    """
    repo_root = repo_root.resolve()
    agents_path = repo_root / "AGENTS.md"
    if not agents_path.exists():
        return 1, [f"AUDIT_FAIL AGENTS.md not found: {agents_path}"], []

    try:
        text = agents_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return 1, [f"AUDIT_FAIL cannot read AGENTS.md: {exc}"], []
    targets = _extract_local_markdown_links(text)
    errors: list[str] = []
    warnings: list[str] = []

    local_guides = [agents_path, *_iter_linked_agents_files(repo_root, targets)]
    overlay = repo_root / ".local" / "AGENTS.md"
    if overlay.is_file():
        local_guides.append(overlay)
    for guide in local_guides:
        try:
            guide_text = text if guide == agents_path else guide.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(f"AUDIT_FAIL cannot read local guide {guide}: {exc}")
            continue
        for line in _gh_auth_switch_lines(guide_text):
            warnings.append(
                f"AUDIT_WARN {guide.relative_to(repo_root)}:{line} recommends banned "
                "host-global gh auth switch; bind GH_TOKEN per process instead"
            )

    for core_file in WAVE1_CORE_FILES:
        if not _has_common_core_link(targets, core_file):
            errors.append(
                f"AUDIT_FAIL AGENTS.md missing Markdown link to Wave 1 core file: "
                f"common/{core_file} (expected link to .agents/common/{core_file})"
            )

    has_watcher = _has_watcher_start_step(text)
    if not has_watcher:
        for linked_file in _iter_linked_agents_files(repo_root, targets):
            try:
                linked_text = linked_file.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if _has_watcher_start_step(linked_text):
                has_watcher = True
                break

    if not has_watcher:
        errors.append(
            "AUDIT_FAIL AGENTS.md (and linked .agents/ files) missing board watcher "
            "start step (expected both board_watch.py and --session in the same file)"
        )

    line_count = len(text.splitlines())
    if line_count > AGENTS_MD_LINE_BUDGET:
        warnings.append(
            f"AUDIT_WARN AGENTS.md is {line_count} lines "
            f"(exceeds {AGENTS_MD_LINE_BUDGET}-line budget)"
        )

    lowered_text = text.lower()
    if (
        "board_watch.py" in lowered_text
        and _BACKGROUND_RE.search(text)
        and "harness-copilot.md" not in lowered_text
        and "harness-claude-code.md" not in lowered_text
    ):
        warnings.append(
            "AUDIT_WARN AGENTS.md mentions board_watch.py 'in the background' without "
            "referencing harness-copilot.md or harness-claude-code.md (in Copilot, "
            "launch watchers as separate child sessions via create_session so the "
            "coordinator stays responsive)"
        )

    if _is_coordinator_agents_md(text):
        missing_harnesses = [
            f"common/{name}"
            for name in HARNESS_RUNBOOK_FILES
            if not _has_common_core_link(targets, name)
        ]
        if missing_harnesses:
            warnings.append(
                "AUDIT_WARN coordinator AGENTS.md missing Markdown link(s) to harness "
                f"runbook(s): {', '.join(missing_harnesses)} (expected links to both "
                ".agents/common/harness-copilot.md and .agents/common/harness-claude-code.md)"
            )
        if not _has_watcher_first_guidance(text):
            warnings.append(
                "AUDIT_WARN coordinator AGENTS.md missing watcher-first cold-start "
                "guidance (list arming dual watchers (primary + backup watchdog) as "
                "the first Start Here action)"
            )

    return (1 if errors else 0), errors, warnings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check vendored `.agents/common/UPSTREAM.json` against upstream."
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help="Path to UPSTREAM.json (default: .agents/common/UPSTREAM.json).",
    )
    parser.add_argument(
        "--repo-root",
        "--root",
        dest="repo_root",
        type=Path,
        default=None,
        help="Repository root for resolving local_path entries and AGENTS.md.",
    )
    parser.add_argument(
        "--branch",
        type=str,
        default="main",
        help="Upstream branch to check (default: main).",
    )
    parser.add_argument(
        "--local-only",
        action="store_true",
        help="Only verify local file hashes; skip GitHub API check.",
    )
    parser.add_argument(
        "--gh-user",
        type=str,
        default=None,
        help="GitHub.com username to bind GH_TOKEN per subprocess (without running gh auth switch).",
    )
    parser.add_argument(
        "--audit",
        action="store_true",
        help=(
            "Also audit target repo AGENTS.md for Wave 1 common/ core links, "
            "board_watch.py --session startup step, and 150-line budget in "
            "addition to sync verification."
        ),
    )
    parser.add_argument(
        "--audit-only",
        action="store_true",
        help="Audit AGENTS.md and any opted-in knowledge pack without querying GitHub.",
    )
    parser.add_argument(
        "--include-knowledge", action="store_true",
        help="Check the knowledge pack, or persist opt-in when installing from --upstream-dir.",
    )
    parser.add_argument(
        "--upstream-dir", type=Path,
        help="Install or refresh an opted-in knowledge pack from this reviewed Git checkout's HEAD.",
    )
    args = parser.parse_args(argv)
    if args.audit_only and args.upstream_dir is not None:
        parser.error("--audit-only cannot install files")

    if args.manifest is None:
        manifest_path = (
            args.repo_root / ".agents/common/UPSTREAM.json"
            if args.repo_root is not None
            else Path(".agents/common/UPSTREAM.json")
        )
    else:
        manifest_path = args.manifest

    resolved_root = args.repo_root.resolve() if args.repo_root is not None else manifest_path.resolve().parent.parent.parent
    exit_code = 0

    run_sync = not args.audit_only
    run_audit = args.audit or args.audit_only

    if args.upstream_dir is not None or args.audit_only:
        manifest = {}
        try:
            if args.upstream_dir is not None or manifest_path.exists():
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            opted_in = args.include_knowledge or manifest.get("include_knowledge") is True
            if args.upstream_dir is not None:
                if not opted_in:
                    parser.error("use --include-knowledge to install the optional knowledge pack")
                sha = sync_knowledge(resolved_root, manifest_path, manifest, args.upstream_dir)
                print(f"Installed knowledge pack from {sha}")
            elif opted_in:
                for line in check_knowledge(resolved_root, manifest):
                    print(line, file=sys.stderr)
                    exit_code = 1
        except (OSError, ValueError, TypeError, AttributeError, KeyError) as exc:
            print(f"Cannot process knowledge pack: {exc}", file=sys.stderr)
            exit_code = 2
            if args.upstream_dir is not None:
                return exit_code

    if run_sync:
        sync_code, sync_messages = check_sync(
            manifest_path,
            repo_root=args.repo_root,
            branch=args.branch,
            check_remote=not args.local_only,
            include_knowledge=args.include_knowledge,
            gh_user=args.gh_user,
        )
        stream = sys.stderr if sync_code == 2 else sys.stdout
        for line in sync_messages:
            print(line, file=stream)
        exit_code = max(exit_code, sync_code)

    if run_audit:
        audit_code, audit_errors, audit_warnings = audit_agents_md(resolved_root)
        for line in audit_errors:
            print(line, file=sys.stderr)
        for line in audit_warnings:
            print(line, file=sys.stderr)
        exit_code = max(exit_code, audit_code)

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
