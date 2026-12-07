"""Unit tests for .agents/tools/board_watch.py."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import board_watch as bw


class BoardWatchTests(unittest.TestCase):
    def test_first_run_seeds_silently(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            out = io.StringIO()

            def fake_fetch(*_args, **_kwargs) -> bw.FetchResult:
                return bw.FetchResult(
                    status=200,
                    etag='"e1"',
                    comments=[
                        {"id": 10, "created_at": "2026-12-05T13:00:00Z", "body": "[knav @ copilot] old"},
                        {"id": 11, "created_at": "2026-12-05T13:10:00Z", "body": "[wc @ copilot] newest"},
                    ],
                )

            rc = bw.run_watcher(
                repo="johnshew/life",
                issue=419,
                state_path=state_path,
                ignore_prefixes=bw.DEFAULT_IGNORE_PREFIXES,
                interval=60,
                max_seconds=60,
                once=True,
                seed_id=None,
                fetcher=fake_fetch,
                token_provider=lambda: "tok",
                now_fn=lambda: "2026-12-05T13:15:00Z",
                out=out,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(out.getvalue(), "")
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["last_comment_id"], 11)
            self.assertEqual(saved["since"], "2026-12-05T13:10:00Z")

    def test_304_not_modified_is_silent_zero_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            bw.save_state(
                state_path,
                {"last_comment_id": 11, "since": "2026-12-05T13:10:00Z", "etag": '"e1"'},
            )
            out = io.StringIO()
            seen_etags: list[str | None] = []

            def fake_fetch(*_args, **kwargs) -> bw.FetchResult:
                seen_etags.append(kwargs.get("etag"))
                return bw.FetchResult(status=304, etag='"e1"', comments=[])

            rc = bw.run_watcher(
                repo="johnshew/life",
                issue=419,
                state_path=state_path,
                ignore_prefixes=bw.DEFAULT_IGNORE_PREFIXES,
                interval=60,
                max_seconds=60,
                once=True,
                seed_id=None,
                fetcher=fake_fetch,
                token_provider=lambda: "tok",
                now_fn=lambda: "2026-12-05T13:20:00Z",
                out=out,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(out.getvalue(), "")
            self.assertEqual(seen_etags, ['"e1"'])

    def test_self_authored_comment_advances_watermark_silently(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            bw.save_state(
                state_path,
                {"last_comment_id": 11, "since": "2026-12-05T13:10:00Z", "etag": '"e1"'},
            )
            out = io.StringIO()

            def fake_fetch(*_args, **_kwargs) -> bw.FetchResult:
                return bw.FetchResult(
                    status=200,
                    etag='"e2"',
                    comments=[
                        {
                            "id": 12,
                            "created_at": "2026-12-05T13:12:00Z",
                            "body": "[cos-coord @ copilot | host-6710b81e] ASK cos-4: test\nline2",
                        }
                    ],
                )

            rc = bw.run_watcher(
                repo="johnshew/life",
                issue=419,
                state_path=state_path,
                ignore_prefixes=bw.build_ignore_prefixes(None, ["cos-coord"]),
                interval=60,
                max_seconds=60,
                once=True,
                seed_id=None,
                fetcher=fake_fetch,
                token_provider=lambda: "tok",
                now_fn=lambda: "2026-12-05T13:20:00Z",
                out=out,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(out.getvalue(), "")
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["last_comment_id"], 12)
            self.assertIsNone(saved["etag"])

    def test_external_comment_wakes_with_exit_1_and_sanitizes_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            bw.save_state(
                state_path,
                {"last_comment_id": 12, "since": "2026-12-05T13:12:00Z", "etag": None},
            )
            out = io.StringIO()

            def fake_fetch(*_args, **_kwargs) -> bw.FetchResult:
                return bw.FetchResult(
                    status=200,
                    etag='"e3"',
                    comments=[
                        {
                            "id": 13,
                            "created_at": "2026-12-05T13:14:00Z",
                            "body": "[knav-coord @ copilot] ANSWER cos-4 from C:\\secret\\path\nbody line",
                        }
                    ],
                )

            rc = bw.run_watcher(
                repo="johnshew/life",
                issue=419,
                state_path=state_path,
                ignore_prefixes=bw.DEFAULT_IGNORE_PREFIXES,
                interval=60,
                max_seconds=60,
                once=True,
                seed_id=None,
                fetcher=fake_fetch,
                token_provider=lambda: "tok",
                now_fn=lambda: "2026-12-05T13:20:00Z",
                out=out,
            )
            self.assertEqual(rc, 1)
            line = out.getvalue().strip()
            self.assertIn("BOARD 13 2026-12-05T13:14:00Z", line)
            self.assertIn("[path]", line)
            self.assertNotIn("C:\\secret\\path", line)
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["last_comment_id"], 13)

    def test_duplicate_lock_exits_silently_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            lock_path = state_path.with_suffix(".lock")
            out = io.StringIO()
            called = False

            def fake_fetch(*_args, **_kwargs) -> bw.FetchResult:
                nonlocal called
                called = True
                return bw.FetchResult(status=304, etag=None, comments=[])

            with bw.exclusive_file_lock(lock_path):
                rc = bw.run_watcher(
                    repo="johnshew/life",
                    issue=419,
                    state_path=state_path,
                    ignore_prefixes=bw.DEFAULT_IGNORE_PREFIXES,
                    interval=60,
                    max_seconds=60,
                    once=True,
                    seed_id=None,
                    fetcher=fake_fetch,
                    token_provider=lambda: "tok",
                    out=out,
                )
            self.assertEqual(rc, 0)
            self.assertFalse(called)
            self.assertEqual(out.getvalue(), "")

    def test_three_consecutive_errors_exit_2_without_advancing_watermark(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            bw.save_state(
                state_path,
                {"last_comment_id": 13, "since": "2026-12-05T13:14:00Z", "etag": '"e3"'},
            )
            out = io.StringIO()
            now_t = [0.0]

            def fake_clock() -> float:
                return now_t[0]

            def fake_sleep(sec: float) -> None:
                now_t[0] += sec

            def failing_fetch(*_args, **_kwargs) -> bw.FetchResult:
                raise RuntimeError("GitHub HTTP 502")

            rc = bw.run_watcher(
                repo="johnshew/life",
                issue=419,
                state_path=state_path,
                ignore_prefixes=bw.DEFAULT_IGNORE_PREFIXES,
                interval=15,
                max_seconds=120,
                once=False,
                seed_id=None,
                fetcher=failing_fetch,
                token_provider=lambda: "tok",
                sleep_fn=fake_sleep,
                clock_fn=fake_clock,
                out=out,
            )
            self.assertEqual(rc, 2)
            self.assertIn("ERROR board_watch johnshew/life#419: GitHub HTTP 502", out.getvalue())
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["last_comment_id"], 13)


def _poll(state_path: Path, comments: list[dict], *, etag: str = '"e"', **kw) -> tuple[int, str]:
    out = io.StringIO()
    rc = bw.run_watcher(
        repo="johnshew/life",
        issue=419,
        state_path=state_path,
        ignore_prefixes=kw.pop("ignore_prefixes", bw.DEFAULT_IGNORE_PREFIXES),
        interval=60,
        max_seconds=60,
        once=True,
        seed_id=None,
        fetcher=lambda *_a, **_k: bw.FetchResult(status=200, etag=etag, comments=comments),
        token_provider=lambda: "tok",
        now_fn=lambda: "2026-12-05T14:00:00Z",
        out=out,
        **kw,
    )
    return rc, out.getvalue()


def _c(cid: int, body: str, created: str = "2026-12-05T13:00:00Z", updated: str | None = None) -> dict:
    return {"id": cid, "created_at": created, "updated_at": updated or created, "body": body}


class EditAndFilterTests(unittest.TestCase):
    def test_seeded_empty_state_always_gets_since_and_drops_etag(self) -> None:
        for comments in (
            [],
            [{"id": 5, "created_at": "2026-12-05T10:00:00Z",
              "updated_at": "2026-12-05T10:00:00Z", "body": "[x @ y] STATUS: old"}],
        ):
            posts, state = bw.evaluate_poll(
                bw.FetchResult(status=200, etag='"page1"', comments=comments),
                {},
                ignore_prefixes=("[cos ",),
                now_iso="2026-12-05T12:00:00Z",
                seed_id=5,
            )
            self.assertEqual(posts, [])
            self.assertTrue(state.get("since"))
            self.assertIsNone(state.get("etag"))

    def test_last_non_304_written_only_when_content_returned(self) -> None:
        base = {"last_comment_id": 5, "since": "2026-12-05T10:00:00Z", "etag": '"e"'}
        _, st = bw.evaluate_poll(
            bw.FetchResult(status=304, etag='"e"', comments=[]), base,
            ignore_prefixes=(), now_iso="2026-12-05T12:00:00Z",
        )
        self.assertEqual(st["last_check_utc"], "2026-12-05T12:00:00Z")
        self.assertNotIn("last_non_304_utc", st)
        _, st = bw.evaluate_poll(
            bw.FetchResult(status=200, etag='"f"', comments=[]), base,
            ignore_prefixes=(), now_iso="2026-12-05T12:01:00Z",
        )
        self.assertEqual(st["last_non_304_utc"], "2026-12-05T12:01:00Z")

    def test_check_liveness_fresh_stale_and_missing(self) -> None:
        from datetime import UTC, datetime
        now = datetime(2026, 12, 5, 12, 10, 0, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            out = io.StringIO()
            self.assertEqual(bw.check_liveness(path, 600, now=now, out=out), 1)
            self.assertIn("STALE", out.getvalue())
            path.write_text(json.dumps({"last_check_utc": "2026-12-05T12:05:00Z"}), encoding="utf-8")
            out = io.StringIO()
            self.assertEqual(bw.check_liveness(path, 600, now=now, out=out), 0)
            self.assertEqual(out.getvalue(), "")
            path.write_text(json.dumps({"last_check_utc": "2026-12-05T11:00:00Z"}), encoding="utf-8")
            out = io.StringIO()
            self.assertEqual(bw.check_liveness(path, 600, now=now, out=out), 1)
            self.assertIn("age=4200s", out.getvalue())
            self.assertIn("last_non_304_utc=never", out.getvalue())

    def test_check_liveness_reasons_are_distinct_and_never_writes(self) -> None:
        from datetime import UTC, datetime
        now = datetime(2026, 12, 5, 12, 10, 0, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            out = io.StringIO()
            self.assertEqual(bw.check_liveness(path, 600, now=now, out=out), 1)
            self.assertIn("state missing", out.getvalue())
            self.assertFalse(path.exists())
            path.write_text("{not json", encoding="utf-8")
            out = io.StringIO()
            self.assertEqual(bw.check_liveness(path, 600, now=now, out=out), 1)
            self.assertIn("state unreadable", out.getvalue())
            self.assertEqual(path.read_text(encoding="utf-8"), "{not json")

    def test_check_liveness_sleeps_first_and_never_locks_or_fetches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            bw.save_state(path, {"last_check_utc": bw.utc_now()})
            order: list[str] = []
            with mock.patch.object(bw.time, "sleep", lambda s: order.append(f"sleep {s}")),                 mock.patch.object(bw, "exclusive_file_lock", side_effect=AssertionError("lock")),                 mock.patch.object(bw, "fetch_comments_http", side_effect=AssertionError("fetch")),                 mock.patch.object(bw, "resolve_gh_token", side_effect=AssertionError("token")):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = bw.main(["--check-liveness", "--state", str(path), "--sleep", "7"])
            self.assertEqual((rc, out.getvalue(), order), (0, "", ["sleep 7"]))
            self.assertFalse(path.with_suffix(".lock").exists())

    def test_edit_of_old_comment_reported_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / "state.json"
            bw.save_state(
                sp,
                {
                    "last_comment_id": 12,
                    "since": "2026-12-05T13:10:00Z",
                    "etag": None,
                    "seen_updates": {"10": "2026-12-05T13:00:00Z"},
                },
            )
            edited = [_c(10, "[wc @ copilot] changed", updated="2026-12-05T13:30:00Z")]
            rc, out = _poll(sp, edited)
            self.assertEqual(rc, 1)
            self.assertEqual(out.strip(), "EDIT 10 2026-12-05T13:30:00Z [wc @ copilot] changed")
            saved = json.loads(sp.read_text(encoding="utf-8"))
            self.assertEqual(saved["since"], "2026-12-05T13:30:00Z")
            self.assertEqual(saved["seen_updates"]["10"], "2026-12-05T13:30:00Z")
            rc2, out2 = _poll(sp, edited)
            self.assertEqual((rc2, out2), (0, ""))

    def test_legacy_state_does_not_replay_old_comments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / "state.json"
            bw.save_state(
                sp,
                {
                    "last_comment_id": 12,
                    "since": "2026-12-05T13:10:00Z",
                    "etag": '"e1"',
                    "last_check_utc": "2026-12-05T13:11:00Z",
                },
            )
            # since= is inclusive on updated_at, so the watermark comment returns again.
            same = [_c(11, "[wc @ copilot] a", updated="2026-12-05T13:10:00Z"), _c(12, "[wc @ x] b")]
            rc, out = _poll(sp, same)
            self.assertEqual((rc, out), (0, ""))
            # A strictly newer updated_at is an edit.
            rc, out = _poll(sp, [_c(11, "[wc @ copilot] a2", updated="2026-12-05T13:20:00Z")])
            self.assertEqual(rc, 1)
            self.assertTrue(out.startswith("EDIT 11 2026-12-05T13:20:00Z"))

    def test_self_authored_edit_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / "state.json"
            bw.save_state(
                sp,
                {
                    "last_comment_id": 12,
                    "since": "2026-12-05T13:10:00Z",
                    "seen_updates": {"10": "2026-12-05T13:00:00Z"},
                },
            )
            rc, out = _poll(
                sp,
                [_c(10, "[cos @ copilot] mine", updated="2026-12-05T13:30:00Z")],
                ignore_prefixes=bw.build_ignore_prefixes(None, ["cos"]),
            )
            self.assertEqual((rc, out), (0, ""))
            saved = json.loads(sp.read_text(encoding="utf-8"))
            self.assertEqual(saved["since"], "2026-12-05T13:30:00Z")

    def test_seen_updates_is_bounded(self) -> None:
        seen = {str(i): f"2026-12-05T13:{i % 60:02d}:00Z" for i in range(1, 400)}
        self.assertEqual(len(bw._prune_seen(seen)), bw.MAX_SEEN_UPDATES)

    def test_role_prefixes(self) -> None:
        self.assertEqual(bw.build_ignore_prefixes(None, None), ())
        self.assertFalse(bw.is_ignored("[cos @ copilot | host-1] ASK cos-1", bw.build_ignore_prefixes(None, None)))
        self.assertEqual(bw.build_ignore_prefixes(["[x "], None), ("[x ",))
        prefixes = bw.build_ignore_prefixes(None, ["wc"])
        self.assertEqual(prefixes, ("[wc ", "[wc @"))
        self.assertTrue(bw.is_ignored("`[WC @ copilot] hi", prefixes))
        self.assertTrue(bw.is_ignored("[wc-2 @ x]", bw.build_ignore_prefixes(None, ["wc-2"])))
        self.assertFalse(bw.is_ignored("[wcx @ x]", prefixes))

    def test_only_to_filter(self) -> None:
        f = bw.passes_addressee_filter
        names = ("wc",)
        self.assertTrue(f("[a @ b] POST (TO: ALL) x", names))
        self.assertTrue(f("[a @ b] POST (TO: `WC`) x", names))
        self.assertTrue(f("[a @ b] POST (TO: knav and wc) x", names))
        self.assertTrue(f("[a @ b] POST (TO: knav; wc) x", names))
        self.assertTrue(f("[a @ b] ASK (TO: knav) x", names))
        self.assertTrue(f("[a @ b] no addressee here", names))
        self.assertFalse(f("[a @ b] POST (TO: knav) x", names))
        self.assertFalse(f("[a @ b] POST (TO: knav, cos/life) x", names))
        self.assertTrue(f("[a @ b] POST (TO: knav) x", ()))

    def test_only_to_host_qualified_and_cc_fyi(self) -> None:
        f = bw.passes_addressee_filter
        # Bare --only-to matches both bare and host-qualified addressees.
        self.assertTrue(f("[a @ b] STATUS a-1 (TO: knav-coord): x", ("knav-coord",)))
        self.assertTrue(f("[a @ b] STATUS a-1 (TO: knav-coord@host-8bd8d5c6): x", ("knav-coord",)))
        self.assertTrue(f("[a @ b] STATUS a-1 (TO: cos; CC: knav-coord): x", ("knav-coord",)))
        self.assertTrue(f("[a @ b] STATUS a-1 (TO: cos; CC: knav-coord@host-8bd8d5c6): x", ("knav-coord",)))
        self.assertTrue(f("[a @ b] STATUS a-1 (TO: cos; FYI: knav-coord): x", ("knav-coord",)))
        self.assertTrue(f("[a @ b] STATUS a-1 (TO: cos; FYI: knav-coord@host-8bd8d5c6): x", ("knav-coord",)))
        self.assertFalse(f("[a @ b] STATUS a-1 (TO: cos@host-1db83383): x", ("knav-coord",)))

        # Host-qualified --only-to matches its own host and bare <role>, not other hosts.
        hq = ("knav-coord@host-8bd8d5c6",)
        self.assertTrue(f("[a @ b] STATUS a-1 (TO: knav-coord@host-8bd8d5c6): x", hq))
        self.assertTrue(f("[a @ b] STATUS a-1 (TO: knav-coord@HOST-8BD8D5C6): x", hq))
        self.assertTrue(f("[a @ b] STATUS a-1 (TO: knav-coord): x", hq))
        self.assertTrue(f("[a @ b] STATUS a-1 (TO: ALL): x", hq))
        self.assertTrue(f("[a @ b] STATUS a-1 (TO: cos; CC: knav-coord@host-8bd8d5c6): x", hq))
        self.assertTrue(f("[a @ b] STATUS a-1 (TO: cos; FYI: knav-coord@host-8bd8d5c6): x", hq))
        self.assertFalse(f("[a @ b] STATUS a-1 (TO: knav-coord@host-1db83383): x", hq))
        self.assertFalse(f("[a @ b] STATUS a-1 (TO: cos@host-8bd8d5c6): x", hq))

    def test_only_to_role_matches_host_names_without_prefix_matches(self) -> None:
        target = ("knav-coord",)
        for address in ("knav-coord@host-1db83383", "KNAV-COORD@HOST-OTHER"):
            for routing in (f"TO: {address}", f"TO: cos; CC: {address}"):
                with self.subTest(routing=routing):
                    self.assertTrue(
                        bw.passes_addressee_filter(f"[a @ b] STATUS a-1 ({routing}): x", target)
                    )
        for address in ("knav-coord-other", "knav@host-1db83383"):
            with self.subTest(address=address):
                self.assertFalse(
                    bw.passes_addressee_filter(f"[a @ b] STATUS a-1 (TO: {address}): x", target)
                )

    def test_only_to_explicit_host_preserves_bare_role_and_all(self) -> None:
        for target in ("knav-coord@host-1db83383", "knav-coord@host-other"):
            for address in (target.upper(), "knav-coord", "ALL"):
                with self.subTest(target=target, address=address):
                    self.assertTrue(
                        bw.passes_addressee_filter(
                            f"[a @ b] STATUS a-1 (TO: {address}): x", (target,)
                        )
                    )
        self.assertFalse(
            bw.passes_addressee_filter(
                "[a @ b] STATUS a-1 (TO: knav-coord@host-other): x",
                ("knav-coord@host-1db83383",),
            )
        )

    def test_only_to_ignores_summary_lookalikes(self) -> None:
        f = bw.passes_addressee_filter
        target = ("knav-coord",)
        hq = ("knav-coord@host-8bd8d5c6",)
        # Summary text containing CC:/FYI:/TO: or parenthesized lookalikes after "): " must not match.
        self.assertFalse(
            f("[a @ b] STATUS a-1 (TO: other): mentions CC: knav-coord or FYI: knav-coord", target)
        )
        self.assertFalse(
            f("[a @ b] STATUS a-1 (TO: other): summary (CC: knav-coord)", target)
        )
        self.assertFalse(
            f("[a @ b] STATUS a-1 (TO: other): summary (FYI: knav-coord@host-8bd8d5c6)", target)
        )
        self.assertFalse(
            f("[a @ b] STATUS a-1 (TO: other): summary (TO: knav-coord)", target)
        )
        self.assertFalse(
            f("[a @ b] STATUS a-1 (TO: other): summary (CC: knav-coord@host-8bd8d5c6)", hq)
        )
        # Unaddressed header whose summary happens to mention "(TO: other)" still wakes.
        self.assertTrue(
            f("[a @ b] STATUS a-1: summary mentions (TO: other)", target)
        )

    def test_only_to_post_type_from_header_and_ignores_re_labels(self) -> None:
        f = bw.passes_addressee_filter
        # Header ASK still wakes even when addressed to another role.
        self.assertTrue(f("[a @ b] ASK a-1 (TO: other): please review", ("knav-coord",)))
        # Summary-only ASK in STATUS/INFO posts must NOT trigger ASK matching.
        self.assertFalse(
            f("[a @ b] STATUS a-1 (TO: other): answered ASK cos-75", ("knav-coord",))
        )
        self.assertFalse(
            f("[a @ b] INFO a-1 (TO: other): follow-up on ASK coach-100", ("knav-coord",))
        )
        # RE: labels must not be treated as TO/CC/FYI recipients.
        self.assertFalse(
            f("[a @ b] ANSWER a-1 (TO: other; RE: cos-75): done", ("cos-75", "cos"))
        )
        self.assertFalse(
            f("[a @ b] ANSWER a-1 (TO: other; RE: coach-100): done", ("coach-100", "coach"))
        )
        self.assertFalse(
            f(
                "[a @ b] ANSWER a-1 (TO: other; RE: cos-75, knav-coord): done",
                ("knav-coord",),
            )
        )

    def test_filtered_post_advances_watermark_silently(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / "state.json"
            bw.save_state(sp, {"last_comment_id": 12, "since": "2026-12-05T13:10:00Z"})
            rc, out = _poll(
                sp,
                [_c(13, "[k @ c] POST (TO: knav) hi", created="2026-12-05T13:15:00Z")],
                only_to=("wc",),
            )
            self.assertEqual((rc, out), (0, ""))
            saved = json.loads(sp.read_text(encoding="utf-8"))
            self.assertEqual(saved["last_comment_id"], 13)
            self.assertEqual(saved["since"], "2026-12-05T13:15:00Z")
            rc, out = _poll(
                sp,
                [_c(14, "[k @ c] POST (TO: ALL) hi", created="2026-12-05T13:16:00Z")],
                only_to=("wc",),
            )
            self.assertEqual(rc, 1)
            self.assertTrue(out.startswith("BOARD 14 "))

    def test_session_filter_ignores_own_tag_and_wakes_on_same_role_other_session(self) -> None:
        self.assertEqual(bw.normalize_sessions(["AAAA1111", " s-bbbb2222 ", ""]), ("s-aaaa1111", "s-bbbb2222"))
        self.assertTrue(
            bw.is_ignored_session("[cos @ copilot | host-6710b81e | s-aaaa1111] STATUS cos-1", ("s-aaaa1111",))
        )
        self.assertFalse(
            bw.is_ignored_session("[cos @ copilot | host-6710b81e | s-bbbb2222] CLAIM cos-2", ("s-aaaa1111",))
        )
        self.assertFalse(
            bw.is_ignored_session("[cos @ copilot | host-6710b81e] STATUS cos-3", ("s-aaaa1111",))
        )

        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / "state.json"
            bw.save_state(sp, {"last_comment_id": 20, "since": "2026-12-05T13:10:00Z"})
            own_sessions = bw.normalize_sessions(["s-aaaa1111"])

            # Own session tag is ignored silently and persists session_tag in state.
            rc, out = _poll(
                sp,
                [_c(21, "[cos @ copilot | host-6710b81e | s-aaaa1111] STATUS cos-10", created="2026-12-05T13:15:00Z")],
                ignore_sessions=own_sessions,
            )
            self.assertEqual((rc, out), (0, ""))
            saved = json.loads(sp.read_text(encoding="utf-8"))
            self.assertEqual(saved["last_comment_id"], 21)
            self.assertEqual(saved["session_tag"], "s-aaaa1111")

            # Same role with a different session tag wakes the watcher.
            rc, out = _poll(
                sp,
                [_c(22, "[cos @ copilot | host-6710b81e | s-bbbb2222] CLAIM cos-11 (TO: ALL)", created="2026-12-05T13:16:00Z")],
                ignore_sessions=own_sessions,
            )
            self.assertEqual(rc, 1)
            self.assertIn("BOARD 22 ", out)
            self.assertIn("s-bbbb2222", out)
            saved = json.loads(sp.read_text(encoding="utf-8"))
            self.assertEqual(saved["last_comment_id"], 22)
            self.assertEqual(saved["session_tag"], "s-aaaa1111")

    def test_combined_role_and_session_warns_and_wakes_on_successor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / "state.json"
            bw.save_state(sp, {"last_comment_id": 20, "since": "2026-12-05T13:10:00Z"})

            own_post = _c(
                21,
                "[cos @ copilot | host-6710b81e | s-aaaa1111] STATUS cos-10",
                created="2026-12-05T13:15:00Z",
            )
            successor_post = _c(
                22,
                "[cos @ copilot | host-6710b81e | s-bbbb2222] CLAIM cos-11 (TO: cos)",
                created="2026-12-05T13:16:00Z",
            )
            responses = iter(
                [
                    bw.FetchResult(status=200, etag='"e1"', comments=[own_post]),
                    bw.FetchResult(status=200, etag='"e2"', comments=[successor_post]),
                ]
            )

            with (
                mock.patch.object(bw, "fetch_comments_http", side_effect=lambda *_a, **_k: next(responses)),
                mock.patch.object(bw, "resolve_gh_token", return_value="tok"),
            ):
                out1, err1 = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out1), contextlib.redirect_stderr(err1):
                    rc1 = bw.main(["--state", str(sp), "--role", "cos", "--session", "s-aaaa1111", "--once"])
                self.assertEqual(rc1, 0)
                self.assertEqual(out1.getvalue(), "")
                self.assertIn("WARNING board_watch:", err1.getvalue())
                self.assertIn("--role", err1.getvalue())

                out2, err2 = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out2), contextlib.redirect_stderr(err2):
                    rc2 = bw.main(["--state", str(sp), "--role", "cos", "--session", "s-aaaa1111", "--once"])
                self.assertEqual(rc2, 1)
                self.assertIn("BOARD 22 ", out2.getvalue())
                self.assertIn("s-bbbb2222", out2.getvalue())
                self.assertIn("WARNING board_watch:", err2.getvalue())

    def test_rearmed_watcher_without_session_reuses_state_session_tag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / "state.json"
            bw.save_state(
                sp,
                {
                    "last_comment_id": 20,
                    "since": "2026-12-05T13:10:00Z",
                    "session_tag": "s-aaaa1111",
                },
            )

            # Re-armed watcher omits --session; own stored s- tag is still ignored.
            rc1, out1 = _poll(
                sp,
                [_c(21, "[cos @ copilot | host-6710b81e | s-aaaa1111] STATUS cos-10", created="2026-12-05T13:15:00Z")],
            )
            self.assertEqual((rc1, out1), (0, ""))
            saved = json.loads(sp.read_text(encoding="utf-8"))
            self.assertEqual(saved["last_comment_id"], 21)
            self.assertEqual(saved["session_tag"], "s-aaaa1111")

            # Successor with different s- tag wakes the re-armed watcher.
            rc2, out2 = _poll(
                sp,
                [_c(22, "[cos @ copilot | host-6710b81e | s-bbbb2222] CLAIM cos-11 (TO: cos)", created="2026-12-05T13:16:00Z")],
            )
            self.assertEqual(rc2, 1)
            self.assertIn("BOARD 22 ", out2)
            self.assertIn("s-bbbb2222", out2)

    def test_print_child_prompts_outputs_create_session_payloads(self) -> None:
        parent_uri = "agent-host-session://parent-123"
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = bw.main(
                [
                    "--print-child-prompts",
                    "--state",
                    ".local/board-watch-state.json",
                    "--session",
                    "s-deadbeef",
                    "--parent",
                    parent_uri,
                    "--only-to",
                    "cos",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(err.getvalue(), "")
        payload = json.loads(out.getvalue())
        self.assertEqual(set(payload.keys()), {"primary", "watchdog", "notes"})

        for key in ("primary", "watchdog"):
            self.assertEqual(payload[key]["relationship"], "currentSession")
            self.assertEqual(payload[key]["model"], "gpt-6-luna")
            self.assertNotIn("worktree", payload[key])
            self.assertIn(parent_uri, payload[key]["prompt"])

        notes_text = " ".join(payload["notes"])
        self.assertIn("worktree", notes_text)
        self.assertIn("workspace", notes_text)
        self.assertIn("0 running attached shells", notes_text)
        self.assertIn("0 running background task agents", notes_text)

        primary_prompt = payload["primary"]["prompt"]
        self.assertIn("--state .local/board-watch-state.json", primary_prompt)
        self.assertIn("--session s-deadbeef", primary_prompt)
        self.assertIn("--only-to cos", primary_prompt)
        self.assertIn("--interval 60 --max-seconds 1200", primary_prompt)

        watchdog_prompt = payload["watchdog"]["prompt"]
        self.assertIn("--check-liveness", watchdog_prompt)
        self.assertIn("--state .local/board-watch-state.json", watchdog_prompt)
        self.assertIn("--max-age 2700 --sleep 900", watchdog_prompt)
        self.assertIn("After forwarding a stale line, run the command again", watchdog_prompt)

    def test_print_child_prompts_uses_stored_session_and_rejects_missing_parent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / "state.json"
            bw.save_state(sp, {"session_tag": "s-cafe1234"})
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = bw.main(
                    [
                        "--print-child-prompts",
                        "--state",
                        str(sp),
                        "--parent",
                        "agent-host-session://p1",
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(out.getvalue())
            self.assertIn("--session s-cafe1234", payload["primary"]["prompt"])

        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                bw.main(["--print-child-prompts", "--session", "s-deadbeef"])
        self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
