#!/usr/bin/env python3
"""Unit tests for tools/run_hidden.py."""

from __future__ import annotations

import contextlib
import io
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import run_hidden as rh  # noqa: E402

DETACHED_PROCESS = 0x00000008


class RunHiddenTests(unittest.TestCase):
    def test_flags_win32_never_sets_detached_process(self) -> None:
        with mock.patch.object(rh.sys, "platform", "win32"):
            fg = rh._flags(False)
            bg = rh._flags(True)
            bg_no_breakaway = rh._flags(True, breakaway=False)

        self.assertEqual(fg, rh._CREATE_NO_WINDOW)
        self.assertEqual(
            bg,
            rh._CREATE_NO_WINDOW
            | rh._CREATE_NEW_PROCESS_GROUP
            | rh._CREATE_BREAKAWAY_FROM_JOB,
        )
        self.assertEqual(
            bg_no_breakaway,
            rh._CREATE_NO_WINDOW | rh._CREATE_NEW_PROCESS_GROUP,
        )
        for value in (fg, bg, bg_no_breakaway):
            self.assertEqual(value & DETACHED_PROCESS, 0)

    def test_flags_posix_returns_zero(self) -> None:
        with mock.patch.object(rh.sys, "platform", "linux"):
            self.assertEqual(rh._flags(False), 0)
            self.assertEqual(rh._flags(True), 0)

    def test_spawn_detached_win32_winerror5_fallback(self) -> None:
        seen_flags: list[int] = []
        fake_proc = mock.Mock(pid=43210)

        def fake_popen(cmd, **kwargs):
            seen_flags.append(int(kwargs["creationflags"]))
            if len(seen_flags) == 1:
                exc = OSError("Access is denied")
                exc.winerror = 5  # type: ignore[attr-defined]
                raise exc
            return fake_proc

        stderr = io.StringIO()
        with (
            mock.patch.object(rh.sys, "platform", "win32"),
            contextlib.redirect_stderr(stderr),
        ):
            proc = rh.spawn_detached(["python", "-V"], popen_fn=fake_popen)

        self.assertIs(proc, fake_proc)
        self.assertEqual(
            seen_flags,
            [
                rh._CREATE_NO_WINDOW
                | rh._CREATE_NEW_PROCESS_GROUP
                | rh._CREATE_BREAKAWAY_FROM_JOB,
                rh._CREATE_NO_WINDOW | rh._CREATE_NEW_PROCESS_GROUP,
            ],
        )
        self.assertIn("WinError 5", stderr.getvalue())

    def test_spawn_detached_win32_other_oserror_does_not_retry(self) -> None:
        calls = 0

        def fake_popen(cmd, **kwargs):
            nonlocal calls
            calls += 1
            exc = OSError("Not found")
            exc.winerror = 2  # type: ignore[attr-defined]
            raise exc

        with mock.patch.object(rh.sys, "platform", "win32"):
            with self.assertRaises(OSError):
                rh.spawn_detached(["missing"], popen_fn=fake_popen)
        self.assertEqual(calls, 1)

    def test_spawn_detached_posix_uses_start_new_session(self) -> None:
        captured: dict[str, object] = {}
        fake_proc = mock.Mock(pid=9999)

        def fake_popen(cmd, **kwargs):
            captured.update(kwargs)
            return fake_proc

        with mock.patch.object(rh.sys, "platform", "linux"):
            proc = rh.spawn_detached(["echo", "hi"], popen_fn=fake_popen)

        self.assertIs(proc, fake_proc)
        self.assertTrue(captured.get("start_new_session"))
        self.assertNotIn("creationflags", captured)

    def test_main_detach_prints_pid(self) -> None:
        fake_proc = mock.Mock(pid=12345)
        stdout = io.StringIO()
        with (
            mock.patch.object(rh, "spawn_detached", return_value=fake_proc) as spawn,
            contextlib.redirect_stdout(stdout),
        ):
            rc = rh.main(["--detach", "--", "python", "-c", "pass"])
        self.assertEqual(rc, 0)
        self.assertEqual(stdout.getvalue().strip(), "12345")
        spawn.assert_called_once()
        self.assertEqual(spawn.call_args[0][0], ["python", "-c", "pass"])

    def test_main_foreground_relays_exit_code(self) -> None:
        fake_res = subprocess.CompletedProcess(["cmd"], 7)
        with (
            mock.patch.object(rh.sys, "platform", "win32"),
            mock.patch.object(rh.subprocess, "run", return_value=fake_res) as run_mock,
        ):
            rc = rh.main(["--", "cmd", "/c", "exit 7"])
        self.assertEqual(rc, 7)
        self.assertEqual(run_mock.call_args.kwargs["creationflags"], rh._CREATE_NO_WINDOW)


if __name__ == "__main__":
    unittest.main()
