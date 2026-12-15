import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import board_watch
import delegation_models as models


class DelegationModelsTests(unittest.TestCase):
    def test_records_both_harnesses_and_checks_mixed_delivery_log(self):
        policy = models.load_policy()
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "delivery.jsonl"
            log.write_text('{"source":"guard"}\n', encoding="utf-8")
            fallback = policy["copilot"]["standard_review"]["models"][-1]
            alias = policy["claude-code"]["strict_review"]["models"][0]
            self.assertEqual(models.main(["record", str(log), "copilot", "standard_review", fallback]), 0)
            self.assertEqual(models.main(["record", str(log), "claude-code", "strict_review", f"claude-{alias}-9-1"]), 0)
            with contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(models.main(["check", str(log)]), 0)
            self.assertEqual(errors.getvalue(), "")
            row = json.loads(log.read_text(encoding="utf-8").splitlines()[1])
            self.assertEqual(row, dict(
                source="delegation", harness="copilot", task_type="standard_review",
                model=fallback, policy_revision=models.policy_revision(policy),
            ))

    def test_drift_is_persisted_and_reported_without_echoing_log_content(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stderr(io.StringIO()) as errors:
            log = Path(directory) / "delivery.jsonl"
            self.assertEqual(models.main(["record", str(log), "copilot", "implementation", "wrong-model"]), 1)
            revision = models.policy_revision(models.load_policy())
            with log.open("a", encoding="utf-8") as rows:
                rows.write(json.dumps(dict(source="delegation", policy_revision=revision)) + "\nnot-json\n")
            self.assertEqual(models.main(["check", str(log)]), 1)
            diagnostics = errors.getvalue()
            self.assertIn("delivery line 1: copilot/implementation: model drift", diagnostics)
            self.assertIn("delivery line 2: missing or unknown harness/task_type", diagnostics)
            self.assertIn("delivery line 3: expected a JSON object", diagnostics)
            self.assertNotIn("wrong-model", diagnostics)

    def test_show_rejects_incomplete_policy(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stderr(io.StringIO()) as errors:
            table = Path(directory) / "delegation-models.json"
            table.write_text('{"copilot": {}, "claude-code": {}}', encoding="utf-8")
            with patch.object(models, "POLICY", table):
                self.assertEqual(models.main(["show"]), 2)
            self.assertIn("must define every task type", errors.getvalue())

    def test_single_model_requires_a_no_fallback_reason(self):
        policy = models.load_policy()
        del policy["copilot"]["strict_review"]["no_fallback"]
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stderr(io.StringIO()) as errors:
            table = Path(directory) / models.POLICY.name
            table.write_text(json.dumps(policy), encoding="utf-8")
            with patch.object(models, "POLICY", table):
                self.assertEqual(models.main(["show"]), 2)
            self.assertIn("missing reason for no fallback", errors.getvalue())

    def test_lint_ignores_policy_but_rejects_ids_in_tracked_files(self):
        policy = models.load_policy()
        model = policy["copilot"]["standard_review"]["models"][0]
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stderr(io.StringIO()) as errors:
            root = Path(directory)
            table = root / "table.json"
            example = root / "launch.md"
            table.write_text(json.dumps(policy), encoding="utf-8")
            example.write_text("copilot / <model> / med / default\n", encoding="utf-8")
            models.git_output(root, "init", "--quiet")
            models.git_output(root, "add", "--", table.name, example.name)
            with patch.object(models, "POLICY", table):
                self.assertEqual(models.main(["lint"]), 0)
                example.write_text(f"Launch model: {model.upper()}.\n", encoding="utf-8")
                self.assertEqual(models.main(["lint"]), 1)
            self.assertIn("launch.md:1: canonical model ID outside policy table", errors.getvalue())
            self.assertNotIn("table.json", errors.getvalue())

    def test_missing_log_and_policy_change_do_not_report_historical_drift(self):
        policy = models.load_policy()
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stderr(io.StringIO()) as errors:
            table = Path(directory) / models.POLICY.name
            log = table.with_name("delivery.jsonl")
            original = json.dumps(policy)
            table.write_text(original, encoding="utf-8")
            with patch.object(models, "POLICY", table):
                self.assertEqual(models.main(["check", str(log)]), 0)
                self.assertFalse(log.exists())
                self.assertEqual(models.main(["record", str(log), "copilot", "implementation", "old-drift-model"]), 1)
                self.assertEqual(models.main(["check", str(log)]), 1)
                history = log.read_bytes()
                policy["copilot"]["implementation"]["models"] = ["next-model"]
                table.write_text(json.dumps(policy), encoding="utf-8")
                errors.truncate(0)
                errors.seek(0)
                self.assertEqual(models.main(["check", str(log)]), 0)
                self.assertEqual(errors.getvalue(), "")
                self.assertEqual(log.read_bytes(), history)
                self.assertEqual(models.main(["record", str(log), "copilot", "implementation", "wrong-model"]), 1)
                self.assertEqual(models.main(["check", str(log)]), 1)
                table.write_text(original, encoding="utf-8")
                self.assertEqual(models.main(["check", str(log)]), 0)
            self.assertIn("delivery line 2: copilot/implementation: model drift", errors.getvalue())

    def test_complex_implementation_supported_for_both_harnesses(self):
        policy = models.load_policy()
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "delivery.jsonl"
            for harness in models.HARNESSES:
                rule = policy[harness]["complex_implementation"]
                self.assertEqual(len(rule["models"]), 1)
                self.assertTrue(rule.get("no_fallback", "").strip())
                self.assertEqual(
                    models.main(["record", str(log), harness, "complex_implementation", rule["models"][0]]),
                    0,
                )
            with contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(models.main(["check", str(log)]), 0)
            self.assertEqual(errors.getvalue(), "")

    def test_watcher_generator_reads_model_from_policy(self):
        updated = {"copilot": {"watcher": {"models": ["updated-model"]}}}
        with patch.object(models, "load_policy", return_value=updated):
            payload = board_watch.build_child_prompts(
                state_path=Path(".local/watch.json"), session_tag="s-deadbeef", parent_uri="session",
            )
        self.assertEqual([payload[key]["model"] for key in ("primary", "watchdog")], ["updated-model"] * 2)
