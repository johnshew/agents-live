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
            expected_local = (file_parent / Path(companion_key).name).as_posix()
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
            if actual_local.parent != file_parent or actual_local.name != Path(companion_key).name:
                drifted.append(
                    f"MISPLACED {companion_meta['local_path']} "
                    f"(expected {expected_local} alongside {file_key})"
                )
    return drifted


def check_sync(
    manifest_path: Path,
    *,
    repo_root: Path | None = None,
    branch: str = "main",
    check_remote: bool = True,
    fetch_sha: Callable[[str, str], str] | None = None,
    include_knowledge: bool = False,
) -> tuple[int, list[str]]:
    """Return (exit_code, messages)."""
    if not manifest_path.exists():
        return 2, [f"Manifest not found: {manifest_path}"]

    root = repo_root or manifest_path.parent.parent.parent
    messages: list[str] = []

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        include_knowledge = include_knowledge or manifest.get("include_knowledge") is True
        messages.extend(check_local_hashes(root, manifest))
        if include_knowledge:
            messages.extend(check_knowledge(root, manifest))
    except (OSError, ValueError, TypeError, AttributeError, KeyError) as exc:
        return 2, [f"Cannot check manifest or vendored files: {exc}"]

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
        if include_knowledge and manifest.get("knowledge_synced_sha") != remote_sha:
            short_local = (manifest.get("knowledge_synced_sha") or "none")[:8]
            messages.append(
                f"KNOWLEDGE_UPSTREAM_AHEAD {upstream_repo}@{branch}: "
                f"local={short_local} remote={remote_sha[:8]}"
            )

    return (1 if messages else 0), messages


_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_INLINE_LINK_RE = re.compile(r"\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+[\"'][^\"']*[\"'])?\s*\)")
_REF_LINK_RE = re.compile(r"^\s*\[[^\]]+\]:\s*<?(\S+?)>?(?:\s+|$)", re.MULTILINE)
_BACKGROUND_RE = re.compile(r"\bin\s+the\s+background\b", re.IGNORECASE)
_COORDINATOR_RE = re.compile(r"\b(coordinators?|chief\s+of\s+staff)\b", re.IGNORECASE)
_START_HERE_HEADING_RE = re.compile(r"^#{1,6}\s+start\s+here\b.*$", re.IGNORECASE | re.MULTILINE)
_HEADING_RE = re.compile(r"^#{1,6}\s+", re.MULTILINE)
_STEP_ONE_RE = re.compile(r"^\s*1\.\s+(.+?)(?=\n\s*2\.\s|\n#{1,6}\s|\Z)", re.DOTALL | re.MULTILINE)
_WATCHER_START_RE = re.compile(
    r"\b(?:arm|start|launch|mint|run)\b.{0,120}?\b(?:board_watch\.py|watchers?|watchdog)\b",
    re.IGNORECASE,
)
_WATCHER_DEFERRED_RE = re.compile(
    r"\b(?:not|never|don't|avoid|skip|defer|postpone|later|last|afterwards?|eventually)\b",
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
    """Return True if `AGENTS.md` puts watcher startup first on cold start."""
    match = _START_HERE_HEADING_RE.search(text)
    if match:
        rest = text[match.end():]
        next_heading = _HEADING_RE.search(rest)
        section = rest[: next_heading.start()] if next_heading else rest
    else:
        section = text

    step_one = _STEP_ONE_RE.search(section)
    startup = step_one.group(1) if step_one else section
    clauses = re.split(r"[;!?]|\.(?:\s+|$)", " ".join(startup.split()))
    return any(
        _WATCHER_START_RE.search(clause)
        and not _WATCHER_DEFERRED_RE.search(clause)
        and (step_one is not None or _WATCHER_FIRST_PROSE_RE.search(clause))
        for clause in clauses
    )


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

    resolved_root = args.repo_root or manifest_path.parent.parent.parent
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
