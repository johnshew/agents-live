"""Unit tests for board_post_check.py."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import board_post_check
from board_post_check import (
    allocate_next_label,
    check_and_claim_label,
    check_live_duplicate,
    check_post,
    compute_host_tag,
    extract_label,
    generate_session_tag,
    get_or_create_session_tag,
    highest_role_label_on_issue,
)

VALID_POST = """[cos @ copilot | host-6710b81e] ASK cos-6 (TO: ALL): Adopt factory practices?

- VERIFY: prove regression tests fail without the fix.
- Safety in tools: run board_post_check.py before posting.
- Phase 0: coder + reviewer agree on plan before coding.
- Check time: 2026-12-05T18:00Z.
"""


class BoardPostCheckTests(unittest.TestCase):
    def test_valid_post_passes(self) -> None:
        self.assertEqual(check_post(VALID_POST), [])

    def test_empty_post_fails(self) -> None:
        self.assertTrue(check_post("   \n"))

    def test_missing_header_fails(self) -> None:
        violations = check_post("ASK cos-6 (TO: ALL): missing header")
        self.assertTrue(any("header" in v.lower() for v in violations))

    def test_windows_path_blocked(self) -> None:
        post = VALID_POST + "\n- See D:\\cos\\AGENTS.md for details.\n"
        violations = check_post(post)
        self.assertTrue(any("Windows absolute" in v for v in violations))

    def test_unix_path_blocked(self) -> None:
        post = VALID_POST + "\n- See /Users/example/repo/file.md.\n"
        violations = check_post(post)
        self.assertTrue(any("Unix absolute" in v for v in violations))

    def test_email_blocked_but_board_header_at_allowed(self) -> None:
        post = VALID_POST + "\n- Contact someone@example.com.\n"
        violations = check_post(post)
        self.assertTrue(any("email" in v.lower() for v in violations))

    def test_secret_token_blocked(self) -> None:
        post = VALID_POST + "\n- Token: ghp_1234567890abcdefghij1234567890abcd\n"
        violations = check_post(post)
        self.assertTrue(any("secret" in v.lower() for v in violations))

    def test_long_blockquote_blocked(self) -> None:
        post = (
            VALID_POST
            + "\n> This is a quoted source body that clearly exceeds forty characters in length.\n"
        )
        violations = check_post(post)
        self.assertTrue(any("blockquote" in v.lower() for v in violations))

    def test_long_double_quoted_string_blocked(self) -> None:
        post = (
            VALID_POST
            + '\n- Body: "This quoted source excerpt is definitely longer than forty characters."\n'
        )
        violations = check_post(post)
        self.assertTrue(any("quoted string" in v.lower() for v in violations))

    def test_short_quote_allowed(self) -> None:
        post = (
            "[cos @ copilot | host-6710b81e] Note:\n\n"
            '- Short phrase "a test that cannot fail" is fine.\n'
        )
        self.assertEqual(check_post(post), [])

    def test_bullet_limit_enforced(self) -> None:
        post = (
            "[cos @ copilot | host-6710b81e] Too many bullets:\n"
            "- 1\n- 2\n- 3\n- 4\n- 5\n- 6\n"
        )
        violations = check_post(post)
        self.assertTrue(any("Too many bullets" in v for v in violations))

    def test_extract_label(self) -> None:
        self.assertEqual(extract_label(VALID_POST), ("cos", 6))
        self.assertEqual(
            extract_label("[coach @ claude-code | host-6710b81e] coach-17: hi"),
            ("coach", 17),
        )
        self.assertIsNone(extract_label("[cos @ copilot | host-6710b81e] Note: hi"))

    def test_atomic_allocate_next_label_prevents_collision(self) -> None:
        seq = Path(tempfile.mkdtemp()) / "board-seq.json"
        self.assertEqual(allocate_next_label("cos", seq, min_next=14), "cos-14")
        self.assertEqual(allocate_next_label("cos", seq, min_next=14), "cos-15")
        self.assertEqual(allocate_next_label("coach", seq), "coach-1")

    def test_check_and_claim_blocks_duplicate_label(self) -> None:
        seq = Path(tempfile.mkdtemp()) / "board-seq.json"
        allocate_next_label("cos", seq, min_next=13)
        dup_post = "[cos @ copilot | host-6710b81e] ANNOUNCE cos-12 (TO: ALL): dup\n"
        violations = check_and_claim_label(dup_post, seq, claim=True)
        self.assertTrue(any("Duplicate" in v and "cos-14" in v for v in violations))

        fresh_post = "[cos @ copilot | host-6710b81e] ASK cos-14 (TO: ALL): fresh\n"
        self.assertEqual(check_and_claim_label(fresh_post, seq, claim=True), [])
        # Second tab trying cos-14 is now blocked.
        self.assertTrue(check_and_claim_label(fresh_post, seq, claim=True))

    def test_check_live_duplicate_blocks_existing_issue_label(self) -> None:
        post = "[cos @ copilot | host-6710b81e] ANNOUNCE cos-12 (TO: ALL): hi\n"
        violations = check_live_duplicate(
            post,
            "johnshew/life#419",
            fetcher=lambda _ref: {"cos-12", "coach-17"},
        )
        self.assertTrue(any("cos-12" in v for v in violations))
        self.assertEqual(
            check_live_duplicate(
                "[cos @ copilot | host-6710b81e] ASK cos-14 (TO: ALL): hi\n",
                "johnshew/life#419",
                fetcher=lambda _ref: {"cos-12", "coach-17"},
            ),
            [],
        )

    def test_host_tag_and_dated_coordinator_header(self) -> None:
        tag = compute_host_tag("My-Workstation")
        self.assertEqual(tag, compute_host_tag("my-workstation"))
        self.assertRegex(tag, r"^host-[0-9a-f]{8}$")
        dated_post = (
            f"[life-20261205 @ claude-code | {tag}] STATUS life-12 (TO: ALL): online.\n"
        )
        self.assertEqual(check_post(dated_post), [])
        self.assertEqual(extract_label(dated_post), ("life", 12))

    def test_session_header_optional_vs_required(self) -> None:
        with_session = "[cos @ copilot | host-6710b81e | s-1a2b3c4d] STATUS cos-10 (TO: ALL): ok.\n"
        without_session = "[cos @ copilot | host-6710b81e] STATUS cos-10 (TO: ALL): ok.\n"
        bad_session = "[cos @ copilot | host-6710b81e | s-xyz] STATUS cos-10 (TO: ALL): ok.\n"

        self.assertEqual(check_post(with_session), [])
        self.assertEqual(check_post(without_session), [])
        self.assertTrue(check_post(bad_session))

        self.assertEqual(check_post(with_session, require_session=True), [])
        violations = check_post(without_session, require_session=True)
        self.assertTrue(any("s-<8hex>" in v for v in violations))
        self.assertTrue(check_post(bad_session, require_session=True))

    def test_generate_session_tag_format(self) -> None:
        tag1 = generate_session_tag()
        tag2 = generate_session_tag()
        self.assertRegex(tag1, r"^s-[0-9a-f]{8}$")
        self.assertRegex(tag2, r"^s-[0-9a-f]{8}$")
        self.assertNotEqual(tag1, tag2)

    def test_highest_role_label_on_issue(self) -> None:
        labels = {"cos-3", "cos-12", "cos-9", "coach-25", "cos-work-99"}
        self.assertEqual(
            highest_role_label_on_issue("cos", "johnshew/life#419", fetcher=lambda _ref: labels),
            12,
        )
        self.assertEqual(
            highest_role_label_on_issue("coach", "johnshew/life#419", fetcher=lambda _ref: labels),
            25,
        )
        self.assertEqual(
            highest_role_label_on_issue("life", "johnshew/life#419", fetcher=lambda _ref: labels),
            0,
        )

    def test_session_tag_with_state_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "watch-state.json"
            state_path.write_text(json.dumps({"last_comment_id": 42}) + "\n", encoding="utf-8")

            out1 = io.StringIO()
            with contextlib.redirect_stdout(out1):
                rc1 = board_post_check.main(["--session-tag", "--state", str(state_path)])
            self.assertEqual(rc1, 0)
            tag1 = out1.getvalue().strip()
            self.assertRegex(tag1, r"^s-[0-9a-f]{8}$")

            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["session_tag"], tag1)
            self.assertEqual(saved["last_comment_id"], 42)

            out2 = io.StringIO()
            with contextlib.redirect_stdout(out2):
                rc2 = board_post_check.main(["--session-tag", "--state", str(state_path)])
            self.assertEqual(rc2, 0)
            self.assertEqual(out2.getvalue().strip(), tag1)
            self.assertEqual(get_or_create_session_tag(state_path), tag1)

    def test_next_label_check_issue_fails_closed_on_fetcher_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            seq_path = Path(tmp) / "board-seq.json"
            with mock.patch.object(
                board_post_check,
                "fetch_issue_labels",
                side_effect=RuntimeError("gh api failed (1)"),
            ):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = board_post_check.main(
                        [
                            "--next-label",
                            "cos",
                            "--seq-file",
                            str(seq_path),
                            "--check-issue",
                            "johnshew/life#419",
                        ]
                    )
            self.assertEqual(rc, 2)
            self.assertEqual(out.getvalue(), "")
            self.assertIn("BLOCKED:", err.getvalue())
            self.assertIn("gh api failed (1)", err.getvalue())
            self.assertFalse(seq_path.exists())


if __name__ == "__main__":
    unittest.main()
