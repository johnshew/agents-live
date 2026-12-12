"""Scheduler self-healing tests; no GitHub, running sessions, or real wake queue."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

import board_watch as bw
import watcher_self_heal as heal


class SelfHealTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.history = self.root / "history.json"
        self.queue = self.root / "queue"
        self.now = datetime(2026, 12, 12, 12, tzinfo=UTC)
        self.a = self.watcher("a")
        self.b = self.watcher("b")

    def watcher(self, repo: str, name: str = "watch") -> heal.Watcher:
        return heal.Watcher(
            repo, self.root / repo / (name + ".json"), self.root / repo,
            "agent-host-claude:/test-session-" + repo, "agent-host-claude",
        )

    def tick(self, *watchers: heal.Watcher, seconds: int = 0) -> int:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            result = heal.tick(
                list(watchers or (self.a,)), self.history, self.queue,
                now=self.now + timedelta(seconds=seconds),
            )
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(result, 0)
        return result

    def requests(self) -> list[dict]:
        return [json.loads(p.read_text()) for p in self.queue.glob("*.json")]

    def count(self, watcher: heal.Watcher) -> int:
        return heal.load_history(self.history)["stale"][watcher.key]

    def healthy(self, watcher: heal.Watcher, seconds: int = 0) -> None:
        stamp = self.now + timedelta(seconds=seconds)
        bw.save_state(watcher.state, {"last_check_utc": stamp.strftime("%Y-%m-%dT%H:%M:%SZ")})

    def test_healthy_resets_counter_without_queue_write(self) -> None:
        self.tick()
        self.healthy(self.a)
        self.tick()
        self.assertEqual(self.count(self.a), 0)
        self.assertFalse(self.queue.exists())
        self.a.state.unlink()
        self.tick()
        self.assertEqual(self.count(self.a), 1)
        self.assertFalse(self.queue.exists())

    def test_first_stale_silent_then_second_uses_exact_wake_schema(self) -> None:
        self.tick()
        self.assertEqual(self.count(self.a), 1)
        self.assertFalse(self.queue.exists())
        self.tick(seconds=600)
        self.assertEqual(self.count(self.a), 0)
        request, = self.requests()
        self.assertEqual(request, {
            "id": request["id"],
            "provider": "agent-host-claude",
            "sessionUri": self.a.session_uri,
            "workspaceRoot": str(self.a.workspace),
            "kind": "restart-health-check",
            "createdAt": "2026-12-12T12:10:00Z",
        })
        self.assertRegex(request["id"], r"^self-heal-[a-f0-9]{32}$")
        self.assertTrue((self.queue / (request["id"] + ".json")).is_file())
        self.assertEqual(list(self.queue.glob("*.tmp")), [])
        self.tick(seconds=1200)
        self.assertEqual(self.count(self.a), 1)
        self.assertEqual(len(self.requests()), 1)
        self.tick(seconds=1800)
        self.assertEqual(self.count(self.a), 0)
        self.assertEqual(len(self.requests()), 2)

    def test_four_unanswered_wakes_latch_across_hours_until_healthy_tick(self) -> None:
        for seconds in range(0, 18001, 600):
            self.tick(seconds=seconds)
        self.assertEqual(sorted(r["createdAt"] for r in self.requests()), [
            "2026-12-12T12:10:00Z", "2026-12-12T12:30:00Z",
            "2026-12-12T13:20:00Z", "2026-12-12T13:40:00Z",
        ])
        self.assertEqual(heal.load_history(self.history)["unanswered"][self.a.key], 4)
        self.tick(self.b, seconds=18600)
        self.tick(self.b, seconds=19200)
        self.assertEqual(len(self.requests()), 5)
        self.healthy(self.a, seconds=20000)
        self.tick(seconds=20000)
        self.assertEqual(self.count(self.a), 0)
        self.assertEqual(heal.load_history(self.history)["unanswered"][self.a.key], 0)
        self.a.state.unlink()
        self.tick(seconds=20600)
        self.assertEqual(len(self.requests()), 5)
        self.tick(seconds=21200)
        self.assertEqual(len(self.requests()), 6)

    def test_latch_is_per_checkpoint_and_healthy_reset_preserves_hourly_cap(self) -> None:
        for seconds in range(0, 6001, 600):
            self.tick(seconds=seconds)
        self.assertEqual(len(self.requests()), 4)
        other = self.watcher("a", "other")
        self.tick(other, seconds=8400)
        self.tick(other, seconds=9000)
        self.assertEqual(len(self.requests()), 5)
        self.assertEqual(heal.load_history(self.history)["unanswered"][other.key], 1)
        self.healthy(self.a, seconds=9100)
        self.tick(seconds=9100)
        self.a.state.unlink()
        self.tick(seconds=9200)
        self.tick(seconds=9300)
        self.assertEqual(len(self.requests()), 5)
        self.tick(seconds=12601)
        self.assertEqual(len(self.requests()), 6)

    def test_legacy_history_keeps_budget_and_gains_unanswered_counter(self) -> None:
        bw.save_state(self.history, {
            "stale": {self.a.key: 1},
            "wakes": {"a": [self.now.timestamp()]},
        })
        self.tick(seconds=600)
        history = heal.load_history(self.history)
        self.assertEqual(len(history["wakes"]["a"]), 2)
        self.assertEqual(history["unanswered"][self.a.key], 1)
        self.assertEqual(self.count(self.a), 0)

    def test_sliding_limit_shared_by_repo_not_checkpoint_or_health_reset(self) -> None:
        other = self.watcher("a", "other")
        self.tick(self.a, other)
        self.tick(self.a, other, seconds=600)
        self.assertEqual(len(self.requests()), 2)
        self.tick(self.a, other, seconds=1200)
        self.healthy(self.a, seconds=1201)
        self.tick(self.a, seconds=1201)
        self.a.state.unlink()
        self.tick(self.a, seconds=1800)
        self.tick(self.a, other, seconds=4200)  # Exactly 60 min: still capped.
        self.assertEqual(len(self.requests()), 2)
        self.tick(self.a, other, seconds=4201)
        self.assertEqual(len(self.requests()), 4)

    def test_missing_and_corrupt_checkpoints_do_not_block_other_repos(self) -> None:
        self.a.state.parent.mkdir()
        self.a.state.write_text("{bad json", encoding="utf-8")
        self.tick(self.a, self.b)
        self.tick(self.a, seconds=600)
        self.tick(self.a, seconds=1200)
        self.tick(self.a, self.b, seconds=1800)
        self.assertEqual(self.count(self.b), 0)
        self.assertEqual(len(self.requests()), 3)
        self.assertEqual(self.a.state.read_text(), "{bad json")
        self.assertEqual(len(heal.load_history(self.history)["wakes"]["b"]), 1)

    def test_corrupt_helper_history_fails_closed_and_is_preserved(self) -> None:
        for text in (
            "{bad", '{"stale": {}, "wakes": {"a": [NaN]}}', "[]",
            '{"stale": {}, "wakes": {}, "unanswered": []}',
            '{"stale": {}, "wakes": {}, "unanswered": {"a": -1}}',
            '{"stale": {}, "wakes": {}, "unanswered": {"a": true}}',
        ):
            with self.subTest(text=text):
                self.history.write_text(text, encoding="utf-8")
                with contextlib.redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(heal.tick([self.a], self.history, self.queue), 2)
                self.assertIn("ERROR watcher_self_heal history", err.getvalue())
                self.assertEqual(self.history.read_text(), text)
                self.assertFalse(self.queue.exists())

    def test_queue_failure_reserves_budget_and_other_repos_continue(self) -> None:
        self.tick(self.a, self.b)
        save = bw.save_state

        def fail_first_queue(path: Path, data: dict) -> None:
            if path.parent == self.queue and data["sessionUri"] == self.a.session_uri:
                raise PermissionError(13, "denied")
            save(path, data)

        with (
            mock.patch.object(bw, "save_state", side_effect=fail_first_queue),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            self.assertEqual(heal.tick(
                [self.a, self.b], self.history, self.queue, now=self.now,
            ), 2)
        self.assertIn("ERROR watcher_self_heal entry=1", err.getvalue())
        self.assertEqual(len(self.requests()), 1)
        history = heal.load_history(self.history)
        self.assertEqual(len(history["wakes"]["a"]), 1)
        self.assertEqual(history["unanswered"][self.a.key], 1)
        self.assertEqual(self.count(self.a), 0)

    def test_overlapping_process_exits_silently_without_counting(self) -> None:
        config = self.root / "config.json"
        config.write_text(json.dumps([{
            "repo": "a", "state": str(self.a.state),
            "workspaceRoot": str(self.a.workspace), "sessionUri": self.a.session_uri,
        }]), encoding="utf-8")
        with bw.exclusive_file_lock(self.history.with_suffix(".json.lock")):
            result = subprocess.run(
                [sys.executable, str(Path(heal.__file__)), "--config", str(config),
                 "--state", str(self.history), "--wake-queue", str(self.queue)],
                capture_output=True, text=True, timeout=30,
            )
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.assertFalse(self.history.exists())
        self.assertFalse(self.queue.exists())

    def test_config_normalizes_repo_and_rejects_bad_routes_and_duplicates(self) -> None:
        config = self.root / "config.json"
        entry = {
            "repo": "Owner/Repo", "state": str(self.a.state),
            "workspaceRoot": str(self.a.workspace), "sessionUri": self.a.session_uri,
        }
        config.write_text(json.dumps([entry]), encoding="utf-8")
        self.assertEqual(heal.load_config(config)[0].repo, "owner/repo")
        for uri in (
            "untrusted:/id", "agent-host-claude://host/id",
            "agent-host-claude:/", "agent-host-claude:/bad id",
        ):
            config.write_text(json.dumps([{**entry, "sessionUri": uri}]), encoding="utf-8")
            with self.subTest(uri=uri), self.assertRaises(ValueError):
                heal.load_config(config)
        config.write_text(json.dumps([entry, entry]), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            heal.load_config(config)


if __name__ == "__main__":
    unittest.main()
