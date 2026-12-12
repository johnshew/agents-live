"""Inspect and edit shared user Host Settings without applying host changes."""
from __future__ import annotations

import argparse
import json
import sys

from ... import preflight
from ...state import user_config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action")
    actions.add_parser("show", help="Show effective Host Settings")
    setting = actions.add_parser("set", help="Set one Host Setting")
    setting.add_argument("key")
    setting.add_argument("value")
    reset = actions.add_parser("reset", help="Restore one setting's default")
    reset.add_argument("key")
    args = parser.parse_args(argv)
    warnings: list[str] = []
    try:
        settings = (
            user_config.change_host_setting(
                args.key, args.value if args.action == "set" else None,
                warnings=warnings)
            if args.action in {"set", "reset"}
            else user_config.load_host_settings(warnings=warnings)
        )
    except (OSError, ValueError) as exc:
        preflight.emit_failure("config", str(exc))
        return 1
    if preflight.json_mode():
        print(json.dumps({
            "ok": True, "path": str(user_config.config_path()),
            "host_settings": settings.to_dict(),
            "warnings": warnings,
        }))
    else:
        for warning in warnings:
            print(f"warning: {warning}", file=sys.stderr)
        print(f"Host Settings: {user_config.config_path()}")
        for section, values in settings.to_dict().items():
            for key, value in values.items():
                if isinstance(value, dict):
                    for provider, mode in sorted(value.items()):
                        print(f"{section}.{key}.{provider} = {mode}")
                else:
                    rendered = str(value).lower() if isinstance(value, bool) else value
                    print(f"{section}.{key} = {rendered}")
        print("Saved preferences only; no host services are changed by config.")
    return 0
