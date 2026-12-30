"""Unit tests for tools/board_post.py."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import board_post as bp
import board_post_check as bpc


def _valid_post(label: str = "cos-10", extra: str = "- First bullet with `backticks` and 'quotes'") -> str:
    host = bpc.compute_host_tag()
    return (
        f"[cos @ copilot | {host} | s-1234abcd] STATUS {label} (TO: life): ready for review\n"
        f"{extra}\n"
    )


def _valid_state() -> str:
    host = bpc.compute_host_tag()
    return (
        f"[cos @ copilot | {host} | s-1234abcd] STATE\n"
        "- Status: nominal\n"
        "- Last label: cos-10\n"
        "- Bullet 3\n"
        "- Bullet 4\n"
        "- Bullet 5\n"
        "- Bullet 6 (STATE allows >5 bullets)\n"
    )


class BoardPostTests(unittest.TestCase):
    def test_lint_rejection_fails_fast_without_posting_or_claiming(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            seq_file = Path(tmp) / "seq.json"
            post_calls: list[tuple] = []
            wake_calls: list[dict] = []
            out = io.StringIO()
            err = io.StringIO()

            args = bp.build_parser().parse_args(
                ["--stdin", "--seq-file", str(seq_file)]
            )
            bad_body = _valid_post(extra=r"- Local path C:\Users\alice\secret.txt")
            rc = bp.run_board_post(
                args,
                body_text=bad_body,
                token_provider=lambda _u: "tok",
                post_fn=lambda *a: post_calls.append(a) or {"id": 999},
                wake_fn=lambda **kw: wake_calls.append(kw) or (True, None),
                out=out,
                err=err,
            )
            self.assertEqual(rc, 2)
            self.assertIn("BLOCKED:", err.getvalue())
            self.assertEqual(post_calls, [])
            self.assertEqual(wake_calls, [])
            self.assertFalse(seq_file.exists())

    def test_label_mismatch_fails_fast(self) -> None:
        out = io.StringIO()
        err = io.StringIO()
        args = bp.build_parser().parse_args(["--stdin", "--label", "cos-99"])
        rc = bp.run_board_post(
            args,
            body_text=_valid_post(label="cos-10"),
            token_provider=lambda _u: "tok",
            post_fn=lambda *a: self.fail("should not post on label mismatch"),
            out=out,
            err=err,
        )
        self.assertEqual(rc, 2)
        self.assertIn("Label mismatch", err.getvalue())

    def test_happy_path_body_file_claim_post_wake_and_state_patch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            body_file = tmp_path / "draft.md"
            state_file = tmp_path / "state.md"
            seq_file = tmp_path / "seq.json"
            body_text = _valid_post(label="cos-11")
            state_text = _valid_state()
            body_file.write_text(body_text, encoding="utf-8")
            state_file.write_text(state_text, encoding="utf-8")

            posted: list[tuple[str, int, str, str]] = []
            wakes: list[dict] = []
            patches: list[tuple[str, int, str, str]] = []
            out = io.StringIO()
            err = io.StringIO()

            args = bp.build_parser().parse_args(
                [
                    "--body-file",
                    str(body_file),
                    "--repo",
                    "owner/repo",
                    "--issue",
                    "426",
                    "--seq-file",
                    str(seq_file),
                    "--state-comment-id",
                    "55555",
                    "--state-body-file",
                    str(state_file),
                ]
            )
            rc = bp.run_board_post(
                args,
                body_text=body_file.read_text(encoding="utf-8"),
                state_body_text=state_file.read_text(encoding="utf-8"),
                token_provider=lambda _u: "verified-tok",
                post_fn=lambda repo, issue, body, tok: (
                    posted.append((repo, issue, body, tok))
                    or {
                        "id": 777001,
                        "created_at": "2026-12-20T18:00:00Z",
                        "html_url": "https://github.com/owner/repo/issues/1#issuecomment-777001",
                    }
                ),
                wake_fn=lambda **kw: wakes.append(kw) or (True, None),
                patch_fn=lambda repo, cid, body, tok: patches.append((repo, cid, body, tok)) or {"id": cid},
                out=out,
                err=err,
            )

            self.assertEqual(rc, 0)
            self.assertEqual(err.getvalue(), "")
            self.assertEqual(len(posted), 1)
            self.assertEqual(posted[0][2], body_text)
            self.assertIn("`backticks`", posted[0][2])
            self.assertEqual(len(wakes), 1)
            self.assertEqual(wakes[0]["comment_id"], 777001)
            self.assertEqual(wakes[0]["body"], body_text)
            self.assertEqual(len(patches), 1)
            self.assertEqual(patches[0][1], 55555)
            self.assertEqual(patches[0][2], state_text)

            seq_data = json.loads(seq_file.read_text(encoding="utf-8"))
            self.assertEqual(seq_data, {"cos": 11})

            result = json.loads(out.getvalue())
            self.assertTrue(result["ok"])
            self.assertTrue(result["comment_posted"])
            self.assertEqual(result["comment_id"], 777001)
            self.assertTrue(result["bus_wake_published"])
            self.assertTrue(result["state_patched"])

    def test_partial_success_wake_failure_reports_comment_id_and_retry_never_reposts(self) -> None:
        body_text = _valid_post(label="cos-12")
        out1 = io.StringIO()
        err1 = io.StringIO()

        args1 = bp.build_parser().parse_args(["--stdin"])
        rc1 = bp.run_board_post(
            args1,
            body_text=body_text,
            token_provider=lambda _u: "tok",
            post_fn=lambda _r, _i, _b, _t: {
                "id": 888002,
                "created_at": "2026-12-20T18:05:00Z",
            },
            wake_fn=lambda **_kw: (False, "TransportError"),
            out=out1,
            err=err1,
        )
        self.assertEqual(rc1, 1)
        res1 = json.loads(out1.getvalue())
        self.assertFalse(res1["ok"])
        self.assertTrue(res1["comment_posted"])
        self.assertEqual(res1["comment_id"], 888002)
        self.assertFalse(res1["bus_wake_published"])
        self.assertEqual(res1["bus_wake_error"], "TransportError")
        self.assertIn("--retry-comment-id 888002", res1["retry_hint"])

        # Now retry using --retry-comment-id: must NEVER call post_fn.
        fetched: list[int] = []
        wakes: list[dict] = []
        out2 = io.StringIO()
        err2 = io.StringIO()
        args2 = bp.build_parser().parse_args(["--retry-comment-id", "888002"])
        rc2 = bp.run_board_post(
            args2,
            token_provider=lambda _u: "tok",
            post_fn=lambda *a: self.fail("retry mode must never repost a comment"),
            fetch_fn=lambda _r, cid, _t: fetched.append(cid) or {
                "id": cid,
                "created_at": "2026-12-20T18:05:00Z",
                "body": body_text,
            },
            wake_fn=lambda **kw: wakes.append(kw) or (True, None),
            out=out2,
            err=err2,
        )
        self.assertEqual(rc2, 0)
        self.assertEqual(fetched, [888002])
        self.assertEqual(len(wakes), 1)
        self.assertEqual(wakes[0]["comment_id"], 888002)
        self.assertEqual(wakes[0]["body"], body_text)
        res2 = json.loads(out2.getvalue())
        self.assertTrue(res2["ok"])
        self.assertTrue(res2["retry_mode"])
        self.assertFalse(res2["comment_posted"])
        self.assertTrue(res2["bus_wake_published"])

    def test_partial_success_state_failure_and_retry_without_repost(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.md"
            state_text = _valid_state()
            state_file.write_text(state_text, encoding="utf-8")

            out1 = io.StringIO()
            args1 = bp.build_parser().parse_args(
                [
                    "--stdin",
                    "--state-comment-id",
                    "44444",
                    "--state-body-file",
                    str(state_file),
                ]
            )
            rc1 = bp.run_board_post(
                args1,
                body_text=_valid_post(label="cos-13"),
                state_body_text=state_text,
                token_provider=lambda _u: "tok",
                post_fn=lambda _r, _i, _b, _t: {"id": 888003, "created_at": "2026-12-20T18:10:00Z"},
                wake_fn=lambda **_kw: (True, None),
                patch_fn=lambda *_a: (_ for _ in ()).throw(RuntimeError("GitHub HTTP 502")),
                out=out1,
                err=io.StringIO(),
            )
            self.assertEqual(rc1, 1)
            res1 = json.loads(out1.getvalue())
            self.assertEqual(res1["comment_id"], 888003)
            self.assertTrue(res1["bus_wake_published"])
            self.assertFalse(res1["state_patched"])
            self.assertIn("502", res1["state_error"])
            self.assertIn("--retry-comment-id 888003", res1["retry_hint"])
            self.assertIn("--no-wake", res1["retry_hint"])

            # Retry only the STATE patch with --no-wake.
            patches: list[int] = []
            out2 = io.StringIO()
            args2 = bp.build_parser().parse_args(
                [
                    "--retry-comment-id",
                    "888003",
                    "--no-wake",
                    "--state-comment-id",
                    "44444",
                    "--state-body-file",
                    str(state_file),
                ]
            )
            rc2 = bp.run_board_post(
                args2,
                state_body_text=state_text,
                token_provider=lambda _u: "tok",
                post_fn=lambda *_a: self.fail("retry mode must never repost"),
                wake_fn=lambda **_kw: self.fail("--no-wake should skip wake"),
                patch_fn=lambda _r, cid, _b, _t: patches.append(cid) or {"id": cid},
                out=out2,
                err=io.StringIO(),
            )
            self.assertEqual(rc2, 0)
            self.assertEqual(patches, [44444])
            res2 = json.loads(out2.getvalue())
            self.assertTrue(res2["ok"])
            self.assertTrue(res2["state_patched"])
            self.assertTrue(res2["bus_wake_skipped"])

    def test_resolve_bus_env_merges_windows_user_env_without_overriding_process_env(self) -> None:
        merged = bp.resolve_bus_env(
            env={"AGENT_BUS_API_URL": "https://process.example/api"},
            win_env_loader=lambda: {
                "AGENT_BUS_API_URL": "https://registry.example/api",
                "AGENT_BUS_TOKEN": "reg-tok",
                "AGENT_BUS_KEY_FILE": "/tmp/bus.key",
            },
        )
        self.assertEqual(merged["AGENT_BUS_API_URL"], "https://process.example/api")
        self.assertEqual(merged["AGENT_BUS_TOKEN"], "reg-tok")
        self.assertEqual(merged["AGENT_BUS_KEY_FILE"], "/tmp/bus.key")

    def test_main_reads_utf8_stdin_safely(self) -> None:
        body_text = _valid_post(label="cos-14", extra="- UTF-8 check: `code` — em-dash")
        fake_stdin = io.StringIO(body_text)
        out = io.StringIO()
        with (
            mock.patch.object(bp.sys, "stdin", fake_stdin),
            mock.patch.object(bp.sys, "stdout", out),
            mock.patch.object(bp.bw, "resolve_gh_token", return_value="tok"),
            mock.patch.object(
                bp,
                "post_issue_comment",
                return_value={"id": 9001, "created_at": "2026-12-20T18:20:00Z"},
            ) as post_mock,
            mock.patch.object(bp, "publish_wake_strict", return_value=(True, None)),
        ):
            rc = bp.main(["--stdin"])
        self.assertEqual(rc, 0)
        self.assertEqual(post_mock.call_args.args[2], body_text)
        res = json.loads(out.getvalue())
        self.assertEqual(res["comment_id"], 9001)

    def test_send_timing_fields_and_content_free_jsonl_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            timing_log = Path(tmp) / "board-timing.jsonl"
            state_file = Path(tmp) / "state.md"
            state_text = _valid_state()
            state_file.write_text(state_text, encoding="utf-8")
            body_text = _valid_post(label="cos-25", extra="- UniqueMarkerBody98765")
            out = io.StringIO()
            args = bp.build_parser().parse_args(
                [
                    "--stdin",
                    "--state-comment-id",
                    "55555",
                    "--state-body-file",
                    str(state_file),
                    "--timing-log",
                    str(timing_log),
                ]
            )
            rc = bp.run_board_post(
                args,
                body_text=body_text,
                state_body_text=state_text,
                token_provider=lambda _u: "ghp_SuperSecretTokenValue123456",
                post_fn=lambda _r, _i, _b, _t: {
                    "id": 9025,
                    "created_at": "2026-12-20T18:30:00Z",
                },
                wake_fn=lambda **_kw: (True, None),
                patch_fn=lambda _r, cid, _b, _t: {"id": cid},
                out=out,
                err=io.StringIO(),
            )
            self.assertEqual(rc, 0)
            res = json.loads(out.getvalue())
            self.assertRegex(res["started_utc"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
            self.assertRegex(res["finished_utc"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
            for field in ("lint_ms", "github_post_ms", "bus_publish_ms", "state_patch_ms", "total_ms"):
                self.assertIsInstance(res[field], int)
                self.assertGreaterEqual(res[field], 0)

            raw_log = timing_log.read_text(encoding="utf-8")
            self.assertNotIn("UniqueMarkerBody98765", raw_log)
            self.assertNotIn("ghp_SuperSecretTokenValue123456", raw_log)
            lines = raw_log.splitlines()
            self.assertEqual(len(lines), 1)
            rec = json.loads(lines[0])
            self.assertEqual(rec["direction"], "send")
            self.assertEqual(rec["comment_id"], 9025)
            self.assertTrue(rec["bus_wake_published"])
            self.assertIn("state_patch_ms", rec)

            # Verify BOARD_TIMING_LOG env var fallback when --timing-log is omitted.
            out2 = io.StringIO()
            args2 = bp.build_parser().parse_args(["--stdin"])
            with mock.patch.dict(os.environ, {"BOARD_TIMING_LOG": str(timing_log)}, clear=False):
                rc2 = bp.run_board_post(
                    args2,
                    body_text=_valid_post(label="cos-26"),
                    token_provider=lambda _u: "tok",
                    post_fn=lambda _r, _i, _b, _t: {
                        "id": 9026,
                        "created_at": "2026-12-20T18:31:00Z",
                    },
                    wake_fn=lambda **_kw: (True, None),
                    out=out2,
                    err=io.StringIO(),
                )
            self.assertEqual(rc2, 0)
            self.assertEqual(len(timing_log.read_text(encoding="utf-8").splitlines()), 2)

    def test_publish_wake_strict_ignores_stale_agent_bus_topic(self) -> None:
        published: list[tuple[str, dict]] = []

        class _FakeBus:
            def publish(self, topic: str, payload: dict, **kwargs: object) -> None:
                published.append((topic, payload))

            def close(self) -> None:
                pass

        err = io.StringIO()
        with mock.patch.object(bp.bw.sys, "stderr", err):
            ok, err_msg = bp.publish_wake_strict(
                repo="owner/repo",
                issue=444,
                comment_id=12345,
                created_at="2026-12-28T00:00:00Z",
                body=_valid_post(label="cos-30"),
                bus_env={
                    "AGENT_BUS_API_URL": "https://bus.example/api",
                    "AGENT_BUS_TOKEN": "tok",
                    "AGENT_BUS_KEY": "k",
                    "AGENT_BUS_TOPIC": "board.owner.repo.426",
                },
                bus_factory=_FakeBus,
            )
        self.assertTrue(ok)
        self.assertIsNone(err_msg)
        self.assertEqual(len(published), 1)
        self.assertEqual(published[0][0], "board.owner.repo.444")
        self.assertIn("ignoring stale AGENT_BUS_TOPIC='board.owner.repo.426'", err.getvalue())


if __name__ == "__main__":
    unittest.main()
