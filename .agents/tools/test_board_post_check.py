"""Unit tests for board_post_check.py."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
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
    fetch_issue_labels,
    generate_session_tag,
    get_or_create_session_tag,
    highest_role_label_on_issue,
)

LOCAL_HOST_TAG = compute_host_tag()

VALID_POST = f"""[cos @ copilot | {LOCAL_HOST_TAG}] ASK cos-6 (TO: ALL): Adopt factory practices?

- VERIFY: prove regression tests fail without the fix.
- Safety in tools: run board_post_check.py before posting.
- Phase 0: coder + reviewer agree on plan before coding.
- Check time: 2026-12-05T18:00Z.
"""


class BoardPostCheckTests(unittest.TestCase):
    def test_valid_post_passes(self) -> None:
        self.assertEqual(check_post(VALID_POST), [])

    def test_dev_assistant_headers_and_labels(self) -> None:
        for session in ("", " | s-1a2b3c4d"):
            with self.subTest(session=session):
                post = (
                    f"[dev-assistant @ copilot | {LOCAL_HOST_TAG}{session}] "
                    "ASK dev-assistant-1 (TO: cos): Route developer request.\n"
                )
                self.assertEqual(check_post(post, require_session=bool(session)), [])
                self.assertEqual(extract_label(post), ("dev-assistant", 1))

    def test_blank_structured_headline_warns_without_blocking(self) -> None:
        for headline in (
            "STATUS cos-20 (TO: ALL):",
            "ANSWER cos-21 (TO: life; RE: life-38): \t",
            "STATE (role: coordinator; updated: 2026-12-07T13:00Z):",
        ):
            with self.subTest(headline=headline):
                post = (
                    f"[cos @ copilot | {LOCAL_HOST_TAG} | s-1a2b3c4d] {headline}\n\n"
                    "- Details here do not replace the line-1 summary.\n"
                )
                self.assertEqual(check_post(post), [])
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = board_post_check.main(["--text", post])
                self.assertEqual(rc, 0)
                self.assertIn("OK:", out.getvalue())
                self.assertIn("WARN:", err.getvalue())
                self.assertIn("line 1", err.getvalue())
                self.assertIn("summary", err.getvalue())

    def test_populated_structured_headline_does_not_warn(self) -> None:
        for summary in (
            "Ready.",
            " \tHealthy; next check: 13:30 UTC.",
            "Ready (next):",
        ):
            with self.subTest(summary=summary):
                post = (
                    f"[cos @ copilot | {LOCAL_HOST_TAG}] "
                    f"STATUS cos-20 (TO: ALL; RE: life-38): {summary}\n"
                )
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = board_post_check.main(["--text", post])
                self.assertEqual(rc, 0)
                self.assertIn("OK:", out.getvalue())
                self.assertEqual(err.getvalue(), "")

    def test_blank_headline_warning_does_not_bypass_content_checks(self) -> None:
        post = (
            f"[cos @ copilot | {LOCAL_HOST_TAG}] STATUS cos-20 (TO: ALL):\n\n"
            "- Contact someone@example.com.\n"
        )
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = board_post_check.main(["--text", post])
        self.assertEqual(rc, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("BLOCKED:", err.getvalue())
        self.assertIn("email address", err.getvalue())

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

    def test_host_qualified_addressees_allowed_and_real_email_still_blocked(self) -> None:
        other_host = "host-8bd8d5c6" if LOCAL_HOST_TAG != "host-8bd8d5c6" else "host-22222222"
        post = (
            f"[cos @ copilot | {LOCAL_HOST_TAG} | s-1a2b3c4d] STATUS cos-20 "
            f"(TO: app-coord@{other_host}, cos@{LOCAL_HOST_TAG}; "
            f"CC: hub@host-22222222; FYI: coach@host-11111111): ready.\n\n"
            f"- Handed off to app-coord@{other_host}.\n"
        )
        self.assertEqual(check_post(post), [])
        self.assertEqual(extract_label(post), ("cos", 20))

        email_lookalike = post + f"\n- Not a host tag: app-coord@{other_host}.com\n"
        violations = check_post(email_lookalike)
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
            f"[cos @ copilot | {LOCAL_HOST_TAG}] Note:\n\n"
            '- Short phrase "a test that cannot fail" is fine.\n'
        )
        self.assertEqual(check_post(post), [])

    def test_cos_developer_directive_passes(self) -> None:
        for prefix in ("", "- "):
            with self.subTest(prefix=prefix):
                post = (
                    f"[cos @ copilot | {LOCAL_HOST_TAG} | s-1a2b3c4d] "
                    "ASK cos-359 (TO: ALL): Approved installation.\n"
                    f"{prefix}DEVELOPER DIRECTIVE: Install the reviewed template; "
                    f"action: install; target: user instructions; hosts: {LOCAL_HOST_TAG}.\n"
                )
                self.assertEqual(check_post(post, require_session=True), [])

    def test_developer_directive_requires_cos_header(self) -> None:
        for role in ("coach", "release", "peer", "cos-peer"):
            for require_header in (True, False):
                with self.subTest(role=role, require_header=require_header):
                    post = (
                        f"[{role} @ copilot | {LOCAL_HOST_TAG}] STATUS: Request.\n"
                        "DEVELOPER DIRECTIVE: Install the reviewed template.\n"
                    )
                    violations = check_post(post, require_header=require_header)
                    self.assertTrue(any("requires a valid cos header" in v for v in violations))
        violations = check_post(
            "DEVELOPER DIRECTIVE: Install the reviewed template.", require_header=False
        )
        self.assertTrue(any("requires a valid cos header" in v for v in violations))

    def test_empty_developer_directive_rejected(self) -> None:
        for instruction in ("", " \t", "\nInstall the reviewed template."):
            with self.subTest(instruction=instruction):
                post = (
                    f"[cos @ copilot | {LOCAL_HOST_TAG}] STATUS: Request.\n"
                    f"DEVELOPER DIRECTIVE:{instruction}\n"
                )
                self.assertTrue(any("non-empty" in v for v in check_post(post)))

    def test_inline_marker_is_not_a_directive_line(self) -> None:
        for role in ("cos", "coach"):
            with self.subTest(role=role):
                post = (
                    f"[{role} @ copilot | {LOCAL_HOST_TAG}] STATUS: Request.\n"
                    "Note: DEVELOPER DIRECTIVE: Install the template.\n"
                )
                violations = check_post(post)
                self.assertTrue(any("must start its own line" in v for v in violations))
                if role != "cos":
                    self.assertTrue(any("valid cos header" in v for v in violations))

    def test_long_directive_quote_allowed_only_on_cos_marker_line(self) -> None:
        quote = '"Install the reviewed instruction template on the listed hosts only."'
        post = (
            f"[cos @ copilot | {LOCAL_HOST_TAG}] STATUS: Request.\n"
            f"DEVELOPER DIRECTIVE: {quote}\n"
        )
        self.assertEqual(check_post(post), [])
        self.assertTrue(any("quoted string" in v for v in check_post(post + f"- Note: {quote}\n")))
        peer_post = post.replace("[cos @", "[coach @")
        violations = check_post(peer_post)
        self.assertTrue(any("valid cos header" in v for v in violations))
        self.assertTrue(any("quoted string" in v for v in violations))

    def test_near_miss_directive_markers_rejected(self) -> None:
        for role in ("cos", "coach"):
            for marker in (
                "developer directive:",
                "Developer Directive:",
                "DEVELOPER DIRECTIVE :",
                "DEVELOPER DIRECTIVE\t:",
            ):
                for prefix in ("", "- ", "Note: "):
                    with self.subTest(role=role, marker=marker, prefix=prefix):
                        post = (
                            f"[{role} @ copilot | {LOCAL_HOST_TAG}] STATUS: Request.\n"
                            f'{prefix}{marker} "Install the reviewed template on listed hosts only."\n'
                        )
                        violations = check_post(post)
                        self.assertTrue(any("exact DEVELOPER DIRECTIVE:" in v for v in violations))
                        self.assertTrue(any("quoted string" in v for v in violations))
                        if role != "cos":
                            self.assertTrue(any("valid cos header" in v for v in violations))

    def test_inline_backticked_marker_mentions_allowed(self) -> None:
        for role in ("cos", "coach"):
            for ticks in ("`", "``"):
                with self.subTest(role=role, ticks=ticks):
                    post = (
                        f"[{role} @ copilot | {LOCAL_HOST_TAG}] STATUS: Discussion.\n"
                        f"- Use the {ticks}DEVELOPER DIRECTIVE:{ticks} marker only as specified.\n"
                        f"Reject the {ticks}developer directive :{ticks} variant.\n"
                    )
                    self.assertEqual(check_post(post), [])
                    unsafe = post + "DEVELOPER DIRECTIVE: Install the template.\n"
                    if role != "cos":
                        self.assertTrue(any("valid cos header" in v for v in check_post(unsafe)))
                    private = post + "- Contact `someone@example.com`.\n"
                    self.assertTrue(any("email address" in v for v in check_post(private)))

    def test_standalone_backticked_markers_rejected(self) -> None:
        for role in ("cos", "coach"):
            for prefix in ("", "- "):
                with self.subTest(role=role, prefix=prefix):
                    post = (
                        f"[{role} @ copilot | {LOCAL_HOST_TAG}] STATUS: Request.\n"
                        f"{prefix}`DEVELOPER DIRECTIVE:` Install the template.\n"
                    )
                    violations = check_post(post)
                    self.assertTrue(any("exact DEVELOPER DIRECTIVE:" in v for v in violations))
                    if role != "cos":
                        self.assertTrue(any("valid cos header" in v for v in violations))

    def test_directive_quotes_still_enforce_content_free_checks(self) -> None:
        for private_text, expected in (
            ("someone@example.com", "email address"),
            ("ghp_1234567890abcdefghij1234567890abcd", "possible secret"),
            ("D:\\private\\instructions.md", "Windows absolute"),
            ("/Users/example/instructions.md", "Unix absolute"),
        ):
            with self.subTest(expected=expected):
                post = (
                    f"[cos @ copilot | {LOCAL_HOST_TAG}] STATUS: Request.\n"
                    f'DEVELOPER DIRECTIVE: "Install the reviewed template using {private_text}."\n'
                )
                violations = check_post(post)
                self.assertTrue(any(expected in v for v in violations))
                self.assertFalse(any("quoted string" in v for v in violations))

    def test_bullet_limit_enforced(self) -> None:
        post = (
            f"[cos @ copilot | {LOCAL_HOST_TAG}] Too many bullets:\n"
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
            "owner/repo#1",
            fetcher=lambda _ref: {"cos-12", "coach-17"},
        )
        self.assertTrue(any("cos-12" in v for v in violations))
        self.assertEqual(
            check_live_duplicate(
                "[cos @ copilot | host-6710b81e] ASK cos-14 (TO: ALL): hi\n",
                "owner/repo#1",
                fetcher=lambda _ref: {"cos-12", "coach-17"},
            ),
            [],
        )

    def test_host_tag_and_dated_coordinator_header(self) -> None:
        tag = compute_host_tag("My-Workstation")
        self.assertEqual(tag, compute_host_tag("my-workstation"))
        self.assertRegex(tag, r"^host-[0-9a-f]{8}$")
        dated_post = (
            f"[hub-20261205 @ claude-code | {tag}] STATUS hub-12 (TO: ALL): online.\n"
        )
        self.assertEqual(check_post(dated_post, allow_host_mismatch=True), [])
        self.assertEqual(extract_label(dated_post), ("hub", 12))

    def test_host_tag_file_override_and_os_hash_fallback(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(Path, "home", return_value=Path(tmp)),
            mock.patch.dict(os.environ),
            mock.patch.object(board_post_check.socket, "gethostname", return_value="CPC-EXAMPLE"),
        ):
            os.environ.pop("FLEET_HOST_ALIAS", None)
            legacy = "host-" + hashlib.sha256(b"cpc-example").hexdigest()[:8]
            self.assertEqual(compute_host_tag(), legacy)
            path = Path(tmp) / ".config" / "agent-standards" / "host-alias"
            path.parent.mkdir(parents=True)
            path.write_text("devbox-main\n", encoding="utf-8")
            self.assertEqual(compute_host_tag(), "devbox-main")
            os.environ["FLEET_HOST_ALIAS"] = "laptop-a"
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(board_post_check.main(["--host-tag"]), 0)
            self.assertEqual(out.getvalue(), "laptop-a\n")
            for tag in ("laptop-a", legacy):
                post = f"[coord @ cli | {tag} | s-11111111] STATUS coord-1 (TO: ALL): ok"
                self.assertEqual(check_post(post, require_session=True), [])
            for tag in ("devbox-main", "host-00000000"):
                self.assertIn("Host tag mismatch", check_post(f"[coord @ cli | {tag}]")[0])

    def test_bad_alias_blocks_without_echoing_asset_name_or_using_fallback(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(Path, "home", return_value=Path(tmp)),
            mock.patch.dict(os.environ),
        ):
            path = Path(tmp) / ".config" / "agent-standards" / "host-alias"
            path.parent.mkdir(parents=True)
            path.write_text("cpc-example\n", encoding="utf-8")
            os.environ.pop("FLEET_HOST_ALIAS", None)
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(board_post_check.main(["--host-tag"]), 2)
            self.assertEqual(out.getvalue(), "")
            self.assertNotIn("cpc-example", err.getvalue())
            self.assertTrue(check_post("[coord @ cli | host-11111111]"))
            for alias in ("", "x", "a" * 33, "1a", "a_b", "Abox", "a\nb", "CPC-EXAMPLE", "cpc-example"):
                with self.subTest(alias=alias):
                    os.environ["FLEET_HOST_ALIAS"] = alias
                    with self.assertRaises(ValueError):
                        compute_host_tag()
                    self.assertTrue(check_post(f"[coord @ cli | {alias}]", allow_host_mismatch=True))
            for alias in ("ab", "a" * 32, "workstation-1"):
                os.environ["FLEET_HOST_ALIAS"] = alias
                self.assertEqual(compute_host_tag(), alias)
            self.assertTrue(check_post("[coord @ cli | workstation-1] ASK coord-1 (TO: peer@CPC-EXAMPLE): hi"))

    def test_host_tag_matching_local_machine_passes(self) -> None:
        post = f"[cos @ copilot | {LOCAL_HOST_TAG} | s-1a2b3c4d] STATUS cos-10 (TO: ALL): ok.\n"
        self.assertEqual(check_post(post), [])
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = board_post_check.main(["--text", post])
        self.assertEqual(rc, 0)
        self.assertEqual(err.getvalue(), "")

    def test_host_tag_mismatch_fails_with_helpful_error(self) -> None:
        other_tag = "host-00000000" if LOCAL_HOST_TAG != "host-00000000" else "host-ffffffff"
        post = f"[cos @ copilot | {other_tag} | s-1a2b3c4d] STATUS cos-10 (TO: ALL): ok.\n"
        violations = check_post(post)
        self.assertEqual(len(violations), 1)
        self.assertIn(other_tag, violations[0])
        self.assertIn(LOCAL_HOST_TAG, violations[0])
        self.assertIn("python .agents/tools/board_post_check.py --host-tag", violations[0])

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = board_post_check.main(["--text", post])
        self.assertEqual(rc, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("BLOCKED:", err.getvalue())
        self.assertIn(other_tag, err.getvalue())
        self.assertIn(LOCAL_HOST_TAG, err.getvalue())
        self.assertIn("--host-tag", err.getvalue())

    def test_allow_host_mismatch_overrides_mismatch(self) -> None:
        other_tag = "host-00000000" if LOCAL_HOST_TAG != "host-00000000" else "host-ffffffff"
        post = f"[cos @ copilot | {other_tag} | s-1a2b3c4d] STATUS cos-10 (TO: ALL): ok.\n"
        self.assertEqual(check_post(post, allow_host_mismatch=True), [])
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = board_post_check.main(["--text", post, "--allow-host-mismatch"])
        self.assertEqual(rc, 0)
        self.assertEqual(err.getvalue(), "")

    def test_malformed_host_tag_fails_header_check(self) -> None:
        for bad_tag in ("host-laptop", "host-6710b81", "host-6710b81e9"):
            post = f"[cos @ copilot | {bad_tag} | s-1a2b3c4d] STATUS cos-10 (TO: ALL): ok.\n"
            violations = check_post(post)
            self.assertTrue(
                any("header" in v.lower() for v in violations),
                f"Expected header violation for {bad_tag}, got: {violations}",
            )
            self.assertTrue(
                any("header" in v.lower() for v in check_post(post, require_session=True)),
                f"Expected session header violation for {bad_tag}",
            )

    def test_session_header_optional_vs_required(self) -> None:
        with_session = f"[cos @ copilot | {LOCAL_HOST_TAG} | s-1a2b3c4d] STATUS cos-10 (TO: ALL): ok.\n"
        without_session = f"[cos @ copilot | {LOCAL_HOST_TAG}] STATUS cos-10 (TO: ALL): ok.\n"
        bad_session = f"[cos @ copilot | {LOCAL_HOST_TAG} | s-xyz] STATUS cos-10 (TO: ALL): ok.\n"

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
            highest_role_label_on_issue("cos", "owner/repo#1", fetcher=lambda _ref: labels),
            12,
        )
        self.assertEqual(
            highest_role_label_on_issue("coach", "owner/repo#1", fetcher=lambda _ref: labels),
            25,
        )
        self.assertEqual(
            highest_role_label_on_issue("hub", "owner/repo#1", fetcher=lambda _ref: labels),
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

    def test_session_tag_new_flag_mints_fresh_tag_while_plain_reuses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "watch-state.json"
            state_path.write_text(json.dumps({"last_comment_id": 99}) + "\n", encoding="utf-8")

            # Session 1 mints a fresh tag with --new.
            out1 = io.StringIO()
            with contextlib.redirect_stdout(out1):
                rc1 = board_post_check.main(["--session-tag", "--new", "--state", str(state_path)])
            self.assertEqual(rc1, 0)
            tag1 = out1.getvalue().strip()
            self.assertRegex(tag1, r"^s-[0-9a-f]{8}$")

            # Plain --session-tag --state reuses Session 1's tag (e.g. after compaction).
            out1_reuse = io.StringIO()
            with contextlib.redirect_stdout(out1_reuse):
                rc1_reuse = board_post_check.main(["--session-tag", "--state", str(state_path)])
            self.assertEqual(rc1_reuse, 0)
            self.assertEqual(out1_reuse.getvalue().strip(), tag1)

            # Session 2 on the same state file mints a distinct tag with --new.
            out2 = io.StringIO()
            with contextlib.redirect_stdout(out2):
                rc2 = board_post_check.main(["--session-tag", "--new", "--state", str(state_path)])
            self.assertEqual(rc2, 0)
            tag2 = out2.getvalue().strip()
            self.assertRegex(tag2, r"^s-[0-9a-f]{8}$")
            self.assertNotEqual(tag2, tag1)

            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["session_tag"], tag2)
            self.assertEqual(saved["last_comment_id"], 99)

            # Plain --session-tag --state now reuses Session 2's tag.
            out2_reuse = io.StringIO()
            with contextlib.redirect_stdout(out2_reuse):
                rc2_reuse = board_post_check.main(["--session-tag", "--state", str(state_path)])
            self.assertEqual(rc2_reuse, 0)
            self.assertEqual(out2_reuse.getvalue().strip(), tag2)

            # Even on a simulated random collision, force_new retries for a distinct tag.
            with mock.patch.object(
                board_post_check,
                "generate_session_tag",
                side_effect=[tag2, "s-deadbeef"],
            ):
                tag3 = get_or_create_session_tag(state_path, force_new=True)
            self.assertEqual(tag3, "s-deadbeef")
            self.assertNotEqual(tag3, tag2)

    def test_session_tag_rejects_corrupt_state_then_watcher_fails_closed(self) -> None:
        tools = Path(__file__).resolve().parent
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "private-state.json"
            for contents in (b'{"private-marker":', b"\xff\xfe\x00", b"", b"[]", b"null"):
                for new_args in ([], ["--new"]):
                    with self.subTest(contents=contents, new_args=new_args):
                        state_path.write_bytes(contents)
                        result = subprocess.run(
                            [
                                sys.executable, str(tools / "board_post_check.py"),
                                "--session-tag", "--state", str(state_path), *new_args,
                            ],
                            capture_output=True, text=True, timeout=15, check=False,
                        )
                        self.assertEqual(result.returncode, 2)
                        self.assertEqual(result.stdout, "")
                        self.assertRegex(
                            result.stderr,
                            r"^BLOCKED: Session state unavailable \([A-Za-z]+Error\)\.\n$",
                        )
                        self.assertEqual(state_path.read_bytes(), contents)
                        watcher = subprocess.run(
                            [
                                sys.executable, str(tools / "board_watch.py"),
                                "--once", "--state", str(state_path),
                            ],
                            capture_output=True, text=True, timeout=15, check=False,
                        )
                        self.assertEqual(watcher.returncode, 2)
                        self.assertEqual(watcher.stdout, "ERROR board_watch: state unreadable\n")
                        self.assertEqual(watcher.stderr, "")
                        self.assertEqual(state_path.read_bytes(), contents)

    def test_session_tag_unreadable_state_error_is_sanitized_and_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "private-state.json"
            contents = b'{"last_comment_id": 42}'
            state_path.write_bytes(contents)
            for new_args in ([], ["--new"]):
                with self.subTest(new_args=new_args):
                    out, err = io.StringIO(), io.StringIO()
                    with (
                        mock.patch.object(
                            Path, "read_text",
                            side_effect=PermissionError(13, "private-marker", str(state_path)),
                        ),
                        contextlib.redirect_stdout(out),
                        contextlib.redirect_stderr(err),
                    ):
                        rc = board_post_check.main(
                            ["--session-tag", "--state", str(state_path), *new_args]
                        )
                    self.assertEqual(rc, 2)
                    self.assertEqual(out.getvalue(), "")
                    self.assertEqual(
                        err.getvalue(),
                        "BLOCKED: Session state unavailable (PermissionError).\n",
                    )
                    self.assertEqual(state_path.read_bytes(), contents)

    def test_session_tag_initializes_only_missing_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for force_new in (False, True):
                with self.subTest(force_new=force_new):
                    state_path = Path(tmp) / f"state-{force_new}.json"
                    tag = get_or_create_session_tag(state_path, force_new=force_new)
                    self.assertRegex(tag, r"^s-[0-9a-f]{8}$")
                    self.assertEqual(
                        json.loads(state_path.read_text(encoding="utf-8")),
                        {"session_tag": tag},
                    )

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
                            "owner/repo#1",
                        ]
                    )
            self.assertEqual(rc, 2)
            self.assertEqual(out.getvalue(), "")
            self.assertIn("BLOCKED:", err.getvalue())
            self.assertIn("gh api failed (1)", err.getvalue())
            self.assertFalse(seq_path.exists())


class AccountIsolationTests(unittest.TestCase):
    def test_board_read_binds_personal_token_without_switching_auth(self) -> None:
        calls = []

        def run(command, **kwargs):
            calls.append((command, kwargs))
            if command[:3] == ["gh", "auth", "token"]:
                return subprocess.CompletedProcess(command, 0, "test-token\n", "")
            return subprocess.CompletedProcess(command, 0, VALID_POST, "")

        clean = {
            key: value
            for key, value in os.environ.items()
            if key not in {"GH_TOKEN", "GITHUB_TOKEN"}
        }
        with (
            mock.patch.dict(os.environ, clean, clear=True),
            mock.patch.object(board_post_check.subprocess, "run", side_effect=run),
        ):
            self.assertEqual(
                fetch_issue_labels("owner/repo#1", gh_user="octocat"),
                {"cos-6"},
            )
            self.assertNotIn("GH_TOKEN", os.environ)
        self.assertEqual(
            calls[0][0],
            ["gh", "auth", "token", "--hostname", "github.com", "--user", "octocat"],
        )
        self.assertEqual(calls[1][1]["env"]["GH_TOKEN"], "test-token")
        self.assertFalse(
            any(command[:3] == ["gh", "auth", "switch"] for command, _ in calls)
        )

    def test_explicit_process_token_is_preserved(self) -> None:
        with (
            mock.patch.dict(
                os.environ, {"GH_TOKEN": "explicit-test-token"}, clear=False
            ),
            mock.patch.object(
                board_post_check.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0, VALID_POST, ""),
            ) as run,
        ):
            self.assertEqual(
                fetch_issue_labels("owner/repo#1", gh_user="octocat"),
                {"cos-6"},
            )
            self.assertEqual(os.environ["GH_TOKEN"], "explicit-test-token")
        self.assertEqual(run.call_count, 1)
        self.assertEqual(
            run.call_args.kwargs["env"]["GH_TOKEN"], "explicit-test-token"
        )


class PingPongPostTypeTests(unittest.TestCase):
    def test_ping_and_pong_recognized_and_pong_marked_automatic(self) -> None:
        ping = (
            "[cos @ copilot | host-11111111 | s-aaaaaaaa] PING cos-10 (TO: life@host-22222222): liveness probe\n"
            "- Checking reachability.\n"
        )
        pong = (
            "[life @ watcher | host-22222222 | s-bbbbbbbb] PONG (TO: cos@host-11111111; RE: ping-777): auto-pong for ping-777\n"
            "- Correlation: ping_id=777, ping_source=bus, auto=true\n"
            "- Watcher: bus_status=connected, bus_last_connected_utc=2026-12-20T12:00:00Z, tick_age_s=5, liveness=live\n"
            "- Agent: last_non_auto_post_utc=2026-12-20T11:50:00Z, unanswered_addressed_count=0, oldest_unanswered_age_s=none\n"
        )
        self.assertEqual(board_post_check.extract_post_type(ping), "PING")
        self.assertEqual(board_post_check.extract_post_type(pong), "PONG")
        self.assertFalse(board_post_check.is_automatic_post(ping))
        self.assertTrue(board_post_check.is_automatic_post(pong))
        self.assertEqual(check_post(ping, allow_host_mismatch=True), [])
        self.assertEqual(check_post(pong, allow_host_mismatch=True), [])

    def test_automatic_pong_forbids_developer_directive(self) -> None:
        bad_pong = (
            "[life @ watcher | host-22222222 | s-bbbbbbbb] PONG (TO: cos; RE: ping-777): auto-pong for ping-777\n"
            "- DEVELOPER DIRECTIVE: do something\n"
        )
        errors = check_post(bad_pong, allow_host_mismatch=True)
        self.assertTrue(any("forbidden in automatic PONG posts" in err for err in errors))


if __name__ == "__main__":
    unittest.main()
