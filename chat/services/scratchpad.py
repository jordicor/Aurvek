"""Scratchpad chat domain: one persistent quick-question conversation per user.

The scratchpad is a normal CONVERSATIONS row flagged ``is_scratchpad = 1``. It
is never incognito and never hidden from history; listing surfaces filter it
explicitly. Its messages are grouped into one-level SCRATCHPAD_THREADS and the
feed is paginated by whole threads, never by individual messages.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import sqlite3
import unicodedata
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

import aiosqlite
import orjson

import common
import database
from chat.services.annotations import (
    extract_annotation_preview_text,
    has_annotations_column,
    remap_annotations_source_ids,
)
from chat.services.conversations import create_conversation_core, load_conversation_payload
from chat.services.locks import conversation_write_lock
from chat.services.privacy import delete_message_rows, ensure_conversation_privacy_schema
from file_storage import (
    clone_attachments_for_branch,
    ensure_file_storage_schema,
    prune_unreferenced_blobs,
)
from integrations.messaging_voice_notes.service import (
    clone_message_channel_provenance_for_branch,
)
from ai_runtime.provider_health import provider_from_machine, touch_provider_activity
from llm_catalog import get_selector_llms, normalize_runtime_capability
from log_config import logger
from prompt_access import get_user_accessible_prompts
from prompts import can_user_access_prompt
from storage_quota import StorageQuotaExceededError, ensure_known_growth_fits


SCRATCHPAD_CHAT_NAME = "Scratchpad"
THREAD_SORT_RECENT_ACTIVITY = "recent_activity"
THREAD_SORT_CHRONOLOGICAL = "chronological"
THREAD_SORT_COLUMNS = {
    THREAD_SORT_RECENT_ACTIVITY: "last_activity",
    THREAD_SORT_CHRONOLOGICAL: "created_at",
}
TITLE_PREVIEW_MAX_CHARS = 120
SCRATCHPAD_UNAVAILABLE_CODE = "scratchpad_operation_unavailable"

_THREADS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS SCRATCHPAD_THREADS (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL
        REFERENCES CONVERSATIONS(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL
        REFERENCES USERS(id) ON DELETE CASCADE,
    title_preview TEXT,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_activity TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    extracted_to_conversation_id INTEGER DEFAULT NULL
        REFERENCES CONVERSATIONS(id) ON DELETE SET NULL,
    extracted_at TIMESTAMP DEFAULT NULL,
    extracted_chat_name TEXT DEFAULT NULL,
    thread_number INTEGER DEFAULT NULL,
    prompt_id INTEGER DEFAULT NULL
        REFERENCES PROMPTS(id) ON DELETE SET NULL
)
"""

_THREAD_INDEX_STATEMENTS = (
    """
    CREATE INDEX IF NOT EXISTS idx_scratchpad_threads_activity
    ON SCRATCHPAD_THREADS(conversation_id, last_activity DESC, id DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_scratchpad_threads_created
    ON SCRATCHPAD_THREADS(conversation_id, created_at DESC, id DESC)
    """,
    # Child-key index for the ON DELETE SET NULL action when a target is deleted.
    """
    CREATE INDEX IF NOT EXISTS idx_scratchpad_threads_extracted_to
    ON SCRATCHPAD_THREADS(extracted_to_conversation_id)
    WHERE extracted_to_conversation_id IS NOT NULL
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_scratchpad_threads_number
    ON SCRATCHPAD_THREADS(conversation_id, thread_number)
    WHERE thread_number IS NOT NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_scratchpad_threads_prompt
    ON SCRATCHPAD_THREADS(prompt_id)
    WHERE prompt_id IS NOT NULL
    """,
)

_TAG_PATTERN = re.compile(r"<[^>]+>")
_WHITESPACE_PATTERN = re.compile(r"\s+")


class ScratchpadError(Exception):
    """Domain failure with a stable protocol code and HTTP status."""

    def __init__(self, code: str, status_code: int, extra: dict[str, Any] | None = None):
        super().__init__(code)
        self.code = code
        self.status_code = status_code
        self.extra = dict(extra) if extra else {}


async def _columns(conn: aiosqlite.Connection, table_name: str) -> set[str]:
    cursor = await conn.execute(f"PRAGMA table_info({table_name})")
    return {str(row[1]) for row in await cursor.fetchall()}


async def ensure_scratchpad_schema_on_connection(conn: aiosqlite.Connection) -> None:
    """Add scratchpad schema idempotently without committing.

    Invoked from the conversation privacy schema guard so every caller that
    already prepares conversation flags also gets ``is_scratchpad``, threads,
    and ``MESSAGES.thread_id`` under the same once-per-database guard.
    """
    if "is_scratchpad" not in await _columns(conn, "CONVERSATIONS"):
        await conn.execute(
            "ALTER TABLE CONVERSATIONS ADD COLUMN is_scratchpad "
            "INTEGER NOT NULL DEFAULT 0 CHECK(is_scratchpad IN (0, 1))"
        )
    await conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_conversations_single_scratchpad
        ON CONVERSATIONS(user_id) WHERE is_scratchpad = 1
        """
    )
    await conn.execute(_THREADS_TABLE_SQL)
    thread_cols = await _columns(conn, "SCRATCHPAD_THREADS")
    if "thread_number" not in thread_cols:
        await conn.execute(
            "ALTER TABLE SCRATCHPAD_THREADS ADD COLUMN thread_number INTEGER DEFAULT NULL"
        )
    if "prompt_id" not in thread_cols:
        await conn.execute(
            "ALTER TABLE SCRATCHPAD_THREADS ADD COLUMN prompt_id INTEGER DEFAULT NULL "
            "REFERENCES PROMPTS(id) ON DELETE SET NULL"
        )
        if "role_id" in await _columns(conn, "CONVERSATIONS"):
            await conn.execute(
                """
                UPDATE SCRATCHPAD_THREADS
                SET prompt_id = (
                    SELECT c.role_id
                    FROM CONVERSATIONS c
                    WHERE c.id = SCRATCHPAD_THREADS.conversation_id
                )
                WHERE prompt_id IS NULL
                """
            )
    missing_cursor = await conn.execute(
        "SELECT id, conversation_id FROM SCRATCHPAD_THREADS "
        "WHERE thread_number IS NULL ORDER BY conversation_id ASC, id ASC"
    )
    missing_rows = await missing_cursor.fetchall()
    if missing_rows:
        max_cursor = await conn.execute(
            "SELECT conversation_id, COALESCE(MAX(thread_number), 0) "
            "FROM SCRATCHPAD_THREADS GROUP BY conversation_id"
        )
        max_by_conv = {
            int(row[0]): int(row[1]) for row in await max_cursor.fetchall()
        }
        updates = []
        for row in missing_rows:
            cid = int(row[1])
            next_num = max_by_conv.get(cid, 0) + 1
            max_by_conv[cid] = next_num
            updates.append((next_num, int(row[0])))
        await conn.executemany(
            "UPDATE SCRATCHPAD_THREADS SET thread_number = ? WHERE id = ?",
            updates,
        )
    for statement in _THREAD_INDEX_STATEMENTS:
        await conn.execute(statement)

    message_columns = await _columns(conn, "MESSAGES")
    if not message_columns:
        # Lightweight fixtures without MESSAGES cannot hold thread messages.
        return
    if "thread_id" not in message_columns:
        await conn.execute(
            "ALTER TABLE MESSAGES ADD COLUMN thread_id INTEGER DEFAULT NULL "
            "REFERENCES SCRATCHPAD_THREADS(id) ON DELETE SET NULL"
        )
    # Partial: only scratchpad messages carry a thread. thread_id leads so the
    # index serves per-thread reads and the FK action when a thread is deleted.
    await conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_messages_thread
        ON MESSAGES(thread_id, id) WHERE thread_id IS NOT NULL
        """
    )


async def scratchpad_column_exists(conn: aiosqlite.Connection) -> bool:
    """Return whether CONVERSATIONS can mark scratchpads (accepts a connection or cursor).

    Without the column no scratchpad can exist, so integrations that run on
    lightweight schemas can skip scratchpad filters entirely.
    """
    return "is_scratchpad" in await _columns(conn, "CONVERSATIONS")


async def is_scratchpad_conversation(conn: aiosqlite.Connection, conversation_id: int) -> bool:
    """Return whether a conversation is a scratchpad (accepts a connection or cursor)."""
    if not await scratchpad_column_exists(conn):
        return False
    cursor = await conn.execute(
        "SELECT COALESCE(is_scratchpad, 0) FROM CONVERSATIONS WHERE id = ?",
        (int(conversation_id),),
    )
    row = await cursor.fetchone()
    return bool(row and row[0])


async def get_scratchpad_conversation_id(conn: aiosqlite.Connection, user_id: int) -> int | None:
    cursor = await conn.execute(
        "SELECT id FROM CONVERSATIONS WHERE user_id = ? AND is_scratchpad = 1",
        (int(user_id),),
    )
    row = await cursor.fetchone()
    return int(row[0]) if row else None


async def get_scratchpad_conversation(user_id: int) -> dict[str, Any] | None:
    """Return the user's scratchpad metadata without creating it."""
    await ensure_conversation_privacy_schema()
    async with database.get_db_connection(readonly=True) as conn:
        cursor = await conn.execute(
            """
            SELECT c.id, c.chat_name, c.start_date, c.last_activity, c.llm_id, c.role_id,
                   (SELECT COUNT(*) FROM SCRATCHPAD_THREADS t
                    WHERE t.conversation_id = c.id) AS thread_count
            FROM CONVERSATIONS c
            WHERE c.user_id = ? AND c.is_scratchpad = 1
            """,
            (int(user_id),),
        )
        row = await cursor.fetchone()
    if row is None:
        return None
    return {
        "id": int(row[0]),
        "chat_name": row[1],
        "start_date": row[2],
        "last_activity": row[3],
        "llm_id": row[4],
        "prompt_id": row[5],
        "thread_count": int(row[6] or 0),
    }


async def _create_scratchpad_row(conn, current_user, llm_id: int | None) -> int:
    """Insert the conversation row with a usable chat model (inside the caller's TX).

    An explicit ``llm_id`` is honored or rejected. Otherwise the user's default
    model is tried first and then each selectable web chat model. The default
    prompt is kept unless it forces an unusable model or enables GranSabio.
    Validation in ``create_conversation_core`` runs before its INSERT, so a
    failed attempt writes nothing.
    """
    user_id = int(current_user.id)
    cursor = await conn.cursor()

    if llm_id is not None:
        llm_check = await conn.execute(
            "SELECT machine FROM LLM WHERE id = ?", (int(llm_id),)
        )
        llm_row = await llm_check.fetchone()
        if llm_row and llm_row[0] == "GranSabio":
            raise ScratchpadError("model_unavailable", 409)

    allow_default_prompt = True
    if "gransabio_enabled" in await _columns(conn, "PROMPTS"):
        prompt_check = await conn.execute(
            """
            SELECT COALESCE(p.gransabio_enabled, 0)
            FROM USER_DETAILS ud
            JOIN PROMPTS p ON p.id = ud.current_prompt_id
            WHERE ud.user_id = ?
            """,
            (user_id,),
        )
        prompt_row = await prompt_check.fetchone()
        if prompt_row and bool(prompt_row[0]):
            allow_default_prompt = False

    candidates: list[int | None] = []
    if llm_id is not None:
        candidates.append(llm_id)
    else:
        default_llm_check = await conn.execute(
            """
            SELECT l.machine
            FROM USER_DETAILS ud
            LEFT JOIN LLM l ON l.id = ud.llm_id
            WHERE ud.user_id = ?
            """,
            (user_id,),
        )
        default_llm_row = await default_llm_check.fetchone()
        if default_llm_row is None or default_llm_row[0] != "GranSabio":
            candidates.append(None)
        candidates += [int(row["id"]) for row in await get_selector_llms(conn)]

    prompt_modes = (True, False) if allow_default_prompt else (False,)
    first_error: ValueError | None = None
    for candidate in candidates:
        for inherit_default_prompt in prompt_modes:
            try:
                return await create_conversation_core(
                    user_id,
                    cursor,
                    current_user,
                    llm_id=candidate,
                    inherit_default_prompt=inherit_default_prompt,
                )
            except ValueError as exc:
                first_error = first_error or exc
    details = await conn.execute("SELECT 1 FROM USER_DETAILS WHERE user_id = ?", (user_id,))
    if await details.fetchone() is None:
        raise first_error
    raise ScratchpadError("model_unavailable", 409)


async def ensure_scratchpad_conversation(
    current_user, *, llm_id: int | None = None
) -> tuple[int, bool]:
    """Return ``(conversation_id, created)``, creating the scratchpad at most once.

    Creation runs under BEGIN IMMEDIATE and the partial unique index backs it,
    so concurrent requests converge on the single row instead of failing.
    ``llm_id`` only applies when the scratchpad is created.
    """
    user_id = int(current_user.id)
    async with database.get_db_connection() as conn:
        await ensure_conversation_privacy_schema(conn)
        existing_id = await get_scratchpad_conversation_id(conn, user_id)
        if existing_id is not None:
            return existing_id, False

        await conn.execute("BEGIN IMMEDIATE")
        try:
            existing_id = await get_scratchpad_conversation_id(conn, user_id)
            if existing_id is not None:
                await conn.rollback()
                return existing_id, False

            conversation_id = await _create_scratchpad_row(conn, current_user, llm_id)
            await conn.execute(
                """
                UPDATE CONVERSATIONS
                SET is_scratchpad = 1,
                    chat_name = ?,
                    folder_id = NULL,
                    is_incognito = 0,
                    hidden_from_history = 0,
                    purge_on_close = 0
                WHERE id = ? AND user_id = ?
                """,
                (SCRATCHPAD_CHAT_NAME, conversation_id, user_id),
            )
            await conn.commit()
            return int(conversation_id), True
        except sqlite3.IntegrityError:
            # Another writer created it between our check and the update.
            await conn.rollback()
            existing_id = await get_scratchpad_conversation_id(conn, user_id)
            if existing_id is None:
                raise
            return existing_id, False
        except BaseException:
            await conn.rollback()
            raise


def _sanitize_single_line_text(value: str | None, *, max_chars: int | None = None) -> str:
    if not value:
        return ""
    cleaned = "".join(
        " " if unicodedata.category(ch) in ("Cc", "Cf") else ch for ch in value
    )
    cleaned = _WHITESPACE_PATTERN.sub(" ", cleaned).strip()
    if max_chars is not None:
        cleaned = cleaned[:max_chars].strip()
    return cleaned


def build_thread_title_preview(
    message: str | None,
    *,
    annotations_json: str | None = None,
) -> str | None:
    """Return a short, single-line preview of a root question.

    Accepts plain text or the stored multimodal JSON list
    (``[{"type": "text", "text": ...}, {"type": "image_url", ...}]``), falling
    back to the first user annotation comment or selected text when no message
    body text is present.
    """
    text = ""
    if message:
        text = message
        try:
            parsed = orjson.loads(message)
        except orjson.JSONDecodeError:
            parsed = None
        if isinstance(parsed, list):
            text = " ".join(
                str(part.get("text") or "")
                for part in parsed
                if isinstance(part, dict) and part.get("type") == "text"
            )
        text = _sanitize_single_line_text(_TAG_PATTERN.sub(" ", text))
    if not text and annotations_json:
        preview = extract_annotation_preview_text(annotations_json, TITLE_PREVIEW_MAX_CHARS)
        text = _sanitize_single_line_text(_TAG_PATTERN.sub(" ", preview))
    if not text:
        return None
    if len(text) > TITLE_PREVIEW_MAX_CHARS:
        text = text[: TITLE_PREVIEW_MAX_CHARS - 3].rstrip() + "..."
    return text


async def validate_scratchpad_thread(
    conn: aiosqlite.Connection,
    *,
    thread_id: int,
    conversation_id: int,
    user_id: int,
) -> dict[str, Any]:
    """Return an active thread owned by this scratchpad and user.

    Raises ``ScratchpadError`` 404 when missing or foreign, 409 when extracted.
    """
    cursor = await conn.execute(
        """
        SELECT t.id, t.conversation_id, t.user_id, t.title_preview,
               t.created_at, t.last_activity, t.extracted_at,
               t.extracted_to_conversation_id, t.thread_number, t.prompt_id
        FROM SCRATCHPAD_THREADS t
        JOIN CONVERSATIONS c ON c.id = t.conversation_id
        WHERE t.id = ? AND t.conversation_id = ? AND t.user_id = ?
          AND c.user_id = t.user_id AND c.is_scratchpad = 1
        """,
        (int(thread_id), int(conversation_id), int(user_id)),
    )
    row = await cursor.fetchone()
    if row is None:
        raise ScratchpadError("scratchpad_thread_not_found", 404)
    if row[6] is not None:
        raise ScratchpadError("scratchpad_thread_extracted", 409)
    return {
        "id": int(row[0]),
        "thread_number": int(row[8]) if row[8] is not None else int(row[0]),
        "prompt_id": int(row[9]) if row[9] is not None else None,
        "conversation_id": int(row[1]),
        "user_id": int(row[2]),
        "title_preview": row[3],
        "created_at": row[4],
        "last_activity": row[5],
    }


_THREAD_SELECT = """
    SELECT t.id, t.title_preview, t.created_at, t.last_activity,
           t.extracted_at, t.extracted_to_conversation_id,
           t.extracted_chat_name, target.id AS target_id,
           target.chat_name AS target_chat_name, t.thread_number,
           t.prompt_id, tp.name AS prompt_name
    FROM SCRATCHPAD_THREADS t
    LEFT JOIN CONVERSATIONS target
      ON target.id = t.extracted_to_conversation_id
     AND target.user_id = t.user_id
    LEFT JOIN PROMPTS tp
      ON tp.id = t.prompt_id
"""


def _thread_payload(row) -> dict[str, Any]:
    extracted = row[4] is not None
    target_alive = row[7] is not None
    return {
        "id": int(row[0]),
        "thread_number": int(row[9]) if row[9] is not None else int(row[0]),
        "prompt_id": int(row[10]) if row[10] is not None else None,
        "prompt_name": row[11],
        "title_preview": row[1],
        "created_at": row[2],
        "last_activity": row[3],
        "extracted": extracted,
        "extracted_at": row[4],
        "extracted_to_conversation_id": int(row[7]) if target_alive else None,
        "extracted_chat_name": (row[8] or row[6]) if target_alive else row[6],
        "extracted_target_deleted": extracted and not target_alive,
        "messages": [],
    }


async def _resolve_jump_thread(
    conn: aiosqlite.Connection,
    *,
    conversation_id: int,
    around_message_id: int | None,
    thread_id: int | None,
) -> int:
    if around_message_id is not None:
        cursor = await conn.execute(
            "SELECT thread_id FROM MESSAGES WHERE id = ? AND conversation_id = ?",
            (int(around_message_id), int(conversation_id)),
        )
        row = await cursor.fetchone()
        if row is None or row[0] is None:
            raise ScratchpadError("scratchpad_thread_not_found", 404)
        return int(row[0])
    return int(thread_id)


async def load_scratchpad_thread_page(
    conn: aiosqlite.Connection,
    *,
    conversation_id: int,
    sort: str = THREAD_SORT_RECENT_ACTIVITY,
    limit: int = 20,
    before_sort_ts: str | None = None,
    before_thread_id: int | None = None,
    around_message_id: int | None = None,
    thread_id: int | None = None,
) -> dict[str, Any]:
    """Load one page of whole threads in feed order (oldest first).

    Default mode walks backwards from the newest thread by the sort key
    (``last_activity`` or ``created_at``) with ``id`` as a stable tie-breaker.
    ``next_cursor`` loads the next older page. Jump mode (``around_message_id``
    or ``thread_id``) returns the target thread followed by newer threads and
    reports ``has_newer`` so the client can offer a return to the latest page.
    Message rows are raw; the caller renders them.
    """
    column = THREAD_SORT_COLUMNS.get(sort)
    if column is None:
        raise ScratchpadError("invalid_request", 400)
    if (before_sort_ts is None) != (before_thread_id is None):
        raise ScratchpadError("pagination_invalid", 400)
    jump = around_message_id is not None or thread_id is not None
    if jump and (before_thread_id is not None or (around_message_id is not None and thread_id is not None)):
        raise ScratchpadError("pagination_invalid", 400)

    result: dict[str, Any] = {"sort": sort}
    if jump:
        target_id = await _resolve_jump_thread(
            conn,
            conversation_id=conversation_id,
            around_message_id=around_message_id,
            thread_id=thread_id,
        )
        cursor = await conn.execute(
            f"SELECT {column} FROM SCRATCHPAD_THREADS WHERE id = ? AND conversation_id = ?",
            (target_id, conversation_id),
        )
        target_row = await cursor.fetchone()
        if target_row is None:
            raise ScratchpadError("scratchpad_thread_not_found", 404)
        target_key = target_row[0]
        cursor = await conn.execute(
            f"""
            {_THREAD_SELECT}
            WHERE t.conversation_id = ?
              AND (t.{column} > ? OR (t.{column} = ? AND t.id >= ?))
            ORDER BY t.{column} ASC, t.id ASC
            LIMIT ?
            """,
            (conversation_id, target_key, target_key, target_id, limit + 1),
        )
        rows = list(await cursor.fetchall())
        result["has_newer"] = len(rows) > limit
        rows = rows[:limit]
        cursor = await conn.execute(
            f"""
            SELECT 1 FROM SCRATCHPAD_THREADS t
            WHERE t.conversation_id = ?
              AND (t.{column} < ? OR (t.{column} = ? AND t.id < ?))
            LIMIT 1
            """,
            (conversation_id, target_key, target_key, target_id),
        )
        has_more = await cursor.fetchone() is not None
        result["target_thread_id"] = target_id
    else:
        params: list[Any] = [conversation_id]
        keyset = ""
        if before_thread_id is not None:
            keyset = f" AND (t.{column} < ? OR (t.{column} = ? AND t.id < ?))"
            params.extend([before_sort_ts, before_sort_ts, int(before_thread_id)])
        params.append(limit + 1)
        cursor = await conn.execute(
            f"""
            {_THREAD_SELECT}
            WHERE t.conversation_id = ?{keyset}
            ORDER BY t.{column} DESC, t.id DESC
            LIMIT ?
            """,
            params,
        )
        rows = list(await cursor.fetchall())
        has_more = len(rows) > limit
        rows = rows[:limit]
        rows.reverse()

    threads = [_thread_payload(row) for row in rows]
    oldest = threads[0] if threads else None
    sort_field = "last_activity" if column == "last_activity" else "created_at"
    result["threads"] = threads
    result["has_more"] = has_more
    result["next_cursor"] = (
        {"before_sort_ts": oldest[sort_field], "before_thread_id": oldest["id"]}
        if has_more and oldest is not None
        else None
    )
    result["message_rows"] = await _load_thread_message_rows(
        conn, conversation_id=conversation_id, thread_ids=[t["id"] for t in threads]
    )
    return result


async def _load_thread_message_rows(
    conn: aiosqlite.Connection,
    *,
    conversation_id: int,
    thread_ids: list[int],
) -> list[Any]:
    if not thread_ids:
        return []
    placeholders = ",".join("?" for _ in thread_ids)
    annotations_select = (
        "m.annotations_json"
        if await has_annotations_column(conn)
        else "NULL AS annotations_json"
    )
    cursor = await conn.execute(
        f"""
        SELECT m.id AS message_id, m.conversation_id, m.user_id, u.username,
               m.message, m.type, strftime('%Y-%m-%d %H:%M:%S', m.date) AS date_utc,
               m.is_bookmarked, m.llm_id, l.machine AS llm_machine, l.model AS llm_model,
               m.citations_json, m.thread_id, {annotations_select}
        FROM MESSAGES m
        LEFT JOIN USERS u ON m.user_id = u.id
        LEFT JOIN LLM l ON m.llm_id = l.id
        WHERE m.conversation_id = ? AND m.thread_id IN ({placeholders})
        ORDER BY m.thread_id ASC, m.id ASC
        """,
        (conversation_id, *thread_ids),
    )
    return list(await cursor.fetchall())


async def _table_exists(conn: aiosqlite.Connection, table_name: str) -> bool:
    cursor = await conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    )
    return await cursor.fetchone() is not None


def _conversation_files_location(username: str, conversation_id: int) -> tuple[str, str, Path]:
    """Return ``(user_prefix, path_segment, disk_dir)`` for a conversation."""
    hash_prefix1, hash_prefix2, user_hash = common.generate_user_hash(username)
    conv_str = f"{int(conversation_id):07d}"
    user_prefix = f"{hash_prefix1}/{hash_prefix2}/{user_hash}"
    path_segment = f"files/{conv_str[:3]}/{conv_str[3:]}"
    disk_dir = (
        Path(common.users_directory)
        / hash_prefix1
        / hash_prefix2
        / user_hash
        / "files"
        / conv_str[:3]
        / conv_str[3:]
    )
    return user_prefix, path_segment, disk_dir


def _normalize_media_subpath(raw_subpath: str) -> str | None:
    cleaned = unquote(raw_subpath).replace("\\", "/").strip("/")
    if not cleaned or "\x00" in cleaned:
        return None
    parts = [p for p in cleaned.split("/") if p]
    if not parts or any(part in (".", "..") or ":" in part for part in parts):
        return None
    return "/".join(parts)


_COMPANION_IMAGE_RE = re.compile(
    r"^(img/[^/]+/[0-9a-f]{40})_(256|fullsize)(\.[a-z0-9]+)$",
    re.IGNORECASE,
)


def _companion_image_subpath(subpath: str) -> str | None:
    """Return the paired ``_256`` / ``_fullsize`` image subpath written by ``save_image_locally``."""
    match = _COMPANION_IMAGE_RE.match(subpath)
    if not match:
        return None
    prefix, variant, ext = match.groups()
    other = "fullsize" if variant.lower() == "256" else "256"
    return f"{prefix}_{other}{ext}"


def _extract_thread_disk_subpaths(
    messages: list[str],
    *,
    path_segment: str,
    src_dir: Path,
) -> tuple[list[str], list[str]]:
    """Find safe relative subpaths under ``path_segment/`` referenced by ``messages``.

    Includes paired ``save_image_locally`` companion files (``_256.<ext>`` /
    ``_fullsize.<ext>``) so callers like QR codes and static maps that embed only
    one variant never strand the companion file or its quota row.
    Returns ``(all_safe_subpaths, existing_file_subpaths)`` sorted deterministically.
    Path traversal attempts, absolute paths, and symlinks escaping ``src_dir`` are rejected.
    """
    pattern = re.compile(re.escape(path_segment) + r"/([^\"'\s()<>\\?#]+)")
    src_root = src_dir.resolve()
    safe_subpaths: set[str] = set()
    for raw_message in messages:
        if not raw_message or path_segment not in raw_message:
            continue
        for match in pattern.finditer(raw_message):
            normalized = _normalize_media_subpath(match.group(1))
            if not normalized:
                continue
            candidate = (src_root / normalized).resolve()
            if not candidate.is_relative_to(src_root) or candidate == src_root:
                continue
            safe_subpaths.add(normalized)
            companion = _companion_image_subpath(normalized)
            if companion:
                companion_candidate = (src_root / companion).resolve()
                if companion_candidate.is_relative_to(src_root) and companion_candidate != src_root:
                    safe_subpaths.add(companion)

    all_sorted = sorted(safe_subpaths)
    existing: list[str] = []
    if src_dir.exists():
        for subpath in all_sorted:
            raw_path = src_dir / subpath
            # Reject symlinks inside src_dir that point outside src_root.
            try:
                resolved = raw_path.resolve(strict=True)
            except OSError:
                continue
            if resolved.is_relative_to(src_root) and resolved.is_file():
                existing.append(subpath)
    return all_sorted, existing


def _rewrite_thread_disk_paths(
    raw_message: str,
    *,
    old_path_segment: str,
    new_path_segment: str,
    allowed_subpaths: set[str],
) -> str:
    """Rewrite only explicitly copied ``old_path_segment/<subpath>`` URLs."""
    if not raw_message or not allowed_subpaths or old_path_segment not in raw_message:
        return raw_message
    pattern = re.compile(re.escape(old_path_segment) + r"/([^\"'\s()<>\\?#]+)")

    def _replace(match: re.Match[str]) -> str:
        normalized = _normalize_media_subpath(match.group(1))
        if normalized in allowed_subpaths:
            return f"{new_path_segment}/{match.group(1)}"
        return match.group(0)

    return pattern.sub(_replace, raw_message)


async def _surviving_scratchpad_references_subpath(
    conn: aiosqlite.Connection,
    *,
    conversation_id: int,
    excluded_thread_id: int,
    path_segment: str,
    subpath: str,
) -> bool:
    candidates = [subpath]
    companion = _companion_image_subpath(subpath)
    if companion:
        candidates.append(companion)
    needles: list[str] = []
    for candidate in candidates:
        for variant in (candidate, quote(candidate, safe="/")):
            needle = f"{path_segment}/{variant}"
            if needle not in needles:
                needles.append(needle)
    match_clause = " OR ".join("instr(message, ?) > 0" for _ in needles)
    cursor = await conn.execute(
        f"""
        SELECT 1
        FROM MESSAGES
        WHERE conversation_id = ?
          AND COALESCE(thread_id, -1) != ?
          AND ({match_clause})
        LIMIT 1
        """,
        (int(conversation_id), int(excluded_thread_id), *needles),
    )
    return (await cursor.fetchone()) is not None


def _copy_selected_files(src_dir: Path, dst_dir: Path, subpaths: list[str]) -> None:
    """Copy ONLY the explicitly enumerated relative files from ``src_dir`` to ``dst_dir``."""
    src_root = src_dir.resolve()
    dst_root = dst_dir.resolve()
    for subpath in subpaths:
        src_file = (src_root / subpath).resolve(strict=True)
        if not src_file.is_relative_to(src_root) or not src_file.is_file():
            raise ValueError(f"Unsafe source media path: {subpath}")
        dst_file = (dst_root / subpath).resolve()
        if not dst_file.is_relative_to(dst_root):
            raise ValueError(f"Unsafe destination media path: {subpath}")
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, dst_file)


def _remove_files_best_effort(paths: list[Path]) -> None:
    for path in paths:
        try:
            if path.is_file():
                path.unlink()
        except OSError as exc:
            logger.warning("Failed to remove scratchpad media file %s: %s", path, exc)


async def _check_gptsub_allowed(current_user, *, model: str | None) -> bool:
    try:
        from subscription_auth import gptsub_allowed
    except ImportError:
        return False
    return bool(await gptsub_allowed(current_user, model=model))


async def _parse_allowed_llms(raw_value: Any) -> list[int] | None:
    if not raw_value:
        return None
    try:
        parsed = orjson.loads(raw_value) if isinstance(raw_value, (str, bytes)) else raw_value
    except orjson.JSONDecodeError:
        return None
    if not isinstance(parsed, list):
        return None
    ids: list[int] = []
    for item in parsed:
        try:
            val = int(item)
        except (TypeError, ValueError):
            continue
        if val > 0 and val not in ids:
            ids.append(val)
    return ids or None


async def list_scratchpad_prompts(conn: aiosqlite.Connection, current_user) -> list[dict[str, Any]]:
    """Return prompts accessible to ``current_user`` that are compatible with Scratchpad.

    Excludes GranSabio-enabled prompts because Scratchpad blocks GranSabio.
    """
    user_id = int(current_user.id)
    if not await _table_exists(conn, "PROMPTS") or not await _table_exists(conn, "USER_DETAILS"):
        return []
    ud_cols = await _columns(conn, "USER_DETAILS")
    all_access = False
    public_access = False
    category_access = None
    select_parts = []
    if "all_prompts_access" in ud_cols:
        select_parts.append("COALESCE(all_prompts_access, 0)")
    else:
        select_parts.append("0")
    if "public_prompts_access" in ud_cols:
        select_parts.append("COALESCE(public_prompts_access, 0)")
    else:
        select_parts.append("0")
    if "category_access" in ud_cols:
        select_parts.append("category_access")
    else:
        select_parts.append("NULL")
    ud_cur = await conn.execute(
        f"SELECT {', '.join(select_parts)} FROM USER_DETAILS WHERE user_id = ?",
        (user_id,),
    )
    ud_row = await ud_cur.fetchone()
    if ud_row is not None:
        all_access = bool(ud_row[0])
        public_access = bool(ud_row[1])
        category_access = ud_row[2]

    cursor = await conn.cursor()
    accessible = await get_user_accessible_prompts(
        current_user,
        cursor,
        all_prompts_access=all_access,
        public_prompts_access=public_access,
        category_access=category_access,
    )
    if not accessible:
        return []

    prompt_ids = [int(p["id"]) for p in accessible]
    prompt_cols = await _columns(conn, "PROMPTS")
    gransabio_expr = "COALESCE(gransabio_enabled, 0)" if "gransabio_enabled" in prompt_cols else "0"
    forced_expr = "forced_llm_id" if "forced_llm_id" in prompt_cols else "NULL"
    allowed_expr = "allowed_llms" if "allowed_llms" in prompt_cols else "NULL"
    hide_expr = "COALESCE(hide_llm_name, 0)" if "hide_llm_name" in prompt_cols else "0"
    paid_expr = "COALESCE(is_paid, 0)" if "is_paid" in prompt_cols else "0"
    disable_ws_expr = "COALESCE(disable_web_search, 0)" if "disable_web_search" in prompt_cols else "0"
    force_ws_expr = "COALESCE(force_web_search, 0)" if "force_web_search" in prompt_cols else "0"

    placeholders = ",".join("?" for _ in prompt_ids)
    meta_cur = await conn.execute(
        f"""
        SELECT id, {gransabio_expr}, {forced_expr}, {allowed_expr},
               {hide_expr}, {paid_expr}, {disable_ws_expr}, {force_ws_expr}
        FROM PROMPTS
        WHERE id IN ({placeholders})
        """,
        prompt_ids,
    )
    meta_by_id: dict[int, tuple[Any, ...]] = {
        int(row[0]): tuple(row) for row in await meta_cur.fetchall()
    }

    result: list[dict[str, Any]] = []
    for item in accessible:
        pid = int(item["id"])
        meta = meta_by_id.get(pid)
        if meta is None or bool(meta[1]):
            continue
        if not await can_user_access_prompt(current_user, pid, cursor):
            continue
        allowed_list = await _parse_allowed_llms(meta[3])
        result.append(
            {
                "id": pid,
                "name": item["name"],
                "is_favorite": bool(item.get("is_favorite")),
                "is_mine": bool(item.get("is_mine")),
                "forced_llm_id": int(meta[2]) if meta[2] is not None else None,
                "allowed_llms": allowed_list,
                "hide_llm_name": bool(meta[4]),
                "is_paid": bool(meta[5]),
                "web_search_allowed": not bool(meta[6]),
                "web_search_forced": bool(meta[7]),
            }
        )
    return result


async def enrich_scratchpad_conversation_payload(
    cursor,
    payload: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Attach live LLM availability and provider health to a scratchpad payload."""
    if payload is None:
        return None
    llm_id = payload.get("llm_id")
    llm_enabled = False
    machine = payload.get("machine")
    model = payload.get("llm_model")
    if llm_id is not None:
        await cursor.execute(
            "SELECT COALESCE(enabled, 1), machine, model FROM LLM WHERE id = ?",
            (int(llm_id),),
        )
        llm_row = await cursor.fetchone()
        if llm_row is not None:
            llm_enabled = bool(llm_row[0])
            machine = llm_row[1] or machine
            model = llm_row[2] or model
    payload["llm_enabled"] = llm_enabled
    payload["provider_health"] = touch_provider_activity(
        provider_from_machine(machine, model)
    )
    return payload


async def _is_llm_usable_for_scratchpad(
    conn: aiosqlite.Connection,
    llm_id: int,
    *,
    gptsub_allowed_ids: set[int] | None,
) -> bool:
    cur = await conn.execute(
        "SELECT id, COALESCE(enabled, 1), machine, model FROM LLM WHERE id = ?",
        (int(llm_id),),
    )
    row = await cur.fetchone()
    if not row or not bool(row[1]) or row[2] == "GranSabio":
        return False
    if "web" not in normalize_runtime_capability(row[2], row[3])["channels"]:
        return False
    if row[2] == "GPTSub" and (
        gptsub_allowed_ids is None or int(row[0]) not in gptsub_allowed_ids
    ):
        return False
    return True


async def _pick_prompt_compatible_llm(
    conn: aiosqlite.Connection,
    *,
    current_llm_id: int | None,
    forced_llm_id: int | None,
    allowed_llms: list[int] | None,
    gptsub_allowed_ids: set[int] | None = None,
) -> tuple[int | None, bool]:
    """Return ``(resolved_llm_id, changed)`` honoring prompt LLM constraints.

    When no change is required, returns ``(current_llm_id, False)``. When a
    prompt forces or restricts models and no enabled web-chat model matches,
    returns ``(None, True)``.
    """
    candidates: list[int] | None = None
    if forced_llm_id is not None:
        if (
            current_llm_id is not None
            and int(current_llm_id) == int(forced_llm_id)
            and await _is_llm_usable_for_scratchpad(
                conn, int(current_llm_id), gptsub_allowed_ids=gptsub_allowed_ids
            )
        ):
            return int(current_llm_id), False
        candidates = [int(forced_llm_id)]
    elif allowed_llms:
        if (
            current_llm_id is not None
            and int(current_llm_id) in allowed_llms
            and await _is_llm_usable_for_scratchpad(
                conn, int(current_llm_id), gptsub_allowed_ids=gptsub_allowed_ids
            )
        ):
            return int(current_llm_id), False
        candidates = list(allowed_llms)
    else:
        return current_llm_id, False

    for candidate_id in candidates:
        if await _is_llm_usable_for_scratchpad(
            conn, int(candidate_id), gptsub_allowed_ids=gptsub_allowed_ids
        ):
            return int(candidate_id), True
    return None, True


async def _collect_allowed_gptsub_ids(
    conn: aiosqlite.Connection,
    current_user,
    llm_ids: list[int],
) -> set[int]:
    if not llm_ids:
        return set()
    placeholders = ",".join("?" for _ in llm_ids)
    cur = await conn.execute(
        f"SELECT id, model FROM LLM WHERE id IN ({placeholders}) AND machine = 'GPTSub' AND COALESCE(enabled, 1) = 1",
        llm_ids,
    )
    allowed: set[int] = set()
    for row in await cur.fetchall():
        if await _check_gptsub_allowed(current_user, model=row[1]):
            allowed.add(int(row[0]))
    return allowed


async def set_scratchpad_prompt(
    current_user,
    *,
    prompt_id: int | None,
) -> dict[str, Any]:
    """Update the user's scratchpad active prompt (``CONVERSATIONS.role_id``).

    Validates prompt access and non-GranSabio eligibility. If the selected prompt
    forces or restricts models, also switches ``CONVERSATIONS.llm_id`` to a
    compatible enabled web-chat model.
    """
    user_id = int(current_user.id)
    scratchpad_conv_id, _ = await ensure_scratchpad_conversation(current_user)
    target_prompt_id = int(prompt_id) if prompt_id is not None else None
    if target_prompt_id is not None and target_prompt_id <= 0:
        raise ScratchpadError("invalid_request", 400)

    async with conversation_write_lock(scratchpad_conv_id):
        async with database.get_db_connection() as conn:
            await ensure_conversation_privacy_schema(conn)
            prompt_cols = await _columns(conn, "PROMPTS")
            gransabio_expr = "COALESCE(gransabio_enabled, 0)" if "gransabio_enabled" in prompt_cols else "0"
            forced_expr = "forced_llm_id" if "forced_llm_id" in prompt_cols else "NULL"
            allowed_expr = "allowed_llms" if "allowed_llms" in prompt_cols else "NULL"

            # Pre-evaluate GPTSub eligibility outside BEGIN IMMEDIATE.
            pre_gptsub_allowed: set[int] = set()
            if target_prompt_id is not None:
                pre_cur = await conn.execute(
                    f"SELECT {forced_expr}, {allowed_expr} FROM PROMPTS WHERE id = ?",
                    (target_prompt_id,),
                )
                pre_p = await pre_cur.fetchone()
                if pre_p is not None:
                    cand_ids: list[int] = []
                    if pre_p[0] is not None:
                        cand_ids.append(int(pre_p[0]))
                    allowed_pre = await _parse_allowed_llms(pre_p[1])
                    if allowed_pre:
                        cand_ids.extend(allowed_pre)
                    if cand_ids:
                        pre_gptsub_allowed = await _collect_allowed_gptsub_ids(
                            conn, current_user, list(dict.fromkeys(cand_ids))
                        )

            await conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = await conn.cursor()
                await cursor.execute(
                    "SELECT llm_id FROM CONVERSATIONS WHERE id = ? AND user_id = ? AND is_scratchpad = 1",
                    (scratchpad_conv_id, user_id),
                )
                conv_row = await cursor.fetchone()
                if conv_row is None:
                    raise ScratchpadError("conversation_not_found", 404)
                current_llm_id = int(conv_row[0]) if conv_row[0] is not None else None
                next_llm_id = current_llm_id

                if target_prompt_id is not None:
                    await cursor.execute(
                        f"SELECT id, {gransabio_expr}, {forced_expr}, {allowed_expr} FROM PROMPTS WHERE id = ?",
                        (target_prompt_id,),
                    )
                    p_row = await cursor.fetchone()
                    if p_row is None:
                        raise ScratchpadError("prompt_not_found", 404)
                    if not await can_user_access_prompt(current_user, target_prompt_id, cursor):
                        raise ScratchpadError("prompt_access_denied", 403)
                    if bool(p_row[1]):
                        raise ScratchpadError(SCRATCHPAD_UNAVAILABLE_CODE, 400)
                    forced_llm_id = int(p_row[2]) if p_row[2] is not None else None
                    allowed_llms = await _parse_allowed_llms(p_row[3])
                    resolved_llm_id, changed = await _pick_prompt_compatible_llm(
                        conn,
                        current_llm_id=current_llm_id,
                        forced_llm_id=forced_llm_id,
                        allowed_llms=allowed_llms,
                        gptsub_allowed_ids=pre_gptsub_allowed,
                    )
                    if changed:
                        if resolved_llm_id is None:
                            raise ScratchpadError("model_unavailable", 409)
                        next_llm_id = resolved_llm_id

                await cursor.execute(
                    """
                    UPDATE CONVERSATIONS
                    SET role_id = ?, llm_id = ?, active_extension_id = NULL
                    WHERE id = ? AND user_id = ? AND is_scratchpad = 1
                    """,
                    (target_prompt_id, next_llm_id, scratchpad_conv_id, user_id),
                )
                payload = await load_conversation_payload(
                    cursor,
                    conversation_id=scratchpad_conv_id,
                    user_id=user_id,
                    default_name=SCRATCHPAD_CHAT_NAME,
                )
                await enrich_scratchpad_conversation_payload(cursor, payload)
                await conn.commit()
            except BaseException:
                await conn.rollback()
                raise

    if payload is None:
        raise ScratchpadError("conversation_not_found", 404)
    return payload


async def extract_scratchpad_thread(
    current_user,
    *,
    thread_id: int,
    chat_name: str | None = None,
    folder_id: int | None = None,
    default_chat_name: str = "New Chat",
) -> dict[str, Any]:
    """Atomically move one scratchpad thread into a new normal conversation.

    Copies only the messages, attachments, and disk media referenced by this
    thread; removes the original scratchpad messages through
    ``delete_message_rows`` (keeping FTS5 duplicate-free); and turns the
    ``SCRATCHPAD_THREADS`` row into a clickable marker pointing at the new chat.
    """
    user_id = int(current_user.id)
    await ensure_conversation_privacy_schema()
    async with database.get_db_connection(readonly=True) as conn_ro:
        scratchpad_conv_id = await get_scratchpad_conversation_id(conn_ro, user_id)
    if scratchpad_conv_id is None:
        raise ScratchpadError("scratchpad_thread_not_found", 404)

    dst_dir_created: Path | None = None
    files_to_remove_after_commit: list[Path] = []
    conversation_payload: dict[str, Any] | None = None
    thread_marker: dict[str, Any] | None = None
    messages_moved = 0

    async with conversation_write_lock(scratchpad_conv_id):
        async with database.get_db_connection() as conn:
            conn.row_factory = aiosqlite.Row
            await ensure_conversation_privacy_schema(conn)
            await ensure_file_storage_schema(conn)

            for attempt in range(2):
                # Evaluate GPTSub eligibility outside BEGIN IMMEDIATE so a legacy
                # link-generation upgrade never deadlocks against our write txn.
                pre_cursor = await conn.execute(
                    """
                    SELECT t.extracted_at, t.prompt_id AS thread_prompt_id,
                           c.role_id, c.llm_id,
                           p.forced_llm_id, p.allowed_llms
                    FROM SCRATCHPAD_THREADS t
                    JOIN CONVERSATIONS c ON c.id = t.conversation_id
                    LEFT JOIN PROMPTS p ON p.id = t.prompt_id
                    WHERE t.id = ? AND t.conversation_id = ? AND t.user_id = ?
                      AND c.user_id = t.user_id AND c.is_scratchpad = 1
                    """,
                    (int(thread_id), scratchpad_conv_id, user_id),
                )
                pre_row = await pre_cursor.fetchone()
                await pre_cursor.close()
                pre_gptsub_allowed: set[int] = set()
                pre_gptsub_checked_ids: set[int] = set()
                if pre_row is not None and pre_row["extracted_at"] is None:
                    cand_ids: list[int] = []
                    if pre_row["llm_id"] is not None:
                        cand_ids.append(int(pre_row["llm_id"]))
                    if pre_row["forced_llm_id"] is not None:
                        cand_ids.append(int(pre_row["forced_llm_id"]))
                    pre_allowed_llms = await _parse_allowed_llms(pre_row["allowed_llms"])
                    if pre_allowed_llms:
                        cand_ids.extend(pre_allowed_llms)
                    unique_cands = list(dict.fromkeys(cand_ids))
                    pre_gptsub_checked_ids = set(unique_cands)
                    pre_gptsub_allowed = await _collect_allowed_gptsub_ids(
                        conn, current_user, unique_cands
                    )

                dst_dir_created = None
                files_to_remove_after_commit = []
                await conn.execute("BEGIN IMMEDIATE")
                try:
                    cursor = await conn.cursor()
                    await cursor.execute(
                        """
                        SELECT t.id, t.conversation_id, t.user_id, t.title_preview,
                               t.created_at, t.last_activity, t.extracted_at,
                               t.extracted_to_conversation_id, t.extracted_chat_name,
                               t.prompt_id AS thread_prompt_id,
                               target.id AS target_id,
                               c.role_id, c.llm_id, c.active_extension_id
                        FROM SCRATCHPAD_THREADS t
                        JOIN CONVERSATIONS c ON c.id = t.conversation_id
                        LEFT JOIN CONVERSATIONS target
                          ON target.id = t.extracted_to_conversation_id
                         AND target.user_id = t.user_id
                        WHERE t.id = ? AND t.conversation_id = ? AND t.user_id = ?
                          AND c.user_id = t.user_id AND c.is_scratchpad = 1
                        """,
                        (int(thread_id), scratchpad_conv_id, user_id),
                    )
                    thread_row = await cursor.fetchone()
                    if thread_row is None:
                        raise ScratchpadError("scratchpad_thread_not_found", 404)
                    if thread_row["extracted_at"] is not None:
                        live_target_id = (
                            int(thread_row["target_id"])
                            if thread_row["target_id"] is not None
                            else None
                        )
                        raise ScratchpadError(
                            "scratchpad_thread_extracted",
                            409,
                            extra={"extracted_to_conversation_id": live_target_id},
                        )

                    if folder_id is not None:
                        await cursor.execute(
                            "SELECT id FROM CHAT_FOLDERS WHERE id = ? AND user_id = ?",
                            (int(folder_id), user_id),
                        )
                        if await cursor.fetchone() is None:
                            raise ScratchpadError("folder_invalid", 400)

                    annotations_col_available = await has_annotations_column(conn)
                    annotations_select = (
                        "annotations_json"
                        if annotations_col_available
                        else "NULL AS annotations_json"
                    )
                    await cursor.execute(
                        f"""
                        SELECT id, message, type, date, input_tokens_used, output_tokens_used,
                               is_bookmarked, llm_id, citations_json, {annotations_select}
                        FROM MESSAGES
                        WHERE conversation_id = ? AND thread_id = ?
                        ORDER BY id ASC
                        """,
                        (scratchpad_conv_id, int(thread_id)),
                    )
                    source_messages = list(await cursor.fetchall())
                    if not source_messages:
                        raise ScratchpadError("invalid_request", 400)

                    source_role_id = thread_row["thread_prompt_id"]
                    source_llm_id = thread_row["llm_id"]
                    source_extension_id = (
                        thread_row["active_extension_id"]
                        if source_role_id is not None and source_role_id == thread_row["role_id"]
                        else None
                    )

                    if source_role_id and not await can_user_access_prompt(
                        current_user, source_role_id, cursor
                    ):
                        raise ScratchpadError("prompt_access_denied", 403)

                    if source_role_id:
                        await cursor.execute(
                            "SELECT forced_llm_id, allowed_llms FROM PROMPTS WHERE id = ?",
                            (source_role_id,),
                        )
                        prompt_limits = await cursor.fetchone()
                        if prompt_limits is not None:
                            forced_id = int(prompt_limits[0]) if prompt_limits[0] is not None else None
                            allowed_ids = await _parse_allowed_llms(prompt_limits[1])
                            resolved_llm_id, llm_changed = await _pick_prompt_compatible_llm(
                                conn,
                                current_llm_id=source_llm_id,
                                forced_llm_id=forced_id,
                                allowed_llms=allowed_ids,
                                gptsub_allowed_ids=pre_gptsub_allowed,
                            )
                            if llm_changed:
                                if resolved_llm_id is None:
                                    raise ScratchpadError("model_unavailable", 409)
                                source_llm_id = resolved_llm_id

                    await cursor.execute(
                        "SELECT COALESCE(enabled, 1), machine, model FROM LLM WHERE id = ?",
                        (source_llm_id,),
                    )
                    llm_row = await cursor.fetchone()
                    if not llm_row or not bool(llm_row[0]):
                        raise ScratchpadError("model_unavailable", 409)
                    if llm_row[1] == "GPTSub":
                        if int(source_llm_id) not in pre_gptsub_checked_ids:
                            if attempt == 0:
                                await conn.rollback()
                                continue
                            raise ScratchpadError("subscription_branch_required", 403)
                        if int(source_llm_id) not in pre_gptsub_allowed:
                            raise ScratchpadError("subscription_branch_required", 403)

                    cleaned_name = _sanitize_single_line_text(chat_name, max_chars=256)
                    if not cleaned_name:
                        cleaned_name = _sanitize_single_line_text(
                            thread_row["title_preview"], max_chars=256
                        )
                    if not cleaned_name:
                        first_user_msg = next(
                            (m for m in source_messages if m["type"] == "user"),
                            source_messages[0],
                        )
                        cleaned_name = (
                            build_thread_title_preview(
                                first_user_msg["message"],
                                annotations_json=first_user_msg["annotations_json"],
                            )
                            or default_chat_name
                        )

                    user_prefix, old_path_segment, src_dir = _conversation_files_location(
                        current_user.username, scratchpad_conv_id
                    )
                    all_subpaths, existing_subpaths = _extract_thread_disk_subpaths(
                        [str(m["message"] or "") for m in source_messages],
                        path_segment=old_path_segment,
                        src_dir=src_dir,
                    )
                    exclusive_subpaths: set[str] = set()
                    for subpath in all_subpaths:
                        if not await _surviving_scratchpad_references_subpath(
                            conn,
                            conversation_id=scratchpad_conv_id,
                            excluded_thread_id=int(thread_id),
                            path_segment=old_path_segment,
                            subpath=subpath,
                        ):
                            exclusive_subpaths.add(subpath)

                    thread_media_bytes = 0
                    if existing_subpaths:
                        src_root = src_dir.resolve()
                        thread_media_bytes = sum(
                            (src_root / subpath).stat().st_size for subpath in existing_subpaths
                        )
                    try:
                        await ensure_known_growth_fits(conn, user_id, thread_media_bytes)
                    except StorageQuotaExceededError:
                        raise ScratchpadError("storage_quota_exceeded", 413)

                    await cursor.execute(
                        """
                        INSERT INTO CONVERSATIONS (
                            user_id, role_id, llm_id, folder_id, active_extension_id,
                            branched_from_id, branched_at_message_id, chat_name,
                            start_date, last_activity,
                            is_scratchpad, is_incognito, hidden_from_history, purge_on_close
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 0)
                        RETURNING id
                        """,
                        (
                            user_id,
                            source_role_id,
                            source_llm_id,
                            int(folder_id) if folder_id is not None else None,
                            source_extension_id,
                            scratchpad_conv_id,
                            int(source_messages[-1]["id"]),
                            cleaned_name,
                            source_messages[0]["date"],
                            thread_row["last_activity"],
                        ),
                    )
                    new_conv_id = int((await cursor.fetchone())[0])

                    _, new_path_segment, dst_dir = _conversation_files_location(
                        current_user.username, new_conv_id
                    )
                    existing_subpath_set = set(existing_subpaths)
                    if existing_subpaths:
                        dst_dir_created = dst_dir
                        await asyncio.to_thread(_copy_selected_files, src_dir, dst_dir, existing_subpaths)

                    has_channel_provenance = await _table_exists(conn, "MESSAGE_CHANNEL_PROVENANCE")
                    has_input_provenance = await _table_exists(conn, "MESSAGE_INPUT_PROVENANCE")
                    old_to_new_id_map: dict[int, int] = {}

                    for src_msg in source_messages:
                        initial_message = _rewrite_thread_disk_paths(
                            src_msg["message"],
                            old_path_segment=old_path_segment,
                            new_path_segment=new_path_segment,
                            allowed_subpaths=existing_subpath_set,
                        )
                        remapped_annotations = (
                            remap_annotations_source_ids(
                                src_msg["annotations_json"],
                                old_to_new_id_map,
                            )
                            if src_msg["annotations_json"]
                            else None
                        )
                        if annotations_col_available:
                            await cursor.execute(
                                """
                                INSERT INTO MESSAGES (
                                    conversation_id, user_id, message, type, date,
                                    input_tokens_used, output_tokens_used, is_bookmarked,
                                    llm_id, citations_json, thread_id, annotations_json
                                )
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                                RETURNING id
                                """,
                                (
                                    new_conv_id,
                                    user_id,
                                    initial_message,
                                    src_msg["type"],
                                    src_msg["date"],
                                    src_msg["input_tokens_used"],
                                    src_msg["output_tokens_used"],
                                    src_msg["is_bookmarked"],
                                    src_msg["llm_id"],
                                    src_msg["citations_json"],
                                    remapped_annotations,
                                ),
                            )
                        else:
                            await cursor.execute(
                                """
                                INSERT INTO MESSAGES (
                                    conversation_id, user_id, message, type, date,
                                    input_tokens_used, output_tokens_used, is_bookmarked,
                                    llm_id, citations_json, thread_id
                                )
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                                RETURNING id
                                """,
                                (
                                    new_conv_id,
                                    user_id,
                                    initial_message,
                                    src_msg["type"],
                                    src_msg["date"],
                                    src_msg["input_tokens_used"],
                                    src_msg["output_tokens_used"],
                                    src_msg["is_bookmarked"],
                                    src_msg["llm_id"],
                                    src_msg["citations_json"],
                                ),
                            )
                        new_msg_id = int((await cursor.fetchone())[0])
                        old_to_new_id_map[int(src_msg["id"])] = new_msg_id
                        rewritten = await clone_attachments_for_branch(
                            conn,
                            old_message_id=int(src_msg["id"]),
                            new_message_id=new_msg_id,
                            new_conversation_id=new_conv_id,
                            user_id=user_id,
                            message_json=initial_message,
                        )
                        if rewritten != initial_message:
                            await cursor.execute(
                                "UPDATE MESSAGES SET message = ? WHERE id = ?",
                                (rewritten, new_msg_id),
                            )
                        if has_channel_provenance:
                            await clone_message_channel_provenance_for_branch(
                                conn,
                                old_message_id=int(src_msg["id"]),
                                old_conversation_id=scratchpad_conv_id,
                                new_message_id=new_msg_id,
                                new_conversation_id=new_conv_id,
                                user_id=user_id,
                            )
                        elif has_input_provenance:
                            await cursor.execute(
                                """
                                INSERT OR IGNORE INTO MESSAGE_INPUT_PROVENANCE (message_id, origin, perception)
                                SELECT ?, p.origin, p.perception
                                FROM MESSAGE_INPUT_PROVENANCE AS p
                                WHERE p.message_id = ?
                                """,
                                (new_msg_id, int(src_msg["id"])),
                            )

                    if all_subpaths and await _table_exists(conn, "GENERATED_MEDIA_FILES"):
                        for subpath in all_subpaths:
                            old_rel = f"{user_prefix}/{old_path_segment}/{subpath}"
                            new_rel = f"{user_prefix}/{new_path_segment}/{subpath}"
                            if subpath in existing_subpaths:
                                await cursor.execute(
                                    """
                                    INSERT OR IGNORE INTO GENERATED_MEDIA_FILES
                                        (user_id, conversation_id, kind, rel_path, size_bytes)
                                    SELECT user_id, ?, kind, ?, size_bytes
                                    FROM GENERATED_MEDIA_FILES
                                    WHERE user_id = ? AND conversation_id = ? AND rel_path = ?
                                    """,
                                    (new_conv_id, new_rel, user_id, scratchpad_conv_id, old_rel),
                                )
                            if subpath in exclusive_subpaths:
                                await cursor.execute(
                                    """
                                    DELETE FROM GENERATED_MEDIA_FILES
                                    WHERE user_id = ? AND conversation_id = ? AND rel_path = ?
                                    """,
                                    (user_id, scratchpad_conv_id, old_rel),
                                )

                    if existing_subpaths:
                        src_root = src_dir.resolve()
                        for subpath in existing_subpaths:
                            if subpath in exclusive_subpaths:
                                files_to_remove_after_commit.append(src_root / subpath)

                    old_message_ids = [int(m["id"]) for m in source_messages]
                    await delete_message_rows(
                        conn,
                        conversation_id=scratchpad_conv_id,
                        message_ids=old_message_ids,
                    )

                    await cursor.execute(
                        """
                        UPDATE SCRATCHPAD_THREADS
                        SET extracted_to_conversation_id = ?,
                            extracted_at = CURRENT_TIMESTAMP,
                            extracted_chat_name = ?
                        WHERE id = ? AND conversation_id = ?
                        """,
                        (new_conv_id, cleaned_name, int(thread_id), scratchpad_conv_id),
                    )

                    conversation_payload = await load_conversation_payload(
                        cursor,
                        conversation_id=new_conv_id,
                        user_id=user_id,
                        default_name=cleaned_name,
                    )
                    await cursor.execute(
                        f"{_THREAD_SELECT} WHERE t.id = ? AND t.conversation_id = ?",
                        (int(thread_id), scratchpad_conv_id),
                    )
                    marker_row = await cursor.fetchone()
                    thread_marker = _thread_payload(marker_row) if marker_row is not None else None
                    messages_moved = len(source_messages)

                    await conn.commit()
                    break
                except BaseException:
                    await conn.rollback()
                    if dst_dir_created is not None and dst_dir_created.exists():
                        shutil.rmtree(dst_dir_created, ignore_errors=True)
                    raise

    if files_to_remove_after_commit:
        await asyncio.to_thread(_remove_files_best_effort, files_to_remove_after_commit)
    await prune_unreferenced_blobs()

    return {
        "conversation": conversation_payload,
        "thread": thread_marker,
        "messages_moved": messages_moved,
    }


async def delete_scratchpad_thread(
    current_user,
    *,
    thread_id: int,
) -> dict[str, Any]:
    """Delete one thread (or extracted-thread marker) from the user's scratchpad.

    Deleting an extracted marker removes ONLY the marker row in
    ``SCRATCHPAD_THREADS`` and never touches the destination conversation.
    """
    user_id = int(current_user.id)
    await ensure_conversation_privacy_schema()
    async with database.get_db_connection(readonly=True) as conn_ro:
        scratchpad_conv_id = await get_scratchpad_conversation_id(conn_ro, user_id)
    if scratchpad_conv_id is None:
        raise ScratchpadError("scratchpad_thread_not_found", 404)

    files_to_remove_after_commit: list[Path] = []
    was_extracted_marker = False

    async with conversation_write_lock(scratchpad_conv_id):
        async with database.get_db_connection() as conn:
            conn.row_factory = aiosqlite.Row
            await ensure_conversation_privacy_schema(conn)
            await conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = await conn.cursor()
                await cursor.execute(
                    """
                    SELECT t.id, t.extracted_at
                    FROM SCRATCHPAD_THREADS t
                    JOIN CONVERSATIONS c ON c.id = t.conversation_id
                    WHERE t.id = ? AND t.conversation_id = ? AND t.user_id = ?
                      AND c.user_id = t.user_id AND c.is_scratchpad = 1
                    """,
                    (int(thread_id), scratchpad_conv_id, user_id),
                )
                row = await cursor.fetchone()
                if row is None:
                    raise ScratchpadError("scratchpad_thread_not_found", 404)

                was_extracted_marker = row["extracted_at"] is not None
                if not was_extracted_marker:
                    await cursor.execute(
                        """
                        SELECT id, message
                        FROM MESSAGES
                        WHERE conversation_id = ? AND thread_id = ?
                        ORDER BY id ASC
                        """,
                        (scratchpad_conv_id, int(thread_id)),
                    )
                    msg_rows = list(await cursor.fetchall())
                    user_prefix, path_segment, src_dir = _conversation_files_location(
                        current_user.username, scratchpad_conv_id
                    )
                    all_subpaths, existing_subpaths = _extract_thread_disk_subpaths(
                        [str(m["message"] or "") for m in msg_rows],
                        path_segment=path_segment,
                        src_dir=src_dir,
                    )
                    exclusive_subpaths: set[str] = set()
                    for subpath in all_subpaths:
                        if not await _surviving_scratchpad_references_subpath(
                            conn,
                            conversation_id=scratchpad_conv_id,
                            excluded_thread_id=int(thread_id),
                            path_segment=path_segment,
                            subpath=subpath,
                        ):
                            exclusive_subpaths.add(subpath)

                    message_ids = [int(m["id"]) for m in msg_rows]
                    if message_ids:
                        await delete_message_rows(
                            conn,
                            conversation_id=scratchpad_conv_id,
                            message_ids=message_ids,
                        )
                    if exclusive_subpaths and await _table_exists(conn, "GENERATED_MEDIA_FILES"):
                        for subpath in sorted(exclusive_subpaths):
                            old_rel = f"{user_prefix}/{path_segment}/{subpath}"
                            await cursor.execute(
                                """
                                DELETE FROM GENERATED_MEDIA_FILES
                                WHERE user_id = ? AND conversation_id = ? AND rel_path = ?
                                """,
                                (user_id, scratchpad_conv_id, old_rel),
                            )
                    if existing_subpaths:
                        src_root = src_dir.resolve()
                        for subpath in existing_subpaths:
                            if subpath in exclusive_subpaths:
                                files_to_remove_after_commit.append(src_root / subpath)

                await cursor.execute(
                    "DELETE FROM SCRATCHPAD_THREADS WHERE id = ? AND conversation_id = ?",
                    (int(thread_id), scratchpad_conv_id),
                )
                await conn.commit()
            except BaseException:
                await conn.rollback()
                raise

    if files_to_remove_after_commit:
        await asyncio.to_thread(_remove_files_best_effort, files_to_remove_after_commit)
    if not was_extracted_marker:
        await prune_unreferenced_blobs()

    return {
        "success": True,
        "deleted_thread_id": int(thread_id),
        "was_extracted_marker": was_extracted_marker,
    }
