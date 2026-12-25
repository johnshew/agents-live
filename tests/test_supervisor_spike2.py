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
    STATE_BUSY,
    STATE_DEGRADED,
    STATE_READY_IDLE,
    STATE_WAITING_AUTH,
    STATE_WEDGED,
    HostProcessOps,
    RoleSupervisor,
    StaleEpochError,
    SupervisorConfig,
    WorkerHandle,
    build_challenge_prompt,
    classify_failure,
    compute_backoff_s,
    sanitize_text,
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
        self.assertEqual(["joined", "started"], actions)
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
        self.assertIn("fence_wedged", event_actions)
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
            sleeper=sleeps.append,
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

        # Verify no secrets were persisted anywhere in lease or fencing audit.
        serialized = json.dumps({
            "lease": blocked.lease.to_dict() if blocked.lease else None,
            "events": [e.to_dict() for e in events],
        })
        self.assertNotIn(fake_gh, serialized)
        self.assertNotIn(fake_bearer, serialized)
        self.assertNotIn("supersecretvalue999", serialized)
        self.assertIn("[REDACTED", serialized)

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


if __name__ == "__main__":
    unittest.main()
