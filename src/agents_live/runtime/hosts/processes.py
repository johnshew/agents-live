"""Subprocess and detached-process host capabilities."""
from __future__ import annotations

import contextlib
import errno
import ntpath
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from ..values import ChildResult, ProcessRef
from . import system


def pid_exists(pid: int) -> bool:
    if os.name == "nt":
        return system.is_alive(pid, unknown=True)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class RunCancelled(KeyboardInterrupt):
    """Unwind the run after the active child has been stopped."""


@dataclass
class RunCancellation:
    requested: bool = False
    timed_out: bool = False
    cleanup_error: str | None = None

    def check(self) -> None:
        if self.requested:
            raise RunCancelled


_run_cancellation: ContextVar[RunCancellation | None] = ContextVar(
    "run_cancellation", default=None)


def check_run_cancellation() -> None:
    if (scope := _run_cancellation.get()) is not None:
        scope.check()


@contextlib.contextmanager
def _adopt_linux_orphans():
    if not sys.platform.startswith("linux"):
        yield
        return
    import ctypes

    prctl = ctypes.CDLL(None, use_errno=True).prctl
    previous = ctypes.c_int()
    if (prctl(37, ctypes.byref(previous), 0, 0, 0)  # PR_GET_CHILD_SUBREAPER
            or prctl(36, 1, 0, 0, 0)):  # PR_SET_CHILD_SUBREAPER
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    try:
        yield
    finally:
        if prctl(36, previous.value, 0, 0, 0):
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))


@contextlib.contextmanager
def cancellable_run():
    scope = RunCancellation()

    def request(_signum, _frame):
        # Do not raise here: a signal can arrive between spawn and ownership,
        # or during teardown. The runner checks this flag at safe points.
        scope.requested = True

    with contextlib.ExitStack() as stack:
        token = _run_cancellation.set(scope)
        stack.callback(_run_cancellation.reset, token)
        if threading.current_thread() is threading.main_thread():
            signals = [signal.SIGINT, signal.SIGTERM]
            if hasattr(signal, "SIGBREAK"):
                signals.append(signal.SIGBREAK)
            for sig in signals:
                stack.callback(signal.signal, sig, signal.signal(sig, request))
            stack.enter_context(_adopt_linux_orphans())
        yield scope


def within(candidate: str, root: Path | str) -> bool:
    """Whether a command-line argument names something inside *root*."""
    return bool(candidate) and Path(root) in Path(candidate).parents


def process_generation(argv: Sequence[str]) -> str:
    from ...deploy.layout import generation_of

    return next((generation for argument in argv[:2]
                 if (generation := generation_of(argument))), "")


def watchers_on_host(
    *, under: Path | None = None,
) -> list[tuple[int, str, str | None]]:
    """Return running Agents Live watchers as ``(pid, agent, project)``."""
    found: list[tuple[int, str, str | None]] = []
    for pid, command in system.process_command_lines():
        args = system.split_command_line(command)
        invocation = _cli_argv(args)
        if not invocation:
            continue
        if under is not None and not any(
            within(argument, under) for argument in args):
            continue
        name = _watcher_name(invocation[1:])
        if not name:
            continue
        project = next(
            (
                second
                for first, second in zip(args, args[1:])
                if first == "--repo"
            ),
            None,
        )
        found.append((pid, name, project))
    return found


def _cli_argv(argv: Sequence[str]) -> Sequence[str]:
    """Strip a Python launcher without searching inside unrelated commands."""
    if not argv:
        return ()
    command = ntpath.basename(argv[0]).casefold()
    if re.fullmatch(r"pythonw?(?:\d+(?:\.\d+)*)?(?:\.exe)?", command):
        argv = argv[1:]
        if tuple(argv[:2]) == ("-m", "agents_live.cli"):
            return argv[1:]
        if not argv:
            return ()
        command = ntpath.basename(argv[0]).casefold()
    if command in {"agents-live", "agents-live.exe", "cli.py", "activate.py"}:
        return argv
    return ()


def _watcher_name(args: Sequence[str]) -> str | None:
    from .. import artifacts

    route: list[str] = []
    tokens = iter(args)
    for token in tokens:
        if token == "--":
            break
        if token in {"--repo", "--metadata"}:
            next(tokens, None)
        elif token != "--json":
            route.append(token)
    if route[:2] == ["internal", "watch-loop"]:
        route = route[1:]
    if not route or route[0] not in {"watch-loop", "--watch-loop"}:
        return None
    metadata = artifacts.from_argv(args)
    if metadata is not None and metadata.target.startswith("agent:"):
        return metadata.target.removeprefix("agent:") or None
    return route[1] if len(route) > 1 else None


class LocalProcesses:
    def spawn_detached(
        self,
        argv: Sequence[str],
        *,
        role: str,
        key: str = "",
        fingerprint: str = "",
        cwd: str | None = None,
        stdout: IO[bytes] | int | None = None,
        stderr: IO[bytes] | int | None = None,
    ) -> ProcessRef:
        if role == "watcher":
            from .. import watcher
            process = watcher.spawn(argv, cwd=cwd, key=key,
                                    stdout=stdout if stdout is not None else subprocess.DEVNULL)
            return ProcessRef(
                process.pid, process.created_at, Path(argv[0]).name,
                role, key, fingerprint, generation=process_generation(argv))
        process = system.spawn_detached(
            argv,
            cwd=cwd,
            stdout=stdout if stdout is not None else subprocess.DEVNULL,
            stderr=stderr if stderr is not None else subprocess.DEVNULL,
        )
        return ProcessRef(
            process.pid,
            time.time(),
            Path(argv[0]).name,
            role,
            key,
            fingerprint,
            generation=process_generation(argv),
        )

    def alive(self, ref: ProcessRef) -> bool:
        try:
            os.kill(ref.pid, 0)
        except OSError:
            return False
        started = system.process_start_time(ref.pid)
        return started is not None and abs(started - ref.created_at) < 2.0

    def watcher_health(self, ref: ProcessRef) -> str:
        from .. import watcher
        return watcher.health(ref)

    def adopt(
        self, pid: int, *, role: str, key: str = "",
        fingerprint: str = "", image: str = "",
    ) -> ProcessRef:
        return ProcessRef(pid, time.time(), image, role, key, fingerprint)

    def terminate(self, ref: ProcessRef) -> None:
        if not self.alive(ref):
            return
        system.terminate(ref.pid)

    def owned(self, role: str | None = None) -> list[ProcessRef]:
        proc = Path("/proc")
        if not proc.is_dir():
            return []
        found: list[ProcessRef] = []
        for item in proc.iterdir():
            if not item.name.isdigit():
                continue
            try:
                argv = (item / "cmdline").read_bytes().decode(
                    errors="replace").split("\0")
                stat = (item / "stat").read_text(encoding="utf-8").split()
            except OSError:
                continue
            parsed = _markers(argv)
            if parsed is None or (role is not None and parsed["role"] != role):
                continue
            found.append(ProcessRef(
                int(item.name),
                system.process_start_time(int(item.name)) or 0.0,
                Path(argv[0]).name,
                parsed["role"],
                parsed["key"],
                parsed["fingerprint"],
                generation=process_generation(argv),
            ))
        return found


class LocalChildRunner:
    diagnostic_limit = 64 * 1024 * 1024
    completion_limit = 64 * 1024 * 1024

    def run_child(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        input_text: str | None = None,
        timeout: float | None = None,
        use_pty: bool = False,
    ) -> ChildResult:
        scope = _run_cancellation.get()
        check_run_cancellation()
        argv = _shell_processor_argv(argv)
        overflow = system.command_line_overflow(argv)
        if overflow is not None:
            # Reported as a failed child rather than raised, so it travels
            # the path every other launch failure takes. The prompt is the
            # only argument that grows without bound, so it is named.
            prompt = max((str(part) for part in argv), key=len, default="")
            return ChildResult(
                tuple(argv),
                -1,
                "",
                f"prompt too large: the longest argument is {len(prompt)} "
                f"characters, putting this host's command line {overflow} "
                "characters over its limit. Windows caps a command line at "
                "32767 characters and reports the overflow as 'the filename "
                "or extension is too long'. Shorten the definition, the "
                "instructions passed with --prompt, or what the pre-processor "
                "passes through the prompt.",
            )
        terminal = use_pty and os.name != "nt"
        if terminal and scope is None:
            return self._run_pty(
                argv, cwd=cwd, env=env, input_text=input_text, timeout=timeout)
        started = time.monotonic()
        limited = threading.Event()
        capture_failed = threading.Event()
        capture_errors = []
        buffers = [bytearray(), bytearray()]
        byte_counts = [0, 0]
        completion_limit = (min(self.completion_limit, 64 * 1024 * 1024)
                    if (env or {}).get("AGENTS_LIVE_CAPTURE_COMPLETION") == "1" else 0)
        completion_buffer = bytearray()
        completion_limited = threading.Event()
        with contextlib.ExitStack() as launch_streams:
            stdout = stderr = subprocess.PIPE
            if terminal:
                # `script` creates a second session. Attach the terminal
                # directly so the provider stays in the group we can stop.
                import pty

                master, slave = pty.openpty()
                output = launch_streams.enter_context(os.fdopen(master, "rb"))
                launch_streams.callback(os.close, slave)
                stdout = stderr = slave
            process = subprocess.Popen(
                argv, cwd=cwd, env=env,
                stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
                stdout=stdout, stderr=stderr,
                start_new_session=os.name != "nt",
                creationflags=(0x00000004 | (
                    subprocess.CREATE_NEW_PROCESS_GROUP if scope is not None else 0)
                    if os.name == "nt" else 0),
            )
            terminate_child = system.supervise_child(process, verify=scope is not None)
            if terminal:
                launch_streams.pop_all()
                os.close(slave)
        streams = (output if terminal else process.stdout, process.stderr)

        capture_prefix = (env or {}).get("AGENTS_LIVE_CAPTURE_PREFIX")

        def collect(stream, buffer, suffix, index):
            snapshot = None
            prefix_size = self.diagnostic_limit // 2
            tail_size = self.diagnostic_limit - prefix_size - 1
            tail = None
            try:
                if capture_prefix:
                    descriptor = os.open(capture_prefix + suffix, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    snapshot = os.fdopen(descriptor, "wb")
                while True:
                    try:
                        chunk = stream.read1(65536)
                    except OSError as exc:
                        if not (terminal and exc.errno == errno.EIO):
                            raise
                        break  # PTY EOF on Linux.
                    if not chunk:
                        break
                    byte_counts[index] += len(chunk)
                    if index == 0 and completion_limit and not completion_limited.is_set():
                        if len(completion_buffer) + len(chunk) <= completion_limit:
                            completion_buffer.extend(chunk)
                        else:
                            completion_buffer.clear()
                            completion_limited.set()
                    if tail is None and len(buffer) + len(chunk) <= self.diagnostic_limit:
                        buffer.extend(chunk)
                        if snapshot is not None:
                            snapshot.write(chunk)
                            snapshot.flush()
                        continue
                    if tail is None:
                        buffer.extend(chunk)
                        tail = buffer[prefix_size:]
                        del buffer[prefix_size:]
                        limited.set()
                    else:
                        tail.extend(chunk)
                    # Front deletion only advances the bytearray start, so the tail stays linear.
                    del tail[:max(0, len(tail) - tail_size)]
                if tail is not None:
                    buffer.extend(b"\n")
                    buffer.extend(tail)
                if snapshot is not None and tail is not None:
                    snapshot.seek(0)
                    snapshot.write(buffer)
                    snapshot.truncate()
                    snapshot.flush()
            except OSError as exc:
                capture_errors.append(exc)
                capture_failed.set()
            finally:
                stream.close()
                if snapshot is not None:
                    snapshot.close()

        def feed():
            try:
                process.stdin.write(input_text.encode("utf-8"))
                process.stdin.flush()
            except (BrokenPipeError, OSError):
                pass
            finally:
                process.stdin.close()

        workers = [
            threading.Thread(target=collect, args=(stream, buffer, suffix, index), daemon=True)
            for index, (stream, buffer, suffix) in enumerate(zip(
                streams, buffers, (".stdout", ".stderr"))) if stream is not None
        ]
        if input_text is not None:
            workers.append(threading.Thread(target=feed, daemon=True))
        timed_out = False
        try:
            for worker in workers:
                worker.start()
            while process.poll() is None or any(worker.is_alive() for worker in workers):
                timed_out = timeout is not None and time.monotonic() - started >= timeout
                if timed_out or capture_failed.is_set() or (scope is not None and scope.requested):
                    break
                capture_failed.wait(0.02)
        except KeyboardInterrupt:
            if scope is None:
                raise
            scope.requested = True
        finally:
            cleanup_started = time.monotonic()
            if scope is not None:
                scope.timed_out |= timed_out
            try:
                terminate_child()
                process.wait(timeout=3)
            except (OSError, subprocess.TimeoutExpired) as exc:
                if scope is not None:
                    scope.cleanup_error = str(exc)
                raise RuntimeError(f"child process teardown failed: {exc}") from exc
        cleanup_deadline = time.monotonic() + 2
        for worker in workers:
            worker.join(timeout=max(0, cleanup_deadline - time.monotonic()))
        check_run_cancellation()
        if any(worker.is_alive() for worker in workers):
            raise RuntimeError("child stream cleanup did not complete")
        if capture_errors:
            raise RuntimeError("child diagnostic capture failed") from capture_errors[0]
        cleanup_s = time.monotonic() - cleanup_started if timed_out else 0.0
        return ChildResult(
            tuple(argv), process.returncode,
            _text(bytes(buffers[0])), _text(bytes(buffers[1])), timed_out,
            limited.is_set(), cleanup_s, *byte_counts, self.diagnostic_limit,
            _text(bytes(completion_buffer)) if completion_limit and not completion_limited.is_set() else None,
            completion_limited.is_set(), completion_limit,
        )

    def _run_pty(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None,
        env: dict[str, str] | None,
        input_text: str | None,
        timeout: float | None,
    ) -> ChildResult:
        from dataclasses import replace

        result = self.run_child(
            ["script", "-qec", shlex.join(argv), os.devnull],
            cwd=cwd, env=env, input_text=input_text, timeout=timeout)
        return replace(result, argv=tuple(argv), stdout=result.stdout.replace("\r", ""))


def _text(value: bytes | str | None) -> str:
    if value is None:
        return ""
    text = value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _shell_processor_argv(argv: Sequence[str]) -> tuple[str, ...]:
    invocation = tuple(argv)
    if len(invocation) != 1 or Path(invocation[0]).suffix.lower() != ".sh":
        return invocation
    if os.name == "nt":
        return ("sh", invocation[0])
    if not os.access(invocation[0], os.X_OK):
        raise ValueError(f"shell processor is not executable: {invocation[0]}")
    return invocation


def _markers(argv: Sequence[str]) -> dict[str, str] | None:
    from .. import artifacts
    argv = _cli_argv(argv)
    metadata = artifacts.from_argv(argv)
    if metadata is None or _watcher_name(argv[1:]) is None:
        return None
    return {
        "role": "watcher",
        "key": metadata.id,
        "fingerprint": artifacts.PREFIX + metadata.id + ":supervised",
    }
