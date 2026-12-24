#!/usr/bin/env python3
"""Run a command with no visible window on Windows.

Usage:
    uv run tools/run_hidden.py [--detach] [--log FILE] -- COMMAND [ARGS...]

Without --detach, waits for the command, relays its output and exit code.
With --detach, starts it in the background (output to --log, or discarded)
and prints its process ID. Children inherit the hidden console, so uv, uvx,
and Python trampolines launched under it never open a terminal window.
"""

from __future__ import annotations

# Helper for launching hidden subprocesses on Windows without console popups.
import argparse
import contextlib
import subprocess
import sys
from collections.abc import Sequence
from typing import Any, BinaryIO, Callable

_CREATE_NO_WINDOW = 0x08000000
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_CREATE_BREAKAWAY_FROM_JOB = 0x01000000
_ERROR_ACCESS_DENIED = 5


def _flags(detach: bool, *, breakaway: bool = True) -> int:
    if sys.platform != "win32":
        return 0
    flags = int(getattr(subprocess, "CREATE_NO_WINDOW", _CREATE_NO_WINDOW))
    if detach:
        flags |= int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", _CREATE_NEW_PROCESS_GROUP))
        if breakaway:
            flags |= int(getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", _CREATE_BREAKAWAY_FROM_JOB))
    return flags


def spawn_detached(
    command: Sequence[str],
    log: BinaryIO | None = None,
    *,
    popen_fn: Callable[..., Any] = subprocess.Popen,
) -> subprocess.Popen[bytes]:
    stdout = log if log else subprocess.DEVNULL
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": stdout,
        "stderr": subprocess.STDOUT,
        "close_fds": True,
    }
    if sys.platform != "win32":
        kwargs["start_new_session"] = True
        return popen_fn(command, **kwargs)

    flags = _flags(True)
    try:
        return popen_fn(command, creationflags=flags, **kwargs)
    except OSError as exc:
        fallback = _flags(True, breakaway=False)
        if getattr(exc, "winerror", None) != _ERROR_ACCESS_DENIED or fallback == flags:
            raise
        proc = popen_fn(command, creationflags=fallback, **kwargs)
        print(
            "run_hidden: warning: Windows Job Object breakaway denied "
            "(WinError 5); detached child remains in the parent job and "
            "may exit when the job closes.",
            file=sys.stderr,
            flush=True,
        )
        return proc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--detach", action="store_true")
    parser.add_argument("--log", help="file for combined stdout and stderr")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("no command given")

    with contextlib.ExitStack() as stack:
        log = stack.enter_context(open(args.log, "ab")) if args.log else None
        if args.detach:
            proc = spawn_detached(command, log)
            print(proc.pid)
            return 0
        run_kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": log if log else None,
            "stderr": subprocess.STDOUT if log else None,
            "check": False,
        }
        if sys.platform == "win32":
            run_kwargs["creationflags"] = _flags(False)
        return subprocess.run(command, **run_kwargs).returncode


if __name__ == "__main__":
    sys.exit(main())
