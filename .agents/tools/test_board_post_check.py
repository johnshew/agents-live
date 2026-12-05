"""Unit tests for board_post_check.py."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from board_post_check import (
    allocate_next_label,
    check_and_claim_label,
    check_live_duplicate,
    check_post,
    compute_host_tag,
    extract_label,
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


if __name__ == "__main__":
    unittest.main()
