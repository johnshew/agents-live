# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""One silent scheduler tick: check watchers and queue bounded fixed-kind wakes.

Usage: python watcher_self_heal.py --config CONFIG --state HISTORY --wake-queue DIR
See common/watchers.md for the config and scheduler runbook.
"""

from __future__ import annotations

import argparse
import io
import json
import math
import os
import sys
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

import board_watch as bw

PROVIDERS = {"agent-host-copilotcli", "agent-host-claude", "agent-host-codex"}
WINDOW_SECONDS = 3600
MAX_WAKES = 2
MAX_UNANSWERED_WAKES = 4


@dataclass(frozen=True)
class Watcher:
    repo: str
    state: Path
    workspace: Path
    session_uri: str
    provider: str

    @property
    def key(self) -> str:
        return json.dumps([self.repo, os.path.normcase(str(self.state))])


def load_config(path: Path) -> list[Watcher]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list) or not data:
        raise ValueError("config must be a nonempty array")
    watchers = []
    for entry in data:
        if not isinstance(entry, dict) or any(
            not isinstance(entry.get(key), str) or not entry[key].strip()
            for key in ("repo", "state", "workspaceRoot", "sessionUri")
        ):
            raise ValueError("each watcher needs repo, state, workspaceRoot, sessionUri")
        uri = urlsplit(entry["sessionUri"])
        if (
            uri.scheme not in PROVIDERS or uri.netloc
            or not uri.path.startswith("/") or len(uri.path) <= 1
            or any(c.isspace() for c in entry["sessionUri"])
            or not entry["sessionUri"].startswith(uri.scheme + ":/")
        ):
            raise ValueError("sessionUri must be an allowlisted provider:/session-id URI")
        paths = [Path(entry[key]).expanduser() for key in ("state", "workspaceRoot")]
        if not all(p.is_absolute() for p in paths):
            raise ValueError("state and workspaceRoot must be absolute paths")
        watchers.append(Watcher(
            entry["repo"].strip().casefold(), paths[0].resolve(), paths[1].resolve(),
            entry["sessionUri"], uri.scheme,
        ))
    if len({w.key for w in watchers}) != len(watchers):
        raise ValueError("duplicate repo/state entries")
    return watchers


def load_history(path: Path) -> dict:
    data = bw.load_state(path)
    if data is None:
        return {"stale": {}, "wakes": {}, "unanswered": {}}
    if (
        set(data) not in ({"stale", "wakes"}, {"stale", "wakes", "unanswered"})
        or not isinstance(data["stale"], dict)
        or not isinstance(data["wakes"], dict)
        or any(type(n) is not int or n < 0 for n in data["stale"].values())
        or not isinstance(data.get("unanswered", {}), dict)
        or any(
            type(n) is not int or n < 0
            for n in data.get("unanswered", {}).values()
        )
        or any(
            not isinstance(stamps, list) or any(
                type(t) not in (int, float) or not math.isfinite(t) or t < 0
                for t in stamps
            )
            for stamps in data["wakes"].values()
        )
    ):
        raise ValueError("invalid self-heal history; preserve it and repair before retrying")
    data.setdefault("unanswered", {})
    return data


def tick(
    watchers: list[Watcher], history_path: Path, queue: Path, *,
    max_age: int = 900, now: datetime | None = None,
) -> int:
    current = now or datetime.now(UTC)
    timestamp = current.timestamp()
    errors = False
    try:
        with bw.exclusive_file_lock(history_path.with_suffix(history_path.suffix + ".lock")):
            history = load_history(history_path)
            for index, watcher in enumerate(watchers, 1):
                try:
                    stale = bw.check_liveness(
                        watcher.state, max_age, now=current, out=io.StringIO(),
                    )
                    count = history["stale"].get(watcher.key, 0) + 1 if stale else 0
                    history["stale"][watcher.key] = count
                    unanswered = history["unanswered"].get(watcher.key, 0) if stale else 0
                    history["unanswered"][watcher.key] = unanswered
                    recent = [
                        t for t in history["wakes"].get(watcher.repo, [])
                        if timestamp - t <= WINDOW_SECONDS
                    ]
                    history["wakes"][watcher.repo] = recent
                    wake = (
                        count >= 2 and len(recent) < MAX_WAKES
                        and unanswered < MAX_UNANSWERED_WAKES
                    )
                    if wake:
                        recent.append(timestamp)
                        history["stale"][watcher.key] = 0
                        history["unanswered"][watcher.key] = unanswered + 1
                    # Reserve before publishing: a crash may lose a wake, never the cap.
                    bw.save_state(history_path, history)
                    if wake:
                        request_id = "self-heal-" + uuid.uuid4().hex
                        bw.save_state(queue / (request_id + ".json"), {
                            "id": request_id,
                            "provider": watcher.provider,
                            "sessionUri": watcher.session_uri,
                            "workspaceRoot": str(watcher.workspace),
                            "kind": "restart-health-check",
                            "createdAt": current.isoformat().replace("+00:00", "Z"),
                        })
                except OSError as exc:
                    print(
                        f"ERROR watcher_self_heal entry={index}: "
                        f"{type(exc).__name__} errno={exc.errno}", file=sys.stderr,
                    )
                    errors = True
    except bw.LockHeldError:
        return 0
    except (OSError, ValueError, RecursionError) as exc:
        print(f"ERROR watcher_self_heal history: {type(exc).__name__}", file=sys.stderr)
        return 2
    return 2 if errors else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True, help="shared self-heal history")
    parser.add_argument("--wake-queue", type=Path, required=True)
    parser.add_argument("--max-age", type=int, default=900)
    args = parser.parse_args(argv)
    if args.max_age <= 0:
        parser.error("--max-age must be positive")
    try:
        watchers = load_config(args.config)
    except (OSError, ValueError, RecursionError) as exc:
        print(f"ERROR watcher_self_heal config: {type(exc).__name__}", file=sys.stderr)
        return 2
    paths = [args.state.resolve(), args.wake_queue.resolve()]
    protected = {w.state for w in watchers}
    if paths[0] in protected or paths[0].parent == paths[1]:
        parser.error("history must be separate from watcher checkpoints and the wake queue")
    return tick(watchers, paths[0], paths[1], max_age=args.max_age)


if __name__ == "__main__":
    raise SystemExit(main())
