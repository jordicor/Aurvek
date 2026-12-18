---
id: chat_annotations
title: Inline message annotations (Add to chat)
category: chat
keywords:
  - annotations
  - annotate
  - inline annotations
  - add to chat
  - highlight text
  - quote passage
  - comment on text
  - select text
  - annotation pin
  - annotation badge
  - multiple annotations
required_role: public
tool_visible: true
approval_status: approved
last_reviewed: 2026-12-16
---

## Short answer

Inline annotations let you highlight one or more passages from completed chat messages, attach optional comments, and send them to the AI without copying and pasting. You can send annotations on their own or combine them with a regular message or file attachments, and the AI can reference each one with clickable **Annotation N** badges.

## Steps

1. Select text inside any completed user or assistant message and click **Add to chat** in the floating bar.
2. In the compact popover above the highlight, type an optional comment and press **Enter** (or click the checkmark) to confirm. Use **Shift+Enter** for a new line or **Esc** to cancel. The passage stays highlighted with a numbered pin (`1`, `2`, ...) and appears in the **N annotation(s)** pill above the message box.
3. Repeat to add more passages (up to 20 per message). Hover or click the composer pill to view, **Edit** (**Save**, **Cancel**, or **Delete**), or remove individual annotations (remaining pins renumber automatically), or click **×** to clear all.
4. Press **Enter** or click **Send** to send the annotations by themselves, or type an extra instruction (or attach files) in the message box first.
5. Sent messages display an **N annotation(s)** badge you can hover or click to review. When the AI cites them, hover or click **Annotation N** in the reply to see the quoted passage and your comment.

## Notes

- Works in standard chats, Multi-AI, Scratchpad (one thread at a time: send or clear pending annotations before annotating another thread), and embedded webchat across all 13 themes.
- Not available while a response is streaming, in read-only or admin views, or in locked conversations.
- Limits: up to 20 annotations per message, 4,000 characters per selected passage or comment, and 60,000 characters combined.
- Annotations are indexed in global message search and included in PDF and MP3 exports.

## Related

- chat_bookmarks
- chat_search
- chat_multi_ai
- chat_scratchpad
- chat_export_pdf
