"""Verification tests for owner/agent-standards#127 (all 5 gates + spool auto-recycle)."""

from __future__ import annotations

import io
import json
import os
import queue
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import mock

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import board_watch as bw  # noqa: E402
import heartbeat as hb  # noqa: E402
import sync_common as sc  # noqa: E402


class _QueueBusListener:
    """In-memory Plane 1 bus listener for deterministic sub-second latency tests."""

    def __init__(self, topic: str = "board.owner.repo.1") -> None:
        self.topic = topic
        self._queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self.last_error: str | None = None
        self.closed = False

    def start(self) -> bool:
        return True

    def push(self, event: dict[str, Any]) -> None:
        self._queue.put(event)

    def drain_pending(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        while True:
            try:
                items.append(self._queue.get_nowait())
            except queue.Empty:
                break
        return items

    def wait(self, timeout: float) -> list[dict[str, Any]]:
        try:
            first = self._queue.get(timeout=max(0.01, timeout))
        except queue.Empty:
            return []
        items = [first]
        items.extend(self.drain_pending())
        return items

    def status_snapshot(self) -> tuple[str, str | None, str | None, bool]:
        return "connected", bw.utc_now(), None, False

    def close(self) -> None:
        self.closed = True


def _write_manifest_repo(root: Path, *, synced_sha: str = "1111111122222222") -> tuple[Path, Path]:
    common_dir = root / ".agents" / "common"
    common_dir.mkdir(parents=True, exist_ok=True)
    target = common_dir / "board.md"
    target.write_bytes(b"# board\n")
    manifest = common_dir / "UPSTREAM.json"
    manifest.write_text(
        json.dumps(
            {
                "upstream_repo": "owner/agent-standards",
                "synced_sha": synced_sha,
                "files": {
                    "common/board.md": {
                        "local_path": ".agents/common/board.md",
                        "sha256": sc.normalized_sha256(target.read_bytes()),
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return manifest, target


class UnifiedWatcherHeartbeatGatesTests(unittest.TestCase):
    """Covers all 5 verification gates from owner/agent-standards#127."""

    def test_gate1_subsecond_board_wake_during_stalled_heartbeat_subprocess(self) -> None:
        """Gate 1: Publish-to-watcher-output latency <1s during a hung/stalled sync check."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_path = tmp_path / "cos-state.json"
            now_iso = bw.utc_now()
            bw.save_state(
                state_path,
                {
                    "last_comment_id": 100,
                    "since": now_iso,
                    "last_check_utc": now_iso,
                    "last_poll_utc": now_iso,
                },
            )
            manifest, _ = _write_manifest_repo(tmp_path / "repo")

            # Deliberately stalled heartbeat script that sleeps 15s (simulating hung gh api).
            stalled_script = tmp_path / "stalled_heartbeat.py"
            stalled_script.write_text("import time\ntime.sleep(15)\n", encoding="utf-8")

            bus = _QueueBusListener()
            out = io.StringIO()
            published_at: list[float] = []

            def _publish_after_delay() -> None:
                time.sleep(0.15)
                published_at.append(time.monotonic())
                bus.push(
                    {
                        "comment_id": 101,
                        "created_at": bw.utc_now_ms(),
                        "first_line": "[coach @ claude-code] STATUS (TO: cos): urgent board wake",
                        "body": "[coach @ claude-code] STATUS (TO: cos): urgent board wake",
                        "bus_received_utc": bw.utc_now_ms(),
                    }
                )

            pub_thread = threading.Thread(target=_publish_after_delay, daemon=True)
            pub_thread.start()

            rc = bw.run_watcher(
                repo="owner/repo",
                issue=1,
                state_path=state_path,
                ignore_prefixes=(),
                interval=60,
                max_seconds=10,
                once=False,
                seed_id=None,
                fetcher=lambda *a, **kw: bw.FetchResult(304, '"e"', []),
                token_provider=lambda: "tok",
                out=out,
                bus_listener=bus,
                heartbeat_manifest=manifest,
                heartbeat_interval=60,
                heartbeat_timeout=10,
                heartbeat_script=stalled_script,
            )
            finished_at = time.monotonic()
            pub_thread.join(timeout=2)

            self.assertEqual(rc, 1)
            self.assertIn("BOARD 101 ", out.getvalue())
            self.assertTrue(published_at, "bus wake thread should have published")
            latency = finished_at - published_at[0]
            self.assertLess(
                latency,
                1.0,
                f"Expected <1s publish-to-output latency during stalled heartbeat, got {latency:.3f}s",
            )
            # In-flight heartbeat was cancelled without advancing last_heartbeat_utc.
            saved = bw.load_state(state_path) or {}
            self.assertIsNone(saved.get("last_heartbeat_utc"))

    def test_gate2_simultaneous_board_wake_and_health_alert_without_dropping_either(self) -> None:
        """Gate 2: Simultaneous board wake + health alert delivers BOTH; health-only exits 3."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            manifest, _ = _write_manifest_repo(tmp_path / "repo")

            # Fake heartbeat script that immediately emits a typed HEALTH alert and exits 1.
            done_marker = tmp_path / "hb_done.flag"
            fast_hb = tmp_path / "fast_heartbeat.py"
            fast_hb.write_text(
                "import pathlib, sys\n"
                "print('HEALTH pack_drift.remote UPSTREAM_AHEAD local=11111111 remote=99999999')\n"
                f"pathlib.Path({str(done_marker)!r}).write_text('done', encoding='utf-8')\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )

            # Part A: Simultaneous board wake (poll returns comment 201) + completed HEALTH alert.
            state_both = tmp_path / "both-state.json"
            bw.save_state(
                state_both,
                {"last_comment_id": 200, "since": "2026-01-01T00:00:00Z"},
            )
            out_both = io.StringIO()

            def _fetch_with_post(*args: Any, **kwargs: Any) -> bw.FetchResult:
                # Wait deterministically for fast_hb to finish so both arrive simultaneously.
                wait_deadline = time.monotonic() + 5.0
                while not done_marker.exists() and time.monotonic() < wait_deadline:
                    time.sleep(0.02)
                time.sleep(0.1)
                return bw.FetchResult(
                    200,
                    '"etag2"',
                    [
                        {
                            "id": 201,
                            "created_at": "2026-01-01T00:01:00Z",
                            "updated_at": "2026-01-01T00:01:00Z",
                            "body": "[coach @ claude-code] STATUS (TO: cos): simultaneous post",
                        }
                    ],
                )

            rc_both = bw.run_watcher(
                repo="owner/repo",
                issue=1,
                state_path=state_both,
                ignore_prefixes=(),
                interval=60,
                max_seconds=5,
                once=True,
                seed_id=None,
                fetcher=_fetch_with_post,
                token_provider=lambda: "tok",
                out=out_both,
                heartbeat_manifest=manifest,
                heartbeat_interval=60,
                heartbeat_timeout=5,
                heartbeat_script=fast_hb,
            )
            self.assertEqual(rc_both, 1)
            output_both = out_both.getvalue()
            self.assertIn("BOARD 201 ", output_both)
            self.assertIn("HEALTH pack_drift.remote UPSTREAM_AHEAD", output_both)

            # Part B: Health-only alert (no board post) exits with code 3.
            state_health = tmp_path / "health-only-state.json"
            bw.save_state(
                state_health,
                {"last_comment_id": 201, "since": "2026-01-01T00:01:00Z"},
            )
            out_health = io.StringIO()
            rc_health = bw.run_watcher(
                repo="owner/repo",
                issue=1,
                state_path=state_health,
                ignore_prefixes=(),
                interval=60,
                max_seconds=5,
                once=True,
                seed_id=None,
                fetcher=lambda *a, **kw: bw.FetchResult(304, '"etag2"', []),
                token_provider=lambda: "tok",
                out=out_health,
                heartbeat_manifest=manifest,
                heartbeat_interval=60,
                heartbeat_timeout=5,
                heartbeat_script=fast_hb,
            )
            self.assertEqual(rc_health, 3)
            self.assertIn("HEALTH pack_drift.remote UPSTREAM_AHEAD", out_health.getvalue())
            self.assertNotIn("BOARD ", out_health.getvalue())

            # Part C: Hard timeout kills hung heartbeat and emits scrubbed TIMEOUT health line (exit 3).
            hung_hb = tmp_path / "hung_heartbeat.py"
            hung_hb.write_text("import time\ntime.sleep(10)\n", encoding="utf-8")
            state_timeout = tmp_path / "timeout-state.json"
            bw.save_state(
                state_timeout,
                {"last_comment_id": 201, "since": "2026-01-01T00:01:00Z"},
            )
            out_timeout = io.StringIO()
            rc_timeout = bw.run_watcher(
                repo="owner/repo",
                issue=1,
                state_path=state_timeout,
                ignore_prefixes=(),
                interval=60,
                max_seconds=5,
                once=True,
                seed_id=None,
                fetcher=lambda *a, **kw: bw.FetchResult(304, '"etag2"', []),
                token_provider=lambda: "tok",
                out=out_timeout,
                heartbeat_manifest=manifest,
                heartbeat_interval=60,
                heartbeat_timeout=1,
                heartbeat_script=hung_hb,
            )
            self.assertEqual(rc_timeout, 3)
            self.assertIn("HEALTH heartbeat.subprocess TIMEOUT timeout=1s", out_timeout.getvalue())

    def test_gate3_shared_checkout_independent_cursors_and_single_leased_pack_check(self) -> None:
        """Gate 3: Two roles (cos + coach) share one checkout with independent cursors and 1 leased pack check."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            shared_repo = tmp_path / "shared-checkout"
            other_cwd = tmp_path / "unrelated-cwd"
            other_cwd.mkdir()
            manifest, target_file = _write_manifest_repo(shared_repo, synced_sha="aaaa1111bbbb2222")
            # Introduce local drift so pack check would alert if run.
            target_file.write_bytes(b"# locally drifted\n")

            lease_path = shared_repo / ".local" / "sync-common-lease.json"
            cos_hb_state = tmp_path / "cos-hb.json"
            coach_hb_state = tmp_path / "coach-hb.json"

            sync_calls: list[str] = []

            def _counting_checker(
                m: Path, **kw: Any
            ) -> sc.SyncCheckResult:
                sync_calls.append(str(m))
                return sc.check_sync_detailed(
                    m,
                    repo_root=kw.get("repo_root"),
                    branch=kw.get("branch", "main"),
                    check_remote=False,
                )

            now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
            orig_cwd = os.getcwd()
            try:
                # Run from unrelated cwd to prove repo files resolve relative to --manifest root, not cwd.
                os.chdir(other_cwd)

                # Role 1: cos (designated alert owner) runs and emits local drift.
                out_cos = io.StringIO()
                cfg_cos = hb.build_config(
                    hb.parse_args(
                        [
                            "--state",
                            str(cos_hb_state),
                            "--manifest",
                            str(manifest),
                            "--sync-local-only",
                            "--typed-health",
                            "--emit-recovery",
                            "--repeat-interval",
                            "0",
                            "--role-id",
                            "cos",
                            "--alert-owner",
                            "cos",
                            "--pack-lease-path",
                            str(lease_path),
                            "--pack-lease-ttl",
                            "900",
                        ]
                    )
                )
                rc_cos = hb.run_heartbeat(
                    cfg_cos,
                    now_fn=lambda: now,
                    sync_checker=_counting_checker,
                    out=out_cos,
                )
                self.assertEqual(rc_cos, 1)
                self.assertIn("HEALTH pack_drift.local DRIFT", out_cos.getvalue())
                self.assertEqual(len(sync_calls), 1)

                # Role 2: coach (shares checkout, alert_owner=cos) skips duplicate pack alert.
                out_coach = io.StringIO()
                cfg_coach = hb.build_config(
                    hb.parse_args(
                        [
                            "--state",
                            str(coach_hb_state),
                            "--manifest",
                            str(manifest),
                            "--sync-local-only",
                            "--typed-health",
                            "--emit-recovery",
                            "--repeat-interval",
                            "0",
                            "--role-id",
                            "coach",
                            "--alert-owner",
                            "cos",
                            "--pack-lease-path",
                            str(lease_path),
                            "--pack-lease-ttl",
                            "900",
                        ]
                    )
                )
                rc_coach = hb.run_heartbeat(
                    cfg_coach,
                    now_fn=lambda: now + timedelta(seconds=10),
                    sync_checker=_counting_checker,
                    out=out_coach,
                )
                self.assertEqual(rc_coach, 0)
                self.assertEqual(out_coach.getvalue(), "")
                self.assertEqual(len(sync_calls), 1)

                # Even without --alert-owner, checkout lease TTL prevents a second role from re-running within TTL.
                out_lease = io.StringIO()
                cfg_lease = hb.build_config(
                    hb.parse_args(
                        [
                            "--state",
                            str(coach_hb_state),
                            "--manifest",
                            str(manifest),
                            "--sync-local-only",
                            "--typed-health",
                            "--repeat-interval",
                            "0",
                            "--role-id",
                            "coach",
                            "--pack-lease-path",
                            str(lease_path),
                            "--pack-lease-ttl",
                            "900",
                        ]
                    )
                )
                rc_lease = hb.run_heartbeat(
                    cfg_lease,
                    now_fn=lambda: now + timedelta(seconds=30),
                    sync_checker=_counting_checker,
                    out=out_lease,
                )
                self.assertEqual(rc_lease, 0)
                self.assertEqual(len(sync_calls), 1)
            finally:
                os.chdir(orig_cwd)

            # Verify independent per-role board cursors/locks on the shared checkout.
            cos_board_state = shared_repo / ".local" / "board-watch-cos.json"
            coach_board_state = shared_repo / ".local" / "board-watch-coach.json"
            bw.save_state(cos_board_state, {"last_comment_id": 10, "since": "2026-06-01T00:00:00Z"})
            bw.save_state(coach_board_state, {"last_comment_id": 50, "since": "2026-06-01T00:00:00Z"})
            self.assertNotEqual(
                (bw.load_state(cos_board_state) or {})["last_comment_id"],
                (bw.load_state(coach_board_state) or {})["last_comment_id"],
            )

    def test_gate4_offline_isolation_dedup_recovery_and_scrubbing(self) -> None:
        """Gate 4: Offline/remote failure isolation + recovery without false clears or repeat spam."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            manifest, target_file = _write_manifest_repo(tmp_path / "repo", synced_sha="11111111aaaa1111")
            hb_state = tmp_path / "hb-state.json"

            mode = {"online": True, "remote_sha": "22222222bbbb2222"}

            def _checker(m: Path, **kw: Any) -> sc.SyncCheckResult:
                def _fetch(repo: str, branch: str) -> str:
                    if not mode["online"]:
                        raise RuntimeError(
                            f"gh api failed on {socket.gethostname()} at C:\\Users\\secret\\path"
                        )
                    return mode["remote_sha"]

                return sc.check_sync_detailed(
                    m,
                    repo_root=kw.get("repo_root"),
                    branch=kw.get("branch", "main"),
                    check_remote=True,
                    fetch_sha=_fetch,
                )

            base_cfg = hb.HeartbeatConfig(
                state=hb_state,
                repo_root=tmp_path / "repo",
                pack_drift=hb.PackDriftConfig(
                    manifest=manifest,
                    repo_root=tmp_path / "repo",
                    remote_error_threshold=3,
                ),
                repeat_interval=0,
                typed_health=True,
                emit_recovery=True,
            )
            t0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)

            # Tick 1 (online, upstream ahead): emits UPSTREAM_AHEAD once.
            out1 = io.StringIO()
            rc1 = hb.run_heartbeat(base_cfg, now_fn=lambda: t0, sync_checker=_checker, out=out1)
            self.assertEqual(rc1, 1)
            self.assertIn("HEALTH pack_drift.remote UPSTREAM_AHEAD", out1.getvalue())

            # Tick 2 (online, same SHA, 2 hours later, repeat_interval=0): silent (no hourly repeat!).
            out2 = io.StringIO()
            rc2 = hb.run_heartbeat(
                base_cfg,
                now_fn=lambda: t0 + timedelta(hours=2),
                sync_checker=_checker,
                out=out2,
            )
            self.assertEqual(rc2, 0)
            self.assertEqual(out2.getvalue(), "")

            # Tick 3 (offline #1 + local file modified): emits LOCAL drift, does NOT clear remote!
            mode["online"] = False
            target_file.write_bytes(b"# locally edited while offline\n")
            out3 = io.StringIO()
            rc3 = hb.run_heartbeat(
                base_cfg,
                now_fn=lambda: t0 + timedelta(hours=3),
                sync_checker=_checker,
                out=out3,
            )
            self.assertEqual(rc3, 1)
            self.assertIn("HEALTH pack_drift.local DRIFT", out3.getvalue())
            self.assertNotIn("RECOVERED", out3.getvalue())
            self.assertNotIn("REMOTE_UNAVAILABLE", out3.getvalue())

            # Tick 4 (offline #2): silent (transient remote error below threshold, local already alerted).
            out4 = io.StringIO()
            rc4 = hb.run_heartbeat(
                base_cfg,
                now_fn=lambda: t0 + timedelta(hours=4),
                sync_checker=_checker,
                out=out4,
            )
            self.assertEqual(rc4, 0)
            self.assertEqual(out4.getvalue(), "")

            # Tick 5 (offline #3 = threshold): emits REMOTE_UNAVAILABLE once (scrubbed, no host/path/stderr).
            out5 = io.StringIO()
            rc5 = hb.run_heartbeat(
                base_cfg,
                now_fn=lambda: t0 + timedelta(hours=5),
                sync_checker=_checker,
                out=out5,
            )
            self.assertEqual(rc5, 1)
            txt5 = out5.getvalue()
            self.assertIn("HEALTH pack_drift.remote REMOTE_UNAVAILABLE", txt5)
            self.assertNotIn(socket.gethostname(), txt5)
            self.assertNotIn("C:\\Users", txt5)

            # Tick 6 (offline #4): silent (no repeat spam while offline).
            out6 = io.StringIO()
            rc6 = hb.run_heartbeat(
                base_cfg,
                now_fn=lambda: t0 + timedelta(hours=6),
                sync_checker=_checker,
                out=out6,
            )
            self.assertEqual(rc6, 0)
            self.assertEqual(out6.getvalue(), "")

            # Tick 7 (online again, still same remote SHA 22222222): emits lookup restored, does NOT re-alert SHA!
            mode["online"] = True
            out7 = io.StringIO()
            rc7 = hb.run_heartbeat(
                base_cfg,
                now_fn=lambda: t0 + timedelta(hours=7),
                sync_checker=_checker,
                out=out7,
            )
            self.assertEqual(rc7, 1)
            txt7 = out7.getvalue()
            self.assertIn("HEALTH pack_drift.remote RECOVERED upstream_lookup_restored", txt7)
            self.assertNotIn("UPSTREAM_AHEAD", txt7)

            # Tick 8 (local restored + manifest synced to remote SHA): emits RECOVERED nominal for both!
            target_file.write_bytes(b"# board\n")
            data = json.loads(manifest.read_text(encoding="utf-8"))
            data["synced_sha"] = mode["remote_sha"]
            manifest.write_text(json.dumps(data), encoding="utf-8")
            out8 = io.StringIO()
            rc8 = hb.run_heartbeat(
                base_cfg,
                now_fn=lambda: t0 + timedelta(hours=8),
                sync_checker=_checker,
                out=out8,
            )
            self.assertEqual(rc8, 1)
            txt8 = out8.getvalue()
            self.assertIn("HEALTH pack_drift.local RECOVERED nominal", txt8)
            self.assertIn("HEALTH pack_drift.remote RECOVERED nominal", txt8)

            # Tick 9 (still nominal): completely silent!
            out9 = io.StringIO()
            rc9 = hb.run_heartbeat(
                base_cfg,
                now_fn=lambda: t0 + timedelta(hours=9),
                sync_checker=_checker,
                out=out9,
            )
            self.assertEqual(rc9, 0)
            self.assertEqual(out9.getvalue(), "")

    def test_gate5_external_watchdogs_remain_independent(self) -> None:
        """Gate 5: Killed/stalled worker detection remains independent and external-watchdog testable."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)

            # Board watcher liveness detects stale tick independently.
            bw_state = tmp_path / "bw-state.json"
            bw.save_state(bw_state, {"last_check_utc": "2026-06-01T10:00:00Z"})
            out_bw = io.StringIO()
            rc_bw = bw.check_liveness(bw_state, max_age=600, now=now, out=out_bw)
            self.assertEqual(rc_bw, 1)
            self.assertIn("STALE board_watch:", out_bw.getvalue())

            # Heartbeat watchdog detects stale heartbeat tick independently.
            hb_state = tmp_path / "hb-state.json"
            hb.save_state(hb_state, {"last_tick_utc": "2026-06-01T10:00:00Z"})
            out_hb = io.StringIO()
            rc_hb = hb.check_watchdog(hb_state, max_age=600, now=now, out=out_hb)
            self.assertEqual(rc_hb, 1)
            self.assertIn("STALE heartbeat:", out_hb.getvalue())

    def test_stale_bus_spool_daemon_auto_recycles_only_matching_state(self) -> None:
        """Stale --bus-spool-daemon recycles only the exact PID for its --state when hash changes."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            my_state = tmp_path / "cos-state.json"
            sibling_state = tmp_path / "coach-state.json"
            topic = "board.owner.repo.1"

            # Set up a stale daemon for my_state (pid 44444) and a sibling daemon (pid 55555).
            for sp, pid, shash in (
                (my_state, 44444, "oldhash000000000"),
                (sibling_state, 55555, "oldhash000000000"),
            ):
                lock_p = bw.bus_spool_lock_path(sp)
                lock_p.parent.mkdir(parents=True, exist_ok=True)
                with lock_p.open("wb") as fh:
                    fh.write(b"\x00" + json.dumps({"pid": pid, "session_tag": topic}).encode("utf-8"))
                bw._write_json_atomic(
                    bw.bus_spool_status_path(sp),
                    {"pid": pid, "topic": topic, "status": "connected", "script_hash": shash},
                )

            terminated: list[int] = []
            spawned: list[list[str]] = []

            with mock.patch.object(bw, "process_is_alive", side_effect=lambda p: p in (44444, 55555)):
                ok, err = bw.ensure_bus_spool_daemon(
                    state_path=my_state,
                    topic=topic,
                    expected_script_hash="newhash111111111",
                    terminate_fn=lambda p: (terminated.append(p) or True),
                    process_identity_fn=lambda p, sp: p == 44444 and sp == my_state,
                    popen_fn=lambda cmd, **kw: spawned.append(list(cmd)),
                )

            self.assertTrue(ok)
            self.assertIsNone(err)
            self.assertEqual(terminated, [44444])
            self.assertEqual(len(spawned), 1)
            # Sibling coordinator's daemon (55555) was never touched.
            self.assertNotIn(55555, terminated)

    def test_finding1_spool_daemon_recycle_verifies_pid_identity_and_stop_result(self) -> None:
        """Finding 1: Refuse to kill/spawn on PID mismatch, unverified identity, or failed stop."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_path = tmp_path / "cos-state.json"
            topic = "board.owner.repo.1"
            lock_p = bw.bus_spool_lock_path(state_path)
            status_p = bw.bus_spool_status_path(state_path)
            lock_p.parent.mkdir(parents=True, exist_ok=True)

            # Case A: Lock PID 12345 != Status PID 67890 -> must NOT terminate or spawn.
            with lock_p.open("wb") as fh:
                fh.write(b"\x00" + json.dumps({"pid": 12345, "session_tag": topic}).encode("utf-8"))
            bw._write_json_atomic(
                status_p,
                {"pid": 67890, "topic": topic, "status": "connected", "script_hash": "oldhash"},
            )
            terminated: list[int] = []
            spawned: list[list[str]] = []
            with mock.patch.object(bw, "process_is_alive", return_value=True):
                ok, err = bw.ensure_bus_spool_daemon(
                    state_path=state_path,
                    topic=topic,
                    expected_script_hash="newhash",
                    terminate_fn=lambda p: (terminated.append(p) or True),
                    process_identity_fn=lambda _p, _sp: True,
                    popen_fn=lambda cmd, **kw: spawned.append(list(cmd)),
                )
            self.assertFalse(ok)
            self.assertEqual(err, "bus_spool_pid_mismatch")
            self.assertEqual(terminated, [])
            self.assertEqual(spawned, [])

            # Case B: Matching PID 12345, but process identity is NOT verified -> must NOT terminate or spawn.
            bw._write_json_atomic(
                status_p,
                {"pid": 12345, "topic": topic, "status": "connected", "script_hash": "oldhash"},
            )
            with mock.patch.object(bw, "process_is_alive", return_value=True):
                ok, err = bw.ensure_bus_spool_daemon(
                    state_path=state_path,
                    topic=topic,
                    expected_script_hash="newhash",
                    terminate_fn=lambda p: (terminated.append(p) or True),
                    process_identity_fn=lambda _p, _sp: False,
                    popen_fn=lambda cmd, **kw: spawned.append(list(cmd)),
                )
            self.assertFalse(ok)
            self.assertEqual(err, "bus_spool_identity_unverified")
            self.assertEqual(terminated, [])
            self.assertEqual(spawned, [])

            # Case C: Matching PID + verified identity, but terminate_fn fails -> must NOT spawn.
            with mock.patch.object(bw, "process_is_alive", return_value=True):
                ok, err = bw.ensure_bus_spool_daemon(
                    state_path=state_path,
                    topic=topic,
                    expected_script_hash="newhash",
                    terminate_fn=lambda p: (terminated.append(p) and False) or False,
                    process_identity_fn=lambda _p, _sp: True,
                    popen_fn=lambda cmd, **kw: spawned.append(list(cmd)),
                )
            self.assertFalse(ok)
            self.assertEqual(err, "bus_spool_recycle_failed")
            self.assertEqual(terminated, [12345])
            self.assertEqual(spawned, [])

    def test_finding2_wake_race_outbox_survives_startup_spool_wake_and_sustained_wakes(self) -> None:
        """Finding 2: Pending alerts survive startup spool wakes and in-flight checks are not starved."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            manifest, target_file = _write_manifest_repo(tmp_path / "repo")
            target_file.write_bytes(b"# local edit\n")

            state_path = tmp_path / "cos-state.json"
            hb_state = state_path.with_suffix(".heartbeat.json")
            outbox_dir = hb_state.with_suffix(".outbox")
            now_iso = bw.utc_now()
            bw.save_state(
                state_path,
                {
                    "last_comment_id": 300,
                    "since": now_iso,
                    "last_check_utc": now_iso,
                    "last_poll_utc": now_iso,
                    "last_heartbeat_utc": now_iso,
                },
            )

            # Part A: Heartbeat runs and commits dedup state + durable outbox BEFORE parent reads it.
            cfg = hb.HeartbeatConfig(
                state=hb_state,
                repo_root=tmp_path / "repo",
                pack_drift=hb.PackDriftConfig(
                    manifest=manifest,
                    repo_root=tmp_path / "repo",
                    local_only=True,
                ),
                typed_health=True,
                emit_recovery=True,
                repeat_interval=0,
                outbox=outbox_dir,
            )
            rc_hb = hb.run_heartbeat(cfg, out=io.StringIO())
            self.assertEqual(rc_hb, 1)
            self.assertTrue(list(outbox_dir.glob("*.json")))

            # Next board_watch immediately wakes via startup spool drain (before poll loop).
            bus = _QueueBusListener()
            bus.push(
                {
                    "comment_id": 301,
                    "created_at": bw.utc_now_ms(),
                    "first_line": "[coach @ claude-code] STATUS (TO: cos): startup spool wake",
                    "body": "[coach @ claude-code] STATUS (TO: cos): startup spool wake",
                    "bus_received_utc": bw.utc_now_ms(),
                }
            )
            out_wake = io.StringIO()
            rc_wake = bw.run_watcher(
                repo="owner/repo",
                issue=1,
                state_path=state_path,
                ignore_prefixes=(),
                interval=60,
                max_seconds=5,
                once=False,
                seed_id=None,
                fetcher=lambda *a, **kw: bw.FetchResult(304, '"e"', []),
                token_provider=lambda: "tok",
                out=out_wake,
                bus_listener=bus,
                heartbeat_manifest=manifest,
                heartbeat_interval=900,
                heartbeat_timeout=10,
            )
            self.assertEqual(rc_wake, 1)
            txt_wake = out_wake.getvalue()
            self.assertIn("BOARD 301 ", txt_wake)
            self.assertIn("HEALTH pack_drift.local DRIFT ", txt_wake)
            # Outbox is acked/cleared only after flush!
            self.assertEqual(list(outbox_dir.glob("*.json")), [])

            # Part B: Real heartbeat.py is in-flight when a board wake arrives;
            # board_watch returns EXIT_BOARD without cancelling it, and next run delivers the alert!
            state_race = tmp_path / "race-state.json"
            race_hb_state = state_race.with_suffix(".heartbeat.json")
            race_outbox = race_hb_state.with_suffix(".outbox")
            bw.save_state(
                state_race,
                {
                    "last_comment_id": 400,
                    "since": now_iso,
                    "last_check_utc": now_iso,
                    "last_poll_utc": now_iso,
                },
            )
            bus_race = _QueueBusListener()
            bus_race.push(
                {
                    "comment_id": 401,
                    "created_at": bw.utc_now_ms(),
                    "first_line": "[coach @ claude-code] STATUS (TO: cos): wake during inflight hb",
                    "body": "[coach @ claude-code] STATUS (TO: cos): wake during inflight hb",
                    "bus_received_utc": bw.utc_now_ms(),
                }
            )
            hb_cfg_file = tmp_path / "hb-local.json"
            hb_cfg_file.write_text(
                json.dumps(
                    {
                        "pack_drift": {
                            "manifest": str(manifest),
                            "local_only": True,
                        }
                    }
                ),
                encoding="utf-8",
            )
            out_r1 = io.StringIO()
            rc_r1 = bw.run_watcher(
                repo="owner/repo",
                issue=1,
                state_path=state_race,
                ignore_prefixes=(),
                interval=60,
                max_seconds=5,
                once=False,
                seed_id=None,
                fetcher=lambda *a, **kw: bw.FetchResult(304, '"e"', []),
                token_provider=lambda: "tok",
                out=out_r1,
                bus_listener=bus_race,
                heartbeat_config=hb_cfg_file,
                heartbeat_interval=900,
                heartbeat_timeout=15,
            )
            self.assertEqual(rc_r1, 1)
            self.assertIn("BOARD 401 ", out_r1.getvalue())

            # If the alert wasn't already flushed in run 1, wait briefly for detached heartbeat.py
            # to finish writing the outbox, then verify run 2 drains it with exit 3!
            if "HEALTH pack_drift.local DRIFT " not in out_r1.getvalue():
                deadline = time.monotonic() + 10.0
                while (
                    not (race_outbox.is_dir() and list(race_outbox.glob("*.json")))
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.05)
                self.assertTrue(
                    race_outbox.is_dir() and list(race_outbox.glob("*.json")),
                    "in-flight heartbeat.py should finish and write outbox",
                )
                # Prevent run 2 from starting a second heartbeat; it should drain outbox and exit 3.
                st_r2 = bw.load_state(state_race)
                st_r2["last_heartbeat_utc"] = bw.utc_now()
                bw.save_state(state_race, st_r2)
                out_r2 = io.StringIO()
                rc_r2 = bw.run_watcher(
                    repo="owner/repo",
                    issue=1,
                    state_path=state_race,
                    ignore_prefixes=(),
                    interval=60,
                    max_seconds=5,
                    once=True,
                    seed_id=None,
                    fetcher=lambda *a, **kw: bw.FetchResult(304, '"e"', []),
                    token_provider=lambda: "tok",
                    out=out_r2,
                    heartbeat_config=hb_cfg_file,
                    heartbeat_interval=900,
                    heartbeat_timeout=15,
                )
                self.assertEqual(rc_r2, 3)
                self.assertIn("HEALTH pack_drift.local DRIFT ", out_r2.getvalue())

    def test_finding3_process_tree_kill_remote_timeout_and_failure_surfacing(self) -> None:
        """Finding 3: Tree kill releases child locks, remote timeout delivers local drift, failures surface."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            manifest, target_file = _write_manifest_repo(tmp_path / "repo")
            target_file.write_bytes(b"# locally modified\n")

            # Part A: Process-tree kill releases an exclusive lock held by a grandchild process
            # even when launched through run_hidden.py on Windows.
            lock_file = tmp_path / "grandchild.lock"
            ready_flag = tmp_path / "grandchild.ready"
            locker_script = tmp_path / "locker.py"
            locker_script.write_text(
                "import pathlib, subprocess, sys, time\n"
                "if '--child' in sys.argv:\n"
                "    p = pathlib.Path(sys.argv[1])\n"
                "    fh = p.open('a+b')\n"
                "    if sys.platform == 'win32':\n"
                "        import msvcrt\n"
                "        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)\n"
                "    else:\n"
                "        import fcntl\n"
                "        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                f"    pathlib.Path({str(ready_flag)!r}).write_text('locked', encoding='utf-8')\n"
                "    time.sleep(30)\n"
                "else:\n"
                f"    subprocess.run([sys.executable, __file__, {str(lock_file)!r}, '--child'], check=False)\n",
                encoding="utf-8",
            )
            state_path = tmp_path / "tree-state.json"
            mgr = bw._HeartbeatSubprocessManager(
                state_path=state_path,
                manifest=manifest,
                interval=60,
                timeout=1,
                heartbeat_script=locker_script,
            )
            st: dict[str, Any] = {}
            self.assertTrue(mgr.maybe_start(st, now_fn=bw.utc_now, clock_fn=time.monotonic))
            wait_deadline = time.monotonic() + 8.0
            while not ready_flag.exists() and time.monotonic() < wait_deadline:
                time.sleep(0.05)
            self.assertTrue(ready_flag.exists(), "grandchild should acquire lock before timeout")
            # Force hard timeout -> must kill entire tree (run_hidden + locker + grandchild).
            completed, lines, _ = mgr.poll_completed(st, clock_fn=lambda: time.monotonic() + 5.0)
            self.assertTrue(completed)
            self.assertTrue(any("HEALTH heartbeat.subprocess TIMEOUT" in ln for ln in lines))
            # Verify grandchild's exclusive lock was released!
            time.sleep(0.2)
            with bw.exclusive_file_lock(lock_file):
                pass

            # Part B: Remote API timeout in fetch_upstream_head still delivers local drift!
            with mock.patch.object(
                sc.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired(cmd=["gh", "api"], timeout=2.0),
            ):
                res = sc.check_sync_detailed(manifest, remote_timeout=2.0)
            self.assertTrue(res.local_messages)
            self.assertTrue(any("MODIFIED" in m for m in res.local_messages))
            self.assertIsNotNone(res.remote_error)
            self.assertIn("timed out", res.remote_error or "")

            # Part C: Spawn failure & nonzero empty stdout are surfaced explicitly with transition dedup!
            st_err: dict[str, Any] = {}
            mgr_spawn = bw._HeartbeatSubprocessManager(
                state_path=tmp_path / "spawn-state.json",
                manifest=manifest,
                interval=60,
                timeout=5,
                popen_fn=mock.Mock(side_effect=OSError("missing binary")),
            )
            self.assertFalse(mgr_spawn.maybe_start(st_err, now_fn=bw.utc_now, clock_fn=time.monotonic))
            done_s, lines_s, _ = mgr_spawn.poll_completed(st_err, clock_fn=time.monotonic)
            self.assertTrue(done_s)
            self.assertTrue(any("SPAWN_FAILED" in ln for ln in lines_s))

            # Nonzero empty stdout surfaces EXIT_ERROR rc=2, then recovers on rc=0.
            empty_fail = tmp_path / "empty_fail.py"
            empty_fail.write_text("import sys\nsys.exit(2)\n", encoding="utf-8")
            mgr_fail = bw._HeartbeatSubprocessManager(
                state_path=tmp_path / "fail-state.json",
                manifest=manifest,
                interval=60,
                timeout=5,
                heartbeat_script=empty_fail,
            )
            st_fail: dict[str, Any] = {}
            self.assertTrue(mgr_fail.maybe_start(st_fail, now_fn=bw.utc_now, clock_fn=time.monotonic))
            deadline = time.monotonic() + 8.0
            lines_f: list[str] = []
            while time.monotonic() < deadline:
                done_f, lines_f, _ = mgr_fail.poll_completed(st_fail, clock_fn=time.monotonic)
                if done_f:
                    break
                time.sleep(0.05)
            self.assertTrue(any("EXIT_ERROR rc=2" in ln for ln in lines_f))

    def test_finding4_generated_child_prompts_explicit_heartbeat_role_end_to_end(self) -> None:
        """Finding 4: Generated unfiltered --heartbeat-alert-owner cos derives role cos, not board-watch-state."""
        import shlex

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            manifest, target_file = _write_manifest_repo(tmp_path / "repo")
            target_file.write_bytes(b"# drifted\n")

            # Unfiltered cos prompt with generic state file name board-watch-state.json
            # and explicit --heartbeat-role cos.
            cos_prompts = bw.build_child_prompts(
                state_path=Path(".local/board-watch-state.json"),
                session_tag="s-11111111",
                parent_uri="copilot://cos",
                manifest=manifest,
                heartbeat_role="cos",
                heartbeat_alert_owner="cos",
            )
            cos_cmd_line = [
                ln.strip()
                for ln in cos_prompts["primary"]["prompt"].splitlines()
                if "board_watch.py" in ln
            ][0]
            self.assertIn("--heartbeat-role cos", cos_cmd_line)
            self.assertIn("--heartbeat-alert-owner cos", cos_cmd_line)

            # Coach prompt sharing the same checkout with --heartbeat-role coach.
            coach_prompts = bw.build_child_prompts(
                state_path=Path(".local/board-watch-state.json"),
                session_tag="s-22222222",
                parent_uri="copilot://coach",
                manifest=manifest,
                heartbeat_role="coach",
                heartbeat_alert_owner="cos",
            )
            coach_cmd_line = [
                ln.strip()
                for ln in coach_prompts["primary"]["prompt"].splitlines()
                if "board_watch.py" in ln
            ][0]
            self.assertIn("--heartbeat-role coach", coach_cmd_line)
            self.assertIn("--heartbeat-alert-owner cos", coach_cmd_line)

            # Parse both generated commands via parse_args and run through check_pack_drift!
            def _extract_args(cmd_line: str) -> Any:
                tokens = shlex.split(cmd_line)
                idx = next(i for i, t in enumerate(tokens) if t.endswith("board_watch.py"))
                return bw.parse_args(tokens[idx + 1 :])

            cos_args = _extract_args(cos_cmd_line)
            coach_args = _extract_args(coach_cmd_line)
            cos_role = bw._derive_heartbeat_role_id(
                heartbeat_role=cos_args.heartbeat_role,
                reply_role=cos_args.reply_role,
                only_to=tuple(cos_args.only_to or ()),
                state_path=cos_args.state,
            )
            coach_role = bw._derive_heartbeat_role_id(
                heartbeat_role=coach_args.heartbeat_role,
                reply_role=coach_args.reply_role,
                only_to=tuple(coach_args.only_to or ()),
                state_path=coach_args.state,
            )
            self.assertEqual(cos_role, "cos")
            self.assertEqual(coach_role, "coach")

            lease_path = tmp_path / "pack.lease.json"
            out_cos = hb.check_pack_drift(
                hb.PackDriftConfig(
                    manifest=manifest,
                    repo_root=tmp_path / "repo",
                    local_only=True,
                    role_id=cos_role,
                    alert_owner=cos_args.heartbeat_alert_owner,
                    lease_path=lease_path,
                    lease_ttl_seconds=900,
                ),
                typed_health=True,
            )
            out_coach = hb.check_pack_drift(
                hb.PackDriftConfig(
                    manifest=manifest,
                    repo_root=tmp_path / "repo",
                    local_only=True,
                    role_id=coach_role,
                    alert_owner=coach_args.heartbeat_alert_owner,
                    lease_path=lease_path,
                    lease_ttl_seconds=900,
                ),
                typed_health=True,
            )
            self.assertFalse(out_cos.skipped)
            self.assertEqual(out_cos.fingerprints["pack_drift.local"]["status"], "DRIFT")
            self.assertTrue(out_coach.skipped)

    def test_finding5_path_stderr_scrubbing_and_error_transition_dedup_recovery(self) -> None:
        """Finding 5: Scrub /srv/... paths, drop raw stderr, and dedup+recover persistent errors."""
        # 5a: Synthetic Unix path /srv/checkouts/sample/.agents/common/UPSTREAM.json is scrubbed!
        scrubbed = hb.sanitize_line(
            "Manifest not found: /srv/checkouts/sample/.agents/common/UPSTREAM.json"
        )
        self.assertNotIn("/srv/checkouts/sample", scrubbed)
        self.assertIn("[path]", scrubbed)

        # 5b: check_board never forwards raw stderr in error alerts.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_bw = tmp_path / "board_watch.py"
            fake_bw.write_text("# stub\n", encoding="utf-8")
            board_out = hb.check_board(
                hb.BoardConfig(enabled=True, script=fake_bw, repo="o/r", issue=1),
                runner=lambda *_a, **_kw: subprocess.CompletedProcess(
                    args=["python"],
                    returncode=2,
                    stdout="",
                    stderr="Traceback /srv/secret/file.py raw_secret_detail",
                ),
            )
            self.assertEqual(board_out.error, "board_watch_exit_2")
            self.assertNotIn("raw_secret_detail", board_out.error or "")

            # 5c: Persistent manifest error alerts ONCE on transition, stays silent on tick 2,
            # and emits RECOVERED when fixed!
            missing_manifest = tmp_path / "repo" / ".agents" / "common" / "UPSTREAM.json"
            hb_state = tmp_path / "hb-err.json"
            cfg = hb.HeartbeatConfig(
                state=hb_state,
                repo_root=tmp_path / "repo",
                pack_drift=hb.PackDriftConfig(
                    manifest=missing_manifest,
                    repo_root=tmp_path / "repo",
                    local_only=True,
                ),
                typed_health=True,
                emit_recovery=True,
                repeat_interval=0,
            )
            t0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)

            out1 = io.StringIO()
            rc1 = hb.run_heartbeat(cfg, now_fn=lambda: t0, out=out1)
            self.assertEqual(rc1, 1)
            self.assertIn("HEALTH pack_drift.error ERROR manifest_not_found", out1.getvalue())
            self.assertNotIn(str(tmp_path), out1.getvalue())

            # Tick 2: same persistent manifest error -> SILENT (transition dedup)!
            out2 = io.StringIO()
            rc2 = hb.run_heartbeat(cfg, now_fn=lambda: t0 + timedelta(hours=1), out=out2)
            self.assertEqual(rc2, 0)
            self.assertEqual(out2.getvalue(), "")

            # Tick 3: manifest created and nominal -> emits RECOVERED!
            _write_manifest_repo(tmp_path / "repo")
            out3 = io.StringIO()
            rc3 = hb.run_heartbeat(cfg, now_fn=lambda: t0 + timedelta(hours=2), out=out3)
            self.assertEqual(rc3, 1)
            self.assertIn("HEALTH pack_drift.error RECOVERED", out3.getvalue())

    def test_sanitize_line_scrubs_local_hostname(self) -> None:
        host = socket.gethostname()
        if len(host) >= 3:
            cleaned = hb.sanitize_line(f"failed on {host} at C:\\Users\\dev\\repo")
            self.assertNotIn(host, cleaned)
            self.assertIn("[host]", cleaned)
            self.assertIn("[path]", cleaned)

    def test_resolve_gh_user_env_binds_account_token_per_subprocess(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "COPILOT_GH_ACCOUNT_github_2E_com_octocat": "gho_testtoken1234567890",
                "GH_ENTERPRISE_TOKEN": "ent_secret",
            },
            clear=False,
        ):
            env = sc._resolve_gh_user_env("octocat")
            self.assertEqual(env["GH_HOST"], "github.com")
            self.assertEqual(env["GH_TOKEN"], "gho_testtoken1234567890")
            self.assertEqual(env["GITHUB_TOKEN"], "gho_testtoken1234567890")
            self.assertNotIn("GH_ENTERPRISE_TOKEN", env)

    # ── Round-2 Coach NO-GO regression tests (5 findings) ────────────

    def test_r2_finding1_exact_argv_state_matching_rejects_suffix_collision(self) -> None:
        """R2-1: .local/coach.json must NOT match live --state .local/coach.json.bak."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            coach_state = tmp_path / ".local" / "coach.json"
            bak_state = tmp_path / ".local" / "coach.json.bak"

            bak_cmd = f'python tools/board_watch.py --bus-spool-daemon --state "{bak_state}"'
            self.assertFalse(bw._cmdline_matches_bus_spool_state(bak_cmd, coach_state))

            exact_cmd = f'python tools/board_watch.py --bus-spool-daemon --state "{coach_state}"'
            self.assertTrue(bw._cmdline_matches_bus_spool_state(exact_cmd, coach_state))

            eq_cmd = f'python tools/board_watch.py --bus-spool-daemon --state="{coach_state}"'
            self.assertTrue(bw._cmdline_matches_bus_spool_state(eq_cmd, coach_state))

            ambiguous_cmd = (
                f'python tools/board_watch.py --bus-spool-daemon '
                f'--state "{coach_state}" --state "{bak_state}"'
            )
            self.assertFalse(bw._cmdline_matches_bus_spool_state(ambiguous_cmd, coach_state))

            non_daemon_cmd = f'python tools/board_watch.py --state "{coach_state}"'
            self.assertFalse(bw._cmdline_matches_bus_spool_state(non_daemon_cmd, coach_state))

    def test_r2_finding2_outbox_concurrent_write_and_early_drain_exit3(self) -> None:
        """R2-2: Immutable per-event outbox preserves concurrent B; early drain exits 3 without false EXIT_ERROR."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            manifest, _target = _write_manifest_repo(tmp_path / "repo")
            state_path = tmp_path / "state.json"

            # Part A: Parent reads [A], child concurrently writes [B], parent acks only [A] -> [B] survives!
            mgr = bw._HeartbeatSubprocessManager(
                state_path=state_path,
                manifest=manifest,
                config_path=None,
                heartbeat_state=None,
                interval=900,
                timeout=10,
                gh_user="octocat",
                role_id="cos",
                alert_owner="cos",
            )
            hb._write_outbox_event(
                mgr.outbox_dir, ["HEALTH pack_drift.local DRIFT alert_A"], now=datetime.now(UTC)
            )
            files_a, lines_a = mgr.read_outbox()
            self.assertEqual(lines_a, ["HEALTH pack_drift.local DRIFT alert_A"])
            hb._write_outbox_event(
                mgr.outbox_dir, ["HEALTH pack_drift.remote DRIFT alert_B"], now=datetime.now(UTC)
            )
            mgr.ack_outbox(files_a)
            files_b, lines_b = mgr.read_outbox()
            self.assertEqual(lines_b, ["HEALTH pack_drift.remote DRIFT alert_B"])
            mgr.ack_outbox(files_b)
            self.assertEqual(mgr.read_outbox(), ([], []))

            # Part B: Early drain while subprocess is still running triggers EXIT_HEALTH (3)
            # AND does NOT emit false EXIT_ERROR when the child subsequently exits rc=1!
            class _SlowAlertProc:
                def __init__(self, outbox_dir: Path) -> None:
                    self.pid = 99999
                    self.stdout = None
                    self._polls = 0
                    self._outbox_dir = outbox_dir

                def poll(self) -> int | None:
                    self._polls += 1
                    if self._polls == 1:
                        hb._write_outbox_event(
                            self._outbox_dir,
                            ["HEALTH pack_drift.local DRIFT early_alert"],
                            now=datetime.now(UTC),
                        )
                        return None
                    return 1

                def wait(self, timeout: float | None = None) -> int:
                    return 1

                def terminate(self) -> None:
                    pass

                def kill(self) -> None:
                    pass

            mgr2 = bw._HeartbeatSubprocessManager(
                state_path=state_path,
                manifest=manifest,
                config_path=None,
                heartbeat_state=None,
                interval=900,
                timeout=10,
                gh_user="octocat",
                role_id="cos",
                alert_owner="cos",
                popen_fn=lambda *_a, **_kw: _SlowAlertProc(mgr.outbox_dir),
            )
            st: dict[str, Any] = {}
            self.assertTrue(
                mgr2.maybe_start(st, now_fn=bw.utc_now, clock_fn=time.monotonic)
            )
            done1, lines1, files1 = mgr2.poll_completed(st, clock_fn=time.monotonic)
            self.assertFalse(done1)
            self.assertEqual(lines1, ["HEALTH pack_drift.local DRIFT early_alert"])
            mgr2.ack_outbox(files1)
            done2, lines2, _files2 = mgr2.poll_completed(st, clock_fn=time.monotonic)
            self.assertTrue(done2)
            self.assertEqual(lines2, [])

            # End-to-end run_watcher bus loop: early outbox drain while hb_done=False exits 3!
            now_iso = bw.utc_now()
            bw.save_state(
                state_path,
                {
                    "last_comment_id": 500,
                    "since": now_iso,
                    "last_check_utc": now_iso,
                    "last_poll_utc": now_iso,
                },
            )
            bus = _QueueBusListener()
            out_early = io.StringIO()
            rc_early = bw.run_watcher(
                repo="owner/repo",
                issue=1,
                state_path=state_path,
                ignore_prefixes=(),
                interval=60,
                max_seconds=5,
                once=False,
                seed_id=None,
                fetcher=lambda *a, **kw: bw.FetchResult(304, '"e"', []),
                token_provider=lambda: "tok",
                out=out_early,
                bus_listener=bus,
                heartbeat_manifest=manifest,
                heartbeat_interval=900,
                heartbeat_timeout=10,
                heartbeat_popen=lambda *_a, **_kw: _SlowAlertProc(mgr.outbox_dir),
            )
            self.assertEqual(rc_early, 3)
            self.assertIn("HEALTH pack_drift.local DRIFT early_alert", out_early.getvalue())

    def test_r2_finding3_detached_heartbeat_self_timeout_and_restart_interval(self) -> None:
        """R2-3: Detached heartbeat.py enforces --max-runtime, writes TIMEOUT to outbox, and restart honors interval."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_path = tmp_path / "cos-state.json"
            hb_state = state_path.with_suffix(".heartbeat.json")
            outbox_dir = hb_state.with_suffix(".outbox")

            hung_pid_file = tmp_path / "hung_pid.txt"
            hung_script = tmp_path / "hung_board.py"
            hung_script.write_text(
                f"import os, pathlib, time\n"
                f"pathlib.Path({str(hung_pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
                f"time.sleep(30)\n",
                encoding="utf-8",
            )
            hb_cfg = tmp_path / "hb-hung.json"
            hb_cfg.write_text(
                json.dumps(
                    {
                        "board": {
                            "enabled": True,
                            "script": str(hung_script),
                            "repo": "owner/repo",
                            "issue": 1,
                        }
                    }
                ),
                encoding="utf-8",
            )
            now_iso = bw.utc_now()
            bw.save_state(
                state_path,
                {
                    "last_comment_id": 600,
                    "since": now_iso,
                    "last_check_utc": now_iso,
                    "last_poll_utc": now_iso,
                },
            )

            bus = _QueueBusListener()
            bus.push(
                {
                    "comment_id": 601,
                    "created_at": bw.utc_now_ms(),
                    "first_line": "[coach @ claude-code] STATUS (TO: cos): wake detaches hung hb",
                    "body": "[coach @ claude-code] STATUS (TO: cos): wake detaches hung hb",
                    "bus_received_utc": bw.utc_now_ms(),
                }
            )
            out1 = io.StringIO()
            rc1 = bw.run_watcher(
                repo="owner/repo",
                issue=1,
                state_path=state_path,
                ignore_prefixes=(),
                interval=60,
                max_seconds=5,
                once=False,
                seed_id=None,
                fetcher=lambda *a, **kw: bw.FetchResult(304, '"e"', []),
                token_provider=lambda: "tok",
                out=out1,
                bus_listener=bus,
                heartbeat_config=hb_cfg,
                heartbeat_interval=900,
                heartbeat_timeout=2,
            )
            self.assertEqual(rc1, 1)
            st_after_r1 = bw.load_state(state_path)
            self.assertIsNotNone(st_after_r1.get("last_heartbeat_started_utc"))

            deadline = time.monotonic() + 10.0
            while (
                not (outbox_dir.is_dir() and list(outbox_dir.glob("*.json")))
                and time.monotonic() < deadline
            ):
                time.sleep(0.1)
            self.assertTrue(
                outbox_dir.is_dir() and list(outbox_dir.glob("*.json")),
                "detached heartbeat.py must self-terminate on --max-runtime and write TIMEOUT to outbox",
            )

            # Verify the descendant hung_board.py child PID was actually terminated!
            self.assertTrue(hung_pid_file.exists(), "hung_board.py fixture should have started and recorded its PID")
            hung_pid = int(hung_pid_file.read_text(encoding="utf-8").strip())
            kill_deadline = time.monotonic() + 3.0
            while bw.process_is_alive(hung_pid) and time.monotonic() < kill_deadline:
                time.sleep(0.05)
            self.assertFalse(
                bw.process_is_alive(hung_pid),
                f"descendant hung_board.py PID {hung_pid} must be terminated on --max-runtime timeout",
            )

            spawn_count = 0

            def _counting_popen(*args: Any, **kwargs: Any) -> Any:
                nonlocal spawn_count
                spawn_count += 1
                return subprocess.Popen(*args, **kwargs)

            out2 = io.StringIO()
            rc2 = bw.run_watcher(
                repo="owner/repo",
                issue=1,
                state_path=state_path,
                ignore_prefixes=(),
                interval=60,
                max_seconds=5,
                once=True,
                seed_id=None,
                fetcher=lambda *a, **kw: bw.FetchResult(304, '"e"', []),
                token_provider=lambda: "tok",
                out=out2,
                heartbeat_config=hb_cfg,
                heartbeat_interval=900,
                heartbeat_timeout=2,
                heartbeat_popen=_counting_popen,
            )
            self.assertEqual(
                spawn_count,
                0,
                "restarted watcher must honor interval and not relaunch immediately",
            )
            self.assertEqual(rc2, 3)
            self.assertIn("HEALTH heartbeat.subprocess TIMEOUT timeout=2s", out2.getvalue())

    def test_r2_finding4_alert_owner_requires_explicit_role_and_coach_never_becomes_owner(self) -> None:
        """R2-4: Never infer --heartbeat-role from --heartbeat-alert-owner; require explicit role."""
        with tempfile.TemporaryDirectory() as tmp:
            manifest, _target = _write_manifest_repo(Path(tmp) / "repo")
            with self.assertRaises(ValueError):
                bw.build_child_prompts(
                    state_path=Path(".local/board-watch-state.json"),
                    session_tag="s-11111111",
                    parent_uri="copilot://coach",
                    manifest=manifest,
                    heartbeat_alert_owner="cos",
                )
            with self.assertRaises(SystemExit) as cm:
                bw.parse_args(
                    [
                        "--state",
                        ".local/board-watch-state.json",
                        "--manifest",
                        str(manifest),
                        "--heartbeat-alert-owner",
                        "cos",
                    ]
                )
            self.assertEqual(cm.exception.code, 2)

            coach_prompts = bw.build_child_prompts(
                state_path=Path(".local/board-watch-state.json"),
                session_tag="s-22222222",
                parent_uri="copilot://coach",
                manifest=manifest,
                heartbeat_role="coach",
                heartbeat_alert_owner="cos",
            )
            cmd_line = [
                ln.strip()
                for ln in coach_prompts["primary"]["prompt"].splitlines()
                if "board_watch.py" in ln
            ][0]
            self.assertIn("--heartbeat-role coach", cmd_line)
            self.assertIn("--heartbeat-alert-owner cos", cmd_line)
            self.assertNotIn("--heartbeat-role cos", cmd_line)

    def test_r2_finding5_scrubs_unicode_and_spaced_paths(self) -> None:
        """R2-5: Complete scrubbing of Unicode paths and Windows/Unix spaced paths."""
        unicode_msg = hb.sanitize_line("read failed: /srv/資料/receipt.json")
        self.assertNotIn("/srv/", unicode_msg)
        self.assertNotIn("資料", unicode_msg)
        self.assertNotIn("receipt.json", unicode_msg)
        self.assertIn("[path]", unicode_msg)

        win_spaced = hb.sanitize_line(r"missing C:\Program Files\private\receipt.json in repo")
        self.assertNotIn("Program", win_spaced)
        self.assertNotIn("Files", win_spaced)
        self.assertNotIn("private", win_spaced)
        self.assertNotIn("receipt.json", win_spaced)
        self.assertIn("[path]", win_spaced)

        unix_spaced = hb.sanitize_line("missing /c/Program Files/private/receipt.json in repo")
        self.assertNotIn("Program", unix_spaced)
        self.assertNotIn("Files", unix_spaced)
        self.assertNotIn("private", unix_spaced)
        self.assertNotIn("receipt.json", unix_spaced)
        self.assertIn("[path]", unix_spaced)

        url_msg = hb.sanitize_line("see https://github.com/owner/agent-standards for details")
        self.assertIn("https://github.com/owner/agent-standards", url_msg)

    # ── Round-3 Coach NO-GO regression tests (3 findings) ────────────

    def test_r3_finding1_script_position_and_linux_nul_argv(self) -> None:
        """R3-1: Verify actual launched script position/path and Linux NUL-separated argv with spaces."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            coach_state = tmp_path / "My Dir" / "coach state.json"
            bak_state = tmp_path / "My Dir" / "coach state.json.bak"
            real_script = Path(bw.__file__).resolve()
            other_script = tmp_path / "other.py"
            decoy_bw = tmp_path / "decoy" / "board_watch.py"

            # Unrelated script receiving board_watch.py as an argument must be REJECTED.
            spoofed_cmd = (
                f'python "{other_script}" "{real_script}" '
                f'--bus-spool-daemon --state "{coach_state}"'
            )
            self.assertFalse(bw._cmdline_matches_bus_spool_state(spoofed_cmd, coach_state))

            # Wrong resolved board_watch.py path must be REJECTED.
            decoy_cmd = f'python "{decoy_bw}" --bus-spool-daemon --state "{coach_state}"'
            self.assertFalse(bw._cmdline_matches_bus_spool_state(decoy_cmd, coach_state))

            # Real script launched directly or via uv run must be ACCEPTED.
            valid_py = f'python "{real_script}" --bus-spool-daemon --state "{coach_state}"'
            self.assertTrue(bw._cmdline_matches_bus_spool_state(valid_py, coach_state))
            valid_uv = (
                f'uv run --no-project --script "{real_script}" '
                f'--bus-spool-daemon --state "{coach_state}"'
            )
            self.assertTrue(bw._cmdline_matches_bus_spool_state(valid_uv, coach_state))

            # Linux /proc/<pid>/cmdline NUL-separated bytes preserve spaces without re-splitting.
            raw_nul = (
                b"/usr/bin/python3\x00"
                + str(real_script).encode("utf-8")
                + b"\x00--bus-spool-daemon\x00--state\x00"
                + str(coach_state).encode("utf-8")
                + b"\x00"
            )
            parsed_argv = bw._parse_proc_cmdline_bytes(raw_nul)
            self.assertEqual(parsed_argv[4], str(coach_state))
            self.assertTrue(bw._argv_matches_bus_spool_state(parsed_argv, coach_state))
            self.assertFalse(bw._argv_matches_bus_spool_state(parsed_argv, bak_state))

    def test_r3_finding2_multi_only_to_role_ambiguity_rejected(self) -> None:
        """R3-2: Multi-role --only-to with --heartbeat-alert-owner is rejected in both orders unless --heartbeat-role is set."""
        with tempfile.TemporaryDirectory() as tmp:
            manifest, _target = _write_manifest_repo(Path(tmp) / "repo")
            for pair in (("cos", "coach"), ("coach", "cos")):
                with self.assertRaises(SystemExit) as cm:
                    bw.parse_args(
                        [
                            "--state",
                            ".local/board-watch-state.json",
                            "--manifest",
                            str(manifest),
                            "--heartbeat-alert-owner",
                            "cos",
                            "--only-to",
                            pair[0],
                            "--only-to",
                            pair[1],
                        ]
                    )
                self.assertEqual(cm.exception.code, 2)

                with self.assertRaises(ValueError):
                    bw.build_child_prompts(
                        state_path=Path(".local/board-watch-state.json"),
                        session_tag="s-11111111",
                        parent_uri="copilot://coach",
                        manifest=manifest,
                        only_to=pair,
                        heartbeat_alert_owner="cos",
                    )

                with self.assertRaises(ValueError):
                    bw._derive_heartbeat_role_id(
                        heartbeat_role=None,
                        reply_role=None,
                        only_to=pair,
                        state_path=Path(".local/board-watch-state.json"),
                        heartbeat_alert_owner="cos",
                    )

            # Explicit --heartbeat-role resolves cleanly even with multiple --only-to targets.
            resolved_args = bw.parse_args(
                [
                    "--state",
                    ".local/board-watch-state.json",
                    "--manifest",
                    str(manifest),
                    "--heartbeat-role",
                    "coach",
                    "--heartbeat-alert-owner",
                    "cos",
                    "--only-to",
                    "cos",
                    "--only-to",
                    "coach",
                ]
            )
            self.assertEqual(resolved_args.heartbeat_role, "coach")
            prompts = bw.build_child_prompts(
                state_path=Path(".local/board-watch-state.json"),
                session_tag="s-22222222",
                parent_uri="copilot://coach",
                manifest=manifest,
                only_to=("cos", "coach"),
                heartbeat_role="coach",
                heartbeat_alert_owner="cos",
            )
            cmd_line = [
                ln.strip()
                for ln in prompts["primary"]["prompt"].splitlines()
                if "board_watch.py" in ln
            ][0]
            self.assertIn("--heartbeat-role coach", cmd_line)

            # Single distinct role across multiple host-qualified --only-to entries is unambiguous.
            single_role = bw._derive_heartbeat_role_id(
                heartbeat_role=None,
                reply_role=None,
                only_to=("coach@host-11111111", "coach@host-22222222"),
                state_path=Path(".local/board-watch-state.json"),
                heartbeat_alert_owner="cos",
            )
            self.assertEqual(single_role, "coach")

    def test_r3_finding3_spaced_unicode_and_parenthesized_path_redaction(self) -> None:
        """R3-3: Redact spaced Unicode filenames and parenthesized Unix/Windows directories completely."""
        spaced_unicode = hb.sanitize_line("Error /srv/資料/private receipt.json")
        self.assertEqual(spaced_unicode, "Error [path]")

        paren_unix = hb.sanitize_line("read /srv/foo (bar)/receipt.json failed")
        self.assertEqual(paren_unix, "read [path] failed")

        paren_win = hb.sanitize_line(
            r"missing C:\Program Files (x86)\private\receipt.json in repo"
        )
        self.assertEqual(paren_win, "missing [path] in repo")

        paren_git_bash = hb.sanitize_line(
            "missing /c/Program Files (x86)/private receipt (1).json in repo"
        )
        self.assertEqual(paren_git_bash, "missing [path] in repo")

    # ── Round-4 Coach NO-GO regression tests ─────────────────────────

    def test_r4_structured_health_line_blocks_all_path_and_filename_fragments(self) -> None:
        """R4-1: _format_health_line and emitted HEALTH lines emit structured fields with zero path/filename leaks."""
        synthetic_inputs = [
            r"Error C:\Users\demo\OneDrive - Example, Inc\private receipt.json",
            "Error /srv/資料/team [old]/receipt.json",
            "Error /srv/資料/private receipt",
        ]
        forbidden = (
            "OneDrive",
            "Example",
            "Inc",
            "private",
            "receipt",
            "資料",
            "team",
            "[old]",
            "/srv/",
            "C:\\",
        )
        for raw in synthetic_inputs:
            line = hb._format_health_line("pack_drift.local", "DRIFT", raw)
            self.assertEqual(line, "HEALTH pack_drift.local DRIFT reason=drift")
            for frag in forbidden:
                self.assertNotIn(frag, line)

        # End-to-end through run_heartbeat with synthetic path-bearing drift messages!
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            manifest, _target = _write_manifest_repo(tmp_path / "repo")
            hb_state = tmp_path / "hb.json"

            class _FakeDriftResult:
                manifest_error = None
                local_messages = [
                    r"MODIFIED C:\Users\demo\OneDrive - Example, Inc\private receipt.json",
                    "MISSING /srv/資料/team [old]/receipt.json",
                    "MISPLACED /srv/資料/private receipt",
                ]
                local_drift_hash = "deadbeef12345678"
                remote_error = None
                remote_messages = []
                upstream_sha = ""

            cfg = hb.HeartbeatConfig(
                state=hb_state,
                repo_root=tmp_path / "repo",
                pack_drift=hb.PackDriftConfig(
                    manifest=manifest,
                    repo_root=tmp_path / "repo",
                    local_only=True,
                ),
                typed_health=True,
                emit_recovery=True,
                repeat_interval=0,
            )
            out = io.StringIO()
            rc = hb.run_heartbeat(
                cfg,
                sync_checker=lambda *_a, **_kw: _FakeDriftResult(),
                out=out,
            )
            self.assertEqual(rc, 1)
            emitted = out.getvalue().strip()
            self.assertEqual(
                emitted,
                "HEALTH pack_drift.local DRIFT count=3 modified=1 missing=1 misplaced=1 hash=deadbeef",
            )
            for frag in forbidden:
                self.assertNotIn(frag, emitted)

    def test_r5_max_runtime_blocks_second_sequential_hook_and_kills_first(self) -> None:
        """Round-5 blocker: max_runtime expiry must stop scheduling subsequent hooks
        and terminate the active hook cleanly so hook 2 never spawns."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hook_script = root / "slow_hook.py"
            hook_script.write_text(
                "import os, sys, time\n"
                "with open(sys.argv[1], 'w', encoding='utf-8') as fh:\n"
                "    fh.write(str(os.getpid()))\n"
                "time.sleep(5)\n",
                encoding="utf-8",
            )
            pid1_path = root / "hook1.pid"
            pid2_path = root / "hook2.pid"
            hb_cfg = root / "heartbeat.json"
            hb_cfg.write_text(
                json.dumps(
                    {
                        "repo_root": str(root),
                        "hooks": [
                            {
                                "name": "hook1",
                                "command": [sys.executable, str(hook_script), str(pid1_path)],
                                "timeout": 10,
                            },
                            {
                                "name": "hook2",
                                "command": [sys.executable, str(hook_script), str(pid2_path)],
                                "timeout": 10,
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            state_path = root / "hb-state.json"
            outbox_dir = root / "hb-outbox"
            hb_script = Path(__file__).resolve().with_name("heartbeat.py")
            proc = subprocess.run(
                [
                    sys.executable,
                    str(hb_script),
                    "--config",
                    str(hb_cfg),
                    "--state",
                    str(state_path),
                    "--outbox",
                    str(outbox_dir),
                    "--max-runtime",
                    "2",
                    "--typed-health",
                ],
                cwd=str(root),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(proc.returncode, 2, msg=proc.stderr)
            self.assertTrue(pid1_path.exists(), "first hook should have started")
            pid1 = int(pid1_path.read_text(encoding="utf-8").strip())
            reap_deadline = time.monotonic() + 1.0
            while bw.process_is_alive(pid1) and time.monotonic() < reap_deadline:
                time.sleep(0.05)
            self.assertFalse(
                bw.process_is_alive(pid1),
                f"first hook child PID {pid1} must be terminated on max_runtime expiry",
            )
            self.assertFalse(
                pid2_path.exists(),
                "second sequential hook must not launch after max_runtime expiry",
            )
            drained: list[str] = []
            for event_file in sorted(outbox_dir.glob("*.json")):
                payload = json.loads(event_file.read_text(encoding="utf-8"))
                if isinstance(payload, dict) and isinstance(payload.get("lines"), list):
                    drained.extend(str(item) for item in payload["lines"])
            self.assertTrue(
                any("HEALTH heartbeat.subprocess TIMEOUT timeout=2s" in line for line in drained),
                f"expected TIMEOUT in outbox, got {drained!r}",
            )


if __name__ == "__main__":
    unittest.main()
