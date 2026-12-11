"""Local liveness checks and deduplicated Layer 1 recovery notifications."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tomllib
from datetime import UTC, datetime
from pathlib import Path

from .. import paths
from .hosts import system
from .hosts.recovery import reopen as _reopen, run_hidden as _run, toast as _toast

_AGE = re.compile(r"\bage=(\d+)s\b")


def config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME", "").strip()
    return (Path(base).expanduser() if base else Path.home() / ".config") / (
        "agents-live") / "recovery-supervisor.toml"


def state_path() -> Path:
    base = os.environ.get("XDG_STATE_HOME", "").strip()
    return (Path(base).expanduser() if base else Path.home() / ".local" / "state") / (
        "agents-live") / "recovery-supervisor-state.json"


def _typed(table: dict, key: str, kind: type, default: object) -> object:
    value = table.get(key, default)
    if type(value) is not kind:
        raise ValueError(f"{key} must be {kind.__name__}")
    return value


def load_config(path: Path | None = None) -> dict:
    """Read explicit user configuration, rejecting malformed optional values."""
    with (path or config_path()).expanduser().open("rb") as stream:
        data = tomllib.load(stream)
    config = {
        "stale_threshold_seconds": _typed(data, "stale_threshold_seconds", int, 600),
        "desktop_toast": _typed(data, "desktop_toast", bool, True),
        "reopen_vscode": _typed(data, "reopen_vscode", bool, False),
        "vscode_command": _typed(data, "vscode_command", str, "code"),
    }
    if config["stale_threshold_seconds"] <= 0:
        raise ValueError("stale_threshold_seconds must be positive")
    if not config["vscode_command"].strip():
        raise ValueError("vscode_command must not be empty")
    repos = data.get("repos", [])
    if not isinstance(repos, list):
        raise ValueError("repos must be an array of tables")
    normalized = []
    names = set()
    for repo in repos:
        if not isinstance(repo, dict):
            raise ValueError("each repos entry must be a table")
        name = _typed(repo, "name", str, None)
        root = Path(_typed(repo, "path", str, None)).expanduser()
        if not name.strip() or name in names:
            raise ValueError("repo names must be nonempty and unique")
        if not root.is_absolute():
            raise ValueError("repo path must be absolute")
        names.add(name)
        args = _typed(repo, "vscode_args", list, [])
        if not all(isinstance(arg, str) for arg in args):
            raise ValueError("vscode_args must contain only strings")
        normalized.append({
            "name": name, "path": root,
            "state_file": root / _typed(repo, "state_file", str, ".local/board-watch-state.json"),
            "checker": root / _typed(repo, "checker", str, ".agents/tools/board_watch.py"),
            "reopen_vscode": _typed(repo, "reopen_vscode", bool, config["reopen_vscode"]),
            "vscode_args": args,
        })
    config["repos"] = normalized
    board = data.get("board")
    if board is not None:
        if not isinstance(board, dict):
            raise ValueError("board must be a table")
        target = _typed(board, "repo", str, None)
        issue = _typed(board, "issue", int, None)
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", target) or issue <= 0:
            raise ValueError("board requires owner/repo and a positive issue")
        board = dict(board)
        board["role"] = _typed(board, "role", str, "supervisor")
        for key in ("role", "host_label", "gh_user"):
            if key in board:
                value = _typed(board, key, str, None)
                if not re.fullmatch(r"[A-Za-z0-9_.-]+", value):
                    raise ValueError(f"board {key} must be a nonempty identifier")
    config["board"] = board
    return config


def load_state(path: Path | None = None) -> dict:
    target = path or state_path()
    if not target.exists():
        return {}
    with target.open(encoding="utf-8") as stream:
        data = json.load(stream)
    if not isinstance(data, dict):
        raise ValueError("supervisor incident state must be an object")
    for record in data.values():
        if not isinstance(record, dict):
            raise ValueError("supervisor incident records must be objects")
        for key in ("first_stale_utc", "notified_toast_utc", "notified_board_utc", "reopened_utc"):
            value = record.get(key)
            if value is not None:
                if not isinstance(value, str):
                    raise ValueError(f"incident {key} must be a UTC timestamp")
                _timestamp(value)
        if not record.get("first_stale_utc"):
            raise ValueError("incident first_stale_utc is required")
    return data


def _timestamp(value: str) -> datetime:
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError("incident timestamps must include a timezone")
    return stamp


def _probe(repo: dict, threshold: int) -> dict:
    try:
        result = _run([
            sys.executable, str(repo["checker"]), "--check-liveness",
            "--state", str(repo["state_file"]), "--max-age", str(threshold),
        ], cwd=repo["path"])
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"healthy": False, "reason": f"liveness check failed: {exc}", "age": None,
                "error": True}
    reason = result.stdout.strip() or result.stderr.strip() or f"checker exit {result.returncode}"
    age = _AGE.search(result.stdout) if result.returncode == 1 else None
    return {"healthy": result.returncode == 0, "reason": reason,
            "age": int(age.group(1)) if age else None, "error": result.returncode not in (0, 1)}


def _board_notice(board: dict, count: int) -> None:
    env = os.environ.copy()
    env.pop("GITHUB_TOKEN", None)
    if board.get("gh_user"):
        env.pop("GH_TOKEN", None)
        token = _run(["gh", "auth", "token", "--user", board["gh_user"]], env=env)
        if token.returncode or not token.stdout.strip():
            raise OSError("board account token lookup failed")
        env["GH_TOKEN"] = token.stdout.strip()
        identity = _run(["gh", "api", "user", "--jq", ".login"], env=env)
        if identity.returncode or identity.stdout.strip() != board["gh_user"]:
            raise OSError("board account identity verification failed")
    label = board["role"]
    if board.get("host_label"):
        label += f" | {board['host_label']}"
    body = f"[{label}] STATUS: Recovery attention needed for {count} local coordinator(s)."
    result = _run([
        "gh", "api", f"repos/{board['repo']}/issues/{board['issue']}/comments",
        "-X", "POST", "-f", f"body={body}",
    ], env=env)
    if result.returncode:
        raise OSError("board notice failed")


def check(config: dict, *, dry_run: bool = False, now: datetime | None = None) -> dict:
    """Probe first; healthy passes never invoke network or notification tools."""
    now = now or datetime.now(UTC)
    threshold = config["stale_threshold_seconds"]
    probes = [(repo, _probe(repo, threshold)) for repo in config["repos"]]
    errors = [f"{repo['name']}: {probe['reason']}" for repo, probe in probes if probe["error"]]
    result = {
        "healthy": all(probe["healthy"] for _repo, probe in probes),
        "dry_run": dry_run, "repos": [
            {"name": repo["name"], **probe} for repo, probe in probes],
        "actions": [], "errors": errors,
    }
    target = state_path()
    if dry_run:
        return _incidents(config, probes, load_state(target), now, result, persist=False)
    if result["healthy"] and (not target.exists() or not load_state(target)):
        return result
    # Scheduled fires already use IgnoreNew; serialize manual checks too.
    with system.exclusive_lock(target.with_suffix(".lock")):
        return _incidents(config, probes, load_state(target), now, result, persist=True)


def _incidents(config: dict, probes: list, incidents: dict, now: datetime,
               result: dict, *, persist: bool) -> dict:
    before = json.dumps(incidents, sort_keys=True)
    stamp = now.isoformat()
    overdue = []
    active = {repo["name"] for repo, _probe_result in probes}
    for name in list(incidents):
        if name not in active:
            del incidents[name]
    for repo, probe in probes:
        name = repo["name"]
        if probe["healthy"]:
            incidents.pop(name, None)
            continue
        incident = incidents.setdefault(name, {
            "first_stale_utc": stamp, "last_reason": probe["reason"],
            "notified_toast_utc": None, "notified_board_utc": None,
            "reopened_boot_id": None, "reopened_utc": None,
        })
        incident["last_reason"] = probe["reason"]
        elapsed = (now - _timestamp(incident["first_stale_utc"])).total_seconds()
        if elapsed < config["stale_threshold_seconds"] and (
            probe["age"] is None or probe["age"] < config["stale_threshold_seconds"]
        ):
            continue
        overdue.append((repo, incident))
    for repo, incident in overdue:
        if repo["reopen_vscode"] and not incident.get("reopened_utc"):
            result["actions"].append({"action": "reopen_vscode", "repos": [repo["name"]]})
            if persist:
                try:
                    _reopen(repo, config["vscode_command"])
                    incident["reopened_utc"] = stamp
                except OSError as exc:
                    result["errors"].append(f"workspace reopen failed: {exc}")
    for enabled, field, action in (
        (config["desktop_toast"], "notified_toast_utc", "toast"),
        (config["board"] is not None, "notified_board_utc", "board"),
    ):
        pending = [(repo, incident) for repo, incident in overdue if not incident.get(field)]
        if not enabled or not pending:
            continue
        names = [repo["name"] for repo, _incident in pending]
        result["actions"].append({"action": action, "repos": names})
        if persist:
            try:
                if action == "toast":
                    _toast(names)
                else:
                    _board_notice(config["board"], len(names))
                for _repo, incident in pending:
                    incident[field] = stamp
            except (OSError, subprocess.TimeoutExpired) as exc:
                result["errors"].append(f"{action} notification failed: {exc}")
    if persist and before != json.dumps(incidents, sort_keys=True):
        paths.atomic_write_text(state_path(), json.dumps(incidents, indent=2) + "\n")
    return result
