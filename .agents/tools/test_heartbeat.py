"""Unit tests for heartbeat.py."""

from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

import heartbeat


def _completed(
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=["cmd"],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


class HeartbeatTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state = self.root / ".local" / "heartbeat-state.json"
        self.t0 = datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_nominal_pass_is_silent_exits_zero_and_writes_tick(self) -> None:
        buf = io.StringIO()
        cfg = heartbeat.HeartbeatConfig(state=self.state, repo_root=self.root)
        code = heartbeat.run_heartbeat(cfg, now_fn=lambda: self.t0, out=buf)
        self.assertEqual(code, 0)
        self.assertEqual(buf.getvalue(), "")
        saved = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(saved["last_tick_utc"], "2026-12-06T12:00:00Z")

    def test_duplicate_instance_exits_zero_with_duplicate_line_and_skips_sleep(self) -> None:
        buf = io.StringIO()
        slept: list[float] = []
        cfg = heartbeat.HeartbeatConfig(state=self.state, repo_root=self.root)
        lock_path = self.state.with_suffix(".lock")
        with heartbeat.exclusive_file_lock(lock_path):
            code = heartbeat.run_heartbeat(
                cfg,
                now_fn=lambda: self.t0,
                sleep_seconds=900,
                sleep_fn=slept.append,
                out=buf,
            )
        self.assertEqual(code, 0)
        self.assertIn("HEARTBEAT-DUPLICATE", buf.getvalue())
        self.assertEqual(slept, [])
        self.assertFalse(self.state.exists())

    def test_lock_is_held_during_sleep(self) -> None:
        buf = io.StringIO()
        lock_path = self.state.with_suffix(".lock")
        duplicate_seen: list[bool] = []

        def sleep_probe(seconds: float) -> None:
            self.assertEqual(seconds, 900)
            dup_buf = io.StringIO()
            dup_code = heartbeat.run_heartbeat(
                heartbeat.HeartbeatConfig(state=self.state, repo_root=self.root),
                now_fn=lambda: self.t0,
                out=dup_buf,
            )
            self.assertEqual(dup_code, 0)
            duplicate_seen.append("HEARTBEAT-DUPLICATE" in dup_buf.getvalue())

        code = heartbeat.main(
            ["--state", str(self.state), "--sleep", "900"],
            now_fn=lambda: self.t0,
            sleep_fn=sleep_probe,
            out=buf,
        )
        self.assertEqual(code, 0)
        self.assertEqual(duplicate_seen, [True])
        self.assertTrue(lock_path.exists())

    def test_non_contention_lock_os_error_exits_two(self) -> None:
        import errno
        from unittest import mock

        buf = io.StringIO()
        cfg = heartbeat.HeartbeatConfig(state=self.state, repo_root=self.root)
        with mock.patch.object(
            heartbeat,
            "exclusive_file_lock",
            side_effect=OSError(errno.ENOSPC, "No space left on device"),
        ):
            code = heartbeat.run_heartbeat(cfg, now_fn=lambda: self.t0, out=buf)
        self.assertEqual(code, 2)
        self.assertIn("ERROR heartbeat lock:", buf.getvalue())

    def test_split_command_strips_windows_quotes(self) -> None:
        tokens = heartbeat._split_command(
            'python "scripts/my check.py" --msg \'hello world\' --plain',
            posix=False,
        )
        self.assertEqual(
            tokens,
            ("python", "scripts/my check.py", "--msg", "hello world", "--plain"),
        )

    def test_gap_seconds_emits_heartbeat_gap_only_when_exceeded(self) -> None:
        self.state.parent.mkdir(parents=True, exist_ok=True)
        self.state.write_text(
            json.dumps({"last_tick_utc": "2026-12-06T11:00:00Z"}), encoding="utf-8"
        )
        # Within gap (600s <= 900s) -> silent
        buf = io.StringIO()
        code = heartbeat.main(
            ["--state", str(self.state), "--gap-seconds", "900"],
            now_fn=lambda: datetime(2026, 12, 6, 11, 10, 0, tzinfo=UTC),
            out=buf,
        )
        self.assertEqual(code, 0)
        self.assertEqual(buf.getvalue(), "")

        # Exceeds gap (1800s > 900s) -> HEARTBEAT-GAP
        buf = io.StringIO()
        code = heartbeat.main(
            ["--state", str(self.state), "--gap-seconds", "900"],
            now_fn=lambda: datetime(2026, 12, 6, 11, 40, 0, tzinfo=UTC),
            out=buf,
        )
        self.assertEqual(code, 1)
        self.assertIn("HEARTBEAT-GAP elapsed=1800s limit=900s", buf.getvalue())

    def test_future_clock_skew_flagged_in_watchdog_and_jobs(self) -> None:
        # Small skew (-10s) is tolerated
        self.state.parent.mkdir(parents=True, exist_ok=True)
        self.state.write_text(
            json.dumps({"last_tick_utc": "2026-12-06T12:00:10Z"}), encoding="utf-8"
        )
        buf = io.StringIO()
        self.assertEqual(heartbeat.check_watchdog(self.state, 600, now=self.t0, out=buf), 0)

        # Future skew > 60s -> STALE heartbeat
        self.state.write_text(
            json.dumps({"last_tick_utc": "2026-12-06T12:05:00Z"}), encoding="utf-8"
        )
        buf = io.StringIO()
        code = heartbeat.check_watchdog(self.state, 600, now=self.t0, out=buf)
        self.assertEqual(code, 1)
        self.assertIn("STALE heartbeat: clock skew", buf.getvalue())

        # Job timestamp > 60s in the future -> JOB_STALE clock skew
        future_job = self.root / "future.json"
        future_job.write_text(
            json.dumps({"status": "ok", "last_success_utc": "2026-12-06T12:05:00Z"}),
            encoding="utf-8",
        )
        buf = io.StringIO()
        cfg = heartbeat.HeartbeatConfig(
            state=self.state,
            repo_root=self.root,
            jobs=(heartbeat.JobSpec("future-job", future_job, max_age_seconds=600),),
        )
        code = heartbeat.run_heartbeat(cfg, now_fn=lambda: self.t0, out=buf)
        self.assertEqual(code, 1)
        self.assertIn("JOB_STALE future-job: clock skew", buf.getvalue())

    def test_save_state_retries_transient_permission_error(self) -> None:
        from unittest import mock

        real_replace = Path.replace
        calls = {"count": 0}
        sleeps: list[float] = []

        def flaky_replace(self_path: Path, target: Path) -> Path:
            calls["count"] += 1
            if calls["count"] < 3:
                raise PermissionError("file in use by watchdog")
            return real_replace(self_path, target)

        with mock.patch.object(Path, "replace", flaky_replace):
            heartbeat.save_state(self.state, {"last_tick_utc": "2026-12-06T12:00:00Z"}, sleep_fn=sleeps.append)

        self.assertEqual(calls["count"], 3)
        self.assertEqual(len(sleeps), 2)
        saved = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(saved["last_tick_utc"], "2026-12-06T12:00:00Z")

    def test_no_tick_preserves_existing_last_tick_utc(self) -> None:
        self.state.parent.mkdir(parents=True, exist_ok=True)
        self.state.write_text(
            json.dumps({"last_tick_utc": "2026-12-06T10:00:00Z"}), encoding="utf-8"
        )
        buf = io.StringIO()
        code = heartbeat.main(
            ["--state", str(self.state), "--no-tick"],
            now_fn=lambda: self.t0,
            out=buf,
        )
        self.assertEqual(code, 0)
        saved = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(saved["last_tick_utc"], "2026-12-06T10:00:00Z")

    def test_no_tick_leaves_state_file_and_dedup_watermarks_untouched(self) -> None:
        marker = self.root / "worker.done"
        marker.write_text("ok", encoding="utf-8")

        # When state file does not exist yet, --no-tick does not create it.
        buf = io.StringIO()
        code = heartbeat.main(
            [
                "--state",
                str(self.state),
                "--repo-root",
                str(self.root),
                "--marker",
                str(marker),
                "--no-tick",
            ],
            now_fn=lambda: self.t0,
            out=buf,
        )
        self.assertEqual(code, 1)
        self.assertIn("MARKER worker.done", buf.getvalue())
        self.assertFalse(self.state.exists())

        # When state file already exists, --no-tick leaves bytes and watermarks untouched.
        self.state.parent.mkdir(parents=True, exist_ok=True)
        initial_text = json.dumps(
            {
                "last_tick_utc": "2026-12-06T10:00:00Z",
                "reported_findings": {},
                "consecutive_errors": {},
            }
        )
        self.state.write_text(initial_text, encoding="utf-8")

        buf = io.StringIO()
        code = heartbeat.main(
            [
                "--state",
                str(self.state),
                "--repo-root",
                str(self.root),
                "--marker",
                str(marker),
                "--no-tick",
            ],
            now_fn=lambda: self.t0,
            out=buf,
        )
        self.assertEqual(code, 1)
        self.assertIn("MARKER worker.done", buf.getvalue())
        self.assertEqual(self.state.read_text(encoding="utf-8"), initial_text)

        # Primary loop pass immediately after still sees the finding (not quieted).
        buf = io.StringIO()
        code = heartbeat.main(
            [
                "--state",
                str(self.state),
                "--repo-root",
                str(self.root),
                "--marker",
                str(marker),
            ],
            now_fn=lambda: self.t0 + timedelta(seconds=30),
            out=buf,
        )
        self.assertEqual(code, 1)
        self.assertIn("MARKER worker.done", buf.getvalue())

    def test_board_check_nominal_finding_and_error(self) -> None:
        fake_script = self.root / "board_watch.py"
        fake_script.write_text("# stub\n", encoding="utf-8")
        cfg = heartbeat.HeartbeatConfig(
            state=self.state,
            repo_root=self.root,
            board=heartbeat.BoardConfig(
                enabled=True,
                script=fake_script,
                repo="owner/repo",
                issue=419,
                sessions=("s-12345678",),
                only_to=("cos",),
            ),
        )

        # Nominal (exit 0)
        buf = io.StringIO()
        captured_cmds: list[list[str]] = []

        def ok_runner(cmd, **_kwargs):
            captured_cmds.append(list(cmd))
            return _completed(0, "")

        code = heartbeat.run_heartbeat(cfg, now_fn=lambda: self.t0, runner=ok_runner, out=buf)
        self.assertEqual(code, 0)
        self.assertEqual(buf.getvalue(), "")
        self.assertIn("--once", captured_cmds[0])
        self.assertIn("--session", captured_cmds[0])
        self.assertIn("--only-to", captured_cmds[0])

        # Finding (exit 1)
        buf = io.StringIO()
        code = heartbeat.run_heartbeat(
            cfg,
            now_fn=lambda: self.t0 + timedelta(minutes=1),
            runner=lambda *_a, **_kw: _completed(
                1, "BOARD 999 2026-12-06T12:01:00Z [coach] STATUS ok\n"
            ),
            out=buf,
        )
        self.assertEqual(code, 1)
        self.assertIn("BOARD 999", buf.getvalue())

        # Error (exit 2)
        buf = io.StringIO()
        code = heartbeat.run_heartbeat(
            cfg,
            now_fn=lambda: self.t0 + timedelta(minutes=2),
            runner=lambda *_a, **_kw: _completed(2, "ERROR board_watch: GitHub HTTP 502\n"),
            out=buf,
        )
        self.assertEqual(code, 2)
        self.assertIn("ERROR board:", buf.getvalue())

    def test_markers_reported_once_and_re_reported_on_update_or_recreate(self) -> None:
        markers_dir = self.root / "markers"
        markers_dir.mkdir()
        (markers_dir / ".hidden").write_text("ignore", encoding="utf-8")
        (markers_dir / "temp.tmp").write_text("ignore", encoding="utf-8")
        m1 = markers_dir / "worker-a.done"
        m1.write_text("secret token should never be printed", encoding="utf-8")

        explicit = self.root / "explicit.done"
        explicit.write_text("done", encoding="utf-8")

        cfg = heartbeat.HeartbeatConfig(
            state=self.state,
            repo_root=self.root,
            markers=heartbeat.MarkersConfig(
                dirs=(markers_dir,),
                files=(explicit,),
                glob="*.done",
            ),
        )

        # First pass reports both markers without leaking file content.
        buf = io.StringIO()
        code = heartbeat.run_heartbeat(cfg, now_fn=lambda: self.t0, out=buf)
        self.assertEqual(code, 1)
        output = buf.getvalue()
        self.assertIn("MARKER markers/worker-a.done", output)
        self.assertIn("MARKER explicit.done", output)
        self.assertNotIn("secret token", output)
        self.assertNotIn(".hidden", output)
        self.assertNotIn("temp.tmp", output)

        # Second pass is silent (deduplicated).
        buf = io.StringIO()
        code = heartbeat.run_heartbeat(
            cfg, now_fn=lambda: self.t0 + timedelta(minutes=1), out=buf
        )
        self.assertEqual(code, 0)
        self.assertEqual(buf.getvalue(), "")

        # Updating marker content/size re-triggers once.
        m1.write_text("updated content for new run", encoding="utf-8")
        buf = io.StringIO()
        code = heartbeat.run_heartbeat(
            cfg, now_fn=lambda: self.t0 + timedelta(minutes=2), out=buf
        )
        self.assertEqual(code, 1)
        self.assertIn("MARKER markers/worker-a.done", buf.getvalue())
        self.assertNotIn("explicit.done", buf.getvalue())

        # Removing explicit marker clears it from seen_markers; recreating reports again.
        explicit.unlink()
        buf = io.StringIO()
        code = heartbeat.run_heartbeat(
            cfg, now_fn=lambda: self.t0 + timedelta(minutes=3), out=buf
        )
        self.assertEqual(code, 0)

        explicit.write_text("done", encoding="utf-8")
        buf = io.StringIO()
        code = heartbeat.run_heartbeat(
            cfg, now_fn=lambda: self.t0 + timedelta(minutes=4), out=buf
        )
        self.assertEqual(code, 1)
        self.assertIn("MARKER explicit.done", buf.getvalue())

    def test_pack_drift_change_only_deduplication_and_error(self) -> None:
        manifest = self.root / ".agents" / "common" / "UPSTREAM.json"
        cfg = heartbeat.HeartbeatConfig(
            state=self.state,
            repo_root=self.root,
            pack_drift=heartbeat.PackDriftConfig(manifest=manifest, repo_root=self.root),
        )

        # First drift pass reports MODIFIED and UPSTREAM_AHEAD.
        drift_msgs = [
            "MODIFIED .agents/common/board.md (common/board.md)",
            "UPSTREAM_AHEAD johnshew/agent-standards@main: local=11112222 remote=99998888",
        ]
        buf = io.StringIO()
        code = heartbeat.run_heartbeat(
            cfg,
            now_fn=lambda: self.t0,
            sync_checker=lambda *_a, **_kw: (1, drift_msgs),
            out=buf,
        )
        self.assertEqual(code, 1)
        self.assertIn("PACK_DRIFT MODIFIED", buf.getvalue())
        self.assertIn("PACK_DRIFT UPSTREAM_AHEAD", buf.getvalue())

        # Identical drift on next tick is suppressed (change-only).
        buf = io.StringIO()
        code = heartbeat.run_heartbeat(
            cfg,
            now_fn=lambda: self.t0 + timedelta(minutes=1),
            sync_checker=lambda *_a, **_kw: (1, drift_msgs),
            out=buf,
        )
        self.assertEqual(code, 0)
        self.assertEqual(buf.getvalue(), "")

        # New MISSING item is reported while already-reported items stay quiet.
        buf = io.StringIO()
        code = heartbeat.run_heartbeat(
            cfg,
            now_fn=lambda: self.t0 + timedelta(minutes=2),
            sync_checker=lambda *_a, **_kw: (
                1,
                drift_msgs + ["MISSING .agents/common/decisions.md (common/decisions.md)"],
            ),
            out=buf,
        )
        self.assertEqual(code, 1)
        self.assertIn("PACK_DRIFT MISSING", buf.getvalue())
        self.assertNotIn("MODIFIED", buf.getvalue())

        # Once drift clears, state resets so a future recurrence reports again.
        buf = io.StringIO()
        code = heartbeat.run_heartbeat(
            cfg,
            now_fn=lambda: self.t0 + timedelta(minutes=3),
            sync_checker=lambda *_a, **_kw: (0, []),
            out=buf,
        )
        self.assertEqual(code, 0)

        buf = io.StringIO()
        code = heartbeat.run_heartbeat(
            cfg,
            now_fn=lambda: self.t0 + timedelta(minutes=4),
            sync_checker=lambda *_a, **_kw: (1, [drift_msgs[0]]),
            out=buf,
        )
        self.assertEqual(code, 1)
        self.assertIn("PACK_DRIFT MODIFIED", buf.getvalue())

        # sync_common error (exit 2) yields ERROR + exit 2.
        buf = io.StringIO()
        code = heartbeat.run_heartbeat(
            cfg,
            now_fn=lambda: self.t0 + timedelta(minutes=5),
            sync_checker=lambda *_a, **_kw: (2, ["Failed to query upstream"]),
            out=buf,
        )
        self.assertEqual(code, 2)
        self.assertIn("ERROR pack_drift:", buf.getvalue())

    def test_scheduled_jobs_fresh_stale_missing_failing_mtime_and_dedupe(self) -> None:
        fresh_json = self.root / "fresh.json"
        fresh_json.write_text(
            json.dumps({"status": "ok", "last_success_utc": "2026-12-06T11:55:00Z"}),
            encoding="utf-8",
        )
        stale_json = self.root / "stale.json"
        stale_json.write_text(
            json.dumps({"status": "success", "last_success_utc": "2026-12-06T10:00:00Z"}),
            encoding="utf-8",
        )
        fail_json = self.root / "fail.json"
        fail_json.write_text(
            json.dumps({"status": "failed", "last_success_utc": "2026-12-06T11:59:00Z"}),
            encoding="utf-8",
        )
        missing_file = self.root / "missing.json"
        mtime_file = self.root / "touch.stamp"
        mtime_file.write_text("ok\n", encoding="utf-8")
        old_ts = (self.t0 - timedelta(seconds=900)).timestamp()
        os.utime(mtime_file, (old_ts, old_ts))

        cfg = heartbeat.HeartbeatConfig(
            state=self.state,
            repo_root=self.root,
            jobs=(
                heartbeat.JobSpec("fresh-job", fresh_json, max_age_seconds=600),
                heartbeat.JobSpec("stale-job", stale_json, max_age_seconds=600),
                heartbeat.JobSpec("fail-job", fail_json, max_age_seconds=600),
                heartbeat.JobSpec("missing-job", missing_file, max_age_seconds=600),
                heartbeat.JobSpec("mtime-job", mtime_file, max_age_seconds=600),
            ),
        )

        buf = io.StringIO()
        code = heartbeat.run_heartbeat(cfg, now_fn=lambda: self.t0, out=buf)
        self.assertEqual(code, 1)
        out = buf.getvalue()
        self.assertNotIn("fresh-job", out)
        self.assertIn("JOB_STALE stale-job:", out)
        self.assertIn("JOB_FAIL fail-job: status=failed", out)
        self.assertIn("JOB_MISSING missing-job:", out)
        self.assertIn("JOB_STALE mtime-job:", out)

        # Next tick with unchanged failures is deduplicated (silent).
        buf = io.StringIO()
        code = heartbeat.run_heartbeat(
            cfg, now_fn=lambda: self.t0 + timedelta(seconds=60), out=buf
        )
        self.assertEqual(code, 0)
        self.assertEqual(buf.getvalue(), "")

        # Recovery clears state; subsequent failure reports again.
        stale_json.write_text(
            json.dumps({"status": "ok", "last_success_utc": "2026-12-06T12:01:30Z"}),
            encoding="utf-8",
        )
        buf = io.StringIO()
        code = heartbeat.run_heartbeat(
            cfg, now_fn=lambda: self.t0 + timedelta(seconds=120), out=buf
        )
        self.assertEqual(code, 0)

        stale_json.write_text(
            json.dumps({"status": "ok", "last_success_utc": "2026-12-06T11:00:00Z"}),
            encoding="utf-8",
        )
        buf = io.StringIO()
        code = heartbeat.run_heartbeat(
            cfg, now_fn=lambda: self.t0 + timedelta(seconds=180), out=buf
        )
        self.assertEqual(code, 1)
        self.assertIn("JOB_STALE stale-job:", buf.getvalue())

    def test_local_hooks_summary_default_opt_in_content_free_and_no_stderr_leak(self) -> None:
        # Default (content_free=False): emits summary only, never relays stdout or stderr.
        summary_cfg = heartbeat.HeartbeatConfig(
            state=self.state,
            repo_root=self.root,
            hooks=(heartbeat.HookSpec("local-audit", ("python", "check.py")),),
        )
        buf = io.StringIO()
        code = heartbeat.run_heartbeat(
            summary_cfg,
            now_fn=lambda: self.t0,
            runner=lambda *_a, **_kw: _completed(0, ""),
            out=buf,
        )
        self.assertEqual(code, 0)
        self.assertEqual(buf.getvalue(), "")

        buf = io.StringIO()
        code = heartbeat.run_heartbeat(
            summary_cfg,
            now_fn=lambda: self.t0 + timedelta(minutes=1),
            runner=lambda *_a, **_kw: _completed(
                1, "PRIVATE_PAYLOAD line1\nPRIVATE_PAYLOAD line2\n"
            ),
            out=buf,
        )
        self.assertEqual(code, 1)
        self.assertIn("HOOK local-audit: exit=1 lines=2", buf.getvalue())
        self.assertNotIn("PRIVATE_PAYLOAD", buf.getvalue())

        # Exit >= 2: emits only hook name and exit code, never raw stderr tail.
        buf = io.StringIO()
        code = heartbeat.run_heartbeat(
            summary_cfg,
            now_fn=lambda: self.t0 + timedelta(minutes=2),
            runner=lambda *_a, **_kw: _completed(2, "", "SECRET_STDERR_DETAIL"),
            out=buf,
        )
        self.assertEqual(code, 2)
        self.assertIn("ERROR hook:local-audit: hook local-audit exited 2", buf.getvalue())
        self.assertNotIn("SECRET_STDERR_DETAIL", buf.getvalue())

        # Opt-in (content_free=True): relays sanitized stdout lines.
        optin_cfg = heartbeat.HeartbeatConfig(
            state=self.state,
            repo_root=self.root,
            hooks=(
                heartbeat.HookSpec(
                    "optin-audit", ("python", "check.py"), content_free=True
                ),
            ),
        )
        buf = io.StringIO()
        code = heartbeat.run_heartbeat(
            optin_cfg,
            now_fn=lambda: self.t0 + timedelta(minutes=3),
            runner=lambda *_a, **_kw: _completed(
                1, "DRIFT C:\\Users\\dev\\secret\\file.txt changed\n"
            ),
            out=buf,
        )
        self.assertEqual(code, 1)
        self.assertIn("DRIFT [path] changed", buf.getvalue())
        self.assertNotIn("C:\\Users", buf.getvalue())

        # Timeout -> ERROR + exit 2.
        def _timeout(*_a, **_kw):
            raise subprocess.TimeoutExpired(cmd=["python"], timeout=30)

        buf = io.StringIO()
        code = heartbeat.run_heartbeat(
            optin_cfg,
            now_fn=lambda: self.t0 + timedelta(minutes=4),
            runner=_timeout,
            out=buf,
        )
        self.assertEqual(code, 2)
        self.assertIn("timed out", buf.getvalue())

    def test_error_threshold_delays_transient_errors(self) -> None:
        cfg = heartbeat.HeartbeatConfig(
            state=self.state,
            repo_root=self.root,
            hooks=(heartbeat.HookSpec("flaky", ("python", "check.py")),),
            error_threshold=2,
        )

        # First failure suppressed (below threshold 2).
        buf = io.StringIO()
        code = heartbeat.run_heartbeat(
            cfg,
            now_fn=lambda: self.t0,
            runner=lambda *_a, **_kw: _completed(2, "", "transient"),
            out=buf,
        )
        self.assertEqual(code, 0)
        self.assertEqual(buf.getvalue(), "")

        # Second consecutive failure hits threshold -> ERROR + exit 2.
        buf = io.StringIO()
        code = heartbeat.run_heartbeat(
            cfg,
            now_fn=lambda: self.t0 + timedelta(minutes=1),
            runner=lambda *_a, **_kw: _completed(2, "", "transient"),
            out=buf,
        )
        self.assertEqual(code, 2)
        self.assertIn("ERROR hook:flaky: hook flaky exited 2", buf.getvalue())

    def test_non_utf8_state_file_handled_in_watchdog_and_heartbeat(self) -> None:
        self.state.parent.mkdir(parents=True, exist_ok=True)
        self.state.write_bytes(b"\xff\xfe\x00\x80invalid")

        # Watchdog emits one clean STALE line and exits 1 (no traceback).
        buf = io.StringIO()
        code = heartbeat.check_watchdog(self.state, 600, now=self.t0, out=buf)
        self.assertEqual(code, 1)
        self.assertIn("STALE heartbeat: state unreadable", buf.getvalue())

        # Heartbeat recovers cleanly and writes a valid JSON state file.
        buf = io.StringIO()
        cfg = heartbeat.HeartbeatConfig(state=self.state, repo_root=self.root)
        code = heartbeat.run_heartbeat(cfg, now_fn=lambda: self.t0, out=buf)
        self.assertEqual(code, 0)
        saved = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(saved["last_tick_utc"], "2026-12-06T12:00:00Z")

    def test_top_level_exception_maps_to_exit_two_without_traceback(self) -> None:
        from unittest import mock

        buf = io.StringIO()
        with mock.patch.object(
            heartbeat, "run_heartbeat", side_effect=RuntimeError("C:\\secret\\path boom")
        ):
            code = heartbeat.main(["--state", str(self.state)], out=buf)
        self.assertEqual(code, 2)
        self.assertEqual(buf.getvalue().strip(), "ERROR heartbeat: RuntimeError")

    def test_sanitize_line_scrubs_emails_and_cross_platform_paths(self) -> None:
        raw = (
            "owner alice.smith@example.com edited "
            "C:\\Program Files\\My App\\file.txt and "
            "C:\\Users\\Alice\\My Big Project\\notes.md and "
            "\"D:\\Work Docs\\notes.md\" and "
            "/root/.ssh/id_rsa and /d/agent-standards/tools/heartbeat.py"
        )
        cleaned = heartbeat.sanitize_line(raw, limit=300)
        self.assertNotIn("alice.smith@example.com", cleaned)
        self.assertNotIn("Program Files", cleaned)
        self.assertNotIn("My Big Project", cleaned)
        self.assertNotIn("Work Docs", cleaned)
        self.assertNotIn("/root/", cleaned)
        self.assertNotIn("/d/agent-standards", cleaned)
        self.assertIn("[email]", cleaned)
        self.assertIn("[path]", cleaned)
        # Trailing prose after a path is preserved.
        prose = heartbeat.sanitize_line(
            "C:\\Users\\Alice\\My  Two  Spaces\\file.txt failed with code 1",
            limit=300,
        )
        self.assertEqual(prose, "[path] failed with code 1")

    def test_repeat_interval_applies_uniformly_across_checks(self) -> None:
        marker = self.root / "w1.done"
        marker.write_text("ok", encoding="utf-8")
        missing_job = self.root / "missing.json"
        cfg = heartbeat.HeartbeatConfig(
            state=self.state,
            repo_root=self.root,
            markers=heartbeat.MarkersConfig(files=(marker,)),
            pack_drift=heartbeat.PackDriftConfig(
                manifest=self.root / "UPSTREAM.json", repo_root=self.root
            ),
            jobs=(heartbeat.JobSpec("nightly", missing_job, max_age_seconds=300),),
            hooks=(heartbeat.HookSpec("h1", ("python", "h.py")),),
            repeat_interval=1800,
        )

        # t0: all 4 findings emit immediately.
        buf = io.StringIO()
        code = heartbeat.run_heartbeat(
            cfg,
            now_fn=lambda: self.t0,
            sync_checker=lambda *_a, **_kw: (1, ["MODIFIED a.md (a.md)"]),
            runner=lambda *_a, **_kw: _completed(1, "warn\n"),
            out=buf,
        )
        self.assertEqual(code, 1)
        out = buf.getvalue()
        self.assertIn("MARKER w1.done", out)
        self.assertIn("PACK_DRIFT MODIFIED", out)
        self.assertIn("JOB_MISSING nightly", out)
        self.assertIn("HOOK h1: exit=1 lines=1", out)

        # t0 + 1799s: all 4 suppressed (silent, exit 0).
        buf = io.StringIO()
        code = heartbeat.run_heartbeat(
            cfg,
            now_fn=lambda: self.t0 + timedelta(seconds=1799),
            sync_checker=lambda *_a, **_kw: (1, ["MODIFIED a.md (a.md)"]),
            runner=lambda *_a, **_kw: _completed(1, "warn\n"),
            out=buf,
        )
        self.assertEqual(code, 0)
        self.assertEqual(buf.getvalue(), "")

        # t0 + 1800s: repeat interval reached -> all 4 re-emit once.
        buf = io.StringIO()
        code = heartbeat.run_heartbeat(
            cfg,
            now_fn=lambda: self.t0 + timedelta(seconds=1800),
            sync_checker=lambda *_a, **_kw: (1, ["MODIFIED a.md (a.md)"]),
            runner=lambda *_a, **_kw: _completed(1, "warn\n"),
            out=buf,
        )
        self.assertEqual(code, 1)
        out = buf.getvalue()
        self.assertIn("MARKER w1.done", out)
        self.assertIn("PACK_DRIFT MODIFIED", out)
        self.assertIn("JOB_MISSING nightly", out)
        self.assertIn("HOOK h1: exit=1 lines=1", out)

    def test_cli_job_and_hook_parsing(self) -> None:
        job_path = self.root / "status.json"
        job_path.write_text(
            json.dumps({"status": "ok", "last_success_utc": "2026-12-06T11:59:00Z"}),
            encoding="utf-8",
        )
        buf = io.StringIO()
        code = heartbeat.main(
            [
                "--state",
                str(self.state),
                "--repo-root",
                str(self.root),
                "--job",
                "daily=status.json:300",
                "--hook",
                "python check.py --flag",
                "--hook-content-free",
            ],
            now_fn=lambda: self.t0,
            runner=lambda *_a, **_kw: _completed(1, "CLEAN_FINDING ok\n"),
            out=buf,
        )
        self.assertEqual(code, 1)
        self.assertIn("CLEAN_FINDING ok", buf.getvalue())

    def test_watchdog_fresh_stale_missing_and_unreadable(self) -> None:
        # Missing state -> exit 1 + STALE heartbeat
        buf = io.StringIO()
        code = heartbeat.check_watchdog(self.state, 600, now=self.t0, out=buf)
        self.assertEqual(code, 1)
        self.assertIn("STALE heartbeat: state missing", buf.getvalue())

        # Unreadable JSON -> exit 1 + STALE heartbeat
        self.state.parent.mkdir(parents=True, exist_ok=True)
        self.state.write_text("{corrupt", encoding="utf-8")
        buf = io.StringIO()
        code = heartbeat.check_watchdog(self.state, 600, now=self.t0, out=buf)
        self.assertEqual(code, 1)
        self.assertIn("STALE heartbeat: state unreadable", buf.getvalue())

        # Missing last_tick_utc -> exit 1 + STALE heartbeat
        self.state.write_text(json.dumps({"other": 1}), encoding="utf-8")
        buf = io.StringIO()
        code = heartbeat.check_watchdog(self.state, 600, now=self.t0, out=buf)
        self.assertEqual(code, 1)
        self.assertIn("STALE heartbeat: state unreadable", buf.getvalue())

        # Fresh tick (within max_age) -> exit 0 silently, even if lock is held
        self.state.write_text(
            json.dumps({"last_tick_utc": "2026-12-06T11:55:00Z"}), encoding="utf-8"
        )
        buf = io.StringIO()
        with heartbeat.exclusive_file_lock(self.state.with_suffix(".lock")):
            code = heartbeat.check_watchdog(self.state, 600, now=self.t0, out=buf)
        self.assertEqual(code, 0)
        self.assertEqual(buf.getvalue(), "")

        # Stale tick (age > max_age) -> exit 1 + STALE heartbeat with age
        buf = io.StringIO()
        code = heartbeat.check_watchdog(
            self.state, 600, now=self.t0 + timedelta(minutes=10), out=buf
        )
        self.assertEqual(code, 1)
        self.assertIn("STALE heartbeat: last_tick_utc=2026-12-06T11:55:00Z", buf.getvalue())
        self.assertIn("age=900s limit=600s", buf.getvalue())

    def test_cli_sleep_and_config_file(self) -> None:
        job_file = self.root / "job.json"
        job_file.write_text(
            json.dumps({"status": "ok", "last_success_utc": "2026-12-06T11:58:00Z"}),
            encoding="utf-8",
        )
        config_path = self.root / "heartbeat.json"
        config_path.write_text(
            json.dumps(
                {
                    "state": ".local/hb.json",
                    "jobs": [
                        {
                            "name": "daily",
                            "path": "job.json",
                            "max_age_seconds": 300,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

        slept: list[float] = []
        buf = io.StringIO()
        code = heartbeat.main(
            [
                "--config",
                str(config_path),
                "--repo-root",
                str(self.root),
                "--sleep",
                "15",
            ],
            now_fn=lambda: self.t0,
            sleep_fn=slept.append,
            out=buf,
        )
        self.assertEqual(code, 0)
        self.assertEqual(slept, [15])
        self.assertTrue((self.root / ".local" / "hb.json").exists())

        # Watchdog via CLI using same --config and --sleep
        slept.clear()
        buf = io.StringIO()
        code = heartbeat.main(
            [
                "--watchdog",
                "--config",
                str(config_path),
                "--repo-root",
                str(self.root),
                "--max-age",
                "600",
                "--sleep",
                "30",
            ],
            now_fn=lambda: self.t0 + timedelta(minutes=5),
            sleep_fn=slept.append,
            out=buf,
        )
        self.assertEqual(code, 0)
        self.assertEqual(slept, [30])
        self.assertEqual(buf.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
