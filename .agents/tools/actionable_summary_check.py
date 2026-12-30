#!/usr/bin/env python3
"""Deterministic publish-gate validator for actionable summary and topline documents.

Validates Markdown summary, topline, and priority documents against the shared
Actionable Summaries rubric with zero LLM calls:
  - Every open task (- [ ]) has either a canonical
    <!-- knav-action:v1 id=<uuid> ... --> marker or a projection reference
    <!-- knav-project:v1 id=<uuid> owner=<path|topic-locator> ... --> marker with a unique
    UUID within the document.
  - Across a multi-document set (e.g. topline.md, Now/top-5-work.md,
    Goals/Work/summary.md): each task UUID has at most one canonical
    knav-action:v1 owner, every knav-project:v1 reference resolves to a
    canonical knav-action:v1 task in its declared owner document, and no open
    projection points to a completed canonical owner.
  - Every task with actions=draft_reply has a matching non-empty draft entry keyed
    by that exact UUID in the sibling <stem>.knav-drafts.json (schema_version: 1).
  - Every open task has at least one verified Markdown link, no empty or bare URLs,
    and no outlook.office365.com host on personal Graph (AAkALg...) ItemID links.
  - Numbered open lists (**1. ...**, **2. ...**) are continuously numbered 1..N
    top-to-bottom across all open-item sections (later sections cannot reset to 1).
  - Zero internal jargon in visible text (outside HTML comments and link targets):
    Row NN, host-<8hex>, raw 40-char git SHAs, s-<8hex>, RC<N>, Slice <N>.
  - With --source <path>: no task UUID marked done or under Recently Done /
    Completed Recently in a source document leaks as unchecked (- [ ]) into target.
  - With --previous <path>: no checked (- [x]) task UUID from the previous version
    is silently reopened (- [ ]) or dropped without an archive marker.

Exit codes:
    0  All checked documents passed.
    1  One or more validation errors found (retain last good version).
    2  Invalid CLI usage or unreadable input file.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urlparse

FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
HEADING_RE = re.compile(r"^\s*#{1,6}\s+(?P<title>.+?)\s*#*\s*$")
TASK_RE = re.compile(r"^\s*[-*]\s+\[(?P<state>[ xX])\]\s+(?P<body>.*)$")
NUMBERED_OPEN_RE = re.compile(r"^\*\*(?P<num>\d+)\.\s+")

ACTION_COMMENT_ANY_RE = re.compile(r"<!--\s*knav-action\b(?P<rest>.*?)-->")
ACTION_MARKER_RE = re.compile(r"<!--\s*knav-action:v1(?P<attrs>(?:\s+[^>\s]+)*)\s*-->")
PROJECT_COMMENT_ANY_RE = re.compile(r"<!--\s*knav-project\b(?P<rest>.*?)-->")
PROJECT_MARKER_RE = re.compile(r"<!--\s*knav-project:v1(?P<attrs>(?:\s+[^>\s]+)*)\s*-->")
HTML_COMMENT_RE = re.compile(r"<!--.*?-->")
ARCHIVE_COMMENT_RE = re.compile(r"<!--\s*(?:knav-archive(?::v1)?|archived)\b(?P<rest>.*?)-->", re.IGNORECASE)

UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
UUID_FIND_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)
FRONTMATTER_ID_RE = re.compile(r"^\s*id\s*:\s*(?P<val>.+?)\s*$")
TOPIC_LOCATOR_PREFIX_RE = re.compile(r"^[0-9a-f]+-(?P<doc_id>.+)$", re.IGNORECASE)

# Matches Markdown links [label](target), allowing one level of balanced parens in target.
MD_LINK_RE = re.compile(
    r"(?<!!)\[(?P<label>[^\]]+)\]\((?P<target>(?:[^()\s]|\([^()]*\))*)\)"
)
EMPTY_MD_LINK_RE = re.compile(r"(?<!!)\[(?P<label>[^\]]*)\]\((?P<target>\s*)\)")
BARE_URL_RE = re.compile(r"(?<![(\[<])https?://[^\s<>)\]]+", re.IGNORECASE)

PERSONAL_GRAPH_ITEM_ID_RE = re.compile(r"(?:[?&]|^)ItemID=AAkALg", re.IGNORECASE)

DONE_SECTION_RE = re.compile(
    r"^(?:recently\s+done|completed\s+recently)\b",
    re.IGNORECASE,
)

JARGON_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("row reference", re.compile(r"(?:·\s*)?\bRow\s+\d+\b")),
    ("host identifier", re.compile(r"\bhost-[0-9a-f]{8}\b", re.IGNORECASE)),
    ("raw git SHA", re.compile(r"\b[0-9a-f]{40}\b", re.IGNORECASE)),
    ("session identifier", re.compile(r"\bs-[0-9a-f]{8}\b", re.IGNORECASE)),
    ("RC tracking label", re.compile(r"\bRC\d+\b")),
    ("Slice tracking label", re.compile(r"\bSlice\s+\d+\b", re.IGNORECASE)),
)


@dataclass(frozen=True)
class Finding:
    file: str
    line: int
    code: str
    severity: str
    message: str


@dataclass(frozen=True)
class ParsedTask:
    line: int
    checked: bool
    section: str
    in_done_section: bool
    uuid: str | None
    actions: tuple[str, ...]
    body: str
    marker_kind: str | None = None
    owner: str | None = None


@dataclass
class ParsedDocument:
    tasks: list[ParsedTask]
    archived_uuids: set[str]
    findings: list[Finding]
    doc_id: str | None = None


def _frontmatter_end(lines: list[str]) -> int:
    """Return the 0-based line index after YAML frontmatter, or 0 if none."""
    if not lines or lines[0].strip() != "---":
        return 0
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            return idx + 1
    return 0


def _extract_frontmatter_id(text: str) -> str | None:
    """Return the lowercased YAML frontmatter ``id`` value, or None if absent."""
    lines = re.split(r"\r\n?|\n", text)
    fm_end = _frontmatter_end(lines)
    if fm_end == 0:
        return None
    for line in lines[1 : fm_end - 1]:
        match = FRONTMATTER_ID_RE.match(line)
        if match:
            val = match.group("val").strip().strip("\"'").strip()
            if val:
                return val.lower()
    return None


def _iter_visible_lines(text: str) -> list[tuple[int, str]]:
    """Return (1-based line_no, line) excluding YAML frontmatter and fenced code."""
    lines = re.split(r"\r\n?|\n", text)
    start = _frontmatter_end(lines)
    visible: list[tuple[int, str]] = []
    fence_char = ""
    fence_len = 0
    for idx in range(start, len(lines)):
        line = lines[idx]
        line_no = idx + 1
        if fence_char:
            close_match = re.match(rf"^\s*{re.escape(fence_char)}{{{fence_len},}}\s*$", line)
            if close_match:
                fence_char = ""
                fence_len = 0
            continue
        open_match = FENCE_RE.match(line)
        if open_match:
            token = open_match.group(1)
            fence_char = token[0]
            fence_len = len(token)
            continue
        visible.append((line_no, line))
    return visible


def _parse_action_attrs(attrs_text: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for token in attrs_text.split():
        if "=" in token:
            key, value = token.split("=", 1)
            attrs[key.strip()] = value.strip()
    return attrs


def _strip_comments_and_link_targets(line: str) -> str:
    """Return visible prose of a line with HTML comments and URL targets removed."""
    without_comments = HTML_COMMENT_RE.sub("", line)
    return MD_LINK_RE.sub(lambda m: m.group("label"), without_comments)


def _check_outlook_host(target: str) -> bool:
    """Return True if target uses outlook.office365.com with a personal Graph ItemID."""
    parsed = urlparse(target)
    host = (parsed.hostname or "").lower()
    if host != "outlook.office365.com":
        return False
    return bool(PERSONAL_GRAPH_ITEM_ID_RE.search(parsed.query))


def _check_drafts_companion(
    md_path: Path,
    file_label: str,
    draft_tasks: list[ParsedTask],
    findings: list[Finding],
) -> None:
    drafts_path = md_path.with_name(f"{md_path.stem}.knav-drafts.json")
    if not draft_tasks and not drafts_path.exists():
        return

    if not drafts_path.exists():
        first_line = draft_tasks[0].line if draft_tasks else 1
        findings.append(
            Finding(
                file=file_label,
                line=first_line,
                code="missing_drafts_file",
                severity="error",
                message=f"actions=draft_reply requires sibling drafts file {drafts_path.name}",
            )
        )
        return

    try:
        raw = json.loads(drafts_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        findings.append(
            Finding(
                file=str(drafts_path),
                line=1,
                code="invalid_drafts_json",
                severity="error",
                message=f"cannot parse {drafts_path.name}: {exc}",
            )
        )
        return

    if not isinstance(raw, dict):
        findings.append(
            Finding(
                file=str(drafts_path),
                line=1,
                code="invalid_drafts_schema",
                severity="error",
                message=f"{drafts_path.name} root must be a JSON object",
            )
        )
        return

    schema_version = raw.get("schema_version")
    if type(schema_version) is not int or schema_version != 1:
        findings.append(
            Finding(
                file=str(drafts_path),
                line=1,
                code="invalid_drafts_schema",
                severity="error",
                message=f"{drafts_path.name} must set integer schema_version: 1",
            )
        )

    drafts_map = raw.get("drafts")
    if not isinstance(drafts_map, dict):
        findings.append(
            Finding(
                file=str(drafts_path),
                line=1,
                code="invalid_drafts_schema",
                severity="error",
                message=f"{drafts_path.name} must contain a 'drafts' object",
            )
        )
        return

    for task in draft_tasks:
        if not task.uuid:
            continue
        entry = drafts_map.get(task.uuid)
        if entry is None:
            findings.append(
                Finding(
                    file=file_label,
                    line=task.line,
                    code="missing_draft_entry",
                    severity="error",
                    message=f"no draft entry for UUID {task.uuid} in {drafts_path.name}",
                )
            )
            continue
        if not isinstance(entry, dict):
            findings.append(
                Finding(
                    file=str(drafts_path),
                    line=1,
                    code="empty_draft_entry",
                    severity="error",
                    message=f"draft entry for UUID {task.uuid} must be a JSON object",
                )
            )
            continue
        body_keys = ("draft", "body", "text")
        present_body_keys = [k for k in body_keys if k in entry]
        if present_body_keys:
            has_body = any(
                isinstance(entry.get(k), str) and entry[k].strip()
                for k in present_body_keys
            )
            if not has_body:
                findings.append(
                    Finding(
                        file=file_label,
                        line=task.line,
                        code="empty_draft_entry",
                        severity="error",
                        message=f"draft entry for UUID {task.uuid} has empty draft text in {drafts_path.name}",
                    )
                )
        else:
            subject = entry.get("subject")
            if not (isinstance(subject, str) and subject.strip()):
                findings.append(
                    Finding(
                        file=file_label,
                        line=task.line,
                        code="empty_draft_entry",
                        severity="error",
                        message=f"draft entry for UUID {task.uuid} is missing non-empty draft/body/text or subject in {drafts_path.name}",
                    )
                )


def parse_and_validate(
    text: str,
    file_label: str,
    *,
    md_path: Path | None = None,
    check_drafts: bool = True,
) -> ParsedDocument:
    """Parse a Markdown document and return its tasks and validation findings."""
    findings: list[Finding] = []
    tasks: list[ParsedTask] = []
    archived_uuids: set[str] = set()
    seen_uuids: dict[str, int] = {}

    current_section = ""
    in_done_section = False
    section_numbers: list[tuple[int, int]] = []
    prev_section_last_num: int | None = None

    def flush_section_numbers() -> None:
        nonlocal prev_section_last_num
        if not section_numbers:
            return
        expected_start = 1 if prev_section_last_num is None else prev_section_last_num + 1

        first_line, first_num = section_numbers[0]
        if first_num != expected_start:
            findings.append(
                Finding(
                    file=file_label,
                    line=first_line,
                    code="non_sequential_numbering",
                    severity="error",
                    message=(
                        f"numbered open list in '{current_section or 'top'}' starts at "
                        f"{first_num} (expected {expected_start}; open-item numbering "
                        "must be continuous 1..N across sections)"
                    ),
                )
            )

        seen_in_section: set[int] = {first_num}
        prev_num = first_num
        for line_no, num in section_numbers[1:]:
            if num in seen_in_section:
                findings.append(
                    Finding(
                        file=file_label,
                        line=line_no,
                        code="non_sequential_numbering",
                        severity="error",
                        message=f"duplicate open item number {num} in '{current_section or 'top'}'",
                    )
                )
            elif num != prev_num + 1:
                findings.append(
                    Finding(
                        file=file_label,
                        line=line_no,
                        code="non_sequential_numbering",
                        severity="error",
                        message=(
                            f"non-sequential open item number {num} in "
                            f"'{current_section or 'top'}' (expected {prev_num + 1})"
                        ),
                    )
                )
            seen_in_section.add(num)
            prev_num = num

        prev_section_last_num = max(prev_section_last_num or 0, section_numbers[-1][1])
        section_numbers.clear()

    for line_no, line in _iter_visible_lines(text):
        for arch in ARCHIVE_COMMENT_RE.finditer(line):
            for uid in UUID_FIND_RE.findall(arch.group("rest")):
                archived_uuids.add(uid.lower())

        heading = HEADING_RE.match(line)
        if heading:
            flush_section_numbers()
            current_section = heading.group("title").strip()
            in_done_section = bool(DONE_SECTION_RE.match(current_section))
            continue

        # Check all Markdown links in the line for personal Graph ItemID on wrong Outlook host.
        line_without_comments = HTML_COMMENT_RE.sub("", line)
        for m_link in MD_LINK_RE.finditer(line_without_comments):
            target = m_link.group("target").strip()
            if _check_outlook_host(target):
                findings.append(
                    Finding(
                        file=file_label,
                        line=line_no,
                        code="wrong_outlook_host",
                        severity="error",
                        message=(
                            "personal Graph ItemID (AAkALg...) must use "
                            "outlook.live.com, not outlook.office365.com"
                        ),
                    )
                )

        # Check visible text (excluding HTML comments and link targets) for internal jargon.
        visible_prose = _strip_comments_and_link_targets(line)
        for label, pattern in JARGON_PATTERNS:
            for jmatch in pattern.finditer(visible_prose):
                findings.append(
                    Finding(
                        file=file_label,
                        line=line_no,
                        code="internal_jargon",
                        severity="error",
                        message=f"internal jargon ({label}) in visible text: '{jmatch.group(0)}'",
                    )
                )

        task_match = TASK_RE.match(line)
        if not task_match:
            continue

        checked = task_match.group("state").lower() == "x"
        body = task_match.group("body")

        # Parse knav-action / knav-project markers on the task line.
        any_action_markers = list(ACTION_COMMENT_ANY_RE.finditer(body))
        valid_action_markers = list(ACTION_MARKER_RE.finditer(body))
        any_project_markers = list(PROJECT_COMMENT_ANY_RE.finditer(body))
        valid_project_markers = list(PROJECT_MARKER_RE.finditer(body))
        total_markers = len(any_action_markers) + len(any_project_markers)

        task_uuid: str | None = None
        actions: tuple[str, ...] = ()
        marker_kind: str | None = None
        owner: str | None = None

        if total_markers > 1:
            findings.append(
                Finding(
                    file=file_label,
                    line=line_no,
                    code="duplicate_action_marker",
                    severity="error",
                    message="task line contains multiple knav-action/knav-project markers",
                )
            )
        elif not checked and total_markers == 0:
            findings.append(
                Finding(
                    file=file_label,
                    line=line_no,
                    code="missing_action_marker",
                    severity="error",
                    message=(
                        "open task is missing <!-- knav-action:v1 id=<uuid> --> "
                        "or <!-- knav-project:v1 id=<uuid> owner=<path> --> marker"
                    ),
                )
            )
        elif any_action_markers and not valid_action_markers and not checked:
            findings.append(
                Finding(
                    file=file_label,
                    line=line_no,
                    code="invalid_action_marker",
                    severity="error",
                    message="malformed knav-action marker (expected <!-- knav-action:v1 id=<uuid> ... -->)",
                )
            )
        elif any_project_markers and not valid_project_markers and not checked:
            findings.append(
                Finding(
                    file=file_label,
                    line=line_no,
                    code="invalid_project_marker",
                    severity="error",
                    message="malformed knav-project marker (expected <!-- knav-project:v1 id=<uuid> owner=<path> ... -->)",
                )
            )

        if total_markers == 1 and valid_action_markers:
            marker_kind = "action"
            attrs = _parse_action_attrs(valid_action_markers[0].group("attrs"))
            raw_id = attrs.get("id")
            if not raw_id or not UUID_RE.fullmatch(raw_id):
                findings.append(
                    Finding(
                        file=file_label,
                        line=line_no,
                        code="invalid_action_uuid",
                        severity="error",
                        message=f"knav-action marker has missing or invalid UUID: {raw_id!r}",
                    )
                )
            else:
                task_uuid = raw_id.lower()
                if task_uuid in seen_uuids:
                    findings.append(
                        Finding(
                            file=file_label,
                            line=line_no,
                            code="duplicate_action_uuid",
                            severity="error",
                            message=(
                                f"duplicate knav-action UUID {task_uuid} "
                                f"(first seen on line {seen_uuids[task_uuid]})"
                            ),
                        )
                    )
                else:
                    seen_uuids[task_uuid] = line_no
            raw_actions = attrs.get("actions", "")
            if raw_actions:
                actions = tuple(a.strip() for a in raw_actions.split(",") if a.strip())
        elif total_markers == 1 and valid_project_markers:
            marker_kind = "project"
            attrs = _parse_action_attrs(valid_project_markers[0].group("attrs"))
            raw_id = attrs.get("id")
            if not raw_id or not UUID_RE.fullmatch(raw_id):
                findings.append(
                    Finding(
                        file=file_label,
                        line=line_no,
                        code="invalid_project_uuid",
                        severity="error",
                        message=f"knav-project marker has missing or invalid UUID: {raw_id!r}",
                    )
                )
            else:
                task_uuid = raw_id.lower()
                if task_uuid in seen_uuids:
                    findings.append(
                        Finding(
                            file=file_label,
                            line=line_no,
                            code="duplicate_action_uuid",
                            severity="error",
                            message=(
                                f"duplicate task UUID {task_uuid} "
                                f"(first seen on line {seen_uuids[task_uuid]})"
                            ),
                        )
                    )
                else:
                    seen_uuids[task_uuid] = line_no
            raw_owner = attrs.get("owner", "").strip()
            if not raw_owner:
                findings.append(
                    Finding(
                        file=file_label,
                        line=line_no,
                        code="missing_project_owner",
                        severity="error",
                        message="knav-project marker is missing required owner=<path> attribute",
                    )
                )
            else:
                owner = raw_owner
            raw_actions = attrs.get("actions", "")
            if raw_actions:
                actions = tuple(a.strip() for a in raw_actions.split(",") if a.strip())

        if not checked:
            # Link checks on open tasks.
            body_no_comments = HTML_COMMENT_RE.sub("", body)
            for empty_link in EMPTY_MD_LINK_RE.finditer(body_no_comments):
                findings.append(
                    Finding(
                        file=file_label,
                        line=line_no,
                        code="empty_link_target",
                        severity="error",
                        message=f"empty link target for '[{empty_link.group('label')}]()'",
                    )
                )

            links = [
                m for m in MD_LINK_RE.finditer(body_no_comments)
                if m.group("label").strip() and m.group("target").strip()
            ]
            if not links:
                findings.append(
                    Finding(
                        file=file_label,
                        line=line_no,
                        code="missing_source_link",
                        severity="error",
                        message="open task must include at least one verified Markdown link [label](target)",
                    )
                )

            body_without_links = MD_LINK_RE.sub("", body_no_comments)
            for bare in BARE_URL_RE.finditer(body_without_links):
                findings.append(
                    Finding(
                        file=file_label,
                        line=line_no,
                        code="bare_url",
                        severity="error",
                        message=f"bare URL in open task (wrap in Markdown link): {bare.group(0)}",
                    )
                )

            # Track numbered open items (**1. ...**) across open-item sections.
            if not in_done_section:
                num_match = NUMBERED_OPEN_RE.match(body)
                if num_match:
                    section_numbers.append((line_no, int(num_match.group("num"))))

        tasks.append(
            ParsedTask(
                line=line_no,
                checked=checked,
                section=current_section,
                in_done_section=in_done_section,
                uuid=task_uuid,
                actions=actions,
                body=body,
                marker_kind=marker_kind,
                owner=owner,
            )
        )

    flush_section_numbers()

    if check_drafts and md_path is not None:
        draft_tasks = [t for t in tasks if "draft_reply" in t.actions]
        _check_drafts_companion(md_path, file_label, draft_tasks, findings)

    return ParsedDocument(
        tasks=tasks,
        archived_uuids=archived_uuids,
        findings=findings,
        doc_id=_extract_frontmatter_id(text),
    )


def check_sources_leak(
    target_doc: ParsedDocument,
    target_label: str,
    source_docs: list[tuple[str, ParsedDocument]],
) -> list[Finding]:
    """Fail if any task completed in a source doc appears unchecked in the target rollup."""
    done_in_sources: dict[str, str] = {}
    for source_label, sdoc in source_docs:
        for task in sdoc.tasks:
            if task.uuid and (task.checked or task.in_done_section):
                done_in_sources.setdefault(task.uuid, source_label)

    findings: list[Finding] = []
    for task in target_doc.tasks:
        if not task.checked and task.uuid and task.uuid in done_in_sources:
            findings.append(
                Finding(
                    file=target_label,
                    line=task.line,
                    code="completed_in_source",
                    severity="error",
                    message=(
                        f"open task UUID {task.uuid} is already completed in source "
                        f"{done_in_sources[task.uuid]}"
                    ),
                )
            )
    return findings


def check_previous_regression(
    target_doc: ParsedDocument,
    target_label: str,
    prev_doc: ParsedDocument,
    prev_label: str,
) -> list[Finding]:
    """Fail if a checked task UUID from the previous version was reopened or silently dropped."""
    target_by_uuid: dict[str, ParsedTask] = {
        t.uuid: t for t in target_doc.tasks if t.uuid
    }
    findings: list[Finding] = []
    for prev_task in prev_doc.tasks:
        if not prev_task.checked or not prev_task.uuid:
            continue
        cur = target_by_uuid.get(prev_task.uuid)
        if cur is None:
            if prev_task.uuid in target_doc.archived_uuids:
                continue
            findings.append(
                Finding(
                    file=target_label,
                    line=1,
                    code="dropped_completed_task",
                    severity="error",
                    message=(
                        f"completed task UUID {prev_task.uuid} from {prev_label} "
                        f"(line {prev_task.line}) was silently dropped without an archive marker"
                    ),
                )
            )
        elif not cur.checked:
            findings.append(
                Finding(
                    file=target_label,
                    line=cur.line,
                    code="reopened_completed_task",
                    severity="error",
                    message=(
                        f"completed task UUID {prev_task.uuid} from {prev_label} "
                        f"(line {prev_task.line}) was silently reopened as unchecked"
                    ),
                )
            )
    return findings


def _path_key(path: Path) -> str:
    return os.path.normcase(str(path.resolve()))


def _common_root(paths: Sequence[Path]) -> Path | None:
    if not paths:
        return None
    parents = [str(p.resolve().parent) for p in paths]
    try:
        return Path(os.path.commonpath(parents))
    except ValueError:
        return None


def _resolve_owner_key(
    owner_attr: str,
    ref_path: Path,
    common_root: Path | None,
    known_keys: set[str],
    doc_keys_by_id: dict[str, str] | None = None,
) -> str | None:
    owner_norm = owner_attr.replace("\\", "/")
    candidates: list[Path] = [ref_path.resolve().parent / owner_norm]
    if common_root is not None:
        candidates.append(common_root / owner_norm)
    candidates.append(Path(owner_norm))
    for candidate in candidates:
        key = _path_key(candidate)
        if key in known_keys:
            return key
    if doc_keys_by_id:
        owner_lower = owner_attr.strip().lower()
        if owner_lower in doc_keys_by_id:
            return doc_keys_by_id[owner_lower]
        if not UUID_RE.fullmatch(owner_lower):
            match = TOPIC_LOCATOR_PREFIX_RE.fullmatch(owner_lower)
            if match:
                doc_id = match.group("doc_id")
                if doc_id in doc_keys_by_id:
                    return doc_keys_by_id[doc_id]
    return None


def check_cross_document_references(
    docs: list[tuple[Path, str, ParsedDocument]],
    extra_owner_docs: list[tuple[Path, str, ParsedDocument]] | None = None,
) -> list[Finding]:
    """Validate canonical knav-action:v1 ownership and knav-project:v1 references across files."""
    target_docs: list[tuple[Path, str, ParsedDocument]] = []
    seen_target_keys: set[str] = set()
    for entry in docs:
        fkey = _path_key(entry[0])
        if fkey not in seen_target_keys:
            seen_target_keys.add(fkey)
            target_docs.append(entry)

    extra_docs: list[tuple[Path, str, ParsedDocument]] = []
    seen_all_keys = set(seen_target_keys)
    for entry in extra_owner_docs or []:
        fkey = _path_key(entry[0])
        if fkey not in seen_all_keys:
            seen_all_keys.add(fkey)
            extra_docs.append(entry)

    common_root = _common_root([p for p, _, _ in (*target_docs, *extra_docs)])
    canonical_owners: dict[str, tuple[str, str, ParsedTask]] = {}
    owners_by_file: dict[str, dict[str, ParsedTask]] = {}
    findings: list[Finding] = []

    # Check duplicate canonical knav-action:v1 owners across the validated document set.
    for path, label, doc in target_docs:
        fkey = _path_key(path)
        file_owners = owners_by_file.setdefault(fkey, {})
        for task in doc.tasks:
            if task.marker_kind != "action" or not task.uuid:
                continue
            file_owners.setdefault(task.uuid, task)
            existing = canonical_owners.get(task.uuid)
            if existing is not None and existing[0] != fkey:
                _, first_label, first_task = existing
                findings.append(
                    Finding(
                        file=label,
                        line=task.line,
                        code="duplicate_canonical_owner",
                        severity="error",
                        message=(
                            f"duplicate canonical knav-action UUID {task.uuid} across files "
                            f"(already owned by {first_label}:{first_task.line})"
                        ),
                    )
                )
            elif existing is None:
                canonical_owners[task.uuid] = (fkey, label, task)

    # Index --source files as owner lookup targets without flagging legacy --source overlaps.
    for path, label, doc in extra_docs:
        fkey = _path_key(path)
        file_owners = owners_by_file.setdefault(fkey, {})
        for task in doc.tasks:
            if task.marker_kind != "action" or not task.uuid:
                continue
            file_owners.setdefault(task.uuid, task)
            canonical_owners.setdefault(task.uuid, (fkey, label, task))

    doc_keys_by_id: dict[str, str] = {}
    for path, _, doc in (*target_docs, *extra_docs):
        if doc.doc_id:
            doc_keys_by_id.setdefault(doc.doc_id.lower(), _path_key(path))

    known_keys = set(owners_by_file.keys())
    for path, label, doc in docs:
        for task in doc.tasks:
            if task.marker_kind != "project" or not task.uuid or not task.owner:
                continue
            owner_key = _resolve_owner_key(
                task.owner, path, common_root, known_keys, doc_keys_by_id
            )
            if owner_key is None:
                findings.append(
                    Finding(
                        file=label,
                        line=task.line,
                        code="dangling_project_reference",
                        severity="error",
                        message=(
                            f"knav-project reference UUID {task.uuid} points to owner "
                            f"'{task.owner}' which is not in the validated document set"
                        ),
                    )
                )
                continue
            owner_task = owners_by_file[owner_key].get(task.uuid)
            if owner_task is None:
                actual = canonical_owners.get(task.uuid)
                detail = (
                    f" (canonical owner is {actual[1]}:{actual[2].line})"
                    if actual is not None
                    else ""
                )
                findings.append(
                    Finding(
                        file=label,
                        line=task.line,
                        code="dangling_project_reference",
                        severity="error",
                        message=(
                            f"knav-project reference UUID {task.uuid} not found as canonical "
                            f"knav-action:v1 in owner '{task.owner}'{detail}"
                        ),
                    )
                )
                continue
            if not task.checked and (owner_task.checked or owner_task.in_done_section):
                findings.append(
                    Finding(
                        file=label,
                        line=task.line,
                        code="completed_in_owner",
                        severity="error",
                        message=(
                            f"open knav-project reference UUID {task.uuid} points to a "
                            f"completed task in owner '{task.owner}'"
                        ),
                    )
                )

    return findings


def _read_utf8(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "paths",
        nargs="+",
        type=Path,
        metavar="PATH",
        help="One or more actionable summary / topline / priority Markdown files to validate.",
    )
    parser.add_argument(
        "--source",
        action="append",
        type=Path,
        default=[],
        metavar="PATH",
        help="Source summary/priority Markdown file(s) to check for completed-item leaks into a rollup.",
    )
    parser.add_argument(
        "--previous",
        type=Path,
        default=None,
        metavar="PATH",
        help="Previous version of the target document to detect reopened or dropped completed tasks.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON report to stdout.",
    )
    args = parser.parse_args(argv)

    if args.previous is not None and len(args.paths) != 1:
        parser.error("--previous can only be used with a single target PATH")

    source_docs: list[tuple[str, ParsedDocument]] = []
    source_owner_docs: list[tuple[Path, str, ParsedDocument]] = []
    for src_path in args.source:
        try:
            src_text = _read_utf8(src_path)
        except (OSError, UnicodeDecodeError) as exc:
            print(f"{src_path}: error: cannot read --source file: {exc}", file=sys.stderr)
            return 2
        src_doc = parse_and_validate(src_text, str(src_path), check_drafts=False)
        source_docs.append((str(src_path), src_doc))
        source_owner_docs.append((src_path, str(src_path), src_doc))

    prev_doc: ParsedDocument | None = None
    if args.previous is not None:
        try:
            prev_text = _read_utf8(args.previous)
        except (OSError, UnicodeDecodeError) as exc:
            print(f"{args.previous}: error: cannot read --previous file: {exc}", file=sys.stderr)
            return 2
        prev_doc = parse_and_validate(prev_text, str(args.previous), check_drafts=False)

    all_findings: list[Finding] = []
    checked_files: list[str] = []
    parsed_docs: list[tuple[Path, str, ParsedDocument]] = []

    for path in args.paths:
        try:
            text = _read_utf8(path)
        except (OSError, UnicodeDecodeError) as exc:
            print(f"{path}: error: cannot read file: {exc}", file=sys.stderr)
            return 2

        label = str(path)
        checked_files.append(label)
        doc = parse_and_validate(text, label, md_path=path, check_drafts=True)
        parsed_docs.append((path, label, doc))
        all_findings.extend(doc.findings)

        if source_docs:
            all_findings.extend(check_sources_leak(doc, label, source_docs))
        if prev_doc is not None and args.previous is not None:
            all_findings.extend(
                check_previous_regression(doc, label, prev_doc, str(args.previous))
            )

    all_findings.extend(
        check_cross_document_references(parsed_docs, extra_owner_docs=source_owner_docs)
    )

    ok = len(all_findings) == 0
    if args.as_json:
        payload = {
            "ok": ok,
            "checked_files": checked_files,
            "error_count": len(all_findings),
            "findings": [asdict(f) for f in all_findings],
        }
        print(json.dumps(payload, indent=2))
    else:
        for finding in all_findings:
            print(
                f"{finding.file}:{finding.line}: {finding.severity} [{finding.code}]: {finding.message}",
                file=sys.stderr,
            )
        status_word = "OK" if ok else "FAILED"
        print(
            f"{status_word}: checked {len(checked_files)} file(s), {len(all_findings)} error(s)."
        )

    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
