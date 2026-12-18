from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from auth import get_current_user, unauthenticated_response
from common import custom_unescape
from database import get_db_connection
from models import User

from chat.services.annotations import (
    deserialize_annotations,
    has_annotations_column,
    has_thread_id_column,
    resolve_referenced_annotations_for_payloads,
)
from chat.services.message_rendering import process_message
from chat.services.privacy import ensure_conversation_privacy_schema
from chat.services.scratchpad import scratchpad_column_exists
from integrations.applications.listing import blocked_application_conversation_ids
from integrations.applications.web import require_application_access
from integrations.messaging_voice_notes.service import load_message_channel_provenance

from chat.services.localization import chat_text, chat_translator

router = APIRouter()


@router.post("/api/conversations/{conversation_id}/bookmark")
async def bookmark_message(
    conversation_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
):
    if not current_user:
        return unauthenticated_response()

    data = await request.json()
    message_id = data.get("message_id")
    action = data.get("action")

    async with get_db_connection() as conn:
        async with conn.execute("SELECT user_id FROM conversations WHERE id = ?", (conversation_id,)) as cursor:
            conversation = await cursor.fetchone()

        if not conversation or conversation[0] != current_user.id:
            raise HTTPException(status_code=403, detail=chat_text(current_user, "bookmark_access_denied"))

        await require_application_access(conn, conversation_id, current_user.id)
        is_bookmarked = 1 if action == "add" else 0
        await conn.execute(
            "UPDATE MESSAGES SET is_bookmarked = ? WHERE id = ? AND conversation_id = ?",
            (is_bookmarked, message_id, conversation_id),
        )
        await conn.commit()

    return JSONResponse(content={"success": True})


@router.get("/api/bookmarks")
async def get_bookmarked_messages(
    request: Request,
    current_user: User = Depends(get_current_user),
):
    if current_user is None:
        return unauthenticated_response()

    await ensure_conversation_privacy_schema()
    async with get_db_connection(readonly=True) as conn:
        blocked_ids = await blocked_application_conversation_ids(conn, current_user.id)
        application_filter = ("AND c.id NOT IN (" + ",".join("?" for _ in blocked_ids) + ")") if blocked_ids else ""
        scratchpad_select = (
            "COALESCE(c.is_scratchpad, 0) AS is_scratchpad"
            if await scratchpad_column_exists(conn)
            else "0 AS is_scratchpad"
        )
        annotations_select = (
            "m.annotations_json"
            if await has_annotations_column(conn)
            else "NULL AS annotations_json"
        )
        thread_select = (
            "m.thread_id"
            if await has_thread_id_column(conn)
            else "NULL AS thread_id"
        )
        cursor = await conn.cursor()
        await cursor.execute(
            f"""
            SELECT m.id, m.conversation_id, m.user_id, u.username, m.message, m.type,
                   strftime('%Y-%m-%d %H:%M:%S', m.date) as date_utc,
                   c.chat_name,
                   {scratchpad_select},
                   {annotations_select},
                   {thread_select}
            FROM MESSAGES m
            JOIN USERS u ON m.user_id = u.id
            JOIN CONVERSATIONS c ON m.conversation_id = c.id
            WHERE m.user_id = ? AND c.user_id = ? AND m.is_bookmarked = 1
              AND COALESCE(c.hidden_from_history, 0) = 0
              {application_filter}
            ORDER BY m.conversation_id DESC, m.date ASC
            """,
            (current_user.id, current_user.id, *blocked_ids),
        )
        messages = await cursor.fetchall()
        channel_provenance = await load_message_channel_provenance(
            [int(message["id"]) for message in messages]
        )
        referenced_annotations = await resolve_referenced_annotations_for_payloads(
            conn,
            messages,
            rows_are_contiguous=False,
        )

        translator = chat_translator(current_user)
        messages_list = []
        for msg in messages:
            processed_message = await process_message(
                custom_unescape(msg["message"]),
                request,
                current_user,
                media_owner_username=msg["username"],
            )
            is_scratchpad = bool(msg["is_scratchpad"])
            chat_name = (
                translator.t("chat_ui.scratchpad.title")
                if is_scratchpad
                else (msg["chat_name"] or translator.t("chat.chat_id", id=msg["conversation_id"]))
            )
            message_data = {
                "id": msg["id"],
                "conversation_id": msg["conversation_id"],
                "user_id": msg["user_id"],
                "username": msg["username"],
                "message": processed_message,
                "type": msg["type"],
                "date": msg["date_utc"],
                "is_bookmarked": True,
                "chat_name": chat_name,
                "is_scratchpad": is_scratchpad,
            }
            if msg["type"] == "user":
                user_annotations = deserialize_annotations(msg["annotations_json"])
                if user_annotations:
                    message_data["annotations"] = user_annotations
            elif msg["type"] == "bot":
                ref_annotations = referenced_annotations.get(int(msg["id"]))
                if ref_annotations:
                    message_data["referenced_annotations"] = ref_annotations
            message_data.update(channel_provenance.get(int(msg["id"]), {}))
            messages_list.append(message_data)

    return JSONResponse(content=messages_list)
