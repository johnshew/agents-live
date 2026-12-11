"""Local liveness checks and deduplicated Layer 1 recovery notifications."""
from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import sys
import tomllib
from datetime import UTC, datetime
from pathlib import Path

from .. import paths
from .hosts import recovery as recovery_host
from .hosts import system
from .hosts.recovery import reopen as _reopen
from .hosts.recovery import run_hidden as _run
from .hosts.recovery import toast as _toast

_AGE = re.compile(r"\bage=(\d+)s\b")
_ROLE = re.compile(r"[a-z][a-z0-9_-]*")
_ADDRESS = re.compile(r"[a-z][a-z0-9_-]*(?:@host-[0-9a-f]{8})?")


def _addresses(value: object, key: str) -> list[str]:
    addresses = value.split(",") if isinstance(value, str) else value
    if not isinstance(addresses, list) or not all(
        isinstance(item, str) and _ADDRESS.fullmatch(item.strip()) for item in addresses
    ):
        raise ValueError(f"{key} must contain board role addresses")
    return list(dict.fromkeys(item.strip() for item in addresses))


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
            "name": name, "path": root, "role": _typed(repo, "role", str, name),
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
        if not _ROLE.fullmatch(board["role"]):
            raise ValueError("board role must be a lowercase role identifier")
        board["harness"] = _typed(board, "harness", str, "supervisor")
        if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]*", board["harness"]):
            raise ValueError("board harness must be a lowercase identifier")
        local_host = recovery_host.host_tag()
        board["host_tag"] = _typed(board, "host_tag", str, local_host)
        if not re.fullmatch(r"host-[0-9a-f]{8}", board["host_tag"]) or board["host_tag"] != local_host:
            raise ValueError("board host_tag must match this host's deterministic tag")
        board["to"] = _addresses(board.get("to", ["cos"]), "board to")
        board["cc"] = _addresses(board.get("cc", []), "board cc")
        for repo in normalized:
            if not _ROLE.fullmatch(repo["role"]):
                raise ValueError("each repo role must be a lowercase role identifier when using a board")
        for key in ("gh_user",):
            if key in board:
                value = _typed(board, key, str, None)
                if not re.fullmatch(r"[A-Za-z0-9_.-]+", value):
                    raise ValueError(f"board {key} must be a nonempty identifier")
    config["board"] = board
    return config


def load_state(path: Path | None = None) -> dict:
    target = path or state_path()
    if not target.exists():
        return {"incidents": {}, "session_tag": f"s-{secrets.token_hex(4)}",
                "board_seq": 0, "last_run": None}
    with target.open(encoding="utf-8") as stream:
        data = json.load(stream)
    if not isinstance(data, dict):
        raise ValueError("supervisor incident state must be an object")
    if not isinstance(data.get("incidents"), dict):
        raise ValueError("supervisor incidents must be an object")
    if not isinstance(data.get("session_tag"), str) or not re.fullmatch(
        r"s-[0-9a-f]{8}", data["session_tag"]
    ):
        raise ValueError("supervisor session_tag is invalid")
    if type(data.get("board_seq")) is not int or data["board_seq"] < 0:
        raise ValueError("supervisor board_seq must be a nonnegative integer")
    if data.get("last_run") is not None:
        _validate_last_run(data["last_run"])
    for record in data["incidents"].values():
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
        if type(record.get("stale_passes")) is not int or record["stale_passes"] < 1:
            raise ValueError("incident stale_passes must be a positive integer")
    return data


def _validate_last_run(last_run: object) -> None:
    if not isinstance(last_run, dict) or type(last_run.get("ok")) is not bool:
        raise ValueError("supervisor last_run is invalid")
    if not isinstance(last_run.get("timestamp_utc"), str):
        raise ValueError("supervisor last_run timestamp is invalid")
    _timestamp(last_run["timestamp_utc"])
    if last_run.get("error") is not None and not isinstance(last_run["error"], str):
        raise ValueError("supervisor last_run error must be a string or null")


def _save_state(data: dict) -> None:
    paths.atomic_write_text(state_path(), json.dumps(data, indent=2) + "\n")
    state_path().with_suffix(".last-run.json").unlink(missing_ok=True)


def record_failure(error: str, *, now: datetime | None = None) -> None:
    """Keep failures observable even when the incident document is unreadable."""
    last_run = {"timestamp_utc": (now or datetime.now(UTC)).isoformat(),
                "ok": False, "error": error}
    with system.exclusive_lock(state_path().with_suffix(".lock")):
        try:
            data = load_state()
        except (OSError, ValueError):
            # Preserve the damaged document instead of discarding incident history.
            paths.atomic_write_text(
                state_path().with_suffix(".last-run.json"), json.dumps(last_run) + "\n")
        else:
            data["last_run"] = last_run
            _save_state(data)


def status(config_file: Path | None = None) -> dict:
    result = {"config": str(config_file or config_path()), "repos": [],
              "incidents": {}, "last_run": None, "errors": []}
    try:
        result["repos"] = [repo["name"] for repo in load_config(config_file)["repos"]]
    except (OSError, ValueError) as exc:
        result["errors"].append(f"configuration unreadable: {exc}")
    try:
        data = load_state()
        result["incidents"] = data["incidents"]
        result["last_run"] = data["last_run"]
    except (OSError, ValueError) as exc:
        result["errors"].append(f"incident state unreadable: {exc}")
    diagnostic = state_path().with_suffix(".last-run.json")
    if diagnostic.exists():
        try:
            last_run = json.loads(diagnostic.read_text(encoding="utf-8"))
            _validate_last_run(last_run)
            if result["last_run"] is None or (
                _timestamp(last_run["timestamp_utc"]) >
                _timestamp(result["last_run"]["timestamp_utc"])
            ):
                result["last_run"] = last_run
        except (OSError, ValueError) as exc:
            result["errors"].append(f"last-run diagnostics unreadable: {exc}")
    result["ok"] = not result["errors"] and (
        result["last_run"] is None or result["last_run"]["ok"])
    return result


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


def build_board_notice(board: dict, repos: list[dict], data: dict) -> str:
    addresses = list(dict.fromkeys([
        *(f"{repo['role']}@{board['host_tag']}" for repo in repos), *board["to"]]))
    routing = "TO: " + ", ".join(addresses)
    if board["cc"]:
        routing += "; CC: " + ", ".join(board["cc"])
    return (
        f"[{board['role']} @ {board['harness']} | {board['host_tag']} | {data['session_tag']}] "
        f"ALERT {board['role']}-{data['board_seq']} ({routing}): "
        f"Recovery attention needed for {len(repos)} local coordinator(s).")


def _board_notice(board: dict, body: str) -> None:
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
    # Scheduled fires already use IgnoreNew; serialize manual checks too.
    with system.exclusive_lock(target.with_suffix(".lock")):
        data = load_state(target)
        result = _incidents(config, probes, data, now, result, persist=True)
        data["last_run"] = {
            "timestamp_utc": now.isoformat(),
            "ok": result["healthy"] and not result["errors"],
            "error": "; ".join(result["errors"]) or (
                None if result["healthy"] else "configured coordinator liveness is stale"),
        }
        _save_state(data)
        return result


def _incidents(config: dict, probes: list, data: dict, now: datetime,
               result: dict, *, persist: bool) -> dict:
    incidents = data["incidents"]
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
            "stale_passes": 0, "reopened_utc": None,
        })
        incident["last_reason"] = probe["reason"]
        incident["stale_passes"] += 1
        elapsed = (now - _timestamp(incident["first_stale_utc"])).total_seconds()
        if incident["stale_passes"] < 2 or elapsed < config["stale_threshold_seconds"]:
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
                    data["board_seq"] += 1
                    _save_state(data)
                    _board_notice(config["board"], build_board_notice(
                        config["board"], [repo for repo, _incident in pending], data))
                for _repo, incident in pending:
                    incident[field] = stamp
            except (OSError, subprocess.TimeoutExpired) as exc:
                result["errors"].append(f"{action} notification failed: {exc}")
    return result
