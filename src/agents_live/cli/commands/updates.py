"""Explicit component checks and idle-only updates."""
from __future__ import annotations

import argparse
import json

from ... import preflight
from .. import component_updates as updates


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--apply", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = updates.maintain(
            apply=args.apply, force=True, dry_run=args.dry_run)
    except (OSError, ValueError, RuntimeError) as exc:
        preflight.emit_failure("updates", str(exc))
        return 1
    if preflight.json_mode():
        print(json.dumps(result))
    else:
        print(f"Component updates: {result['status']}")
        if result.get("reason"):
            print(result["reason"])
        for warning in result.get("warnings", []):
            print(f"warning: {warning}")
        for name, state in result.get("components", {}).items():
            print(f"{name}: {result.get('results', {}).get(name, state['result'])}; "
                  f"installed={state['installed']}; available={state['available']}")
            if state["error"]:
                print(f"  last failure: {state['error']}")
    return 0 if result["ok"] else 1
