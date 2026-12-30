"""Tests for tools/actionable_summary_check.py."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

try:
    from actionable_summary_check import main, parse_and_validate
except ImportError:
    from tools.actionable_summary_check import main, parse_and_validate

UUID_1 = "11111111-1111-4111-8111-111111111111"
UUID_2 = "22222222-2222-4222-8222-222222222222"
UUID_3 = "33333333-3333-4333-8333-333333333333"
UUID_4 = "44444444-4444-4444-8444-444444444444"


def _run_cli(args: list[str]) -> tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = main(args)
    return code, stdout.getvalue(), stderr.getvalue()


class ActionableSummaryCheckTests(unittest.TestCase):
    def _write(self, root: Path, name: str, content: str) -> Path:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def test_clean_pass_with_drafts_and_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            md = self._write(
                root,
                "topline.md",
                f"""---
type: knowledge
id: {UUID_4}
---

# Topline

## Do Now

- [ ] **1. Reply to teammate on schedule.** [Open email](https://outlook.office365.com/owa/?ItemID=AAMkAD123456&exvsurl=1) <!-- knav-action:v1 id={UUID_1} actions=draft_reply -->
- [ ] **2. Pay personal utility bill.** [Open email](https://outlook.live.com/owa/?ItemID=AAkALg123456&exvsurl=1) <!-- knav-action:v1 id={UUID_2} -->

## Up Next

- [ ] **3. Track release `2.0.0rc151` across all four slices.** [Release notes](notes.md) <!-- knav-action:v1 id={UUID_3} -->

## Completed Recently

- [x] **Finished quarterly review.** <!-- knav-action:v1 id={UUID_4} -->
""",
            )
            self._write(
                root,
                "topline.knav-drafts.json",
                json.dumps(
                    {
                        "schema_version": 1,
                        "drafts": {
                            UUID_1: {
                                "type": "email_draft",
                                "subject": "Re: Schedule",
                                "draft": "Thursday afternoon works for me.",
                            }
                        },
                    }
                ),
            )
            code, out, err = _run_cli(["--json", str(md)])
            self.assertEqual(code, 0, err)
            payload = json.loads(out)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["error_count"], 0)
            self.assertEqual(payload["findings"], [])

    def test_continuous_numbering_across_sections_passes(self) -> None:
        text = f"""# Summary

## Do Now

- [ ] **1. First item.** [Source](a.md) <!-- knav-action:v1 id={UUID_1} -->
- [ ] **2. Second item.** [Source](b.md) <!-- knav-action:v1 id={UUID_2} -->

## Up Next

- [ ] **3. Third item.** [Source](c.md) <!-- knav-action:v1 id={UUID_3} -->
"""
        doc = parse_and_validate(text, "summary.md", check_drafts=False)
        self.assertEqual(doc.findings, [])

    def test_missing_invalid_and_duplicate_action_markers(self) -> None:
        text = f"""## Do Now

- [ ] **1. Missing marker.** [Doc](a.md)
- [ ] **2. Bad UUID.** [Doc](a.md) <!-- knav-action:v1 id=not-a-uuid -->
- [ ] **3. Valid one.** [Doc](a.md) <!-- knav-action:v1 id={UUID_1} -->
- [ ] **4. Duplicate UUID.** [Doc](a.md) <!-- knav-action:v1 id={UUID_1} -->
- [ ] **5. Malformed marker.** [Doc](a.md) <!-- knav-action:v2 id={UUID_2} -->
- [ ] **6. Two markers.** [Doc](a.md) <!-- knav-action:v1 id={UUID_3} --> <!-- knav-action:v1 id={UUID_4} -->
"""
        doc = parse_and_validate(text, "summary.md", check_drafts=False)
        codes = [f.code for f in doc.findings]
        self.assertIn("missing_action_marker", codes)
        self.assertIn("invalid_action_uuid", codes)
        self.assertIn("duplicate_action_uuid", codes)
        self.assertIn("invalid_action_marker", codes)
        self.assertIn("duplicate_action_marker", codes)

    def test_draft_reply_validation_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            md = self._write(
                root,
                "priorities.md",
                f"""## Do Now

- [ ] **1. Reply to Bob.** [Open email](mail.md) <!-- knav-action:v1 id={UUID_1} actions=draft_reply -->
""",
            )
            # 1. Missing sibling drafts file
            code, out, _ = _run_cli(["--json", str(md)])
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(out)["findings"][0]["code"], "missing_drafts_file")

            # 2. Invalid JSON
            drafts = root / "priorities.knav-drafts.json"
            drafts.write_text("{broken json", encoding="utf-8")
            code, out, _ = _run_cli(["--json", str(md)])
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(out)["findings"][0]["code"], "invalid_drafts_json")

            # 3. Wrong schema_version & missing UUID
            drafts.write_text(json.dumps({"schema_version": 2, "drafts": {}}), encoding="utf-8")
            code, out, _ = _run_cli(["--json", str(md)])
            self.assertEqual(code, 1)
            codes = {f["code"] for f in json.loads(out)["findings"]}
            self.assertIn("invalid_drafts_schema", codes)
            self.assertIn("missing_draft_entry", codes)

            # 4. Empty draft text (even when subject is set)
            drafts.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "drafts": {UUID_1: {"subject": "Re: Hi", "draft": "   "}},
                    }
                ),
                encoding="utf-8",
            )
            code, out, _ = _run_cli(["--json", str(md)])
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(out)["findings"][0]["code"], "empty_draft_entry")

            # 5. Valid draft using 'body' key
            drafts.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "drafts": {UUID_1: {"body": "Sounds good, thanks!"}},
                    }
                ),
                encoding="utf-8",
            )
            code, out, _ = _run_cli(["--json", str(md)])
            self.assertEqual(code, 0, out)

    def test_link_and_outlook_host_checks(self) -> None:
        text = f"""## Do Now

- [ ] **1. No link here.** <!-- knav-action:v1 id={UUID_1} -->
- [ ] **2. Empty target.** [Open email]() <!-- knav-action:v1 id={UUID_2} -->
- [ ] **3. Bare URL.** See https://example.invalid/doc and [Ref](ref.md) <!-- knav-action:v1 id={UUID_3} -->
- [ ] **4. Wrong personal Outlook host.** [Open email](https://outlook.office365.com/owa/?ItemID=AAkALgAAAAAA1234&exvsurl=1) <!-- knav-action:v1 id={UUID_4} -->
"""
        doc = parse_and_validate(text, "summary.md", check_drafts=False)
        codes = {f.code for f in doc.findings}
        self.assertIn("missing_source_link", codes)
        self.assertIn("empty_link_target", codes)
        self.assertIn("bare_url", codes)
        self.assertIn("wrong_outlook_host", codes)

    def test_non_sequential_numbering_detected(self) -> None:
        # Gap in section
        gap_text = f"""## Do Now

- [ ] **1. First.** [Doc](a.md) <!-- knav-action:v1 id={UUID_1} -->
- [ ] **3. Skipped two.** [Doc](b.md) <!-- knav-action:v1 id={UUID_2} -->
"""
        doc = parse_and_validate(gap_text, "gap.md", check_drafts=False)
        self.assertEqual([f.code for f in doc.findings], ["non_sequential_numbering"])

        # Duplicate number in section
        dup_text = f"""## Do Now

- [ ] **1. First.** [Doc](a.md) <!-- knav-action:v1 id={UUID_1} -->
- [ ] **1. Also first.** [Doc](b.md) <!-- knav-action:v1 id={UUID_2} -->
"""
        doc = parse_and_validate(dup_text, "dup.md", check_drafts=False)
        self.assertEqual([f.code for f in doc.findings], ["non_sequential_numbering"])

        # Bad start in first section
        start_text = f"""## Do Now

- [ ] **2. Starts at two.** [Doc](a.md) <!-- knav-action:v1 id={UUID_1} -->
"""
        doc = parse_and_validate(start_text, "start.md", check_drafts=False)
        self.assertEqual([f.code for f in doc.findings], ["non_sequential_numbering"])

        # Resetting to 1 in a later open section (Up Next) must fail
        reset_text = f"""## Do Now

- [ ] **1. First.** [Doc](a.md) <!-- knav-action:v1 id={UUID_1} -->
- [ ] **2. Second.** [Doc](b.md) <!-- knav-action:v1 id={UUID_2} -->

## Up Next

- [ ] **1. Reset to one.** [Doc](c.md) <!-- knav-action:v1 id={UUID_3} -->
"""
        doc = parse_and_validate(reset_text, "reset.md", check_drafts=False)
        self.assertEqual([f.code for f in doc.findings], ["non_sequential_numbering"])
        self.assertIn("expected 3", doc.findings[0].message)

    def test_internal_jargon_rejected_outside_comments_and_urls(self) -> None:
        sha = "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2"
        bad_text = f"""## Do Now

- [ ] **1. Check item · Row 12 on host-6710b81e.** [Doc](a.md) <!-- knav-action:v1 id={UUID_1} -->
- [ ] **2. Commit {sha} from s-1a2b3c4d.** [Doc](b.md) <!-- knav-action:v1 id={UUID_2} -->
- [ ] **3. Ship RC14 in Slice 3.** [Doc](c.md) <!-- knav-action:v1 id={UUID_3} -->
"""
        doc = parse_and_validate(bad_text, "jargon.md", check_drafts=False)
        jargon_findings = [f for f in doc.findings if f.code == "internal_jargon"]
        self.assertEqual(len(jargon_findings), 6, jargon_findings)

        # Jargon inside URL targets, HTML comments, or fenced code blocks must NOT fail.
        safe_text = f"""## Do Now

- [ ] **1. Review commit link.** [Commit](https://example.invalid/commit/{sha}?host=host-6710b81e&s=s-1a2b3c4d) <!-- knav-action:v1 id={UUID_1} --> <!-- Row 99 RC12 Slice 1 -->

```markdown
Row 12 host-6710b81e {sha} s-1a2b3c4d RC14 Slice 3
```
"""
        safe_doc = parse_and_validate(safe_text, "safe.md", check_drafts=False)
        self.assertEqual(safe_doc.findings, [])

    def test_source_completed_leak_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = self._write(
                root,
                "work.md",
                f"""## Recently Done

- [x] **Already finished.** <!-- knav-action:v1 id={UUID_1} -->
- [ ] **Unchecked but under Recently Done.** [Ref](a.md) <!-- knav-action:v1 id={UUID_2} -->
""",
            )
            rollup = self._write(
                root,
                "topline.md",
                f"""## Do Now

- [ ] **1. Leaked checked item.** [Ref](a.md) <!-- knav-action:v1 id={UUID_1} -->
- [ ] **2. Leaked done-section item.** [Ref](a.md) <!-- knav-action:v1 id={UUID_2} -->
- [ ] **3. Genuinely open item.** [Ref](a.md) <!-- knav-action:v1 id={UUID_3} -->
""",
            )
            code, out, _ = _run_cli(["--json", "--source", str(source), str(rollup)])
            self.assertEqual(code, 1)
            findings = json.loads(out)["findings"]
            self.assertEqual([f["code"] for f in findings], ["completed_in_source", "completed_in_source"])

    def test_previous_reopened_and_dropped_completed_tasks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prev = self._write(
                root,
                "prev.md",
                f"""## Completed Recently

- [x] **Item one.** <!-- knav-action:v1 id={UUID_1} -->
- [x] **Item two.** <!-- knav-action:v1 id={UUID_2} -->
- [x] **Item three.** <!-- knav-action:v1 id={UUID_3} -->
""",
            )
            # Item 1 reopened, item 2 silently dropped, item 3 kept checked.
            cur = self._write(
                root,
                "cur.md",
                f"""## Do Now

- [ ] **1. Reopened item one.** [Ref](a.md) <!-- knav-action:v1 id={UUID_1} -->

## Completed Recently

- [x] **Item three.** <!-- knav-action:v1 id={UUID_3} -->
""",
            )
            code, out, _ = _run_cli(["--json", "--previous", str(prev), str(cur)])
            self.assertEqual(code, 1)
            codes = {f["code"] for f in json.loads(out)["findings"]}
            self.assertEqual(codes, {"reopened_completed_task", "dropped_completed_task"})

            # Explicit archive comment allows dropping a previously completed task.
            cur_archived = self._write(
                root,
                "cur_archived.md",
                f"""## Completed Recently

- [x] **Item one.** <!-- knav-action:v1 id={UUID_1} -->
- [x] **Item three.** <!-- knav-action:v1 id={UUID_3} -->
<!-- knav-archive:v1 {UUID_2} -->
""",
            )
            code, out, _ = _run_cli(["--json", "--previous", str(prev), str(cur_archived)])
            self.assertEqual(code, 0, out)

    def test_multi_document_valid_projections_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            owner_doc = self._write(
                root,
                "Goals/Work/summary.md",
                f"""## Do Now

- [ ] **1. Finalize Q3 roadmap.** [Roadmap](roadmap.md) <!-- knav-action:v1 id={UUID_1} -->
- [ ] **2. Review partner deck.** [Deck](deck.md) <!-- knav-action:v1 id={UUID_2} -->

## Completed Recently

- [x] **Shipped onboarding update.** <!-- knav-action:v1 id={UUID_3} -->
""",
            )
            now_doc = self._write(
                root,
                "Now/top-5-work.md",
                f"""## Do Now

- [ ] **1. Finalize Q3 roadmap.** [Roadmap](../Goals/Work/roadmap.md) <!-- knav-project:v1 id={UUID_1} owner=Goals/Work/summary.md -->

## Up Next

- [ ] **2. Review partner deck.** [Deck](../Goals/Work/deck.md) <!-- knav-project:v1 id={UUID_2} owner=../Goals/Work/summary.md -->
""",
            )
            topline_doc = self._write(
                root,
                "topline.md",
                f"""## Do Now

- [ ] **1. Finalize Q3 roadmap.** [Roadmap](Goals/Work/roadmap.md) <!-- knav-project:v1 id={UUID_1} owner=Goals/Work/summary.md -->

## Completed Recently

- [x] **Shipped onboarding update.** <!-- knav-project:v1 id={UUID_3} owner=Goals/Work/summary.md -->
""",
            )
            code, out, err = _run_cli(
                ["--json", str(topline_doc), str(now_doc), str(owner_doc)]
            )
            self.assertEqual(code, 0, f"{out}\n{err}")
            payload = json.loads(out)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["error_count"], 0)

    def test_multi_document_duplicate_canonical_owner_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            doc_a = self._write(
                root,
                "Goals/Work/summary.md",
                f"""## Do Now

- [ ] **1. Canonical item.** [Doc](a.md) <!-- knav-action:v1 id={UUID_1} -->
""",
            )
            doc_b = self._write(
                root,
                "topline.md",
                f"""## Do Now

- [ ] **1. Duplicate canonical owner.** [Doc](a.md) <!-- knav-action:v1 id={UUID_1} -->
""",
            )
            code, out, _ = _run_cli(["--json", str(doc_a), str(doc_b)])
            self.assertEqual(code, 1)
            findings = json.loads(out)["findings"]
            self.assertEqual([f["code"] for f in findings], ["duplicate_canonical_owner"])

    def test_multi_document_dangling_and_completed_project_references_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            owner_doc = self._write(
                root,
                "Goals/Work/summary.md",
                f"""## Do Now

- [ ] **1. Real open item.** [Doc](a.md) <!-- knav-action:v1 id={UUID_1} -->

## Completed Recently

- [x] **Done item.** <!-- knav-action:v1 id={UUID_4} -->
""",
            )
            middle_doc = self._write(
                root,
                "Now/top-5-work.md",
                f"""## Do Now

- [ ] **1. Projected item.** [Doc](a.md) <!-- knav-project:v1 id={UUID_1} owner=Goals/Work/summary.md -->
""",
            )
            topline_doc = self._write(
                root,
                "topline.md",
                f"""## Do Now

- [ ] **1. Missing owner file.** [Doc](a.md) <!-- knav-project:v1 id={UUID_3} owner=Goals/Missing/summary.md -->
- [ ] **2. Missing UUID in owner.** [Doc](b.md) <!-- knav-project:v1 id={UUID_2} owner=Goals/Work/summary.md -->
- [ ] **3. Chained non-canonical owner.** [Doc](c.md) <!-- knav-project:v1 id={UUID_1} owner=Now/top-5-work.md -->
- [ ] **4. Open projection of completed owner.** [Doc](d.md) <!-- knav-project:v1 id={UUID_4} owner=Goals/Work/summary.md -->
""",
            )
            code, out, _ = _run_cli(
                ["--json", str(topline_doc), str(middle_doc), str(owner_doc)]
            )
            self.assertEqual(code, 1)
            codes = [f["code"] for f in json.loads(out)["findings"]]
            self.assertEqual(
                codes,
                [
                    "dangling_project_reference",
                    "dangling_project_reference",
                    "dangling_project_reference",
                    "completed_in_owner",
                ],
            )

    def test_multi_document_topic_locator_owner_resolution_passes(self) -> None:
        owner_frontmatter_id = "8ae5c1e7-a258-488d-a09b-d309ab4f05a9"
        topic_locator = f"59b0eadf081f-{owner_frontmatter_id}"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            owner_doc = self._write(
                root,
                "Goals/Work/summary.md",
                f"""---
type: knowledge
id: {owner_frontmatter_id}
---

## Do Now

- [ ] **1. Finalize Q3 roadmap.** [Roadmap](roadmap.md) <!-- knav-action:v1 id={UUID_1} -->
- [ ] **2. Review partner deck.** [Deck](deck.md) <!-- knav-action:v1 id={UUID_2} -->

## Completed Recently

- [x] **Shipped onboarding update.** <!-- knav-action:v1 id={UUID_3} -->
""",
            )
            topline_doc = self._write(
                root,
                "topline.md",
                f"""## Do Now

- [ ] **1. Finalize Q3 roadmap.** [Roadmap](Goals/Work/roadmap.md) <!-- knav-project:v1 id={UUID_1} owner={topic_locator} -->
- [ ] **2. Review partner deck.** [Deck](Goals/Work/deck.md) <!-- knav-project:v1 id={UUID_2} owner={owner_frontmatter_id} -->

## Completed Recently

- [x] **Shipped onboarding update.** <!-- knav-project:v1 id={UUID_3} owner={topic_locator} -->
""",
            )
            code, out, err = _run_cli(["--json", str(topline_doc), str(owner_doc)])
            self.assertEqual(code, 0, f"{out}\n{err}")
            payload = json.loads(out)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["error_count"], 0)

    def test_multi_document_dangling_topic_locator_owner_rejected(self) -> None:
        owner_frontmatter_id = "8ae5c1e7-a258-488d-a09b-d309ab4f05a9"
        missing_frontmatter_id = "99999999-9999-4999-8999-999999999999"
        topic_locator = f"59b0eadf081f-{owner_frontmatter_id}"
        missing_locator = f"59b0eadf081f-{missing_frontmatter_id}"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            owner_doc = self._write(
                root,
                "Goals/Work/summary.md",
                f"""---
type: knowledge
id: {owner_frontmatter_id}
---

## Do Now

- [ ] **1. Real open item.** [Doc](a.md) <!-- knav-action:v1 id={UUID_1} -->

## Completed Recently

- [x] **Done item.** <!-- knav-action:v1 id={UUID_4} -->
""",
            )
            topline_doc = self._write(
                root,
                "topline.md",
                f"""## Do Now

- [ ] **1. Unknown topic locator.** [Doc](a.md) <!-- knav-project:v1 id={UUID_1} owner={missing_locator} -->
- [ ] **2. Unknown bare frontmatter id.** [Doc](b.md) <!-- knav-project:v1 id={UUID_3} owner={missing_frontmatter_id} -->
- [ ] **3. Missing UUID in resolved topic locator owner.** [Doc](c.md) <!-- knav-project:v1 id={UUID_2} owner={topic_locator} -->
- [ ] **4. Open projection of completed owner via topic locator.** [Doc](d.md) <!-- knav-project:v1 id={UUID_4} owner={topic_locator} -->
""",
            )
            code, out, _ = _run_cli(["--json", str(topline_doc), str(owner_doc)])
            self.assertEqual(code, 1)
            codes = [f["code"] for f in json.loads(out)["findings"]]
            self.assertEqual(
                codes,
                [
                    "dangling_project_reference",
                    "dangling_project_reference",
                    "dangling_project_reference",
                    "completed_in_owner",
                ],
            )

    def test_malformed_project_markers_detected(self) -> None:
        text = f"""## Do Now

- [ ] **1. Missing owner.** [Doc](a.md) <!-- knav-project:v1 id={UUID_1} -->
- [ ] **2. Bad UUID.** [Doc](a.md) <!-- knav-project:v1 id=not-a-uuid owner=summary.md -->
- [ ] **3. Bad version.** [Doc](a.md) <!-- knav-project:v2 id={UUID_2} owner=summary.md -->
- [ ] **4. Both markers.** [Doc](a.md) <!-- knav-action:v1 id={UUID_3} --> <!-- knav-project:v1 id={UUID_4} owner=summary.md -->
"""
        doc = parse_and_validate(text, "bad_proj.md", check_drafts=False)
        codes = [f.code for f in doc.findings]
        self.assertIn("missing_project_owner", codes)
        self.assertIn("invalid_project_uuid", codes)
        self.assertIn("invalid_project_marker", codes)
        self.assertIn("duplicate_action_marker", codes)

    def test_cli_input_errors_return_exit_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "does-not-exist.md"
            code, _, err = _run_cli([str(missing)])
            self.assertEqual(code, 2)
            self.assertIn("cannot read file", err)


if __name__ == "__main__":
    unittest.main()
