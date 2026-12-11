"""Machine-level Layer 1 recovery supervisor commands."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ... import preflight
from ...runtime import recovery_supervisor as supervisor
from ...runtime.hosts import recovery as recovery_host
from ...runtime.hosts import system, task_scheduler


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
        if args.action == "status":
            result = supervisor.status(args.config)
            result["supported"] = recovery_host.supported()
            result["installed"] = False
            if result["supported"]:
                try:
                    result["installed"] = task_scheduler.query_supervisor() is not None
                except task_scheduler.TaskError as exc:
                    result["errors"].append(f"task query failed: {exc}")
                    result["ok"] = False
        elif args.action == "uninstall":
            result = {"removed": task_scheduler.remove_supervisor()}
        else:
            config = (args.config or supervisor.config_path()).expanduser().resolve()
            supervisor.load_config(config)
            result = {"task": task_scheduler.install_supervisor(config)}
        print(json.dumps(result) if preflight.json_mode() else
              "\n".join(f"{key}: {value}" for key, value in result.items()))
        return 0 if result.get("ok", True) else 1
    except (OSError, ValueError, task_scheduler.TaskError, system.LockBusy) as exc:
        detail = str(exc)
        if args.action == "check" and not args.dry_run:
            try:
                supervisor.record_failure(detail)
            except (OSError, ValueError, system.LockBusy) as record_error:
                detail += f"; recording last run failed: {record_error}"
        preflight.emit_failure("supervisor", detail)
        return 1
