"""Unit tests for sync_common.py."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sync_common import audit_agents_md, check_sync, main, normalized_sha256


class SyncCommonTests(unittest.TestCase):
    def _setup_repo(self, synced_sha: str | None = "abcdef1234567890") -> tuple[Path, Path]:
        tmp = Path(tempfile.mkdtemp())
        common = tmp / ".agents" / "common"
        common.mkdir(parents=True)
        sample = common / "core-principles.md"
        sample.write_bytes(b"# Core\n")
        digest = normalized_sha256(sample.read_bytes())
        manifest = common / "UPSTREAM.json"
        manifest.write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "upstream_repo": "johnshew/agent-standards",
                    "synced_sha": synced_sha,
                    "files": {
                        "common/core-principles.md": {
                            "local_path": ".agents/common/core-principles.md",
                            "sha256": digest,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        return tmp, manifest

    def test_in_sync_returns_zero_silently(self) -> None:
        root, manifest = self._setup_repo("1111222233334444")
        code, msgs = check_sync(
            manifest,
            repo_root=root,
            fetch_sha=lambda _r, _b: "1111222233334444",
        )
        self.assertEqual(code, 0)
        self.assertEqual(msgs, [])

    def test_upstream_ahead_returns_one(self) -> None:
        root, manifest = self._setup_repo("1111222233334444")
        code, msgs = check_sync(
            manifest,
            repo_root=root,
            fetch_sha=lambda _r, _b: "9999888877776666",
        )
        self.assertEqual(code, 1)
        self.assertTrue(any("UPSTREAM_AHEAD" in m for m in msgs))

    def test_local_modification_detected(self) -> None:
        root, manifest = self._setup_repo("1111222233334444")
        (root / ".agents/common/core-principles.md").write_text("# Edited\n", encoding="utf-8")
        code, msgs = check_sync(
            manifest,
            repo_root=root,
            check_remote=False,
        )
        self.assertEqual(code, 1)
        self.assertTrue(any("MODIFIED" in m for m in msgs))

    def test_missing_file_detected(self) -> None:
        root, manifest = self._setup_repo("1111222233334444")
        (root / ".agents/common/core-principles.md").unlink()
        code, msgs = check_sync(
            manifest,
            repo_root=root,
            check_remote=False,
        )
        self.assertEqual(code, 1)
        self.assertTrue(any("MISSING" in m for m in msgs))

    def test_crlf_local_file_matches_lf_upstream_hash(self) -> None:
        root, manifest = self._setup_repo("1111222233334444")
        upstream_bytes = b"# Core\nSecond line\n"
        crlf_bytes = b"# Core\r\nSecond line\r\n"
        upstream_hash = hashlib.sha256(upstream_bytes).hexdigest()
        self.assertEqual(normalized_sha256(upstream_bytes), upstream_hash)
        self.assertEqual(normalized_sha256(crlf_bytes), upstream_hash)

        (root / ".agents/common/core-principles.md").write_bytes(crlf_bytes)
        data = json.loads(manifest.read_text(encoding="utf-8"))
        data["files"]["common/core-principles.md"]["sha256"] = upstream_hash
        manifest.write_text(json.dumps(data), encoding="utf-8")

        code, msgs = check_sync(
            manifest,
            repo_root=root,
            check_remote=False,
        )
        self.assertEqual(code, 0)
        self.assertEqual(msgs, [])

    def test_rotate_claude_requires_bootstrap_companion_file(self) -> None:
        root, manifest = self._setup_repo("1111222233334444")
        tools_dir = root / ".agents" / "tools"
        tools_dir.mkdir(parents=True)
        tool = tools_dir / "rotate_claude.py"
        tool.write_bytes(b"# rotate\n")
        tool_hash = normalized_sha256(tool.read_bytes())

        # Vendoring rotate_claude.py without rotation_bootstrap_claude.txt fails.
        data = json.loads(manifest.read_text(encoding="utf-8"))
        data["files"]["tools/rotate_claude.py"] = {
            "local_path": ".agents/tools/rotate_claude.py",
            "sha256": tool_hash,
        }
        manifest.write_text(json.dumps(data), encoding="utf-8")
        code, msgs = check_sync(manifest, repo_root=root, check_remote=False)
        self.assertEqual(code, 1)
        self.assertTrue(
            any("rotation_bootstrap_claude.txt" in m and "MISSING" in m for m in msgs),
            f"Expected missing companion error, got: {msgs}",
        )

        # Vendoring the companion file in the same directory passes.
        bootstrap = tools_dir / "rotation_bootstrap_claude.txt"
        bootstrap.write_bytes(b"bootstrap prompt\n")
        data["files"]["tools/rotation_bootstrap_claude.txt"] = {
            "local_path": ".agents/tools/rotation_bootstrap_claude.txt",
            "sha256": normalized_sha256(bootstrap.read_bytes()),
        }
        manifest.write_text(json.dumps(data), encoding="utf-8")
        code2, msgs2 = check_sync(manifest, repo_root=root, check_remote=False)
        self.assertEqual(code2, 0)
        self.assertEqual(msgs2, [])

        # Putting the companion file in the wrong directory fails.
        other_dir = root / ".agents" / "common"
        misplaced = other_dir / "rotation_bootstrap_claude.txt"
        misplaced.write_bytes(b"bootstrap prompt\n")
        data["files"]["tools/rotation_bootstrap_claude.txt"]["local_path"] = (
            ".agents/common/rotation_bootstrap_claude.txt"
        )
        manifest.write_text(json.dumps(data), encoding="utf-8")
        code3, msgs3 = check_sync(manifest, repo_root=root, check_remote=False)
        self.assertEqual(code3, 1)
        self.assertTrue(any("MISPLACED" in m for m in msgs3))


class AuditAgentsMdTests(unittest.TestCase):
    COMPLIANT_AGENTS_MD = (
        "# Agent guide\n\n"
        "## Start here\n\n"
        "1. Read [core principles](.agents/common/core-principles.md),\n"
        "   [decisions](.agents/common/decisions.md), and\n"
        "   [board protocol](.agents/common/board.md).\n"
        "2. Start `.agents/tools/board_watch.py --session <tag>` per "
        "[Copilot runbook](.agents/common/harness-copilot.md).\n"
    )

    def _setup_repo(self, agents_content: str | None = COMPLIANT_AGENTS_MD) -> Path:
        tmp = Path(tempfile.mkdtemp())
        common = tmp / ".agents" / "common"
        common.mkdir(parents=True)
        sample = common / "core-principles.md"
        sample.write_bytes(b"# Core\n")
        digest = normalized_sha256(sample.read_bytes())
        manifest = common / "UPSTREAM.json"
        manifest.write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "upstream_repo": "johnshew/agent-standards",
                    "synced_sha": "1111222233334444",
                    "files": {
                        "common/core-principles.md": {
                            "local_path": ".agents/common/core-principles.md",
                            "sha256": digest,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        if agents_content is not None:
            (tmp / "AGENTS.md").write_text(agents_content, encoding="utf-8")
        return tmp

    def test_compliant_agents_md_passes_with_no_warnings(self) -> None:
        root = self._setup_repo()
        code, errors, warnings = audit_agents_md(root)
        self.assertEqual(code, 0)
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])

        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            cli_code = main(["--audit-only", "--root", str(root)])
        self.assertEqual(cli_code, 0)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "")

    def test_missing_agents_md_fails(self) -> None:
        root = self._setup_repo(agents_content=None)
        code, errors, warnings = audit_agents_md(root)
        self.assertEqual(code, 1)
        self.assertEqual(warnings, [])
        self.assertTrue(any("AGENTS.md not found" in e for e in errors))

    def test_missing_each_wave1_core_link_fails(self) -> None:
        for missing in ("core-principles.md", "decisions.md", "board.md"):
            with self.subTest(missing=missing):
                content = self.COMPLIANT_AGENTS_MD.replace(missing, "other.md")
                root = self._setup_repo(agents_content=content)
                code, errors, warnings = audit_agents_md(root)
                self.assertEqual(code, 1)
                self.assertEqual(warnings, [])
                self.assertTrue(any(f"common/{missing}" in e for e in errors))

    def test_local_non_common_decisions_link_fails(self) -> None:
        content = self.COMPLIANT_AGENTS_MD.replace(
            ".agents/common/decisions.md",
            ".agents/decisions.md",
        )
        root = self._setup_repo(agents_content=content)
        code, errors, warnings = audit_agents_md(root)
        self.assertEqual(code, 1)
        self.assertEqual(warnings, [])
        self.assertTrue(any("common/decisions.md" in e for e in errors))

    def test_missing_board_watcher_step_fails(self) -> None:
        content = self.COMPLIANT_AGENTS_MD.replace("board_watch.py --session <tag>", "other_tool.py")
        root = self._setup_repo(agents_content=content)
        code, errors, warnings = audit_agents_md(root)
        self.assertEqual(code, 1)
        self.assertEqual(warnings, [])
        self.assertTrue(any("board_watch.py" in e and "--session" in e for e in errors))

    def test_bare_board_watch_without_session_fails(self) -> None:
        content = self.COMPLIANT_AGENTS_MD.replace("board_watch.py --session <tag>", "board_watch.py")
        root = self._setup_repo(agents_content=content)
        code, errors, warnings = audit_agents_md(root)
        self.assertEqual(code, 1)
        self.assertEqual(warnings, [])
        self.assertTrue(any("--session" in e for e in errors))

    def test_role_only_board_watch_fails(self) -> None:
        content = self.COMPLIANT_AGENTS_MD.replace("--session <tag>", "--role cos")
        root = self._setup_repo(agents_content=content)
        code, errors, warnings = audit_agents_md(root)
        self.assertEqual(code, 1)
        self.assertEqual(warnings, [])
        self.assertTrue(any("--session" in e for e in errors))

    def test_watcher_step_in_linked_agents_role_guide_passes(self) -> None:
        agents_md = (
            "# Agent guide\n\n"
            "1. Read [core principles](.agents/common/core-principles.md),\n"
            "   [decisions](.agents/common/decisions.md), and\n"
            "   [board protocol](.agents/common/board.md).\n"
            "2. Follow the [COO guide](.agents/coo.md).\n"
        )
        root = self._setup_repo(agents_content=agents_md)
        (root / ".agents" / "coo.md").write_text(
            "Start `python .agents/tools/board_watch.py --session <tag>`.\n",
            encoding="utf-8",
        )
        code, errors, warnings = audit_agents_md(root)
        self.assertEqual(code, 0)
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])

    def test_watcher_step_in_unlinked_agents_file_fails(self) -> None:
        agents_md = (
            "# Agent guide\n\n"
            "1. Read [core principles](.agents/common/core-principles.md),\n"
            "   [decisions](.agents/common/decisions.md), and\n"
            "   [board protocol](.agents/common/board.md).\n"
        )
        root = self._setup_repo(agents_content=agents_md)
        (root / ".agents" / "coo.md").write_text(
            "Start `python .agents/tools/board_watch.py --session <tag>`.\n",
            encoding="utf-8",
        )
        code, errors, warnings = audit_agents_md(root)
        self.assertEqual(code, 1)
        self.assertEqual(warnings, [])
        self.assertTrue(any("board_watch.py" in e for e in errors))

    def test_watcher_step_in_vendored_common_board_md_does_not_pass(self) -> None:
        agents_md = (
            "# Agent guide\n\n"
            "1. Read [core principles](.agents/common/core-principles.md),\n"
            "   [decisions](.agents/common/decisions.md), and\n"
            "   [board protocol](.agents/common/board.md).\n"
        )
        root = self._setup_repo(agents_content=agents_md)
        (root / ".agents" / "common" / "board.md").write_text(
            "Run `python .agents/tools/board_watch.py --session <tag>`.\n",
            encoding="utf-8",
        )
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            cli_code = main(["--audit-only", "--root", str(root)])
        self.assertEqual(cli_code, 1)
        self.assertIn("board_watch.py", stderr.getvalue())
        self.assertIn("--session", stderr.getvalue())

    def test_board_watcher_check_is_case_insensitive(self) -> None:
        content = self.COMPLIANT_AGENTS_MD.replace(
            "board_watch.py --session",
            "BOARD_WATCH.PY --SESSION",
        )
        root = self._setup_repo(agents_content=content)
        code, errors, warnings = audit_agents_md(root)
        self.assertEqual(code, 0)
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])

    def test_over_150_lines_warns_but_exits_zero(self) -> None:
        filler = "".join(f"Line {i}\n" for i in range(155))
        content = self.COMPLIANT_AGENTS_MD + filler
        expected_lines = len(content.splitlines())
        root = self._setup_repo(agents_content=content)

        code, errors, warnings = audit_agents_md(root)
        self.assertEqual(code, 0)
        self.assertEqual(errors, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn(str(expected_lines), warnings[0])
        self.assertIn("150", warnings[0])

        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            cli_code = main(["--audit-only", "--root", str(root)])
        self.assertEqual(cli_code, 0)
        self.assertIn(str(expected_lines), stderr.getvalue())

    def test_audit_is_additive_with_remote_sync(self) -> None:
        root = self._setup_repo()
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            mock.patch("sync_common.fetch_upstream_head", return_value="9999888877776666") as mocked,
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            cli_code = main(["--audit", "--root", str(root)])
        mocked.assert_called_once()
        self.assertEqual(cli_code, 1)
        self.assertIn("UPSTREAM_AHEAD", stdout.getvalue())
        self.assertEqual(stderr.getvalue(), "")

    def test_audit_only_skips_manifest_and_remote_sync(self) -> None:
        root = Path(tempfile.mkdtemp())
        (root / "AGENTS.md").write_text(self.COMPLIANT_AGENTS_MD, encoding="utf-8")
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            mock.patch("sync_common.fetch_upstream_head") as mocked,
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            cli_code = main(["--audit-only", "--root", str(root)])
        mocked.assert_not_called()
        self.assertEqual(cli_code, 0)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "")

    def test_combined_local_only_and_audit_passes_when_both_clean(self) -> None:
        root = self._setup_repo()
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            cli_code = main(["--local-only", "--audit", "--repo-root", str(root)])
        self.assertEqual(cli_code, 0)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "")

    def test_combined_local_only_and_audit_fails_on_hash_drift(self) -> None:
        root = self._setup_repo()
        (root / ".agents/common/core-principles.md").write_text("# Drifted\n", encoding="utf-8")
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            cli_code = main(["--local-only", "--audit", "--repo-root", str(root)])
        self.assertEqual(cli_code, 1)
        self.assertIn("MODIFIED", stdout.getvalue())

    def test_combined_local_only_and_audit_fails_on_audit_error(self) -> None:
        content = self.COMPLIANT_AGENTS_MD.replace("board_watch.py", "none")
        root = self._setup_repo(agents_content=content)
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            cli_code = main(["--local-only", "--audit", "--repo-root", str(root)])
        self.assertEqual(cli_code, 1)
        self.assertIn("board_watch.py", stderr.getvalue())

    def test_background_board_watch_without_harness_ref_warns(self) -> None:
        content = (
            "# Agent guide\n\n"
            "1. Read [core principles](.agents/common/core-principles.md),\n"
            "   [decisions](.agents/common/decisions.md), and\n"
            "   [board protocol](.agents/common/board.md).\n"
            "2. Start `.agents/tools/board_watch.py --session <tag>` in the background.\n"
        )
        root = self._setup_repo(agents_content=content)
        code, errors, warnings = audit_agents_md(root)
        self.assertEqual(code, 0)
        self.assertEqual(errors, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("in the background", warnings[0])
        self.assertIn("harness-copilot.md", warnings[0])

    def test_background_board_watch_with_harness_ref_has_no_warning(self) -> None:
        for harness_doc in ("harness-copilot.md", "harness-claude-code.md"):
            with self.subTest(harness_doc=harness_doc):
                content = (
                    "# Agent guide\n\n"
                    "1. Read [core principles](.agents/common/core-principles.md),\n"
                    "   [decisions](.agents/common/decisions.md), and\n"
                    "   [board protocol](.agents/common/board.md).\n"
                    "2. Start `.agents/tools/board_watch.py --session <tag>` "
                    f"in the background per [runbook](.agents/common/{harness_doc}).\n"
                )
                root = self._setup_repo(agents_content=content)
                code, errors, warnings = audit_agents_md(root)
                self.assertEqual(code, 0)
                self.assertEqual(errors, [])
                self.assertEqual(warnings, [])


if __name__ == "__main__":
    unittest.main()
