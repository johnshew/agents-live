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
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable

WAVE1_CORE_FILES: tuple[str, ...] = (
    "core-principles.md",
    "decisions.md",
    "board.md",
)
TOOL_COMPANION_FILES: dict[str, tuple[str, ...]] = {
    "tools/rotate_claude.py": ("tools/rotation_bootstrap_claude.txt",),
}
AGENTS_MD_LINE_BUDGET = 150


def fetch_upstream_head(repo: str, branch: str = "main") -> str:
    """Return the latest commit SHA on `repo`'s branch using `gh api`."""
    proc = subprocess.run(
        ["gh", "api", f"repos/{repo}/commits/{branch}", "--jq", ".sha"],
        capture_output=True,
        text=True,
        check=False,
    )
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
    files = manifest.get("files", {})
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
    for tool_key, companions in TOOL_COMPANION_FILES.items():
        if tool_key not in files:
            continue
        tool_local = files[tool_key].get("local_path")
        tool_parent = Path(tool_local).parent if tool_local else Path(".agents/tools")
        for companion_key in companions:
            expected_local = (tool_parent / Path(companion_key).name).as_posix()
            companion_meta = files.get(companion_key)
            if (
                not companion_meta
                or not companion_meta.get("local_path")
                or not companion_meta.get("sha256")
            ):
                drifted.append(
                    f"MISSING {expected_local} ({companion_key}; required alongside {tool_key})"
                )
                continue
            actual_local = Path(companion_meta["local_path"])
            if actual_local.parent != tool_parent or actual_local.name != Path(companion_key).name:
                drifted.append(
                    f"MISPLACED {companion_meta['local_path']} "
                    f"(expected {expected_local} alongside {tool_key})"
                )
    return drifted


def check_sync(
    manifest_path: Path,
    *,
    repo_root: Path | None = None,
    branch: str = "main",
    check_remote: bool = True,
    fetch_sha: Callable[[str, str], str] | None = None,
) -> tuple[int, list[str]]:
    """Return (exit_code, messages)."""
    if not manifest_path.exists():
        return 2, [f"Manifest not found: {manifest_path}"]

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    root = repo_root or manifest_path.parent.parent.parent
    messages: list[str] = []

    drifted = check_local_hashes(root, manifest)
    messages.extend(drifted)

    if check_remote:
        upstream_repo = manifest.get("upstream_repo")
        synced_sha = manifest.get("synced_sha")
        if not upstream_repo:
            return 2, ["Manifest missing upstream_repo."]
        fetcher = fetch_sha or fetch_upstream_head
        try:
            remote_sha = fetcher(upstream_repo, branch)
        except Exception as exc:  # noqa: BLE001
            return 2, [f"Failed to query {upstream_repo}: {exc}"]
        if synced_sha != remote_sha:
            short_local = (synced_sha or "none")[:8]
            short_remote = remote_sha[:8]
            messages.append(
                f"UPSTREAM_AHEAD {upstream_repo}@{branch}: "
                f"local={short_local} remote={short_remote}"
            )

    return (1 if messages else 0), messages


_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_INLINE_LINK_RE = re.compile(r"\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+[\"'][^\"']*[\"'])?\s*\)")
_REF_LINK_RE = re.compile(r"^\s*\[[^\]]+\]:\s*<?(\S+?)>?(?:\s+|$)", re.MULTILINE)
_BACKGROUND_RE = re.compile(r"\bin\s+the\s+background\b", re.IGNORECASE)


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
    agents_path = repo_root / "AGENTS.md"
    if not agents_path.exists():
        return 1, [f"AUDIT_FAIL AGENTS.md not found: {agents_path}"], []

    text = agents_path.read_text(encoding="utf-8")
    targets = _extract_local_markdown_links(text)
    errors: list[str] = []
    warnings: list[str] = []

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
            except OSError:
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
        help=(
            "Run only the AGENTS.md compliance audit without checking "
            "UPSTREAM.json or querying GitHub."
        ),
    )
    args = parser.parse_args(argv)

    if args.manifest is None:
        manifest_path = (
            args.repo_root / ".agents/common/UPSTREAM.json"
            if args.repo_root is not None
            else Path(".agents/common/UPSTREAM.json")
        )
    else:
        manifest_path = args.manifest

    resolved_root = args.repo_root or manifest_path.parent.parent.parent
    exit_code = 0

    run_sync = not args.audit_only
    run_audit = args.audit or args.audit_only

    if run_sync:
        sync_code, sync_messages = check_sync(
            manifest_path,
            repo_root=args.repo_root,
            branch=args.branch,
            check_remote=not args.local_only,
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
