"""Strictly scoped history lookup service for the scratchpad chat tool.

All queries verify server-side that ``conversation_id`` belongs to ``user_id``
and has ``is_scratchpad = 1``. Never reads normal chats, incognito chats,
other users' conversations, or messages inside extracted destination chats.
"""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from typing import Any

import aiosqlite
import orjson

from chat.services.annotations import (
    format_annotation_markers_for_plain_text,
    format_annotations_for_plain_text,
    has_annotations_column,
)
from chat.services.search import build_fts_query

DEFAULT_LIMIT = 5
MIN_LIMIT = 1
MAX_LIMIT = 8
MAX_MATCHES_PER_THREAD = 3
MAX_EXTRACTED_MATCHES = 5
MAX_THREAD_MESSAGES = 24
MAX_SNIPPET_CHARS = 320
MAX_REPLY_PREVIEW_CHARS = 240
MAX_MESSAGE_CHARS = 1200
MAX_RESULT_BYTES = 12_000

_DATA_URI_RE = re.compile(r"data:[^;\s\"')]+;base64,[A-Za-z0-9+/=]+", re.IGNORECASE)
_WHITESPACE_RE = re.compile(r"\s+")
_QUERY_TERM_RE = re.compile(r'"((?:[^"]|"")*)"|(\S+)')
_WORD_RUN_RE = re.compile(r"\w+", re.UNICODE)
_EDGE_NON_WORD_RE = re.compile(r"^\W+|\W+$", re.UNICODE)
MAX_QUERY_CHARS = 500


def _clamp_limit(raw_limit: Any) -> int:
    if raw_limit is None or isinstance(raw_limit, bool):
        return DEFAULT_LIMIT
    try:
        parsed = int(raw_limit)
    except (TypeError, ValueError):
        return DEFAULT_LIMIT
    return max(MIN_LIMIT, min(MAX_LIMIT, parsed))


def _parse_thread_id(raw_thread_id: Any) -> tuple[int | None, bool]:
    """Return ``(thread_id, is_valid)``. ``None`` or empty string means omitted."""
    if raw_thread_id is None:
        return None, True
    if isinstance(raw_thread_id, bool):
        return None, False
    if isinstance(raw_thread_id, str):
        stripped = raw_thread_id.strip()
        if not stripped:
            return None, True
        raw_thread_id = stripped
    try:
        value = int(raw_thread_id)
    except (TypeError, ValueError):
        return None, False
    if value <= 0:
        return None, False
    return value, True


def _clean_plain_text(text: str) -> str:
    cleaned = _DATA_URI_RE.sub("[embedded data omitted]", text)
    cleaned = "".join(
        " " if unicodedata.category(ch) in ("Cc", "Cf") else ch for ch in cleaned
    )
    return _WHITESPACE_RE.sub(" ", cleaned).strip()


def extract_plain_text(raw_message: str | None) -> str:
    """Extract clean plain text from a plain or multimodal JSON message."""
    if not raw_message:
        return ""
    text = str(raw_message)
    stripped = text.lstrip()
    if stripped.startswith("[") or stripped.startswith("{"):
        try:
            parsed = orjson.loads(text)
        except orjson.JSONDecodeError:
            parsed = None
        if isinstance(parsed, list):
            parts: list[str] = []
            attachment_notes: list[str] = []
            for block in parsed:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text":
                    chunk = block.get("text")
                    if isinstance(chunk, str) and chunk.strip():
                        parts.append(chunk)
                elif btype == "image_url":
                    attachment_notes.append("[image]")
                elif btype == "video_url":
                    attachment_notes.append("[video]")
                elif btype in ("document_url", "text_file"):
                    nested = block.get(btype)
                    fname = nested.get("filename") if isinstance(nested, dict) else None
                    attachment_notes.append(f"[file: {fname}]" if fname else "[file]")
            if parts:
                return _clean_plain_text(" ".join(parts))
            return _clean_plain_text(" ".join(attachment_notes))
        if isinstance(parsed, dict) and isinstance(parsed.get("text"), str):
            return _clean_plain_text(parsed["text"])
    return _clean_plain_text(text)


def _fold_for_match(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    without_marks = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return without_marks.casefold()


def _extract_query_terms(raw_query: str) -> list[str]:
    terms: list[str] = []
    for match in _QUERY_TERM_RE.finditer(raw_query):
        phrase, token = match.groups()
        if phrase is not None:
            folded = _fold_for_match(phrase.replace('""', '"'))
            cleaned = _EDGE_NON_WORD_RE.sub("", folded).strip()
            if cleaned:
                terms.append(cleaned)
        else:
            folded = _fold_for_match(token)
            for run in _WORD_RUN_RE.findall(folded):
                if run:
                    terms.append(run)
    return terms


def _clip_text(text: str, max_chars: int) -> tuple[str, bool]:
    if len(text) <= max_chars:
        return text, False
    if max_chars <= 3:
        return text[:max_chars], True
    return text[: max_chars - 3].rstrip() + "...", True


def _build_excerpt(plain_text: str, terms: list[str], max_chars: int = MAX_SNIPPET_CHARS) -> tuple[str, bool]:
    if len(plain_text) <= max_chars:
        return plain_text, False
    folded_text = _fold_for_match(plain_text)
    hit_pos = -1
    for term in terms:
        pos = folded_text.find(term)
        if pos != -1 and (hit_pos == -1 or pos < hit_pos):
            hit_pos = pos
    if hit_pos == -1 or hit_pos < max_chars // 2:
        return _clip_text(plain_text, max_chars)

    # Approximate window around hit_pos in plain_text (safe even when NFKD shifts indices slightly).
    anchor = min(hit_pos, len(plain_text) - 1)
    start = max(0, anchor - max_chars // 3)
    end = min(len(plain_text), start + max_chars - 6)
    snippet = plain_text[start:end].strip()
    prefix = "... " if start > 0 else ""
    suffix = " ..." if end < len(plain_text) else ""
    return f"{prefix}{snippet}{suffix}", True


def _enforce_byte_cap(payload: dict[str, Any], *, trim_keys: tuple[str, ...]) -> dict[str, Any]:
    """Ensure ``len(orjson.dumps(payload)) <= MAX_RESULT_BYTES``."""
    if len(orjson.dumps(payload)) <= MAX_RESULT_BYTES:
        return payload

    payload["truncated"] = True
    for key in trim_keys:
        items = payload.get(key)
        if not isinstance(items, list):
            continue
        while items and len(orjson.dumps(payload)) > MAX_RESULT_BYTES:
            items.pop()
        if len(orjson.dumps(payload)) <= MAX_RESULT_BYTES:
            return payload

    # Final safety clamp if a single remaining string field was oversized.
    for key, value in list(payload.items()):
        if isinstance(value, str) and len(value) > 200 and len(orjson.dumps(payload)) > MAX_RESULT_BYTES:
            payload[key] = value[:197].rstrip() + "..."
    return payload


async def _verify_scratchpad_owner(
    conn: aiosqlite.Connection,
    *,
    conversation_id: int,
    user_id: int,
) -> bool:
    cursor = await conn.execute(
        """
        SELECT 1
        FROM CONVERSATIONS
        WHERE id = ? AND user_id = ? AND COALESCE(is_scratchpad, 0) = 1
        """,
        (int(conversation_id), int(user_id)),
    )
    return (await cursor.fetchone()) is not None


async def _lookup_thread_detail(
    conn: aiosqlite.Connection,
    *,
    user_id: int,
    conversation_id: int,
    thread_id: int,
    current_thread_id: int | None,
) -> dict[str, Any]:
    cursor = await conn.execute(
        """
        SELECT t.id, COALESCE(t.thread_number, t.id) AS display_thread_id,
               t.title_preview,
               strftime('%Y-%m-%d %H:%M:%S', t.created_at) AS created_at,
               strftime('%Y-%m-%d %H:%M:%S', t.last_activity) AS last_activity,
               t.extracted_at, t.extracted_to_conversation_id, t.extracted_chat_name,
               target.id AS target_id, target.chat_name AS live_target_name
        FROM SCRATCHPAD_THREADS t
        LEFT JOIN CONVERSATIONS target
          ON target.id = t.extracted_to_conversation_id
         AND target.user_id = t.user_id
        WHERE t.conversation_id = ? AND t.user_id = ?
          AND COALESCE(t.thread_number, t.id) = ?
        ORDER BY (t.thread_number IS NULL) ASC, t.id ASC
        LIMIT 1
        """,
        (int(conversation_id), int(user_id), int(thread_id)),
    )
    row = await cursor.fetchone()
    if row is None:
        return {"ok": False, "mode": "thread", "error": "thread_not_found"}

    real_thread_id = int(row["id"])
    display_thread_id = int(row["display_thread_id"])

    if row["extracted_at"] is not None:
        target_deleted = row["target_id"] is None
        extracted_name = (
            row["live_target_name"] if not target_deleted else row["extracted_chat_name"]
        )
        return {
            "ok": False,
            "mode": "thread",
            "error": "thread_extracted",
            "thread_id": display_thread_id,
            "title_preview": row["title_preview"],
            "extracted_chat_name": extracted_name,
            "extracted_target_deleted": target_deleted,
        }

    if current_thread_id is not None and real_thread_id == int(current_thread_id):
        return {
            "ok": True,
            "mode": "thread",
            "thread_id": display_thread_id,
            "already_in_context": True,
            "note": "This thread is already loaded in your current conversation context.",
            "messages": [],
            "truncated": False,
        }

    annotations_select = (
        "annotations_json"
        if await has_annotations_column(conn)
        else "NULL AS annotations_json"
    )
    msg_cursor = await conn.execute(
        f"""
        SELECT id, type, message, strftime('%Y-%m-%d %H:%M:%S', date) AS date,
               {annotations_select}
        FROM MESSAGES
        WHERE conversation_id = ? AND thread_id = ?
        ORDER BY id ASC
        LIMIT ?
        """,
        (int(conversation_id), real_thread_id, MAX_THREAD_MESSAGES + 1),
    )
    rows = list(await msg_cursor.fetchall())
    truncated = len(rows) > MAX_THREAD_MESSAGES
    rows = rows[:MAX_THREAD_MESSAGES]

    messages: list[dict[str, Any]] = []
    for msg in rows:
        plain = _format_scratchpad_message_text(
            msg["message"],
            msg["type"],
            msg["annotations_json"],
        )
        clipped, was_clipped = _clip_text(plain, MAX_MESSAGE_CHARS)
        truncated = truncated or was_clipped
        messages.append(
            {
                "role": "user" if msg["type"] == "user" else "assistant",
                "date": msg["date"],
                "text": clipped,
            }
        )

    payload: dict[str, Any] = {
        "ok": True,
        "mode": "thread",
        "thread_id": display_thread_id,
        "title_preview": row["title_preview"],
        "created_at": row["created_at"],
        "last_activity": row["last_activity"],
        "messages": messages,
        "truncated": truncated,
    }
    return _enforce_byte_cap(payload, trim_keys=("messages",))


def _format_scratchpad_message_text(
    raw_message: str | None,
    msg_type: str | None,
    raw_annotations: str | None = None,
) -> str:
    plain = extract_plain_text(raw_message)
    if msg_type == "user" and raw_annotations:
        ann_text = _clean_plain_text(format_annotations_for_plain_text(raw_annotations))
        if ann_text:
            plain = f"{ann_text}\n\n{plain}" if plain else ann_text
    elif msg_type != "user":
        plain = format_annotation_markers_for_plain_text(plain)
    return plain


def _build_recent_replies_sql(thread_count: int, *, include_annotations: bool = True) -> str:
    values_sql = ",".join("(?)" for _ in range(thread_count))
    ann_expr = "m.annotations_json" if include_annotations else "NULL AS annotations_json"
    return f"""
        WITH tids(tid) AS (VALUES {values_sql}),
        chosen AS (
            SELECT tids.tid AS thread_id,
                   COALESCE(
                       (
                           SELECT mb.id
                           FROM MESSAGES mb
                           WHERE mb.thread_id IS NOT NULL
                             AND mb.thread_id = tids.tid
                             AND +mb.conversation_id = ?
                             AND mb.type = 'bot'
                           ORDER BY mb.id DESC
                           LIMIT 1
                       ),
                       (
                           SELECT ma.id
                           FROM MESSAGES ma
                           WHERE ma.thread_id IS NOT NULL
                             AND ma.thread_id = tids.tid
                             AND +ma.conversation_id = ?
                           ORDER BY ma.id DESC
                           LIMIT 1
                       )
                   ) AS message_id
            FROM tids
        )
        SELECT chosen.thread_id, m.type, m.message, {ann_expr}
        FROM chosen
        LEFT JOIN MESSAGES m ON m.id = chosen.message_id
    """


async def _lookup_recent_threads(
    conn: aiosqlite.Connection,
    *,
    user_id: int,
    conversation_id: int,
    current_thread_id: int | None,
    limit: int,
) -> dict[str, Any]:
    params: list[Any] = [int(conversation_id), int(user_id)]
    exclude_sql = ""
    if current_thread_id is not None:
        exclude_sql = "AND t.id != ?"
        params.append(int(current_thread_id))
    params.append(limit + 1)

    cursor = await conn.execute(
        f"""
        SELECT t.id, COALESCE(t.thread_number, t.id) AS display_thread_id,
               t.title_preview,
               strftime('%Y-%m-%d %H:%M:%S', t.created_at) AS created_at,
               strftime('%Y-%m-%d %H:%M:%S', t.last_activity) AS last_activity,
               t.extracted_at, t.extracted_to_conversation_id, t.extracted_chat_name,
               target.id AS target_id, target.chat_name AS live_target_name
        FROM SCRATCHPAD_THREADS t
        LEFT JOIN CONVERSATIONS target
          ON target.id = t.extracted_to_conversation_id
         AND target.user_id = t.user_id
        WHERE t.conversation_id = ?
          AND t.user_id = ?
          {exclude_sql}
        ORDER BY t.last_activity DESC, t.id DESC
        LIMIT ?
        """,
        params,
    )
    rows = list(await cursor.fetchall())
    has_more = len(rows) > limit
    rows = rows[:limit]

    active_ids = [int(r["id"]) for r in rows if r["extracted_at"] is None]
    latest_replies: dict[int, str] = {}
    if active_ids:
        include_annotations = await has_annotations_column(conn)
        reply_cursor = await conn.execute(
            _build_recent_replies_sql(len(active_ids), include_annotations=include_annotations),
            (*active_ids, int(conversation_id), int(conversation_id)),
        )
        for reply_row in await reply_cursor.fetchall():
            plain = _format_scratchpad_message_text(
                reply_row["message"],
                reply_row["type"],
                reply_row["annotations_json"],
            )
            preview, _ = _clip_text(plain, MAX_REPLY_PREVIEW_CHARS)
            if preview:
                latest_replies[int(reply_row["thread_id"])] = preview

    threads: list[dict[str, Any]] = []
    for row in rows:
        tid = int(row["id"])
        extracted = row["extracted_at"] is not None
        target_deleted = extracted and row["target_id"] is None
        extracted_name = None
        if extracted:
            extracted_name = (
                row["live_target_name"] if not target_deleted else row["extracted_chat_name"]
            )
        threads.append(
            {
                "thread_id": int(row["display_thread_id"]),
                "title_preview": row["title_preview"],
                "created_at": row["created_at"],
                "last_activity": row["last_activity"],
                "extracted": extracted,
                "extracted_chat_name": extracted_name,
                "extracted_target_deleted": target_deleted,
                "latest_reply_preview": None if extracted else latest_replies.get(tid),
            }
        )

    payload: dict[str, Any] = {
        "ok": True,
        "mode": "recent",
        "threads": threads,
        "has_more": has_more,
        "truncated": False,
    }
    return _enforce_byte_cap(payload, trim_keys=("threads",))


async def _lookup_extracted_title_matches(
    conn: aiosqlite.Connection,
    *,
    user_id: int,
    conversation_id: int,
    current_thread_id: int | None,
    terms: list[str],
) -> list[dict[str, Any]]:
    if not terms:
        return []
    params: list[Any] = [int(conversation_id), int(user_id)]
    exclude_sql = ""
    if current_thread_id is not None:
        exclude_sql = "AND t.id != ?"
        params.append(int(current_thread_id))

    cursor = await conn.execute(
        f"""
        SELECT t.id, COALESCE(t.thread_number, t.id) AS display_thread_id,
               t.title_preview, t.extracted_chat_name,
               target.id AS target_id, target.chat_name AS live_target_name
        FROM SCRATCHPAD_THREADS t
        LEFT JOIN CONVERSATIONS target
          ON target.id = t.extracted_to_conversation_id
         AND target.user_id = t.user_id
        WHERE t.conversation_id = ?
          AND t.user_id = ?
          AND t.extracted_at IS NOT NULL
          {exclude_sql}
        ORDER BY t.last_activity DESC, t.id DESC
        LIMIT 200
        """,
        params,
    )
    matches: list[dict[str, Any]] = []
    for row in await cursor.fetchall():
        target_deleted = row["target_id"] is None
        extracted_name = (
            row["live_target_name"] if not target_deleted else row["extracted_chat_name"]
        )
        haystack = _fold_for_match(
            f"{row['title_preview'] or ''} {extracted_name or ''}"
        )
        if all(term in haystack for term in terms):
            matches.append(
                {
                    "thread_id": int(row["display_thread_id"]),
                    "title_preview": row["title_preview"],
                    "extracted_chat_name": extracted_name,
                    "extracted_target_deleted": target_deleted,
                }
            )
            if len(matches) >= MAX_EXTRACTED_MATCHES:
                break
    return matches


async def _lookup_search(
    conn: aiosqlite.Connection,
    *,
    user_id: int,
    conversation_id: int,
    current_thread_id: int | None,
    query: str,
    limit: int,
) -> dict[str, Any]:
    fts_query = build_fts_query(query)
    terms = _extract_query_terms(query)
    if not fts_query:
        return {
            "ok": True,
            "mode": "search",
            "query": query,
            "threads": [],
            "extracted_matches": [],
            "truncated": False,
        }

    params: dict[str, Any] = {
        "fts_query": fts_query,
        "conversation_id": int(conversation_id),
        "user_id": int(user_id),
        "raw_limit": limit * MAX_MATCHES_PER_THREAD * 4,
    }
    exclude_sql = ""
    if current_thread_id is not None:
        exclude_sql = "AND m.thread_id != :current_thread_id"
        params["current_thread_id"] = int(current_thread_id)

    annotations_select = (
        "m.annotations_json"
        if await has_annotations_column(conn)
        else "NULL AS annotations_json"
    )
    rows: list[Any] = []
    try:
        cursor = await conn.execute(
            f"""
            SELECT
              m.id AS message_id,
              m.thread_id,
              COALESCE(t.thread_number, t.id) AS display_thread_id,
              m.type,
              m.message,
              {annotations_select},
              strftime('%Y-%m-%d %H:%M:%S', m.date) AS date,
              t.title_preview,
              strftime('%Y-%m-%d %H:%M:%S', t.created_at) AS created_at,
              strftime('%Y-%m-%d %H:%M:%S', t.last_activity) AS last_activity,
              bm25(MESSAGES_FTS) AS rank
            FROM MESSAGES_FTS f
            JOIN MESSAGES m ON m.id = f.rowid
            JOIN CONVERSATIONS c ON c.id = m.conversation_id
            JOIN SCRATCHPAD_THREADS t
              ON t.id = m.thread_id
             AND t.conversation_id = m.conversation_id
             AND t.user_id = c.user_id
            WHERE MESSAGES_FTS MATCH :fts_query
              AND m.conversation_id = :conversation_id
              AND c.user_id = :user_id
              AND COALESCE(c.is_scratchpad, 0) = 1
              AND m.thread_id IS NOT NULL
              AND t.extracted_at IS NULL
              {exclude_sql}
            ORDER BY rank ASC, m.id DESC
            LIMIT :raw_limit
            """,
            params,
        )
        rows = list(await cursor.fetchall())
    except sqlite3.OperationalError:
        rows = []

    grouped: dict[int, dict[str, Any]] = {}
    ordered_threads: list[dict[str, Any]] = []
    truncated = False

    for row in rows:
        tid = int(row["thread_id"])
        entry = grouped.get(tid)
        if entry is None:
            if len(ordered_threads) >= limit:
                truncated = True
                continue
            entry = {
                "thread_id": int(row["display_thread_id"]),
                "title_preview": row["title_preview"],
                "created_at": row["created_at"],
                "last_activity": row["last_activity"],
                "matches": [],
            }
            grouped[tid] = entry
            ordered_threads.append(entry)

        if len(entry["matches"]) >= MAX_MATCHES_PER_THREAD:
            truncated = True
            continue

        plain = _format_scratchpad_message_text(
            row["message"],
            row["type"],
            row["annotations_json"],
        )
        excerpt, was_clipped = _build_excerpt(plain, terms, MAX_SNIPPET_CHARS)
        truncated = truncated or was_clipped
        entry["matches"].append(
            {
                "role": "user" if row["type"] == "user" else "assistant",
                "date": row["date"],
                "excerpt": excerpt,
            }
        )

    extracted_matches = await _lookup_extracted_title_matches(
        conn,
        user_id=user_id,
        conversation_id=conversation_id,
        current_thread_id=current_thread_id,
        terms=terms,
    )

    payload: dict[str, Any] = {
        "ok": True,
        "mode": "search",
        "query": query,
        "threads": ordered_threads,
        "extracted_matches": extracted_matches,
        "truncated": truncated,
    }
    return _enforce_byte_cap(payload, trim_keys=("extracted_matches", "threads"))


async def lookup_scratchpad_history(
    conn: aiosqlite.Connection,
    *,
    user_id: int,
    conversation_id: int,
    current_thread_id: int | None = None,
    query: str | None = None,
    thread_id: Any = None,
    limit: Any = None,
) -> dict[str, Any]:
    """Run a strictly scratchpad-scoped history lookup for ``user_id``."""
    conn.row_factory = aiosqlite.Row
    if not await _verify_scratchpad_owner(
        conn, conversation_id=conversation_id, user_id=user_id
    ):
        return {"ok": False, "error": "scratchpad_unavailable"}

    parsed_thread_id, thread_id_valid = _parse_thread_id(thread_id)
    if not thread_id_valid:
        return {"ok": False, "mode": "thread", "error": "invalid_thread_id"}

    if parsed_thread_id is not None:
        return await _lookup_thread_detail(
            conn,
            user_id=user_id,
            conversation_id=conversation_id,
            thread_id=parsed_thread_id,
            current_thread_id=current_thread_id,
        )

    clamped_limit = _clamp_limit(limit)
    cleaned_query = query.strip()[:MAX_QUERY_CHARS] if isinstance(query, str) else ""
    if cleaned_query:
        return await _lookup_search(
            conn,
            user_id=user_id,
            conversation_id=conversation_id,
            current_thread_id=current_thread_id,
            query=cleaned_query,
            limit=clamped_limit,
        )

    return await _lookup_recent_threads(
        conn,
        user_id=user_id,
        conversation_id=conversation_id,
        current_thread_id=current_thread_id,
        limit=clamped_limit,
    )
