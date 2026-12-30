---
type: instructions
description: Read when writing, reviewing, or automating a summary, topline, or priority document.
ms.date: 2026-12-27
---
# Actionable summary and topline documents

Readers should be able to decide, open the source, reply, or mark a task done
without searching elsewhere. Check later replies, drafts, sent mail, and the
calendar before saying that a response or meeting is still owed.

## Put actions first

Lead with what the reader needs to do. Put any capability or goal waiting
on the developer first under **Blocked on You**, with each blocker on its
own line. In one plain-English sentence, say what to do and what it unlocks.
Never hide a blocker in an agent update or label it optional. Follow blockers
with decisions waiting on the developer under **Your Actions**, then concise
agent status under **Agents On It (No Action Needed)**.

Keep ports, flags, host IDs, and other internal agent plumbing out of the
executive view. Put technical details in linked docs or agent logs and
machine-readable controls in hidden markup. Keep commit hashes, internal
tracking codes, and schema names out of visible text.

1. **Do Now** - Within the ownership groups above, use one or two lines per
   item (one sentence per blocker). Include known deadlines and recommend
   an option for decisions. Never guess a deadline.
2. **Up Next** - Within the ownership groups, show upcoming actions and
   dependencies without moving any current blocker down. Always treat
   requests from managers, peers, and direct reports as high priority,
   including requests in one-to-one chats.
3. **Calendar and health** - Highlight upcoming commitments, conflicts,
   and problems that affect the reader's plans.
4. **Completed Recently** (or **Recently Done**) - State what changed,
   not just what someone attempted.
5. **Full lists by area** - Use one item per row, numbered continuously from
   1 to N top-to-bottom across open-item sections (do not reset a later open
   section such as `Up Next` back to 1). Put Postponed and Done at the bottom.
   Leave status labels unbolded.

## Show who moves next

- **Blocked on You** and **Your Actions** (`You`) list only steps the reader
  can take: blockers in the first group, other decisions and actions in the second.
  **Agents On It (No Action Needed)** (`Agent`) lists agent-owned steps for
  which no reader action is required. Put every **Next action** in the
  appropriate group. When an item needs both, split the human step out of
  the agent update. Label it **optional** only if the agent can proceed
  without it, and say what continues. Do not list work that is waiting on
  the reader as agent work in progress.
- Lead every row or item with a short, unbolded state tag and who moves next,
  before the explanation. Use `Blocked on You` or `Action: You` when the
  reader moves next; otherwise use tags such as `In progress` (Agent),
  `Awaiting Promoter` (Promoter), `Awaiting Coach` (Coach), or `Queued`
  (name the owner who will pick it up).
  Name the role even when it is not the implementer.
- Give every human-owned action a one-step way to respond or act: use
  sequential decision codes (`7A`/`7B`, then `8A`/`8B`) per the
  [decision-prompt format](decisions.md#3-decision-prompt-format), number
  likely next actions on short channels, and stage replies with a one-click
  link to open the draft.
  For each human-owned action, including blockers, add a quick link directly
  to the action when applicable (a staged draft, app, issue, pull request,
  or sign-in target). Link any background separately using verified
  `<repo>:<path>` links that open in Knowledge Navigator. Verify those links
  open the intended context before publishing; flag broken links for repair
  rather than inventing a target. Opening a draft or link is not approval.

Keep delivery and verification separate. `In progress` is not shipped; a
merge is not a release. `Shipped in RC` means the change is available in a
release candidate, not that it passed verification. `Awaiting Promoter` means
an independent verdict is still pending; report that separately from shipment
when both are true. Use `Done` only once the required independent verification
is recorded. See [Definition of Done](core-principles.md#definition-of-done-merged--done).

## SMS replies and notifications

All five principles apply on SMS: lead with the bottom line, distinguish
`You` from `Agents`, tag each item with its state and next mover, give a
one-step way to act, and report verification accurately.

- Put the bottom line on line one. If the developer is blocking a goal,
  lead with `Blocked on You` and say what to do and what it unlocks. Put
  other decisions for `You` before `Agents` updates. Leave out commit SHAs,
  ports, host IDs, flags, and agent internals.
- Fit the reply or notification in one or two SMS segments. Use compact
  `1`/`2`/`3` choices for likely next actions when channel safety allows.
  These are convenience reply shortcuts, not decision codes or explicit
  authorization, and never approve irreversible actions.
  Include the quick action link when applicable and a concise, verified
  Knowledge Navigator link when background or draft review helps. If an
  action requires separate review or explicit approval, link to that step.
- Even in short updates, distinguish work in progress, shipment in a
  release candidate, a pending independent Promoter verdict, and verified
  completion.

## Frame Major Goals by milestone

When a summary or area overview includes a **Major Goals** section, structure
each goal with the four-part **Goal → Next action → Subsequent → Future**
framing so readers immediately see what is executable now versus what comes
later:

1. **Goal** - State the concise desired outcome and include verified evidence
   links (source threads, plans, or reference topics) that ground the goal.
2. **Next action** - Name one concrete, immediately executable next step: a
   **task** (do or verify something), a **planning** step (scope options or
   draft a milestone plan), or a **decision** (choose among explicit options
   with a recommendation). Show its ownership and state as above; the tag
   does not replace the action.
3. **Subsequent** - List the near-term milestone(s) unlocked once the next
   action completes. Keep them concrete and sequential so progress is
   observable without cluttering the active action list.
4. **Future** - State the longer-horizon or steady-state target the goal is
   building toward.

Give the active **Next action** a live checkbox and stable `knav-action:v1`
marker (or a `knav-project:v1` reference to its canonical owner). Do not
auto-promote a subsequent milestone on refresh: when the active next action
completes, the canonical owner records the decision or outcome, checks
prerequisites, and selects one ready task; refresh only projects that
canonical selection. Never infer approval from a checkbox. Keep **Subsequent**
and **Future** milestones as plain prose or bullets without open checkboxes
until the canonical owner promotes one into an active next action.

For example:

```markdown
### Complete annual home maintenance plan

- **Goal:** Finish seasonal safety and energy upgrades on schedule. [Maintenance plan](https://example.invalid/docs/maintenance-plan)
- **Next action: Blocked on You**
  - [ ] Blocked on You - Reply `7A` for quote A (recommended) or `7B` for quote B by Thursday so the inspection can be scheduled. [Open quotes](https://example.invalid/mail/roof-quotes) <!-- knav-action:v1 id=4c8d1b20-5e3f-4a91-8b7c-1d2e3f4a5b6c -->
- **Subsequent:** Schedule the selected inspection; review the written report and prioritize any repairs.
- **Future:** Maintain a repeatable annual inspection checklist with pre-approved service providers.
```

## Make each item usable

- **Complete in one tap.** Give each task a live Markdown checkbox (instead of
  a static numbered list) and a unique, stable UUID. Checking it in the
  document moves that same item to the recent-completions section. Reordering
  or editing must not change its ID.
- **Open the source.** For every item drawn from a message, thread, or
  document, include a verified link to the exact source in the slide-left
  view. Use `Open email`, `Open Teams`, or a descriptive topic or document
  title. If the link cannot be verified, flag it for repair; never invent a URL.
- **Reply immediately.** For every reply or follow-up, prepare editable
  text in advance. Draft Reply must open the populated card without a model
  call. Opening or editing a draft never sends it or marks the task done.

For example, given a verified source link:

```markdown
- [ ] Confirm Friday's review time with the team by noon. [Open email](https://example.invalid/mail/example) <!-- knav-action:v1 id=9aef0941-f00c-4696-be09-0e4fb67380cc actions=draft_reply -->
```

For `priorities.md`, store the matching reply in the sibling
`priorities.knav-drafts.json` under `drafts` keyed by the same UUID
(`schema_version: 1`). Omit `actions=draft_reply` for tasks needing no
reply or follow-up; keep the checkbox and `knav-action:v1` marker.

## Preserve the document on refresh

Every recurring refresh must explicitly preserve checkbox state, action
markers and IDs, matching draft entries and edits, verified source links,
and plain-English wording. Reconcile with the latest document and companion
file together. Never reopen completed work just because it disappeared from
the active list.

## Publish gate (required)

Run `python <agent-standards>/tools/actionable_summary_check.py <file...>` (or
the vendored [actionable_summary_check.py](../tools/actionable_summary_check.py))
before publishing or committing any summary, topline, or priority document; if
validation fails, retain the last good version and fix the source.

```text
python .agents/tools/actionable_summary_check.py topline.md Now/top-5-work.md Goals/Work/summary.md
python .agents/tools/actionable_summary_check.py topline.md --source summary.md --previous prev-topline.md
python .agents/tools/actionable_summary_check.py --json priorities.md
```

When validating a set of summary pages together, each task must have a single
canonical `knav-action:v1 id=<uuid>` owner across the set; rollup or view pages
reference it with `<!-- knav-project:v1 id=<uuid> owner=<path> -->`.

The validator is deterministic (zero LLM calls) and fails closed on missing or
duplicate `knav-action:v1` UUIDs (within a file or across a multi-document
set), dangling `knav-project:v1` references whose owner or canonical UUID is
missing, missing or empty companion `<stem>.knav-drafts.json` entries for
`actions=draft_reply`, missing/empty/bare source links, personal Graph
`AAkALg...` links using `outlook.office365.com` instead of `outlook.live.com`,
non-continuous `1..N` numbering across open-item sections, internal jargon in
visible text (`Row NN`, `host-...`, `s-...`, raw 40-char git SHAs, `RC<N>`,
`Slice <N>`), completed source or owner items leaking as open, and silently
reopened or dropped completed items (`--previous`). Exit `0` passes; exit `1`
blocks publication; exit `2` indicates invalid usage or an unreadable file.
