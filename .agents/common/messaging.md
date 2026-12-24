---
type: instructions
description: Always vendored; loaded on demand when drafting or sending Mail, Teams messages, or calendar invitations on the developer's behalf.
ms.date: 2026-12-08
---
# Outbound Mail and Teams messaging

Apply these rules before drafting or sending any Mail, Teams message, or calendar
invitation on the developer's behalf.

## 1. Explicit approval required

- Sending Mail or Teams messages to other people is
  [Human-Reserved](core-principles.md#4-standardized-human-reserved-list).
- Preparing a draft (in Mail Drafts or Teams notes-to-self) is **never**
  approval to send. Always get explicit, specific confirmation from the developer
  for that message before sending to another person. A reply counts as approval
  only when it directly answers a prompt naming that specific message, its
  recipients, and the act of sending it. A short coded option reply (such as
  `1A`) or an explicit `yes` can qualify. A comment on the draft itself (such as
  "looks good") or a hedged reply does **not** count as approval to send.
- Local repository rules may list specific automatic self-addressed reports
  explicitly approved by the developer.

## 2. Strict channel and content fidelity

- Stick strictly to the requested channel (Mail vs. Teams) and the requested
  content.
- Never silently switch channels, add unrequested facts, or alter recipients
  without checking with the developer first.

## 3. Availability and OOF checks

- Before messaging or assigning actions to people, check their live presence
  and out-of-office (OOF/DTO) status wherever a live lookup is available
  (such as M365 or your directory provider). When no lookup is available (for example,
  personal email), explicitly tell the developer that availability was not
  checked.
- Use that check to inform the developer or pause and ask — never silently
  insert another person's OOF status into the outbound message unless the
  developer asked for it.

## 4. Agent identity framing

- When directed to send as the developer's agent (using the developer's
  designated agent identity), state clearly at the top of the message that it
  is sent by the developer's agent.
- Sending as the developer's agent still requires explicit per-message
  confirmation under Section 1 and never grants standing permission for future
  messages.

## 5. Teams HTML formatting

- Teams collapses vertical margin between adjacent `<p>` blocks.
- Always insert an explicit blank-line spacer (`<p>&nbsp;</p>` or `<br><br>`)
  between paragraphs so messages render with clean spacing.

## 6. Drafts & calendar holds

- **Mail drafts:** Save in the mailbox Drafts folder and leave unsent until
  approved.
- **Teams drafts:** Post to the developer's own notes-to-self chat
  (`48:notes`), formatted as HTML, opening with a bold line naming the
  intended recipient(s).
- **Calendar invitations:** Creating a calendar event with attendees immediately
  sends invitations. Stage an attendee-free hold or wait for explicit approval
  before adding attendees. Changing or cancelling an existing calendar event
  that already has attendees also sends notices and requires the same explicit
  approval first.
