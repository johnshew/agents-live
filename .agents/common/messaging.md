---
type: instructions
description: Mandatory outbound Mail and Teams rules applied before drafting or sending messages on the developer's behalf.
ms.date: 2026-12-08
---
# Outbound Mail and Teams messaging

Apply these rules before drafting or sending any Mail or Teams message on the
developer's behalf.

## 1. Explicit approval required

- Sending Mail or Teams messages to other people is
  [Human-Reserved](core-principles.md#4-standardized-human-reserved-list).
- Preparing a draft (in Mail Drafts or Teams notes-to-self) is **never**
  approval to send. Always get explicit confirmation from the developer before
  sending to another person.

## 2. Strict channel and content fidelity

- Stick strictly to the requested channel (Mail vs. Teams) and the requested
  content.
- Never silently switch channels, add unrequested facts, or alter recipients
  without checking with the developer first.

## 3. Availability and OOF checks

- Before messaging or assigning actions to people, check their live presence
  and out-of-office (OOF/DTO) status wherever a live lookup is available
  (such as M365 / WorkIQ). When no lookup is available (for example,
  personal email), explicitly tell the developer that availability was not
  checked.
- Use that check to inform the developer or pause and ask — never silently
  insert another person's OOF status into the outbound message unless the
  developer asked for it.

## 4. Agent identity framing

- When directed to send as the developer's agent (using the developer's
  designated agent identity), state clearly at the top of the message that it
  is sent by the developer's agent.
- That direction authorizes that single message only. It does not loosen
  Section 1 or grant standing permission to send future messages.

## 5. Teams HTML formatting

- Teams collapses vertical margin between adjacent `<p>` blocks.
- Always insert an explicit blank-line spacer (`<p>&nbsp;</p>` or `<br><br>`)
  between paragraphs so messages render with clean spacing.

## 6. Drafts

- **Mail drafts:** Save in the mailbox Drafts folder and leave unsent until
  approved.
- **Teams drafts:** Post to the developer's own notes-to-self chat
  (`48:notes`), formatted as HTML, opening with a bold line naming the
  intended recipient(s).
