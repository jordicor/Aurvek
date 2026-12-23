---
id: chat_history_context
title: "Which messages and dates can the AI see when I resume a chat?"
category: chat
keywords:
  - "chat history"
  - "conversation time context"
  - "memory off"
  - "old conversations"
  - "60 days"
  - "tokens"
  - "time zone"
  - "dates and times"
  - "repeated attachments"
required_role: public
tool_visible: true
approval_status: approved
last_reviewed: 2026-12-23
---

## Short answer

Without an external memory provider, Aurvek sends the most recent consecutive messages that fit from the current conversation. There is no fixed 60-day cutoff. You can pick up a year-old chat, while only the last few messages of a busy chat may fit.

## Notes

- Older messages remain visible and searchable. If a detail matters, repeat it in your next message. Local history does not read other chats or summarize omitted messages.
- The model, instructions, tools, attachments and room needed for the reply affect how much fits. An administrator can cap history tokens. A user limit can only lower this allowance. Zero excludes history.
- If you attach the same file repeatedly, the AI gets the newest copy and a note in place of each earlier copy. The original messages stay intact.
- Under **Settings → Memory → Conversation time context**, you can switch off historical dates and times sent to the AI. This option is on by default. It marks day changes and breaks of at least two hours using your profile time zone or UTC if unset.
- Date headings in the chat use the browser's local time and stay visible even when the option is off.

## Related

- chat_search
- file_uploads
- settings_profile
