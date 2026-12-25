#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["PyYAML", "mcp[cli]<2", "jsonschema"]
# ///
"""Spike 2 acceptance tests for the 1W Option A headless coordinator supervisor."""
from __future__ import annotations

import contextlib
import io
import json
import os
import random
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import dataclass
from pathlib import Path
from unittest import mock

from agents_live.cli import main as cli_main
from agents_live.runtime.hosts import system
from agents_live.runtime.supervisor import (
    ALLOWED_ERROR_CODES,
    ERROR_AUTH_REQUIRED,
    ERROR_BACKOFF_ACTIVE,
    ERROR_CHALLENGE_MISMATCH,
    ERROR_FENCE_TERMINATION_UNCONFIRMED,
    ERROR_INVALID_WORKER_OWNER,
    ERROR_LOCK_CONTENTION,
    ERROR_PERMISSION_DENIED,
    ERROR_RESUME_SESSION_MISMATCH,
    ERROR_SESSION_ID_CONFLICT,
    ERROR_UNKNOWN_PROCESS_IDENTITY,
    ERROR_WORKER_ACK_TIMEOUT,
    OWNER_ALIVE,
    OWNER_DEAD,
    OWNER_UNKNOWN,
    STATE_BUSY,
    STATE_DEGRADED,
    STATE_READY_IDLE,
    STATE_WAITING_AUTH,
    STATE_WEDGED,
    CopilotCliBackend,
    FenceError,
    HostProcessOps,
    LeaseStore,
    LockContentionError,
    RoleSupervisor,
    StaleEpochError,
    SupervisedWorker,
    SupervisorConfig,
    WorkerHandle,
    _extract_copilot_json_response,
    _parse_copilot_json_stream,
    build_challenge_prompt,
    classify_failure,
    compute_backoff_s,
    expected_challenge_line,
    sanitize_text,
    verify_challenge_response,
)


@dataclass
class _FakeProcess:
    pid: int
    start_token: str
    alive: bool = True
    refuse_terminate: bool = False


class _FakeProcessOps:
    def __init__(self) -> None:
        self._procs: dict[int, _FakeProcess] = {}
        self.terminated: list[int] = []
        self._next_pid = 40000

    def spawn(self, *, refuse_terminate: bool = False) -> _FakeProcess:
        pid = self._next_pid
        self._next_pid += 1
        proc = _FakeProcess(
            pid=pid,
            start_token=f"tok:{pid}:1",
            alive=True,
            refuse_terminate=refuse_terminate,
        )
        self._procs[pid] = proc
        return proc

    def crash(self, pid: int) -> None:
        self._procs[pid].alive = False

    def recycle(self, pid: int) -> None:
        self._procs[pid] = _FakeProcess(
            pid=pid, start_token=f"tok:{pid}:recycled", alive=True,
        )

    def is_alive(self, pid: int) -> bool:
        proc = self._procs.get(pid)
        return bool(proc and proc.alive)

    def start_token(self, pid: int) -> str:
        proc = self._procs.get(pid)
        return proc.start_token if proc and proc.alive else ""

    def matches_owner(self, pid: int, expected_token: str) -> bool:
        if not self.is_alive(pid):
            return False
        if not expected_token:
            return True
        return self.start_token(pid) == expected_token

    def terminate_owned(
        self, pid: int, expected_token: str, *, grace_s: float = 5.0,
    ) -> bool:
        del grace_s
        proc = self._procs.get(pid)
        if proc is None or not proc.alive:
            return True
        if expected_token and proc.start_token != expected_token:
            return True
        self.terminated.append(pid)
        if proc.refuse_terminate:
            return False
        proc.alive = False
        return True


class _FakeBackend:
    def __init__(
        self,
        process_ops: _FakeProcessOps,
        *,
        fail_errors: list[str] | None = None,
        auth_error: str = "",
        bad_challenge: bool = False,
        refuse_terminate_worker: bool = False,
        delay_s: float = 0.0,
    ) -> None:
        self.process_ops = process_ops
        self.fail_errors = list(fail_errors or [])
        self.auth_error = auth_error
        self.bad_challenge = bad_challenge
        self.refuse_terminate_worker = refuse_terminate_worker
        self.delay_s = delay_s
        self.calls: list[dict[str, object]] = []
        self.resume_calls: list[dict[str, object]] = []
        self.active_resumes = 0
        self.max_concurrent_resumes = 0
        self._lock = threading.Lock()
        self._session_counter = 0

    def start_or_resume(
        self,
        *,
        role: str,
        epoch: int,
        session_id: str | None,
        challenge_prompt: str,
        challenge_token: str,
        cwd: Path,
    ) -> WorkerHandle:
        with self._lock:
            call = {
                "role": role,
                "epoch": epoch,
                "session_id": session_id,
                "challenge_token": challenge_token,
                "cwd": str(cwd),
            }
            self.calls.append(call)
            if session_id:
                self.resume_calls.append(call)
                self.active_resumes += 1
                self.max_concurrent_resumes = max(
                    self.max_concurrent_resumes, self.active_resumes,
                )
        try:
            if self.delay_s > 0:
                time.sleep(self.delay_s)
            if self.auth_error:
                return WorkerHandle(
                    pid=None,
                    start_token="",
                    session_id=session_id or "",
                    challenge_response="",
                    auth_error=self.auth_error,
                )
            if self.fail_errors:
                err = self.fail_errors.pop(0)
                return WorkerHandle(
                    pid=None,
                    start_token="",
                    session_id=session_id or "",
                    challenge_response="",
                    error=err,
                )

            proc = self.process_ops.spawn(
                refuse_terminate=self.refuse_terminate_worker,
            )
            if session_id:
                effective_session = session_id
                session_label = session_id
            else:
                self._session_counter += 1
                effective_session = f"sess-{role}-{self._session_counter}"
                session_label = "new"

            response = (
                "WRONG RESPONSE"
                if self.bad_challenge
                else (
                    f"OK role={role} epoch={epoch} "
                    f"session={session_label} token={challenge_token}"
                )
            )
            return WorkerHandle(
                pid=proc.pid,
                start_token=proc.start_token,
                session_id=effective_session,
                challenge_response=response,
                requires_worker_ack=False,
            )
        finally:
            if session_id:
                with self._lock:
                    self.active_resumes -= 1


class _FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class TestSupervisorSpike2(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.state_dir = self.root / "supervisor-state"
        self.host = "test-host"

    def test_duplicate_start_joins_with_zero_concurrent_resume(self) -> None:
        clock = _FakeClock()
        procs = _FakeProcessOps()
        backend = _FakeBackend(procs)
        supervisor = RoleSupervisor(
            self.state_dir,
            config=SupervisorConfig(wedge_threshold_s=60.0),
            process_ops=procs,
            clock=clock,
        )

        first = supervisor.ensure_role("release-coord", backend=backend, host=self.host, cwd=self.root)
        self.assertEqual("started", first.action)
        self.assertEqual(1, first.epoch)
        self.assertIsNotNone(first.lease)
        self.assertEqual(STATE_READY_IDLE, first.lease.state)
        self.assertEqual(1, len(backend.calls))
        self.assertEqual(0, len(backend.resume_calls))

        # Cheap non-model local heartbeat keeps lease fresh without invoking backend.
        clock.advance(30.0)
        hb_lease = supervisor.store.heartbeat(self.host, "release-coord", 1, now=clock())
        self.assertEqual(clock(), hb_lease.heartbeat_at)
        self.assertEqual(1, len(backend.calls))

        # Duplicate start while healthy joins deterministically with zero resume.
        clock.advance(20.0)
        second = supervisor.ensure_role("release-coord", backend=backend, host=self.host, cwd=self.root)
        self.assertEqual("joined", second.action)
        self.assertEqual(1, second.epoch)
        self.assertFalse(second.resumed)
        self.assertEqual(1, len(backend.calls))
        self.assertEqual(0, len(backend.resume_calls))
        self.assertEqual(0, backend.max_concurrent_resumes)

    def test_concurrent_starts_serialize_via_lock_with_zero_duplicate_launch(self) -> None:
        procs = _FakeProcessOps()
        backend = _FakeBackend(procs, delay_s=0.15)
        supervisor = RoleSupervisor(
            self.state_dir,
            config=SupervisorConfig(wedge_threshold_s=60.0),
            process_ops=procs,
        )

        results: list[object] = []
        barrier = threading.Barrier(2)

        def worker() -> None:
            barrier.wait()
            results.append(
                supervisor.ensure_role(
                    "release-coord", backend=backend, host=self.host, cwd=self.root,
                )
            )

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join(timeout=10.0)
        t2.join(timeout=10.0)

        self.assertEqual(2, len(results))
        actions = sorted(r.action for r in results)
        self.assertEqual(["lock_contention", "started"], actions)
        self.assertEqual(1, len(backend.calls))
        self.assertEqual(0, len(backend.resume_calls))

    def test_worker_crash_mid_flight_recovers_same_session_and_bumps_epoch(self) -> None:
        clock = _FakeClock()
        procs = _FakeProcessOps()
        backend = _FakeBackend(procs)
        supervisor = RoleSupervisor(
            self.state_dir,
            config=SupervisorConfig(wedge_threshold_s=60.0),
            process_ops=procs,
            clock=clock,
        )

        first = supervisor.ensure_role("release-coord", backend=backend, host=self.host, cwd=self.root)
        self.assertEqual("started", first.action)
        assert first.lease is not None
        first_pid = first.lease.owner_pid
        first_session = first.lease.session_id
        assert first_pid is not None

        # Transition to busy and crash mid-flight.
        supervisor.store.transition_state(
            self.host, "release-coord", 1, STATE_BUSY, now=clock(),
        )
        procs.crash(first_pid)

        clock.advance(5.0)
        recovered = supervisor.ensure_role(
            "release-coord", backend=backend, host=self.host, cwd=self.root,
        )
        self.assertEqual("recovered", recovered.action)
        self.assertTrue(recovered.resumed)
        self.assertEqual(2, recovered.epoch)
        assert recovered.lease is not None
        self.assertEqual(first_session, recovered.lease.session_id)
        self.assertEqual(STATE_READY_IDLE, recovered.lease.state)
        self.assertNotEqual(first_pid, recovered.lease.owner_pid)
        self.assertIsNotNone(recovered.lease.challenge_verified_at)
        self.assertEqual(1, len(backend.resume_calls))
        self.assertEqual(first_session, backend.resume_calls[0]["session_id"])

        events = supervisor.store.fencing_events(self.host, "release-coord")
        self.assertTrue(any(e.action == "fence_dead" and e.epoch == 2 for e in events))

    def test_live_wedged_real_subprocess_fenced_and_stale_worker_cannot_write(self) -> None:
        clock = _FakeClock()
        host_procs = HostProcessOps()
        supervisor = RoleSupervisor(
            self.state_dir,
            config=SupervisorConfig(wedge_threshold_s=30.0, terminate_grace_s=5.0),
            process_ops=host_procs,
            clock=clock,
        )
        spawned_procs: list[subprocess.Popen[bytes]] = []

        def cleanup_pids() -> None:
            for proc in spawned_procs:
                if host_procs.is_alive(proc.pid):
                    system.terminate(proc.pid, grace_s=2.0)
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=2.0)

        self.addCleanup(cleanup_pids)

        class _RealSubprocessBackend:
            def __init__(self) -> None:
                self.resume_count = 0

            def start_or_resume(
                self,
                *,
                role: str,
                epoch: int,
                session_id: str | None,
                challenge_prompt: str,
                challenge_token: str,
                cwd: Path,
            ) -> WorkerHandle:
                del challenge_prompt
                proc = system.spawn_detached(
                    [sys.executable, "-c", "import time; time.sleep(60)"],
                    cwd=str(cwd),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                spawned_procs.append(proc)
                token = host_procs.start_token(proc.pid)
                if session_id:
                    self.resume_count += 1
                    eff_session = session_id
                    sess_label = session_id
                else:
                    eff_session = "real-sess-1"
                    sess_label = "new"
                return WorkerHandle(
                    pid=proc.pid,
                    start_token=token,
                    session_id=eff_session,
                    challenge_response=(
                        f"OK role={role} epoch={epoch} "
                        f"session={sess_label} token={challenge_token}"
                    ),
                    requires_worker_ack=False,
                )

        backend = _RealSubprocessBackend()
        first = supervisor.ensure_role("release-coord", backend=backend, host=self.host, cwd=self.root)
        self.assertEqual("started", first.action)
        assert first.lease is not None
        wedged_pid = first.lease.owner_pid
        assert wedged_pid is not None
        self.assertTrue(host_procs.is_alive(wedged_pid))

        # Worker stays alive but stops heartbeating past wedge threshold.
        clock.advance(45.0)
        status_rows = supervisor.status("release-coord", host=self.host)
        self.assertEqual(STATE_WEDGED, status_rows[0]["effective_state"])

        recovered = supervisor.ensure_role("release-coord", backend=backend, host=self.host, cwd=self.root)
        self.assertEqual("recovered", recovered.action)
        self.assertEqual(2, recovered.epoch)
        self.assertEqual(wedged_pid, recovered.fenced_pid)
        self.assertFalse(host_procs.is_alive(wedged_pid))
        assert recovered.lease is not None
        self.assertEqual("real-sess-1", recovered.lease.session_id)
        self.assertEqual(1, backend.resume_count)
        self.assertTrue(
            recovered.lease.owner_pid is not None
            and host_procs.is_alive(recovered.lease.owner_pid)
        )

        # Stale worker at epoch=1 MUST refuse to act / cannot write after fencing.
        with self.assertRaises(StaleEpochError):
            supervisor.store.assert_epoch(self.host, "release-coord", 1)
        with self.assertRaises(StaleEpochError):
            supervisor.store.heartbeat(self.host, "release-coord", 1, now=clock())
        with self.assertRaises(StaleEpochError):
            supervisor.store.transition_state(
                self.host, "release-coord", 1, STATE_BUSY, now=clock(),
            )

        events = supervisor.store.fencing_events(self.host, "release-coord")
        event_actions = [e.action for e in events]
        self.assertIn("fence_pending", event_actions)
        self.assertIn("fence_killed", event_actions)

    def test_recycled_pid_is_not_terminated(self) -> None:
        clock = _FakeClock()
        procs = _FakeProcessOps()
        backend = _FakeBackend(procs)
        supervisor = RoleSupervisor(
            self.state_dir,
            config=SupervisorConfig(wedge_threshold_s=30.0),
            process_ops=procs,
            clock=clock,
        )

        first = supervisor.ensure_role("release-coord", backend=backend, host=self.host, cwd=self.root)
        assert first.lease is not None and first.lease.owner_pid is not None
        old_pid = first.lease.owner_pid

        # OS recycled old_pid to an unrelated process with a different start token.
        procs.recycle(old_pid)
        clock.advance(5.0)
        recovered = supervisor.ensure_role("release-coord", backend=backend, host=self.host, cwd=self.root)
        self.assertEqual("recovered", recovered.action)
        self.assertEqual(2, recovered.epoch)
        self.assertNotIn(old_pid, procs.terminated)
        self.assertTrue(procs.is_alive(old_pid))

    def test_unconfirmed_termination_refuses_concurrent_resume(self) -> None:
        clock = _FakeClock()
        procs = _FakeProcessOps()
        backend = _FakeBackend(procs, refuse_terminate_worker=True)
        supervisor = RoleSupervisor(
            self.state_dir,
            config=SupervisorConfig(wedge_threshold_s=30.0),
            process_ops=procs,
            clock=clock,
        )

        first = supervisor.ensure_role("release-coord", backend=backend, host=self.host, cwd=self.root)
        self.assertEqual("started", first.action)
        self.assertEqual(1, len(backend.calls))

        # Wedge the unkillable worker; supervisor must refuse to launch a concurrent resume.
        clock.advance(45.0)
        attempt = supervisor.ensure_role("release-coord", backend=backend, host=self.host, cwd=self.root)
        self.assertEqual("failed", attempt.action)
        self.assertFalse(attempt.resumed)
        self.assertEqual(1, len(backend.calls))
        self.assertEqual(0, len(backend.resume_calls))

    def test_bounded_recovery_caps_at_three_failures_in_15m_with_single_sanitized_alert(self) -> None:
        clock = _FakeClock()
        sleeps: list[float] = []
        procs = _FakeProcessOps()
        fake_gh = "gh" + "p_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
        fake_bearer = "Bearer " + "x" * 24
        backend = _FakeBackend(
            procs,
            fail_errors=[
                f"worker crashed with {fake_bearer}",
                f"challenge failed using {fake_gh}",
                "runtime disconnected api_key=supersecretvalue999",
                "should never be reached",
            ],
        )
        def advance_sleep(delay_s: float) -> None:
            sleeps.append(delay_s)
            clock.advance(delay_s)

        supervisor = RoleSupervisor(
            self.state_dir,
            config=SupervisorConfig(
                wedge_threshold_s=60.0,
                max_failures=3,
                failure_window_s=900.0,
                base_backoff_s=1.0,
                max_backoff_s=10.0,
                jitter_ratio=0.2,
            ),
            process_ops=procs,
            clock=clock,
            sleeper=advance_sleep,
            rng=random.Random(42),
        )

        # Single supervised ensure_role with max_attempts=5 must stop at 3 failures.
        result = supervisor.ensure_role(
            "release-coord",
            backend=backend,
            host=self.host,
            cwd=self.root,
            max_attempts=5,
        )
        self.assertEqual("blocked_degraded", result.action)
        self.assertTrue(result.alert_emitted)
        self.assertEqual(3, len(backend.calls))
        self.assertEqual(2, len(sleeps))
        assert result.lease is not None
        self.assertEqual(STATE_DEGRADED, result.lease.state)
        self.assertTrue(result.lease.alert_emitted)

        # Subsequent ensure_role calls within 15m do not retry and do not re-alert.
        clock.advance(120.0)
        blocked = supervisor.ensure_role(
            "release-coord", backend=backend, host=self.host, cwd=self.root,
        )
        self.assertEqual("blocked_degraded", blocked.action)
        self.assertFalse(blocked.alert_emitted)
        self.assertEqual(3, len(backend.calls))

        events = supervisor.store.fencing_events(self.host, "release-coord")
        degraded_alerts = [e for e in events if e.action == "degraded_alert"]
        self.assertEqual(1, len(degraded_alerts))

        # Verify no secrets or raw CLI text were persisted; only allowlisted codes.
        serialized = json.dumps({
            "lease": blocked.lease.to_dict() if blocked.lease else None,
            "events": [e.to_dict() for e in events],
        })
        self.assertNotIn(fake_gh, serialized)
        self.assertNotIn(fake_bearer, serialized)
        self.assertNotIn("supersecretvalue999", serialized)
        assert blocked.lease is not None
        self.assertIn(blocked.lease.last_error, ALLOWED_ERROR_CODES)
        for ev in events:
            self.assertIn(ev.detail, ALLOWED_ERROR_CODES)

        # After the 15-minute window expires, recovery is allowed again.
        clock.advance(901.0)
        backend.fail_errors.clear()
        recovered = supervisor.ensure_role(
            "release-coord", backend=backend, host=self.host, cwd=self.root,
        )
        self.assertEqual("started", recovered.action)
        assert recovered.lease is not None
        self.assertEqual(STATE_READY_IDLE, recovered.lease.state)
        self.assertFalse(recovered.lease.alert_emitted)

    def test_auth_permission_failure_transitions_immediately_without_retry(self) -> None:
        samples = [
            "Error: Not logged in. Run login first.",
            "HTTP 401 Unauthorized: token expired",
            "Permission denied accessing keyring",
            "Untrusted workspace: trust this folder to continue",
        ]
        for idx, message in enumerate(samples):
            with self.subTest(message=message):
                self.assertEqual("auth", classify_failure(message))
                clock = _FakeClock()
                procs = _FakeProcessOps()
                backend = _FakeBackend(procs, auth_error=message)
                role = f"auth-role-{idx}"
                supervisor = RoleSupervisor(
                    self.state_dir,
                    config=SupervisorConfig(max_failures=3, failure_window_s=900.0),
                    process_ops=procs,
                    clock=clock,
                )

                first = supervisor.ensure_role(
                    role, backend=backend, host=self.host, cwd=self.root, max_attempts=3,
                )
                self.assertEqual("blocked_auth", first.action)
                self.assertTrue(first.alert_emitted)
                self.assertEqual(1, len(backend.calls))
                assert first.lease is not None
                self.assertEqual(STATE_WAITING_AUTH, first.lease.state)

                # Subsequent call does NOT retry or re-alert.
                second = supervisor.ensure_role(
                    role, backend=backend, host=self.host, cwd=self.root, max_attempts=3,
                )
                self.assertEqual("blocked_auth", second.action)
                self.assertFalse(second.alert_emitted)
                self.assertEqual(1, len(backend.calls))

    def test_challenge_mismatch_terminates_worker_and_counts_as_failure(self) -> None:
        clock = _FakeClock()
        procs = _FakeProcessOps()
        backend = _FakeBackend(procs, bad_challenge=True)
        supervisor = RoleSupervisor(
            self.state_dir,
            config=SupervisorConfig(max_failures=3),
            process_ops=procs,
            clock=clock,
        )

        result = supervisor.ensure_role(
            "release-coord", backend=backend, host=self.host, cwd=self.root,
        )
        self.assertEqual("failed", result.action)
        self.assertEqual(1, len(procs.terminated))
        self.assertEqual(
            1,
            supervisor.store.recent_failure_count(
                self.host, "release-coord", now=clock(), window_s=900.0,
            ),
        )

    def test_backoff_and_secret_hygiene_helpers(self) -> None:
        rng = random.Random(7)
        d1 = compute_backoff_s(1, base_s=2.0, max_s=10.0, jitter_ratio=0.25, rng=rng)
        d2 = compute_backoff_s(2, base_s=2.0, max_s=10.0, jitter_ratio=0.25, rng=rng)
        d5 = compute_backoff_s(5, base_s=2.0, max_s=10.0, jitter_ratio=0.25, rng=rng)
        self.assertTrue(1.5 <= d1 <= 2.5)
        self.assertTrue(3.0 <= d2 <= 5.0)
        self.assertTrue(7.5 <= d5 <= 12.5)

        prompt = build_challenge_prompt(
            role="release-coord", epoch=3, session_id="sess-9", challenge_token="chk-abc123",
        )
        self.assertIn("OK role=release-coord epoch=3 session=sess-9 token=chk-abc123", prompt)
        self.assertEqual(
            "failed token=[REDACTED]",
            sanitize_text("failed token=my-secret-value-123"),
        )

    def test_cli_supervisor_status_fence_stop_json(self) -> None:
        procs = _FakeProcessOps()
        backend = _FakeBackend(procs)
        supervisor = RoleSupervisor(self.state_dir, process_ops=procs)
        supervisor.ensure_role("release-coord", backend=backend, host=self.host, cwd=self.root)

        def run_cli(*argv: str) -> tuple[int, dict[str, object]]:
            stdout = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"AGENTS_LIVE_JSON": "1"}),
                contextlib.redirect_stdout(stdout),
            ):
                code = cli_main(["--json", *argv])
            return code, json.loads(stdout.getvalue())

        code, payload = run_cli(
            "supervisor", "status", "release-coord",
            "--host", self.host, "--state-dir", str(self.state_dir),
        )
        self.assertEqual(0, code)
        self.assertTrue(payload["ok"])
        self.assertEqual(1, len(payload["leases"]))
        self.assertEqual(1, payload["leases"][0]["epoch"])

        code, payload = run_cli(
            "supervisor", "fence", "release-coord",
            "--host", self.host, "--state-dir", str(self.state_dir),
            "--reason", "operator_check",
        )
        self.assertEqual(0, code)
        self.assertEqual(2, payload["lease"]["epoch"])
        self.assertEqual(STATE_WEDGED, payload["lease"]["state"])

        code, payload = run_cli(
            "supervisor", "stop", "release-coord",
            "--host", self.host, "--state-dir", str(self.state_dir),
        )
        self.assertEqual(0, code)
        self.assertEqual(3, payload["lease"]["epoch"])
        self.assertEqual(STATE_DEGRADED, payload["lease"]["state"])

    # --- Coach blocker 1: durable pending_fence before kill ---

    def test_pending_fence_blocks_second_ensure_and_preserves_prior_pid_on_failed_kill(self) -> None:
        clock = _FakeClock()
        procs = _FakeProcessOps()
        backend = _FakeBackend(procs, refuse_terminate_worker=True)
        supervisor = RoleSupervisor(
            self.state_dir,
            config=SupervisorConfig(wedge_threshold_s=30.0, base_backoff_s=0.0, jitter_ratio=0.0),
            process_ops=procs,
            clock=clock,
        )

        first = supervisor.ensure_role("release-coord", backend=backend, host=self.host, cwd=self.root)
        assert first.lease is not None and first.lease.owner_pid is not None
        prior_pid = first.lease.owner_pid
        prior_token = first.lease.owner_start_token

        clock.advance(45.0)
        attempt1 = supervisor.ensure_role("release-coord", backend=backend, host=self.host, cwd=self.root)
        self.assertEqual("failed", attempt1.action)
        self.assertEqual(ERROR_FENCE_TERMINATION_UNCONFIRMED, attempt1.detail)

        # Pending fence MUST remain durable and prior owner PID/token MUST NOT be erased.
        pf = supervisor.store.get_pending_fence(self.host, "release-coord")
        self.assertIsNotNone(pf)
        assert pf is not None
        self.assertEqual(prior_pid, pf.prior_pid)
        self.assertEqual(prior_token, pf.prior_start_token)
        lease = supervisor.store.get_lease(self.host, "release-coord")
        assert lease is not None
        self.assertEqual(prior_pid, lease.owner_pid)
        self.assertEqual(prior_token, lease.owner_start_token)

        # Second ensure_role while pending_fence is unresolved MUST still refuse to resume.
        clock.advance(5.0)
        attempt2 = supervisor.ensure_role("release-coord", backend=backend, host=self.host, cwd=self.root)
        self.assertEqual("failed", attempt2.action)
        self.assertEqual(1, len(backend.calls))
        self.assertEqual(0, len(backend.resume_calls))
        self.assertIsNotNone(supervisor.store.get_pending_fence(self.host, "release-coord"))

    def test_supervisor_crash_recovery_mid_fence_resolves_pending_fence_before_resume(self) -> None:
        clock = _FakeClock()
        procs = _FakeProcessOps()
        backend = _FakeBackend(procs)
        sup1 = RoleSupervisor(
            self.state_dir,
            config=SupervisorConfig(wedge_threshold_s=30.0),
            process_ops=procs,
            clock=clock,
        )

        first = sup1.ensure_role("release-coord", backend=backend, host=self.host, cwd=self.root)
        assert first.lease is not None and first.lease.owner_pid is not None
        prior_pid = first.lease.owner_pid
        session_id = first.lease.session_id

        # Simulate supervisor crashing immediately after claim_epoch persisted pending_fence,
        # BEFORE terminate_owned ran.
        clock.advance(45.0)
        claim = sup1.store.claim_epoch(
            self.host, "release-coord", now=clock(), config=sup1.config, process_ops=procs,
        )
        self.assertEqual("pending_fence", claim.action)
        self.assertIsNotNone(sup1.store.get_pending_fence(self.host, "release-coord"))
        self.assertTrue(procs.is_alive(prior_pid))

        # Brand-new supervisor instance starts up after crash: must fence prior_pid first,
        # clear pending_fence, and cleanly resume the exact same session_id.
        sup2 = RoleSupervisor(
            self.state_dir,
            config=SupervisorConfig(wedge_threshold_s=30.0),
            process_ops=procs,
            clock=clock,
        )
        recovered = sup2.ensure_role("release-coord", backend=backend, host=self.host, cwd=self.root)
        self.assertEqual("recovered", recovered.action)
        self.assertEqual(prior_pid, recovered.fenced_pid)
        self.assertFalse(procs.is_alive(prior_pid))
        self.assertIsNone(sup2.store.get_pending_fence(self.host, "release-coord"))
        assert recovered.lease is not None
        self.assertEqual(session_id, recovered.lease.session_id)
        self.assertEqual(claim.lease.epoch, recovered.epoch)

    # --- Coach blocker 2: lock + epoch guard on stop and fence ---

    def test_stop_and_fence_acquire_role_lock_and_guard_expected_epoch(self) -> None:
        procs = _FakeProcessOps()
        started_event = threading.Event()
        release_event = threading.Event()

        class _BlockingBackend(_FakeBackend):
            def start_or_resume(self, **kwargs):
                started_event.set()
                release_event.wait(timeout=5.0)
                return super().start_or_resume(**kwargs)

        backend = _BlockingBackend(procs)
        supervisor = RoleSupervisor(self.state_dir, process_ops=procs)

        ensure_out: list[object] = []

        def run_ensure() -> None:
            ensure_out.append(
                supervisor.ensure_role("release-coord", backend=backend, host=self.host, cwd=self.root)
            )

        t = threading.Thread(target=run_ensure)
        t.start()
        self.assertTrue(started_event.wait(timeout=5.0))
        try:
            # While ensure_role holds the per-role lock, stop and fence MUST fail with LockContentionError.
            with self.assertRaises(LockContentionError):
                supervisor.stop("release-coord", host=self.host)
            with self.assertRaises(LockContentionError):
                supervisor.fence("release-coord", host=self.host)
        finally:
            release_event.set()
            t.join(timeout=5.0)

        self.assertEqual(1, len(ensure_out))
        first = ensure_out[0]
        self.assertEqual("started", first.action)
        assert first.lease is not None

        # Replace owner so epoch advances to 2.
        procs.crash(first.lease.owner_pid)
        recovered = supervisor.ensure_role("release-coord", backend=backend, host=self.host, cwd=self.root)
        self.assertEqual(2, recovered.epoch)
        assert recovered.lease is not None and recovered.lease.owner_pid is not None
        replacement_pid = recovered.lease.owner_pid

        # Stale expected_epoch=1 MUST NOT clear or terminate the epoch=2 replacement owner.
        with self.assertRaises(StaleEpochError):
            supervisor.stop("release-coord", host=self.host, expected_epoch=1)
        with self.assertRaises(StaleEpochError):
            supervisor.fence("release-coord", host=self.host, expected_epoch=1)
        self.assertTrue(procs.is_alive(replacement_pid))
        current = supervisor.store.get_lease(self.host, "release-coord")
        assert current is not None
        self.assertEqual(2, current.epoch)
        self.assertEqual(replacement_pid, current.owner_pid)

    # --- Coach blocker 3: unknown process identity fails closed + cross-platform is_alive ---

    def test_unknown_process_identity_fails_closed_on_liveness_and_kill_paths(self) -> None:
        host_ops = HostProcessOps()

        # Verify HostProcessOps.is_alive calls system.is_alive(pid) with no unknown= kwarg (Ubuntu compat).
        with mock.patch.object(system, "is_alive", return_value=True) as mock_alive:
            self.assertTrue(host_ops.is_alive(12345))
            mock_alive.assert_called_once_with(12345)

        # Kill path: live PID with unreadable start token -> OWNER_UNKNOWN -> raises FenceError, NEVER kills.
        with (
            mock.patch.object(host_ops, "liveness", return_value=True),
            mock.patch.object(host_ops, "start_token", return_value=""),
            mock.patch.object(system, "terminate") as mock_terminate,
        ):
            self.assertEqual(OWNER_UNKNOWN, host_ops.owner_status(4242, "tok:expected"))
            self.assertEqual(OWNER_UNKNOWN, host_ops.owner_status(4242, ""))
            with self.assertRaises(FenceError):
                host_ops.terminate_owned(4242, "tok:expected")
            mock_terminate.assert_not_called()

        # Liveness path: claim_epoch encountering OWNER_UNKNOWN must NOT treat as dead or launch replacement.
        class _UnknownIdentityOps(_FakeProcessOps):
            def __init__(self) -> None:
                super().__init__()
                self.force_unknown = False

            def owner_status(self, pid: int, expected_token: str) -> str:
                if self.force_unknown:
                    return OWNER_UNKNOWN
                if not self.is_alive(pid):
                    return OWNER_DEAD
                if not expected_token:
                    return OWNER_UNKNOWN
                actual = self.start_token(pid)
                if not actual:
                    return OWNER_UNKNOWN
                return OWNER_ALIVE if actual == expected_token else OWNER_DEAD

        clock = _FakeClock()
        uprocs = _UnknownIdentityOps()
        backend = _FakeBackend(uprocs)
        supervisor = RoleSupervisor(self.state_dir, process_ops=uprocs, clock=clock)

        first = supervisor.ensure_role("release-coord", backend=backend, host=self.host, cwd=self.root)
        self.assertEqual("started", first.action)
        uprocs.force_unknown = True
        clock.advance(10.0)

        blocked = supervisor.ensure_role("release-coord", backend=backend, host=self.host, cwd=self.root)
        self.assertEqual("blocked_degraded", blocked.action)
        self.assertEqual(ERROR_UNKNOWN_PROCESS_IDENTITY, blocked.detail)
        self.assertEqual(1, len(backend.calls))
        self.assertEqual(0, len(uprocs.terminated))
        assert blocked.lease is not None
        self.assertEqual(STATE_DEGRADED, blocked.lease.state)
        self.assertEqual(ERROR_UNKNOWN_PROCESS_IDENTITY, blocked.lease.last_error)

    # --- Coach blocker 4: reject None/dead owner PID + real owned worker heartbeat & fencing ---

    def test_missing_or_dead_owner_pid_is_rejected_and_owned_worker_exits_when_fenced(self) -> None:
        procs = _FakeProcessOps()

        class _NoPidBackend:
            def start_or_resume(self, *, role, epoch, session_id, challenge_prompt, challenge_token, cwd):
                return WorkerHandle(
                    pid=None,
                    start_token="",
                    session_id="sess-no-pid",
                    challenge_response=expected_challenge_line(
                        role=role, epoch=epoch, session_id=session_id, challenge_token=challenge_token,
                    ),
                )

        supervisor = RoleSupervisor(
            self.state_dir,
            config=SupervisorConfig(base_backoff_s=0.0, jitter_ratio=0.0),
            process_ops=procs,
        )
        res = supervisor.ensure_role("release-coord", backend=_NoPidBackend(), host=self.host, cwd=self.root)
        self.assertEqual("failed", res.action)
        self.assertEqual(ERROR_INVALID_WORKER_OWNER, res.detail)
        assert res.lease is not None
        self.assertNotEqual(STATE_READY_IDLE, res.lease.state)

        # Real owned worker subprocess (--worker) updates heartbeat and exits cleanly once fenced.
        host_ops = HostProcessOps()
        real_sup = RoleSupervisor(
            self.state_dir / "real-worker",
            config=SupervisorConfig(wedge_threshold_s=60.0),
            process_ops=host_ops,
        )
        spawned: list[subprocess.Popen[bytes]] = []

        class _RealWorkerBackend:
            def start_or_resume(self, *, role, epoch, session_id, challenge_prompt, challenge_token, cwd):
                proc = system.spawn_detached(
                    [
                        sys.executable, "-m", "agents_live.runtime.supervisor",
                        "--worker",
                        "--db", str(real_sup.state_dir / "leases.db"),
                        "--host", self.host,
                        "--role", role,
                        "--epoch", str(epoch),
                        "--heartbeat-interval", "0.1",
                    ],
                    cwd=str(cwd),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                spawned.append(proc)
                return WorkerHandle(
                    pid=proc.pid,
                    start_token=host_ops.start_token(proc.pid),
                    session_id=session_id or "sess-owned-worker",
                    challenge_response=expected_challenge_line(
                        role=role, epoch=epoch, session_id=session_id, challenge_token=challenge_token,
                    ),
                )

            host = self.host

        try:
            started = real_sup.ensure_role(
                "release-coord", backend=_RealWorkerBackend(), host=self.host, cwd=self.root,
            )
            self.assertEqual("started", started.action)
            assert started.lease is not None and started.lease.owner_pid is not None
            initial_hb = started.lease.heartbeat_at
            assert initial_hb is not None

            # Wait for the owned worker process to emit a real heartbeat.
            deadline = time.time() + 5.0
            updated_hb = initial_hb
            while time.time() < deadline:
                cur = real_sup.store.get_lease(self.host, "release-coord")
                if cur is not None and cur.heartbeat_at is not None and cur.heartbeat_at > initial_hb:
                    updated_hb = cur.heartbeat_at
                    break
                time.sleep(0.1)
            self.assertGreater(updated_hb, initial_hb)

            # SupervisedWorker fenced action succeeds at epoch=1, fails after fencing.
            sw = SupervisedWorker(real_sup.store, host=self.host, role="release-coord", epoch=1)
            self.assertEqual("ran", sw.run_fenced_action(lambda: "ran"))

            real_sup.fence("release-coord", host=self.host)
            with self.assertRaises(StaleEpochError):
                sw.run_fenced_action(lambda: "should-not-run")
        finally:
            for proc in spawned:
                if host_ops.is_alive(proc.pid):
                    system.terminate(proc.pid, grace_s=2.0)
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=2.0)

    # --- Coach blocker 5: strict challenge-token & --resume session validation ---

    def test_strict_challenge_rejects_echoed_prompt_and_resume_validates_session_id(self) -> None:
        # Echoed prompt substring spoofing MUST be rejected.
        prompt = build_challenge_prompt(
            role="release-coord", epoch=1, session_id=None, challenge_token="chk-1234567890ab",
        )
        self.assertFalse(verify_challenge_response(
            prompt, role="release-coord", epoch=1, session_id=None, challenge_token="chk-1234567890ab",
        ))
        self.assertFalse(verify_challenge_response(
            "Sure! " + expected_challenge_line(
                role="release-coord", epoch=1, session_id=None, challenge_token="chk-1234567890ab",
            ),
            role="release-coord", epoch=1, session_id=None, challenge_token="chk-1234567890ab",
        ))

        # _extract_copilot_json_response MUST ignore user.message / deltas / raw stdout and read only final assistant.message.
        expected_line = expected_challenge_line(
            role="release-coord", epoch=1, session_id=None, challenge_token="chk-abcdef123456",
        )
        spoofed_stdout = "\n".join([
            json.dumps({"type": "session.start", "data": {"sessionId": "sess-99"}}),
            json.dumps({"type": "user.message", "data": {"content": expected_line}}),
            json.dumps({"type": "assistant.message_delta", "data": {"deltaContent": expected_line}}),
            expected_line,
        ])
        sid, msg = _extract_copilot_json_response(spoofed_stdout)
        self.assertEqual("sess-99", sid)
        self.assertEqual("", msg)

        valid_stdout = "\n".join([
            json.dumps({"type": "session.start", "data": {"sessionId": "sess-99"}}),
            json.dumps({"type": "assistant.message", "data": {"content": "thinking..."}}),
            json.dumps({"type": "assistant.message", "data": {"content": expected_line}}),
        ])
        sid2, msg2 = _extract_copilot_json_response(valid_stdout)
        self.assertEqual("sess-99", sid2)
        self.assertEqual(expected_line, msg2)

        # --resume with missing or mismatched returned sessionId MUST fail with resume_session_mismatch.
        clock = _FakeClock()
        procs = _FakeProcessOps()
        good_backend = _FakeBackend(procs)
        supervisor = RoleSupervisor(
            self.state_dir,
            config=SupervisorConfig(base_backoff_s=0.0, jitter_ratio=0.0),
            process_ops=procs,
            clock=clock,
        )
        first = supervisor.ensure_role("release-coord", backend=good_backend, host=self.host, cwd=self.root)
        assert first.lease is not None and first.lease.owner_pid is not None
        procs.crash(first.lease.owner_pid)

        for bad_sid in ("", "different-session-id"):
            with self.subTest(bad_sid=bad_sid):
                class _BadResumeBackend:
                    def __init__(self, returned_sid: str) -> None:
                        self._returned_sid = returned_sid

                    def start_or_resume(self, *, role, epoch, session_id, challenge_prompt, challenge_token, cwd):
                        p = procs.spawn()
                        return WorkerHandle(
                            pid=p.pid,
                            start_token=p.start_token,
                            session_id=self._returned_sid,
                            challenge_response=expected_challenge_line(
                                role=role, epoch=epoch, session_id=session_id, challenge_token=challenge_token,
                            ),
                        )

                attempt = supervisor.ensure_role(
                    "release-coord", backend=_BadResumeBackend(bad_sid), host=self.host, cwd=self.root,
                )
                self.assertEqual("failed", attempt.action)
                self.assertEqual(ERROR_RESUME_SESSION_MISMATCH, attempt.detail)
                self.assertFalse(attempt.resumed)

    # --- Coach blocker 6: lock contention returns non-zero CLI exit code ---

    def test_cli_lock_contention_without_active_lease_returns_nonzero_exit_code(self) -> None:
        supervisor = RoleSupervisor(self.state_dir)
        lock_path = supervisor._lock_path(self.host, "release-coord")
        with system.exclusive_lock(
            lock_path, blocking=False, kind="supervisor-role-lock", operation="test-hold",
        ):
            stdout = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"AGENTS_LIVE_JSON": "1"}),
                contextlib.redirect_stdout(stdout),
            ):
                code = cli_main([
                    "--json", "supervisor", "ensure-role", "release-coord",
                    "--host", self.host, "--state-dir", str(self.state_dir),
                ])
        payload = json.loads(stdout.getvalue())
        self.assertNotEqual(0, code)
        self.assertFalse(payload["ok"])
        self.assertEqual("lock_contention", payload["action"])
        self.assertEqual(ERROR_LOCK_CONTENTION, payload["detail"])

    # --- Coach blocker 7: persisted backoff, exit-0 stdout auth detection, allowlisted error codes ---

    def test_persisted_backoff_across_separate_supervisor_invocations(self) -> None:
        clock = _FakeClock()
        procs = _FakeProcessOps()
        backend = _FakeBackend(procs, fail_errors=["transient_err"])

        sup1 = RoleSupervisor(
            self.state_dir,
            config=SupervisorConfig(base_backoff_s=10.0, max_backoff_s=60.0, jitter_ratio=0.0),
            process_ops=procs,
            clock=clock,
        )
        r1 = sup1.ensure_role("release-coord", backend=backend, host=self.host, cwd=self.root)
        self.assertEqual("failed", r1.action)
        assert r1.lease is not None and r1.lease.next_retry_at is not None
        self.assertAlmostEqual(clock() + 10.0, r1.lease.next_retry_at, places=3)

        # New RoleSupervisor instance (simulating a separate CLI retry) before backoff expires.
        clock.advance(4.0)
        sup2 = RoleSupervisor(
            self.state_dir,
            config=SupervisorConfig(base_backoff_s=10.0, max_backoff_s=60.0, jitter_ratio=0.0),
            process_ops=procs,
            clock=clock,
        )
        r2 = sup2.ensure_role("release-coord", backend=backend, host=self.host, cwd=self.root)
        self.assertEqual("backoff", r2.action)
        self.assertEqual(ERROR_BACKOFF_ACTIVE, r2.detail)
        self.assertEqual(1, len(backend.calls))

        # Advancing clock past persisted next_retry_at allows the retry to proceed.
        clock.advance(7.0)
        r3 = sup2.ensure_role("release-coord", backend=backend, host=self.host, cwd=self.root)
        self.assertEqual("started", r3.action)
        self.assertEqual(2, len(backend.calls))
        assert r3.lease is not None
        self.assertIsNone(r3.lease.next_retry_at)

    def test_exit_zero_stdout_auth_prompt_routes_to_waiting_auth_not_challenge_mismatch(self) -> None:
        backend = CopilotCliBackend(
            executable="copilot-fake",
            state_dir=self.state_dir,
            host=self.host,
        )
        with mock.patch.object(
            backend,
            "_run_journaled_challenge",
            return_value=(0, "Please sign in to GitHub Copilot: login required to continue.", "", ""),
        ):
            supervisor = RoleSupervisor(self.state_dir)
            result = supervisor.ensure_role(
                "release-coord", backend=backend, host=self.host, cwd=self.root,
            )
        self.assertEqual("blocked_auth", result.action)
        assert result.lease is not None
        self.assertEqual(STATE_WAITING_AUTH, result.lease.state)
        self.assertEqual(ERROR_AUTH_REQUIRED, result.lease.last_error)
        self.assertNotEqual(ERROR_CHALLENGE_MISMATCH, result.lease.last_error)
        self.assertNotIn("Please sign in", result.lease.alert_message)

        # Also test exit-0 permission denied prompt directly through a custom backend.
        procs = _FakeProcessOps()

        class _ExitZeroPermBackend:
            def start_or_resume(self, **kwargs):
                p = procs.spawn()
                return WorkerHandle(
                    pid=p.pid,
                    start_token=p.start_token,
                    session_id="sess-perm",
                    challenge_response="HTTP 403 Forbidden: permission denied for secret-repo-xyz",
                )

        sup2 = RoleSupervisor(self.state_dir / "perm", process_ops=procs)
        res2 = sup2.ensure_role(
            "release-coord", backend=_ExitZeroPermBackend(), host=self.host, cwd=self.root,
        )
        self.assertEqual("blocked_auth", res2.action)
        assert res2.lease is not None
        self.assertEqual(STATE_WAITING_AUTH, res2.lease.state)
        self.assertEqual(ERROR_PERMISSION_DENIED, res2.lease.last_error)
        self.assertNotIn("secret-repo-xyz", res2.lease.last_error)
        self.assertNotIn("secret-repo-xyz", res2.lease.alert_message)

    # --- Coach re-review blocker 1: Windows tri-state liveness on access/query denied ---

    def test_tristate_liveness_access_denied_maps_to_owner_unknown_never_dead(self) -> None:
        host_ops = HostProcessOps()

        # When system.liveness returns None (e.g. Windows ERROR_ACCESS_DENIED / GetExitCodeProcess failure),
        # owner_status MUST return OWNER_UNKNOWN (never OWNER_DEAD) and terminate_owned MUST refuse to kill.
        with (
            mock.patch.object(system, "liveness", return_value=None),
            mock.patch.object(system, "terminate") as mock_terminate,
        ):
            self.assertEqual(OWNER_UNKNOWN, host_ops.owner_status(99999, "tok:known-good"))
            with self.assertRaises(FenceError):
                host_ops.terminate_owned(99999, "tok:known-good")
            mock_terminate.assert_not_called()

        # End-to-end through RoleSupervisor: query/access-denied on live owner transitions to degraded
        # with unknown_process_identity and NEVER launches a concurrent resume.
        procs = _FakeProcessOps()
        backend = _FakeBackend(procs)
        supervisor = RoleSupervisor(self.state_dir, process_ops=procs)
        first = supervisor.ensure_role("release-coord", backend=backend, host=self.host, cwd=self.root)
        self.assertEqual("started", first.action)
        assert first.lease is not None and first.lease.owner_pid is not None

        sup_real_ops = RoleSupervisor(self.state_dir, process_ops=host_ops)
        with mock.patch.object(system, "liveness", return_value=None):
            blocked = sup_real_ops.ensure_role(
                "release-coord", backend=backend, host=self.host, cwd=self.root,
            )
        self.assertEqual("blocked_degraded", blocked.action)
        self.assertEqual(ERROR_UNKNOWN_PROCESS_IDENTITY, blocked.detail)
        self.assertEqual(1, len(backend.calls))
        self.assertEqual(0, len(backend.resume_calls))

    # --- Coach re-review blocker 2: cap & backoff on pending_fence retries without dropping fence ---

    def test_pending_fence_enforces_retry_cap_and_backoff_without_dropping_fence(self) -> None:
        clock = _FakeClock()
        procs = _FakeProcessOps()
        backend = _FakeBackend(procs, refuse_terminate_worker=True)
        supervisor = RoleSupervisor(
            self.state_dir,
            config=SupervisorConfig(
                wedge_threshold_s=30.0,
                max_failures=3,
                failure_window_s=900.0,
                base_backoff_s=10.0,
                max_backoff_s=60.0,
                jitter_ratio=0.0,
            ),
            process_ops=procs,
            clock=clock,
        )

        first = supervisor.ensure_role("release-coord", backend=backend, host=self.host, cwd=self.root)
        assert first.lease is not None and first.lease.owner_pid is not None
        prior_pid = first.lease.owner_pid

        # Failure 1 on pending_fence sets persisted backoff (10s).
        clock.advance(45.0)
        r1 = supervisor.ensure_role("release-coord", backend=backend, host=self.host, cwd=self.root)
        self.assertEqual("failed", r1.action)
        self.assertEqual(1, len(procs.terminated))
        self.assertIsNotNone(supervisor.store.get_pending_fence(self.host, "release-coord"))

        # Retry before backoff expires MUST return backoff, NOT retry terminate, and KEEP pending_fence.
        clock.advance(4.0)
        r_backoff = supervisor.ensure_role("release-coord", backend=backend, host=self.host, cwd=self.root)
        self.assertEqual("backoff", r_backoff.action)
        self.assertEqual(1, len(procs.terminated))
        self.assertIsNotNone(supervisor.store.get_pending_fence(self.host, "release-coord"))

        # Advance past backoff for failures 2 and 3 (hitting the 3-in-15m cap).
        clock.advance(10.0)
        r2 = supervisor.ensure_role("release-coord", backend=backend, host=self.host, cwd=self.root)
        self.assertEqual("failed", r2.action)
        self.assertEqual(2, len(procs.terminated))

        clock.advance(25.0)
        r3 = supervisor.ensure_role("release-coord", backend=backend, host=self.host, cwd=self.root)
        self.assertEqual("blocked_degraded", r3.action)
        self.assertTrue(r3.alert_emitted)
        self.assertEqual(3, len(procs.terminated))
        self.assertIsNotNone(supervisor.store.get_pending_fence(self.host, "release-coord"))

        # Even if the wedged worker would now allow termination, the 4th ensure under the cap
        # MUST remain blocked_degraded, NEVER retry terminate, NEVER resume, and KEEP pending_fence.
        procs._procs[prior_pid].refuse_terminate = False
        clock.advance(120.0)
        r4 = supervisor.ensure_role("release-coord", backend=backend, host=self.host, cwd=self.root)
        self.assertEqual("blocked_degraded", r4.action)
        self.assertFalse(r4.alert_emitted)
        self.assertEqual(3, len(procs.terminated))
        self.assertEqual(1, len(backend.calls))
        self.assertEqual(0, len(backend.resume_calls))
        pf = supervisor.store.get_pending_fence(self.host, "release-coord")
        self.assertIsNotNone(pf)
        assert pf is not None
        self.assertEqual(prior_pid, pf.prior_pid)

    # --- Coach re-review blocker 3: challenge PID journaling, absolute --db, worker first-heartbeat ack ---

    def test_challenge_pid_journaled_relative_db_resolved_and_unacked_worker_rejected(self) -> None:
        host_ops = HostProcessOps()
        spawned_pids: list[int] = []
        spawned_procs: list[subprocess.Popen[bytes]] = []
        try:
            # (a0) Direct _run_journaled_challenge exercises real spawn_detached + pending_fence journaling + cleanup.
            direct_state = self.state_dir / "direct-challenge"
            direct_backend = CopilotCliBackend(
                executable=sys.executable,
                state_dir=direct_state,
                host=self.host,
                timeout_s=10.0,
                process_ops=host_ops,
            )
            rc, out, err, err_code = direct_backend._run_journaled_challenge(
                [sys.executable, "-c", "import sys; print('hello-challenge')"],
                role="direct-role",
                epoch=1,
                cwd=self.root,
                env=dict(os.environ),
            )
            self.assertEqual(0, rc)
            self.assertEqual("hello-challenge", out.strip())
            self.assertEqual("", err)
            self.assertEqual("", err_code)
            self.assertIsNone(
                RoleSupervisor(direct_state, process_ops=host_ops).store.get_pending_fence(
                    self.host, "direct-role",
                )
            )

            # (a) Challenge child PID journaling + mid-challenge supervisor crash recovery.
            challenge_state = self.state_dir / "challenge-journal"
            sup_c = RoleSupervisor(challenge_state, process_ops=host_ops)
            # Create initial epoch=1 lease in starting state, then simulate a challenge CLI
            # spawned and journaled in pending_fences before the supervisor crashed mid-challenge.
            claim = sup_c.store.claim_epoch(
                self.host, "release-coord", now=time.time(),
                config=sup_c.config, process_ops=host_ops,
            )
            orphan_proc = system.spawn_detached(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                cwd=str(self.root),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            spawned_procs.append(orphan_proc)
            spawned_pids.append(orphan_proc.pid)
            orphan_token = host_ops.start_token(orphan_proc.pid)
            sup_c.store.record_pending_fence(
                self.host,
                "release-coord",
                prior_pid=orphan_proc.pid,
                prior_start_token=orphan_token,
                prior_epoch=claim.lease.epoch,
                fence_epoch=claim.lease.epoch,
                reason="challenge_in_flight",
            )
            self.assertTrue(host_ops.is_alive(orphan_proc.pid))

            # Fresh supervisor after crash MUST fence the orphaned challenge child before starting.
            sup_c2 = RoleSupervisor(challenge_state, process_ops=host_ops)

            class _AckedRealWorkerBackend:
                def start_or_resume(self, *, role, epoch, session_id, challenge_prompt, challenge_token, cwd):
                    p = system.spawn_detached(
                        [
                            sys.executable, "-m", "agents_live.runtime.supervisor",
                            "--worker",
                            "--db", str((challenge_state / "leases.db").resolve()),
                            "--host", self.host,
                            "--role", role,
                            "--epoch", str(epoch),
                            "--heartbeat-interval", "0.1",
                        ],
                        cwd=str(cwd),
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    spawned_procs.append(p)
                    spawned_pids.append(p.pid)
                    return WorkerHandle(
                        pid=p.pid,
                        start_token=host_ops.start_token(p.pid),
                        session_id=session_id or "sess-after-crash",
                        challenge_response=expected_challenge_line(
                            role=role, epoch=epoch, session_id=session_id, challenge_token=challenge_token,
                        ),
                        requires_worker_ack=True,
                    )

                host = self.host

            recovered = sup_c2.ensure_role(
                "release-coord", backend=_AckedRealWorkerBackend(), host=self.host, cwd=self.root,
            )
            self.assertEqual("started", recovered.action)
            self.assertEqual(orphan_proc.pid, recovered.fenced_pid)
            self.assertFalse(host_ops.is_alive(orphan_proc.pid))
            self.assertIsNone(sup_c2.store.get_pending_fence(self.host, "release-coord"))
            sup_c2.stop("release-coord", host=self.host)

            # (b) Relative --state-dir resolves --db to an absolute path even when worker cwd differs.
            rel_cwd = self.root / "caller-cwd"
            worker_cwd = self.root / "different-worker-cwd"
            rel_cwd.mkdir(parents=True, exist_ok=True)
            worker_cwd.mkdir(parents=True, exist_ok=True)
            prev_cwd = os.getcwd()
            try:
                os.chdir(rel_cwd)
                rel_backend = CopilotCliBackend(
                    executable="copilot-fake",
                    state_dir=Path("rel-state"),
                    host=self.host,
                    heartbeat_interval_s=0.1,
                    process_ops=host_ops,
                )
            finally:
                os.chdir(prev_cwd)
            self.assertTrue(rel_backend.state_dir.is_absolute())
            self.assertTrue(rel_backend._db_path().is_absolute())
            self.assertEqual((rel_cwd / "rel-state" / "leases.db").resolve(), rel_backend._db_path())

            # Verify spawned --worker receives absolute --db and acks into that DB from a different cwd.
            rel_sup = RoleSupervisor(rel_backend.state_dir, process_ops=host_ops)
            rel_claim = rel_sup.store.claim_epoch(
                self.host, "rel-role", now=time.time(),
                config=rel_sup.config, process_ops=host_ops,
            )
            wpid, _wtoken = rel_backend._spawn_owned_worker(
                role="rel-role", epoch=rel_claim.lease.epoch, cwd=worker_cwd,
            )
            spawned_pids.append(wpid)
            deadline = time.time() + 5.0
            while time.time() < deadline and not rel_sup.store.has_worker_ack(
                self.host, "rel-role", rel_claim.lease.epoch,
            ):
                time.sleep(0.05)
            self.assertTrue(rel_sup.store.has_worker_ack(self.host, "rel-role", rel_claim.lease.epoch))
            system.terminate(wpid, grace_s=2.0)

            # (c) Un-acked live worker process MUST fail with worker_ack_timeout, be terminated,
            # and NEVER mark the role ready-idle.
            unacked_state = self.state_dir / "unacked"
            unacked_sup = RoleSupervisor(
                unacked_state,
                config=SupervisorConfig(
                    worker_ack_timeout_s=0.4,
                    base_backoff_s=0.0,
                    jitter_ratio=0.0,
                ),
                process_ops=host_ops,
            )
            unacked_pids: list[int] = []

            class _SilentWorkerBackend:
                def start_or_resume(self, *, role, epoch, session_id, challenge_prompt, challenge_token, cwd):
                    p = system.spawn_detached(
                        [sys.executable, "-c", "import time; time.sleep(60)"],
                        cwd=str(cwd),
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    unacked_pids.append(p.pid)
                    spawned_procs.append(p)
                    spawned_pids.append(p.pid)
                    return WorkerHandle(
                        pid=p.pid,
                        start_token=host_ops.start_token(p.pid),
                        session_id=session_id or "sess-unacked",
                        challenge_response=expected_challenge_line(
                            role=role, epoch=epoch, session_id=session_id, challenge_token=challenge_token,
                        ),
                        requires_worker_ack=True,
                    )

            unacked_res = unacked_sup.ensure_role(
                "release-coord", backend=_SilentWorkerBackend(), host=self.host, cwd=self.root,
            )
            self.assertEqual("failed", unacked_res.action)
            self.assertEqual(ERROR_WORKER_ACK_TIMEOUT, unacked_res.detail)
            assert unacked_res.lease is not None
            self.assertNotEqual(STATE_READY_IDLE, unacked_res.lease.state)
            self.assertEqual(1, len(unacked_pids))
            self.assertFalse(host_ops.is_alive(unacked_pids[0]))
        finally:
            for pid in spawned_pids:
                if host_ops.is_alive(pid):
                    system.terminate(pid, grace_s=2.0)
            for p in spawned_procs:
                with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                    p.wait(timeout=5.0)

    # --- Coach re-review blocker 4: authoritative sessionId extraction & conflict rejection ---

    def test_authoritative_session_id_ignores_non_lifecycle_events_and_rejects_conflicts(self) -> None:
        expected_line = expected_challenge_line(
            role="release-coord", epoch=1, session_id=None, challenge_token="chk-auth12345678",
        )

        # Non-lifecycle events carrying sessionId MUST be ignored.
        non_auth_stream = "\n".join([
            json.dumps({"type": "user.message", "sessionId": "spoofed-sid", "data": {"content": "hi"}}),
            json.dumps({"type": "assistant.message", "data": {"sessionId": "spoofed-sid", "content": expected_line}}),
        ])
        sid, msg, conflict = _parse_copilot_json_stream(non_auth_stream)
        self.assertEqual("", sid)
        self.assertEqual(expected_line, msg)
        self.assertFalse(conflict)

        # Consistent authoritative session.start + result MUST succeed.
        consistent_stream = "\n".join([
            json.dumps({"type": "session.start", "data": {"sessionId": "sess-real-1"}}),
            json.dumps({"type": "assistant.message", "data": {"content": expected_line}}),
            json.dumps({"type": "result", "sessionId": "sess-real-1"}),
        ])
        sid_ok, msg_ok, conflict_ok = _parse_copilot_json_stream(consistent_stream)
        self.assertEqual("sess-real-1", sid_ok)
        self.assertEqual(expected_line, msg_ok)
        self.assertFalse(conflict_ok)

        # Conflicting authoritative session IDs MUST be rejected.
        conflicting_stream = "\n".join([
            json.dumps({"type": "session.start", "data": {"sessionId": "sess-A"}}),
            json.dumps({"type": "assistant.message", "data": {"content": expected_line}}),
            json.dumps({"type": "result", "sessionId": "sess-B"}),
        ])
        sid_c, msg_c, conflict_c = _parse_copilot_json_stream(conflicting_stream)
        self.assertEqual("", sid_c)
        self.assertEqual(expected_line, msg_c)
        self.assertTrue(conflict_c)
        self.assertEqual(("", expected_line), _extract_copilot_json_response(conflicting_stream))

        # End-to-end through CopilotCliBackend -> RoleSupervisor fails with session_id_conflict.
        backend = CopilotCliBackend(
            executable="copilot-fake",
            state_dir=self.state_dir / "conflict",
            host=self.host,
        )
        with mock.patch.object(
            backend,
            "_run_journaled_challenge",
            return_value=(0, conflicting_stream, "", ""),
        ):
            sup = RoleSupervisor(
                self.state_dir / "conflict",
                config=SupervisorConfig(base_backoff_s=0.0, jitter_ratio=0.0),
            )
            res = sup.ensure_role("release-coord", backend=backend, host=self.host, cwd=self.root)
        self.assertEqual("failed", res.action)
        self.assertEqual(ERROR_SESSION_ID_CONFLICT, res.detail)
        assert res.lease is not None
        self.assertEqual(ERROR_SESSION_ID_CONFLICT, res.lease.last_error)

    # --- Coach final blocker: gate challenge CLI execution on durable pending_fences commit ---

    def test_challenge_gate_blocks_cli_on_stdin_eof_and_journal_failure(self) -> None:
        host_ops = HostProcessOps()
        marker_eof = self.root / "cli-ran-on-eof.txt"
        marker_bad = self.root / "cli-ran-on-mismatch.txt"
        marker_journal_fail = self.root / "cli-ran-on-journal-fail.txt"
        marker_pid = self.root / "bound-child-pid.txt"

        def _gate_cmd(marker: Path) -> list[str]:
            return [
                sys.executable,
                "-m",
                "agents_live.runtime.supervisor",
                "--challenge-gate",
                "--",
                sys.executable,
                "-c",
                f"from pathlib import Path; Path({str(marker)!r}).write_text('RAN', encoding='utf-8')",
            ]

        # (a1) Parent loss / stdin EOF before GO: wrapper exits non-zero, underlying CLI NEVER runs.
        proc_eof = system.spawn_detached(
            _gate_cmd(marker_eof),
            cwd=str(self.root),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert proc_eof.stdin is not None
        proc_eof.stdin.close()
        rc_eof = proc_eof.wait(timeout=10.0)
        for pipe in (proc_eof.stdout, proc_eof.stderr):
            if pipe is not None:
                pipe.close()
        self.assertNotEqual(0, rc_eof)
        self.assertFalse(marker_eof.exists())

        # (a2) Non-GO line on stdin: wrapper exits non-zero, underlying CLI NEVER runs.
        proc_bad = system.spawn_detached(
            _gate_cmd(marker_bad),
            cwd=str(self.root),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        proc_bad.communicate(input=b"ABORT\n", timeout=10.0)
        self.assertNotEqual(0, proc_bad.returncode)
        self.assertFalse(marker_bad.exists())

        # (b) pending_fences journal failure before commit: _run_journaled_challenge aborts gate,
        # wrapper is dead, and underlying CLI NEVER runs.
        gate_state = self.state_dir / "gate-journal-fail"
        backend = CopilotCliBackend(
            executable=sys.executable,
            state_dir=gate_state,
            host=self.host,
            timeout_s=10.0,
            process_ops=host_ops,
        )
        spawned_gate_pids: list[int] = []
        orig_spawn = system.spawn_detached

        def _track_spawn(*args, **kwargs):
            p = orig_spawn(*args, **kwargs)
            spawned_gate_pids.append(p.pid)
            return p

        with (
            mock.patch.object(system, "spawn_detached", side_effect=_track_spawn),
            mock.patch.object(
                LeaseStore,
                "record_pending_fence",
                side_effect=sqlite3.OperationalError("simulated journal commit failure"),
            ),
            self.assertRaises(sqlite3.OperationalError),
        ):
            backend._run_journaled_challenge(
                [
                    sys.executable,
                    "-c",
                    (
                        f"from pathlib import Path; "
                        f"Path({str(marker_journal_fail)!r}).write_text('RAN', encoding='utf-8')"
                    ),
                ],
                role="release-coord",
                epoch=1,
                cwd=self.root,
                env=dict(os.environ),
            )

        self.assertEqual(1, len(spawned_gate_pids))
        self.assertFalse(host_ops.is_alive(spawned_gate_pids[0]))
        self.assertFalse(marker_journal_fail.exists())
        self.assertIsNone(LeaseStore(backend._db_path()).get_pending_fence(self.host, "release-coord"))

        # (c) After GO is sent, terminating the journaled gate PID terminates the bound child cleanly.
        proc_bound = system.spawn_detached(
            [
                sys.executable,
                "-m",
                "agents_live.runtime.supervisor",
                "--challenge-gate",
                "--",
                sys.executable,
                "-c",
                (
                    f"import os, time; from pathlib import Path; "
                    f"Path({str(marker_pid)!r}).write_text(str(os.getpid()), encoding='utf-8'); "
                    f"time.sleep(60)"
                ),
            ],
            cwd=str(self.root),
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            assert proc_bound.stdin is not None
            proc_bound.stdin.write(b"GO\n")
            proc_bound.stdin.flush()
            proc_bound.stdin.close()
            deadline = time.time() + 10.0
            while time.time() < deadline and not marker_pid.exists():
                time.sleep(0.05)
            self.assertTrue(marker_pid.exists(), "bound child never started after GO")
            bound_child_pid = int(marker_pid.read_text(encoding="utf-8").strip())
            self.assertTrue(host_ops.is_alive(bound_child_pid))

            # Terminating the journaled gate wrapper PID MUST also kill the bound child.
            system.terminate(proc_bound.pid, grace_s=3.0)
            proc_bound.wait(timeout=5.0)
            kill_deadline = time.time() + 5.0
            while time.time() < kill_deadline and host_ops.is_alive(bound_child_pid):
                time.sleep(0.05)
            self.assertFalse(host_ops.is_alive(bound_child_pid))
        finally:
            if host_ops.is_alive(proc_bound.pid):
                system.terminate(proc_bound.pid, grace_s=2.0)
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                proc_bound.wait(timeout=5.0)


if __name__ == "__main__":
    unittest.main()
