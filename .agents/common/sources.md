---
type: instructions
description: Write and locally check Markdown Sources rows.
ms.date: 2026-12-05
---
# Markdown Sources contract

This contract governs Topics-format Markdown files. By default the checker
requires opening and closing `---` lines at the start of the file and one
top-level `type: knowledge` field (single or double quotes and inline comments
are accepted). It is not a YAML parser; use `--all-files` for other YAML
spellings or to check arbitrary Markdown.

Use one `## Sources` heading (case-insensitive). Its rows end at the next
heading, evidence/About block marker, or `<!-- related -->` footer. The checker
ignores fenced examples and does not require a Sources section.

## Rows

- **Bullets (preferred):** Start at column one with `- **S1**: Example.` or the
  older `- **S1** — Example.` Keep the description on one line. If there is a
  key, put it alone in single backticks directly below, with exactly two
  leading spaces. An empty, unindented, detached, or multi-token key line is
  malformed. A single-line bullet with no key line is valid and non-live.
- **Legacy tables:** Start each row with `|`. Columns are read by position:
  label, optional backticked key, date. The header above the separator is
  ignored. A blank or unbackticked key cell is treated as keyless, not as an
  error; a missing date is allowed. The checker does not validate dates.
- **Labels:** Use uppercase `S` followed by one to four ASCII digits. Do not
  reuse a label in the same section, even across the two row formats.

```markdown
## Sources

- **S1**: Example.
  `message:example`
- **S2**: Call: Example, 2000-01-01.

| Label | Source | Date |
| --- | --- | --- |
| S3 | `chatMessage:example` | 2000-01-01 |
| S4 | | 2000-01-01 |
```

## Keys and results

Live provider prefixes are case-sensitive: `message:` (Mail), `chatMessage:`
(Teams), `event:` (Calendar), `user:` and `person:` (People), and `onlineMeeting:`
(transcript). Preserve the opaque ID after the colon. Keyless rows,
`topic:<uuid>` keys, and repo-relative `.md` paths (including anchors) pass
silently; topic viewers treat paths as file links, not live provider keys. URLs, custom keys,
`msg:` personal-mailbox keys, and missing live IDs warn without failing.

For legacy keys, compatible viewers rewrite supported `teams:chat:`, `teams:meeting:`, and
bare Teams chat keys, and can look up supported `teams:channel:` keys.
They rewrite supported `mail:graph:` keys and can look up `mail:internet:`
keys. The checker reports these families without trying to resolve them.
Legacy `calendar:` keys, including hashed and native forms, have no supported
resolution route; new live provider calendar citations use `event:`.

```text
python tools/sources_check.py topic.md topics/
python tools/sources_check.py --all-files --verbose --file example.md
```

Directories are scanned recursively for `.md` files. Errors go to stderr as
`path:line: error: message`; warnings are counted per family across the run.
`--verbose` prints warnings by file and line instead. Unknown prefixes share
the `custom` family so no key text is printed. Exit `0` allows warnings;
`1` means malformed Sources; `2` means invalid usage or an input error.
The checker does not fetch sources or edit files.

This Sources-only command remains available for existing callers. Repositories
adopting the optional topic-format pack should run `check_topics.py`, which
uses the same Sources row and key checks and also validates topic identity,
About, addenda, footer placement, and citations.

Use the shared fixtures in `tests/fixtures/sources.json` in `<owner>/agent-standards` to compare readers:
`body` holds Markdown, `valid` describes structural validity, and `rows` lists
the expected line, label, and key for valid bodies. `diagnostics` is checker
output as line, severity, and warning family (or `null` for errors).
