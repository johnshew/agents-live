"""Machine-level Layer 1 recovery supervisor commands."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ... import preflight
from ...runtime import recovery_supervisor as supervisor
from ...runtime.hosts import system, task_scheduler
from ...runtime.hosts import recovery as recovery_host


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("check", "install", "uninstall", "status"):
        child = commands.add_parser(action)
        if action != "uninstall":
            child.add_argument("--config", type=Path)
        if action == "check":
            child.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.action == "check":
            result = supervisor.check(
                supervisor.load_config(args.config), dry_run=args.dry_run)
            if preflight.json_mode():
                print(json.dumps(result))
            else:
                for error in result["errors"]:
                    print(error, file=sys.stderr)
            return 0 if result["healthy"] and not result["errors"] else 1
        if args.action == "uninstall":
            result = {"removed": task_scheduler.remove_supervisor()}
        else:
            config = (args.config or supervisor.config_path()).expanduser().resolve()
            loaded = supervisor.load_config(config)
            if args.action == "install":
                result = {"task": task_scheduler.install_supervisor(config)}
            else:
                supported = recovery_host.supported()
                result = {
                    "config": str(config), "repos": [repo["name"] for repo in loaded["repos"]],
                    "supported": supported,
                    "installed": task_scheduler.query_supervisor() is not None if supported else False,
                    "incidents": supervisor.load_state(),
                }
        print(json.dumps(result) if preflight.json_mode() else
              "\n".join(f"{key}: {value}" for key, value in result.items()))
        return 0
    except (OSError, ValueError, task_scheduler.TaskError, system.LockBusy) as exc:
        preflight.emit_failure("supervisor", str(exc))
        return 1
