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
import subprocess
import sys
from pathlib import Path
from typing import Callable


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
    return drifted


def check_sync(
    manifest_path: Path,
    *,
    repo_root: Path | None = None,
    branch: str = "main",
    check_remote: bool = True,
    fetch_sha: Callable[[str, str], str] = fetch_upstream_head,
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
        try:
            remote_sha = fetch_sha(upstream_repo, branch)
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check vendored `.agents/common/UPSTREAM.json` against upstream."
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=Path(".agents/common/UPSTREAM.json"),
        help="Path to UPSTREAM.json (default: .agents/common/UPSTREAM.json).",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Repository root for resolving local_path entries.",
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
    args = parser.parse_args(argv)

    code, messages = check_sync(
        args.manifest,
        repo_root=args.repo_root,
        branch=args.branch,
        check_remote=not args.local_only,
    )
    stream = sys.stderr if code == 2 else sys.stdout
    for line in messages:
        print(line, file=stream)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
