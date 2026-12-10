"""Unit tests for sync_common.py."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sync_common import audit_agents_md, check_sync, main, normalized_sha256


class SyncCommonTests(unittest.TestCase):
    def _setup_repo(self, synced_sha: str | None = "abcdef1234567890") -> tuple[Path, Path]:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        common = tmp / ".agents" / "common"
        common.mkdir(parents=True)
        sample = common / "core-principles.md"
        sample.write_bytes(b"# Core\n")
        digest = normalized_sha256(sample.read_bytes())
        messaging = common / "messaging.md"
        messaging.write_bytes(b"# Messaging\n")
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
                        },
                        "common/messaging.md": {
                            "local_path": ".agents/common/messaging.md",
                            "sha256": normalized_sha256(messaging.read_bytes()),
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

    def test_core_requires_messaging_alongside_it(self) -> None:
        for problem in ("untracked", "missing", "misplaced"):
            with self.subTest(problem=problem):
                root, manifest = self._setup_repo()
                data = json.loads(manifest.read_text(encoding="utf-8"))
                messaging = root / ".agents/common/messaging.md"
                if problem == "untracked":
                    del data["files"]["common/messaging.md"]
                elif problem == "missing":
                    messaging.unlink()
                else:
                    misplaced = root / "messaging.md"
                    messaging.rename(misplaced)
                    data["files"]["common/messaging.md"]["local_path"] = "messaging.md"
                manifest.write_text(json.dumps(data), encoding="utf-8")

                code, msgs = check_sync(manifest, repo_root=root, check_remote=False)
                self.assertEqual(code, 1)
                self.assertTrue(
                    any("messaging.md" in msg and (
                        "MISSING" in msg or "MISPLACED" in msg
                    ) for msg in msgs),
                    msgs,
                )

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

    def test_knowledge_is_never_installed_by_default_or_by_audit(self) -> None:
        root, _ = self._setup_repo()
        (root / "AGENTS.md").write_text(AuditAgentsMdTests.COMPLIANT_AGENTS_MD, encoding="utf-8")
        stdout, stderr = io.StringIO(), io.StringIO()
        args = ["--root", str(root)]
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            self.assertEqual(main([*args, "--local-only"]), 0)
            self.assertEqual(main([*args, "--audit-only"]), 0)
            self.assertEqual((stdout.getvalue(), stderr.getvalue()), ("", ""))
            self.assertEqual(main([*args, "--audit-only", "--include-knowledge"]), 1)
            with self.assertRaises(SystemExit) as exc:
                main([*args, "--audit-only", "--upstream-dir", str(root), "--include-knowledge"])
            self.assertEqual(exc.exception.code, 2)
        self.assertIn("check_topics.py", stderr.getvalue())
        self.assertFalse((root / ".agents" / "knowledge").exists())
        self.assertFalse((root / ".agents" / "tools" / "check_topics.py").exists())

    def test_installs_committed_pack_and_remembers_opt_in_for_future_checks(self) -> None:
        root, manifest = self._setup_repo("common-sha")
        (root / "AGENTS.md").write_text(AuditAgentsMdTests.COMPLIANT_AGENTS_MD, encoding="utf-8")
        upstream = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def git(*args: str) -> str:
            return subprocess.run(
                ["git", "-C", str(upstream), *args], check=True, capture_output=True,
                text=True, timeout=10,
            ).stdout.strip()

        git("init")
        pack = {
            "knowledge/topics.md": "# Topics\n",
            "knowledge/fixtures/case.md": "# Fixture\n",
            "knowledge/fixtures/manifest.json": '{"cases": [{"file": "case.md"}]}\n',
            "tools/check_topics.py": "# Tool\n",
            "tools/test_check_topics.py": "# Tests\n",
            "tools/sources_check.py": "# Shared Sources checks\n",
        }
        for name, text in pack.items():
            file = upstream / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(text, encoding="utf-8")
        git("add", ".")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "Pack")
        head = git("rev-parse", "HEAD")
        (upstream / "knowledge/topics.md").write_text("# Uncommitted\n", encoding="utf-8")

        args = ["--root", str(root), "--local-only", "--upstream-dir", str(upstream)]
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as exc:
                main(args)
            self.assertEqual(exc.exception.code, 2)
            self.assertFalse((root / ".agents/knowledge").exists())
            self.assertEqual(main([*args, "--include-knowledge"]), 0, stderr.getvalue())
            self.assertEqual(main(args), 0, stderr.getvalue())

        data = json.loads(manifest.read_text(encoding="utf-8"))
        self.assertTrue(data["include_knowledge"])
        self.assertEqual(data["knowledge_synced_sha"], head)
        self.assertEqual(data["synced_sha"], "common-sha")
        self.assertEqual({key for key in data["files"] if key in pack}, pack.keys())
        for key, text in pack.items():
            self.assertEqual((root / ".agents" / key).read_text(encoding="utf-8"), text)
        code, messages = check_sync(manifest, repo_root=root, fetch_sha=lambda _r, _b: head)
        self.assertEqual(code, 1)
        self.assertEqual(len(messages), 1)
        self.assertTrue(messages[0].startswith("UPSTREAM_AHEAD"))

        fixture = root / ".agents/knowledge/fixtures/case.md"
        fixture.write_text("# Local edits\n", encoding="utf-8")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(main(["--root", str(root), "--audit-only"]), 1)
            self.assertIn("MODIFIED .agents/knowledge/fixtures/case.md", stderr.getvalue())
            self.assertEqual(main(args), 2)
        self.assertIn("refusing to overwrite local changes", stderr.getvalue())
        self.assertEqual(fixture.read_text(encoding="utf-8"), "# Local edits\n")
        self.assertEqual(json.loads(manifest.read_text(encoding="utf-8")), data)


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
        messaging = common / "messaging.md"
        messaging.write_bytes(b"# Messaging\n")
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
                        },
                        "common/messaging.md": {
                            "local_path": ".agents/common/messaging.md",
                            "sha256": normalized_sha256(messaging.read_bytes()),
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

    def test_coordinator_agents_md_with_both_harnesses_and_watcher_first_passes(self) -> None:
        content = (
            "# Agent guide\n\n"
            "You are the repository coordinator.\n\n"
            "## Start here\n\n"
            "1. Arm dual board watchers (primary + backup watchdog) with "
            "`.agents/tools/board_watch.py --session <tag>` per "
            "[Copilot](.agents/common/harness-copilot.md) or "
            "[Claude Code](.agents/common/harness-claude-code.md).\n"
            "2. Read [core principles](.agents/common/core-principles.md),\n"
            "   [decisions](.agents/common/decisions.md), and\n"
            "   [board protocol](.agents/common/board.md).\n"
        )
        root = self._setup_repo(agents_content=content)
        code, errors, warnings = audit_agents_md(root)
        self.assertEqual(code, 0)
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])

    def test_coordinator_agents_md_missing_harness_link_warns(self) -> None:
        content = (
            "# Agent guide\n\n"
            "You are the repository coordinator.\n\n"
            "## Start here\n\n"
            "1. Arm dual board watchers with `.agents/tools/board_watch.py --session <tag>` "
            "per [Copilot](.agents/common/harness-copilot.md).\n"
            "2. Read [core principles](.agents/common/core-principles.md),\n"
            "   [decisions](.agents/common/decisions.md), and\n"
            "   [board protocol](.agents/common/board.md).\n"
        )
        root = self._setup_repo(agents_content=content)
        code, errors, warnings = audit_agents_md(root)
        self.assertEqual(code, 0)
        self.assertEqual(errors, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("common/harness-claude-code.md", warnings[0])

    def test_coordinator_agents_md_without_watcher_first_warns(self) -> None:
        content = (
            "# Agent guide\n\n"
            "You are the chief of staff.\n\n"
            "## Start here\n\n"
            "1. Read [core principles](.agents/common/core-principles.md),\n"
            "   [decisions](.agents/common/decisions.md), and\n"
            "   [board protocol](.agents/common/board.md).\n"
            "2. Arm dual watchers with `.agents/tools/board_watch.py --session <tag>` "
            "per [Copilot](.agents/common/harness-copilot.md) or "
            "[Claude Code](.agents/common/harness-claude-code.md).\n"
        )
        root = self._setup_repo(agents_content=content)
        code, errors, warnings = audit_agents_md(root)
        self.assertEqual(code, 0)
        self.assertEqual(errors, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("watcher-first", warnings[0])

    def test_coordinator_agents_md_prose_watcher_first_without_numbered_list_passes(self) -> None:
        content = (
            "# Agent guide\n\n"
            "You are the repository coordinator.\n\n"
            "## Start here\n\n"
            "- Arm dual board watchers (`.agents/tools/board_watch.py --session <tag>`) "
            "as your first cold-start action per [Copilot](.agents/common/harness-copilot.md) "
            "or [Claude Code](.agents/common/harness-claude-code.md).\n"
            "- Read [core principles](.agents/common/core-principles.md), "
            "[decisions](.agents/common/decisions.md), and "
            "[board protocol](.agents/common/board.md).\n"
        )
        root = self._setup_repo(agents_content=content)
        code, errors, warnings = audit_agents_md(root)
        self.assertEqual(code, 0)
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])

    def test_coordinator_agents_md_first_arm_prose_passes(self) -> None:
        for startup in (
            "Coordinator: first arm",
            "Coordinators: first arm",
            "Coordinator: first, arm",
            "Coordinator: first start",
            "Coordinator: first launch",
            "Coordinator: first mint",
            "Coordinator: first run",
        ):
            with self.subTest(startup=startup):
                content = (
                    "# Agent guide\n\n"
                    "## Start here\n\n"
                    f"**{startup} both board-watcher children**, "
                    "before other cold-start\n"
                    "or resumed work: primary `board_watch.py --session` plus the independent\n"
                    "`--check-liveness` watchdog. Follow the "
                    "[Copilot runbook](.agents/common/harness-copilot.md)\n"
                    "and [Claude Code runbook](.agents/common/harness-claude-code.md).\n"
                    "Ordinary questions, edits and single-task workers do not start watchers.\n\n"
                    "At startup, read the shared "
                    "[core principles](.agents/common/core-principles.md),\n"
                    "[decisions](.agents/common/decisions.md) and "
                    "[board protocol](.agents/common/board.md).\n"
                )
                root = self._setup_repo(agents_content=content)
                code, errors, warnings = audit_agents_md(root)
                self.assertEqual(code, 0)
                self.assertEqual(errors, [])
                self.assertEqual(warnings, [])

    def test_coordinator_agents_md_step_one_requires_watcher_startup(self) -> None:
        for step in (
            "Read the guides; the watcher comes last",
            "Read the guides and review the watcher instructions",
            "Do not start watchers",
            "Never launch watchers",
            "Start watchers later",
            "Defer arming watchers until later",
            "Run the checks; the watcher comes last",
        ):
            with self.subTest(step=step):
                content = (
                    "# Agent guide\n\n"
                    "Repository coordinators start here.\n\n"
                    "## Start here\n\n"
                    f"1. {step}.\n"
                    "2. Arm dual watchers with `board_watch.py --session <tag>` per "
                    "[Copilot](.agents/common/harness-copilot.md) or "
                    "[Claude Code](.agents/common/harness-claude-code.md).\n"
                    "3. Read [core principles](.agents/common/core-principles.md), "
                    "[decisions](.agents/common/decisions.md), and "
                    "[board protocol](.agents/common/board.md).\n"
                )
                root = self._setup_repo(agents_content=content)
                code, errors, warnings = audit_agents_md(root)
                self.assertEqual(code, 0)
                self.assertEqual(errors, [])
                self.assertEqual(len(warnings), 1)
                self.assertIn("watcher-first", warnings[0])


if __name__ == "__main__":
    unittest.main()
