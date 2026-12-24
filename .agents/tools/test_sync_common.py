"""Unit tests for sync_common.py."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import subprocess
import sys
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
                    "upstream_repo": "owner/agent-standards",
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

    def test_board_watch_requires_run_hidden_companion_file(self) -> None:
        root, manifest = self._setup_repo("1111222233334444")
        tools_dir = root / ".agents" / "tools"
        tools_dir.mkdir(parents=True)
        common_dir = root / ".agents" / "common"
        bw_file = tools_dir / "board_watch.py"
        bw_file.write_bytes(b"# board_watch\n")
        dm_file = tools_dir / "delegation_models.py"
        dm_file.write_bytes(b"# delegation_models\n")
        dm_json = common_dir / "delegation-models.json"
        dm_json.write_bytes(b"{}\n")

        data = json.loads(manifest.read_text(encoding="utf-8"))
        data["files"]["tools/board_watch.py"] = {
            "local_path": ".agents/tools/board_watch.py",
            "sha256": normalized_sha256(bw_file.read_bytes()),
        }
        data["files"]["tools/delegation_models.py"] = {
            "local_path": ".agents/tools/delegation_models.py",
            "sha256": normalized_sha256(dm_file.read_bytes()),
        }
        data["files"]["common/delegation-models.json"] = {
            "local_path": ".agents/common/delegation-models.json",
            "sha256": normalized_sha256(dm_json.read_bytes()),
        }
        manifest.write_text(json.dumps(data), encoding="utf-8")

        code, msgs = check_sync(manifest, repo_root=root, check_remote=False)
        self.assertEqual(code, 1)
        self.assertTrue(
            any("run_hidden.py" in m and "MISSING" in m for m in msgs),
            f"Expected missing run_hidden.py companion error, got: {msgs}",
        )

        rh_file = tools_dir / "run_hidden.py"
        rh_file.write_bytes(b"# run_hidden\n")
        data["files"]["tools/run_hidden.py"] = {
            "local_path": ".agents/tools/run_hidden.py",
            "sha256": normalized_sha256(rh_file.read_bytes()),
        }
        manifest.write_text(json.dumps(data), encoding="utf-8")
        code_mid, msgs_mid = check_sync(manifest, repo_root=root, check_remote=False)
        self.assertEqual(code_mid, 1)
        self.assertTrue(
            any("heartbeat.py" in m and "MISSING" in m for m in msgs_mid),
            f"Expected missing heartbeat.py companion error, got: {msgs_mid}",
        )

        hb_file = tools_dir / "heartbeat.py"
        hb_file.write_bytes(b"# heartbeat\n")
        sc_file = tools_dir / "sync_common.py"
        sc_file.write_bytes(b"# sync_common\n")
        data["files"]["tools/heartbeat.py"] = {
            "local_path": ".agents/tools/heartbeat.py",
            "sha256": normalized_sha256(hb_file.read_bytes()),
        }
        data["files"]["tools/sync_common.py"] = {
            "local_path": ".agents/tools/sync_common.py",
            "sha256": normalized_sha256(sc_file.read_bytes()),
        }
        manifest.write_text(json.dumps(data), encoding="utf-8")
        code2, msgs2 = check_sync(manifest, repo_root=root, check_remote=False)
        self.assertEqual(code2, 0)
        self.assertEqual(msgs2, [])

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
                    "upstream_repo": "owner/agent-standards",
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

    def test_auth_switch_recommendations_warn_in_local_guides(self) -> None:
        for guide in ("AGENTS.md", ".agents/development.md", ".local/AGENTS.md"):
            for instruction in (
                "Run `gh auth switch --user example` before pushing.",
                "```powershell\ngh auth switch --user example\n```",
                "Use `GH AUTH SWITCH` to select the account.",
                "`gh auth switch` is used to select the account.",
                "Never leak tokens; run `gh auth switch`.",
                "Never use `gh auth switch`, but run `gh auth switch --user example`.",
                "Never use `gh auth switch`.\nRun `gh auth switch` instead.",
                "| Command | Policy |\n| --- | --- |\n| `gh auth switch` | Run before pushing |",
                "## Authentication\n\n```powershell\ngh auth switch\n```",
            ):
                with self.subTest(guide=guide, instruction=instruction):
                    root = self._setup_repo()
                    path = root / guide
                    if guide == "AGENTS.md":
                        instruction = self.COMPLIANT_AGENTS_MD + instruction
                    elif guide.startswith(".agents/"):
                        with (root / "AGENTS.md").open("a", encoding="utf-8") as entry:
                            entry.write("\n[Development](.agents/development.md)\n")
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(instruction, encoding="utf-8")
                    stderr = io.StringIO()
                    with contextlib.redirect_stderr(stderr):
                        code = main(["--audit-only", "--root", str(root)])
                    self.assertEqual(code, 0)
                    self.assertIn("AUDIT_WARN", stderr.getvalue())
                    self.assertNotIn("AUDIT_FAIL", stderr.getvalue())
                    self.assertIn("host-global gh auth switch", stderr.getvalue())
                    self.assertIn(f"{path.relative_to(root)}:", stderr.getvalue())

    def test_auth_switch_prohibitions_pass_without_false_positives(self) -> None:
        for instruction in (
            "Never use `gh auth switch`.",
            "Never run `gh auth switch`.",
            "Do not use `gh auth switch`.",
            "Do not run global `gh auth switch` on a shared host.",
            "Avoid `gh auth switch`; bind GH_TOKEN per process.",
            "You must not execute `gh auth switch`.",
            "Never use\n`gh auth switch`.",
            "`gh auth switch` is forbidden.",
            "`gh auth switch` is banned.",
            "`gh auth switch` is never allowed.",
            "`gh auth switch` is not permitted.",
            "`gh auth switch` must not be used.",
            "Use `gh auth token --user example` to bind GH_TOKEN per process.",
        ):
            with self.subTest(instruction=instruction):
                root = self._setup_repo()
                (root / ".agents" / "development.md").write_text(instruction, encoding="utf-8")
                with (root / "AGENTS.md").open("a", encoding="utf-8") as entry:
                    entry.write(f"\n{instruction}\n[Development](.agents/development.md)\n")
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    code = main(["--audit-only", "--root", str(root)])
                self.assertEqual(code, 0)
                self.assertEqual(stderr.getvalue(), "")

    def test_auth_switch_table_prohibitions_produce_no_warnings(self) -> None:
        for label in ("never use", "banned", "forbidden", "do not", "prohibited"):
            for cells in (
                f"| `gh auth switch` | {label} |",
                f"| {label} | `gh auth switch` |",
            ):
                with self.subTest(cells=cells):
                    root = self._setup_repo(
                        self.COMPLIANT_AGENTS_MD
                        + f"\n| Command | Policy |\n| --- | --- |\n{cells}\n"
                    )
                    stderr = io.StringIO()
                    with contextlib.redirect_stderr(stderr):
                        code = main(["--audit-only", "--root", str(root)])
                    self.assertEqual(code, 0)
                    self.assertEqual(stderr.getvalue(), "")

    def test_auth_switch_prohibition_sections_produce_no_warnings(self) -> None:
        for heading in ("## Banned commands", "### Forbidden", "## Do not run", "## Avoid"):
            for command in (
                "Run `gh auth switch`.",
                "```powershell\ngh auth switch\n```",
                "~~~sh\ngh auth switch\n~~~",
                "#### Examples\n\n```sh\ngh auth switch\n```",
            ):
                with self.subTest(heading=heading, command=command):
                    root = self._setup_repo(
                        self.COMPLIANT_AGENTS_MD + f"\n{heading}\n\n{command}\n"
                    )
                    stderr = io.StringIO()
                    with contextlib.redirect_stderr(stderr):
                        code = main(["--audit-only", "--root", str(root)])
                    self.assertEqual(code, 0)
                    self.assertEqual(stderr.getvalue(), "")

    def test_auth_switch_prohibitions_do_not_hide_commands_outside_their_scope(self) -> None:
        for instruction in (
            "## Banned commands\n\n`gh auth switch`\n\n"
            "## Authentication\n\nRun `gh auth switch`.",
            "## Banned commands\n\n### Examples\n\n`gh auth switch`\n\n"
            "# Authentication\n\nRun `gh auth switch`.",
            "| Command | Policy |\n| --- | --- |\n"
            "| `gh auth switch` | Never use |\n| `gh auth switch` | Run this |",
            "```markdown\n## Banned commands\n```\nRun `gh auth switch`.",
            "~~~markdown\n## Banned commands\n~~~\nRun `gh auth switch`.",
        ):
            with self.subTest(instruction=instruction):
                root = self._setup_repo(self.COMPLIANT_AGENTS_MD + "\n" + instruction)
                code, errors, warnings = audit_agents_md(root)
                self.assertEqual(code, 0)
                self.assertEqual(errors, [])
                self.assertEqual(len(warnings), 1)
                self.assertIn("AUDIT_WARN", warnings[0])
                self.assertIn("host-global gh auth switch", warnings[0])

    def test_unrelated_prohibitions_do_not_suppress_auth_switch_warnings(self) -> None:
        for instruction, line_offset in (
            ("Never leak tokens, then run `gh auth switch`.", 1),
            ("## Never leak tokens\n\nRun `gh auth switch`.", 3),
            ("## Do not delete configuration\n\n```sh\ngh auth switch\n```", 4),
            ("| `gh auth switch` | Do not leak tokens |", 1),
            ("| Never delete configuration | `gh auth switch` |", 1),
        ):
            with self.subTest(instruction=instruction):
                root = self._setup_repo(self.COMPLIANT_AGENTS_MD + "\n" + instruction)
                code, errors, warnings = audit_agents_md(root)
                self.assertEqual((code, errors), (0, []))
                self.assertEqual(len(warnings), 1)
                line_no = len(self.COMPLIANT_AGENTS_MD.splitlines()) + 1 + line_offset
                self.assertIn(f"AGENTS.md:{line_no} recommends banned", warnings[0])

    def test_auth_switch_in_vendored_common_is_not_a_local_guide(self) -> None:
        root = self._setup_repo()
        (root / ".agents" / "common" / "board.md").write_text(
            "Run `gh auth switch`.\n", encoding="utf-8",
        )
        self.assertEqual(audit_agents_md(root), (0, [], []))

    def test_auth_switch_diagnostic_with_relative_root(self) -> None:
        root = self._setup_repo()
        with (root / "AGENTS.md").open("a", encoding="utf-8") as entry:
            entry.write("\n[Development](.agents/development.md)\n")
        (root / ".agents" / "development.md").write_text(
            "# Development\n\nRun `gh auth switch`.\n", encoding="utf-8",
        )
        result = subprocess.run(
            [sys.executable, str(Path(__file__).with_name("sync_common.py").resolve()),
             "--audit-only", "--root", "."],
            cwd=root, capture_output=True, text=True, check=False, timeout=10,
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertEqual(
            result.stderr,
            f"AUDIT_WARN {Path('.agents/development.md')}:3 recommends banned "
            "host-global gh auth switch; bind GH_TOKEN per process instead\n",
        )

    def test_unreadable_local_guide_fails_explicitly(self) -> None:
        root = self._setup_repo()
        with (root / "AGENTS.md").open("a", encoding="utf-8") as entry:
            entry.write("\n[Development](.agents/development.md)\n")
        (root / ".agents" / "development.md").write_bytes(b"\xff")
        code, errors, warnings = audit_agents_md(root)
        self.assertEqual(code, 1)
        self.assertEqual(len(errors), 1)
        self.assertIn("cannot read local guide", errors[0])
        self.assertEqual(warnings, [])

    def test_invalid_utf8_linked_guide_without_entry_watcher_does_not_crash(self) -> None:
        root = self._setup_repo(
            self.COMPLIANT_AGENTS_MD.replace("board_watch.py --session <tag>", "other.py")
            + "\n[Development](.agents/development.md)\n"
        )
        (root / ".agents" / "development.md").write_bytes(b"\xff\xfe\x80")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = main(["--audit-only", "--root", str(root)])
        self.assertEqual(code, 1)
        self.assertIn("cannot read local guide", stderr.getvalue())
        self.assertIn("missing board watcher", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())

    def test_invalid_utf8_entry_file_fails_explicitly(self) -> None:
        root = self._setup_repo()
        (root / "AGENTS.md").write_bytes(b"\xff\xfe\x80")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = main(["--audit-only", "--root", str(root)])
        self.assertEqual(code, 1)
        self.assertIn("cannot read AGENTS.md", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())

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
            "Read the guides first and start watchers after",
            "Read the guides first; start watchers",
            "Read the guides first. Start watchers",
            "Read the guides, then start watchers",
            "Start watchers after reading the guides",
            "Read the guides first, then run `board_watch.py --session <tag>`",
            "Run the checks then start watchers",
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

    def test_watcher_first_known_good_entry_patterns_pass(self) -> None:
        for step in (
            "Responsive coordinators: arm both board watchers (primary + backup watchdog)\n"
            "   as the first cold-start action; code workers do not start watchers.",
            "**For responsive coordinators, arm dual watchers first:** primary board\n"
            "   watcher + backup liveness watchdog.",
            "Start dual watchers; read the guides next.",
            "Run both board watchers first.",
            "Start the primary watcher and backup watchdog first.",
            "Start `board_watch.py --session <tag>` plus the backup liveness watchdog first.",
        ):
            with self.subTest(step=step):
                root = self._setup_repo(
                    "# Repository coordinator\n\n## Start here\n\n"
                    f"1. {step}\n"
                    "   Use `board_watch.py --session <tag>` per "
                    "[Copilot](.agents/common/harness-copilot.md) or "
                    "[Claude Code](.agents/common/harness-claude-code.md).\n"
                    "2. Read [core](.agents/common/core-principles.md), "
                    "[decisions](.agents/common/decisions.md) and "
                    "[board](.agents/common/board.md).\n"
                )
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    code = main(["--audit-only", "--root", str(root)])
                self.assertEqual(code, 0)
                self.assertEqual(stderr.getvalue(), "")

    def test_watcher_first_requires_both_watchers_before_other_actions(self) -> None:
        for step in (
            "Start the primary board watcher first",
            "Start `board_watch.py --session <tag>` first",
            "Run the `--check-liveness` watchdog first",
            "Start watchers first",
            "Start the primary watcher without a backup watchdog",
            "Read the guides, then arm dual board watchers",
            "Read the guides; arm dual board watchers",
            "Read the guides. Arm dual board watchers",
            "Post an acknowledgement, then arm dual board watchers",
            "Post an acknowledgement; arm dual board watchers",
            "Post an acknowledgement. Arm dual board watchers",
            "Run the tests and then start dual watchers",
            "Update status and arm both board watchers",
            "Plan the task before you start the primary watcher and backup watchdog",
            "Start the primary watcher; start the backup watchdog after reading guides",
            "Start the primary watcher and read the backup watchdog instructions",
            "Start the primary watcher and check the backup watchdog instructions",
            "Start the primary watcher and backup documentation first",
            "Start the primary watcher and backup watchdog optionally",
        ):
            with self.subTest(step=step):
                root = self._setup_repo(
                    "# Repository coordinator\n\n## Start here\n\n"
                    f"1. {step}.\n"
                    "   Use `board_watch.py --session <tag>` per "
                    "[Copilot](.agents/common/harness-copilot.md) or "
                    "[Claude Code](.agents/common/harness-claude-code.md).\n"
                    "2. Read [core](.agents/common/core-principles.md), "
                    "[decisions](.agents/common/decisions.md) and "
                    "[board](.agents/common/board.md).\n"
                )
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    code = main(["--audit-only", "--root", str(root)])
                self.assertEqual(code, 0)
                self.assertIn("watcher-first", stderr.getvalue())
                self.assertEqual(stderr.getvalue().count("AUDIT_WARN"), 1)

    def test_watcher_first_does_not_skip_startup_prose_before_a_list(self) -> None:
        for preamble in (
            "Read the guides first.",
            "Post an acknowledgement.",
            "Start the primary board watcher first.",
        ):
            with self.subTest(preamble=preamble):
                root = self._setup_repo(
                    "# Repository coordinator\n\n## Start here\n\n"
                    f"{preamble}\n\n"
                    "1. Arm both board watchers (primary + backup watchdog) with "
                    "`board_watch.py --session <tag>` per "
                    "[Copilot](.agents/common/harness-copilot.md) or "
                    "[Claude Code](.agents/common/harness-claude-code.md).\n"
                    "2. Read [core](.agents/common/core-principles.md), "
                    "[decisions](.agents/common/decisions.md) and "
                    "[board](.agents/common/board.md).\n"
                )
                code, errors, warnings = audit_agents_md(root)
                self.assertEqual((code, errors), (0, []))
                self.assertEqual(len(warnings), 1)
                self.assertIn("watcher-first", warnings[0])

    def test_watcher_first_accepts_first_action_without_start_here_or_a_list(self) -> None:
        for heading, marker in (("", "1."), ("## Start here\n\n", "First")):
            with self.subTest(heading=heading, marker=marker):
                root = self._setup_repo(
                    "# Repository coordinator\n\n"
                    f"{heading}{marker} arm both board watchers (primary + backup watchdog) "
                    "with `board_watch.py --session <tag>` per "
                    "[Copilot](.agents/common/harness-copilot.md) or "
                    "[Claude Code](.agents/common/harness-claude-code.md).\n\n"
                    "1. Read [core](.agents/common/core-principles.md), "
                    "[decisions](.agents/common/decisions.md) and "
                    "[board](.agents/common/board.md).\n"
                )
                self.assertEqual(audit_agents_md(root), (0, [], []))

    def test_watcher_first_accepts_unconditional_first_step_list_styles(self) -> None:
        for first, second in (("-", "-"), ("*", "*"), ("1)", "2)")):
            with self.subTest(marker=first):
                root = self._setup_repo(
                    "# Repository coordinator\n\n## Start here\n\n"
                    f"{first} Arm dual board watchers (`board_watch.py --session <tag>`) per "
                    "[Copilot](.agents/common/harness-copilot.md) or "
                    "[Claude Code](.agents/common/harness-claude-code.md).\n"
                    f"{second} Read [core](.agents/common/core-principles.md), "
                    "[decisions](.agents/common/decisions.md) and "
                    "[board](.agents/common/board.md).\n"
                )
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    code = main(["--audit-only", "--root", str(root)])
                self.assertEqual(code, 0)
                self.assertEqual(stderr.getvalue(), "")

    def test_watcher_first_list_styles_reject_conditional_or_late_startup(self) -> None:
        for first, second in (("1.", "2."), ("-", "-"), ("*", "*"), ("1)", "2)")):
            for step in (
                "If more work is expected, arm both watchers",
                "Arm both watchers if more work is expected",
                "Arm both watchers only when waiting for a reply",
                "Read the guides",
            ):
                with self.subTest(marker=first, step=step):
                    root = self._setup_repo(
                        "# Repository coordinator\n\n## Start here\n\n"
                        f"{first} {step} (`board_watch.py --session <tag>`) per "
                        "[Copilot](.agents/common/harness-copilot.md) or "
                        "[Claude Code](.agents/common/harness-claude-code.md).\n"
                        f"{second} Arm both watchers, then read "
                        "[core](.agents/common/core-principles.md), "
                        "[decisions](.agents/common/decisions.md) and "
                        "[board](.agents/common/board.md).\n"
                    )
                    code, errors, warnings = audit_agents_md(root)
                    self.assertEqual(code, 0)
                    self.assertEqual(errors, [])
                    self.assertEqual(len(warnings), 1)
                    self.assertIn("watcher-first", warnings[0])


if __name__ == "__main__":
    unittest.main()
