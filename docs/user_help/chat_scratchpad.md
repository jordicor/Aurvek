---
id: chat_scratchpad
title: Scratchpad chat (isolated quick questions)
category: chat
keywords:
  - scratchpad
  - quick chat
  - quick questions
  - cajon de sastre
  - threads
  - isolated context
  - extract thread
  - move to chat
  - double backspace
  - sort threads
  - latest activity
  - creation order
required_role: public
tool_visible: true
approval_status: approved
last_reviewed: 2026-12-09
---

## Short answer

Scratchpad is a single persistent space at the top of the sidebar for quick, isolated questions that stay out of your regular chat list. Each new question starts with zero prior history, follow-ups stay grouped in a 1-level thread, and you can extract any thread into a regular conversation whenever it grows.

## Steps

1. Click **Scratchpad** at the top of the sidebar. Opening or returning always starts with no thread selected so your next message begins a fresh question.
2. Send a message. After the reply finishes, the composer automatically anchors to that thread (showing a fade preview bar with `#ID` and **X**) so immediate follow-ups stay in the same indented thread.
3. To start a brand-new question, click **X** on the reply bar, or press **Backspace** twice when the input box is empty (the first press shows a confirmation hint; the second detaches).
4. To continue an older topic, click **Continue thread** (reply icon) on that thread or message.
5. Switch the header sort toggle between **Latest activity** (default; replying moves that thread to the bottom) and **Creation order** (threads stay in creation order). Every message keeps its real timestamp.
6. Click **Extract to chat** on a thread to move it—with its files and generated media—into a normal sidebar chat, leaving a clickable link in Scratchpad. Click **Delete thread** (or **X** on an extracted link) to remove an individual thread or link.

## Notes

- If you refer to an earlier scratchpad question, tool-capable models can search past scratchpad threads automatically without reading your normal chats.
- Scratchpad messages are excluded from cross-chat memory (Atagia/Mem0) until extracted to a normal chat, and appear in global search and bookmarks.
- Not available in embedded views. Multi-AI, GranSabio, voice/phone calls, folders, classic branch/rollback, and WhatsApp/Telegram/device bindings are not supported in Scratchpad.

## Related

- chat_incognito
- chat_branching
- chat_search
- chat_bookmarks
