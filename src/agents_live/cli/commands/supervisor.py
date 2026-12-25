"""CLI entry point for the 1W Option A headless coordinator supervisor."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from ...runtime.supervisor import (
    DEFAULT_FAILURE_WINDOW_S,
    DEFAULT_MAX_FAILURES,
    DEFAULT_WEDGE_THRESHOLD_S,
    ERROR_LOCK_CONTENTION,
    CopilotCliBackend,
    FenceError,
    LockContentionError,
    RoleSupervisor,
    StaleEpochError,
    SupervisorConfig,
    default_host_id,
)

JSON_ENV_VAR = "AGENTS_LIVE_JSON"


def _json_mode() -> bool:
    return os.environ.get(JSON_ENV_VAR, "").strip() == "1"


def _emit(payload: dict[str, object], text: str) -> None:
    if _json_mode():
        print(json.dumps(payload, sort_keys=True))
    else:
        print(text)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agents-live supervisor")
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    ensure = subparsers.add_parser(
        "ensure-role",
        help="Ensure one healthy coordinator owns (host, role).",
    )
    ensure.add_argument("role", help="Coordinator role name.")
    ensure.add_argument("--host", default=None, help="Host identifier override.")
    ensure.add_argument("--state-dir", type=Path, default=None, help="Supervisor state directory.")
    ensure.add_argument("--cwd", type=Path, default=None, help="Working directory for the worker.")
    ensure.add_argument(
        "--wedge-threshold", type=float, default=DEFAULT_WEDGE_THRESHOLD_S,
        help="Seconds without heartbeat before an alive worker is fenced as wedged.",
    )
    ensure.add_argument(
        "--max-failures", type=int, default=DEFAULT_MAX_FAILURES,
        help="Maximum failed recovery attempts within the failure window.",
    )
    ensure.add_argument(
        "--failure-window", type=float, default=DEFAULT_FAILURE_WINDOW_S,
        help="Sliding window in seconds for bounded recovery.",
    )
    ensure.add_argument(
        "--model", default=None,
        help="Optional model override for the Copilot CLI backend.",
    )
    ensure.add_argument(
        "--reset", action="store_true",
        help="Clear degraded or waiting-for-user/auth hold before starting.",
    )

    status = subparsers.add_parser(
        "status",
        help="Inspect coordinator leases and health state.",
    )
    status.add_argument("role", nargs="?", default=None, help="Optional role filter.")
    status.add_argument("--host", default=None, help="Host identifier override.")
    status.add_argument("--state-dir", type=Path, default=None, help="Supervisor state directory.")
    status.add_argument(
        "--wedge-threshold", type=float, default=DEFAULT_WEDGE_THRESHOLD_S,
        help="Seconds without heartbeat before reporting wedged.",
    )

    fence = subparsers.add_parser(
        "fence",
        help="Fence the current owner of a role and bump its epoch.",
    )
    fence.add_argument("role", help="Coordinator role name.")
    fence.add_argument("--host", default=None, help="Host identifier override.")
    fence.add_argument("--state-dir", type=Path, default=None, help="Supervisor state directory.")
    fence.add_argument("--reason", default="manual_fence", help="Reason recorded in fencing audit.")

    stop = subparsers.add_parser(
        "stop",
        help="Stop and fence the current owner of a role.",
    )
    stop.add_argument("role", help="Coordinator role name.")
    stop.add_argument("--host", default=None, help="Host identifier override.")
    stop.add_argument("--state-dir", type=Path, default=None, help="Supervisor state directory.")

    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    host = args.host or default_host_id()

    if args.subcommand == "ensure-role":
        config = SupervisorConfig(
            wedge_threshold_s=args.wedge_threshold,
            max_failures=args.max_failures,
            failure_window_s=args.failure_window,
        )
        supervisor = RoleSupervisor(state_dir=args.state_dir, config=config)
        backend = CopilotCliBackend(
            model=args.model,
            state_dir=supervisor.state_dir,
            host=host,
        )
        result = supervisor.ensure_role(
            args.role,
            backend=backend,
            host=host,
            cwd=args.cwd,
            reset=args.reset,
        )
        ok = result.action in ("joined", "started", "recovered")
        payload = {"ok": ok, "operation": "supervisor ensure-role", **result.to_dict()}
        text = (
            f"{result.action}: role={args.role} host={host} epoch={result.epoch} "
            f"state={result.lease.state if result.lease else 'none'}"
            + (f" ({result.detail})" if result.detail else "")
        )
        _emit(payload, text)
        return 0 if ok else 1

    if args.subcommand == "status":
        config = SupervisorConfig(wedge_threshold_s=args.wedge_threshold)
        supervisor = RoleSupervisor(state_dir=args.state_dir, config=config)
        rows = supervisor.status(args.role, host=host)
        payload = {"ok": True, "operation": "supervisor status", "host": host, "leases": rows}
        if not rows:
            text = f"no leases for host={host}" + (f" role={args.role}" if args.role else "")
        else:
            lines = [
                f"{row['role']}: state={row['effective_state']} epoch={row['epoch']} "
                f"pid={row['owner_pid']} alive={row['owner_alive']} "
                f"session={row['session_id'] or '-'}"
                for row in rows
            ]
            text = "\n".join(lines)
        _emit(payload, text)
        return 0

    if args.subcommand == "fence":
        supervisor = RoleSupervisor(state_dir=args.state_dir)
        try:
            lease = supervisor.fence(args.role, host=host, reason=args.reason)
        except LockContentionError as exc:
            payload = {
                "ok": False,
                "operation": "supervisor fence",
                "action": "lock_contention",
                "error_code": ERROR_LOCK_CONTENTION,
                "detail": str(exc),
            }
            _emit(payload, f"lock_contention: {exc}")
            return 1
        except (FenceError, StaleEpochError) as exc:
            payload = {
                "ok": False,
                "operation": "supervisor fence",
                "action": "failed",
                "detail": str(exc),
            }
            _emit(payload, f"failed: {exc}")
            return 1
        if lease is None:
            payload = {
                "ok": False,
                "operation": "supervisor fence",
                "detail": f"no lease found for ({host}, {args.role})",
            }
            _emit(payload, f"no lease found for ({host}, {args.role})")
            return 1
        payload = {"ok": True, "operation": "supervisor fence", "lease": lease.to_dict()}
        _emit(payload, f"fenced: role={args.role} host={host} epoch={lease.epoch}")
        return 0

    if args.subcommand == "stop":
        supervisor = RoleSupervisor(state_dir=args.state_dir)
        try:
            lease = supervisor.stop(args.role, host=host)
        except LockContentionError as exc:
            payload = {
                "ok": False,
                "operation": "supervisor stop",
                "action": "lock_contention",
                "error_code": ERROR_LOCK_CONTENTION,
                "detail": str(exc),
            }
            _emit(payload, f"lock_contention: {exc}")
            return 1
        except (FenceError, StaleEpochError) as exc:
            payload = {
                "ok": False,
                "operation": "supervisor stop",
                "action": "failed",
                "detail": str(exc),
            }
            _emit(payload, f"failed: {exc}")
            return 1
        if lease is None:
            payload = {
                "ok": False,
                "operation": "supervisor stop",
                "detail": f"no lease found for ({host}, {args.role})",
            }
            _emit(payload, f"no lease found for ({host}, {args.role})")
            return 1
        payload = {"ok": True, "operation": "supervisor stop", "lease": lease.to_dict()}
        _emit(payload, f"stopped: role={args.role} host={host} epoch={lease.epoch}")
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
