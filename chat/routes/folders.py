from fastapi import APIRouter, Body, Depends, Request
from fastapi.responses import JSONResponse, Response
from pydantic import StrictInt

from auth import get_current_user, unauthenticated_response
from database import get_db_connection
from log_config import logger
from models import User
from chat.services.folders import list_chat_folders
from chat.services.privacy import ensure_conversation_privacy_schema
from chat.services.scratchpad import SCRATCHPAD_UNAVAILABLE_CODE, is_scratchpad_conversation
from integrations.applications.listing import blocked_application_conversation_ids

from chat.services.localization import chat_text, chat_error

router = APIRouter()


@router.get("/api/chat-folders")
async def get_chat_folders(current_user: User = Depends(get_current_user)):
    if current_user is None:
        return unauthenticated_response()

    try:
        await ensure_conversation_privacy_schema()
        async with get_db_connection(readonly=True) as conn:
            blocked_ids = await blocked_application_conversation_ids(conn, current_user.id)
            async with conn.cursor() as cursor:
                folders = await list_chat_folders(cursor, current_user.id, blocked_ids)
                return JSONResponse(content={"folders": folders})
    except Exception as exc:
        logger.error("Error getting chat folders: %s", exc)
        return JSONResponse(content={"error": chat_text(current_user, "folders_load_failed")}, status_code=500)


@router.post("/api/chat-folders")
async def create_chat_folder(request: Request, current_user: User = Depends(get_current_user)):
    if current_user is None:
        return unauthenticated_response()

    try:
        body = await request.json()
        name = body.get("name", "").strip()
        color = body.get("color", "#3B82F6")
        if not name:
            return JSONResponse(content={"error": chat_text(current_user, "folder_name_required")}, status_code=400)

        async with get_db_connection() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    "SELECT id FROM CHAT_FOLDERS WHERE user_id = ? AND name = ?",
                    (current_user.id, name),
                )
                if await cursor.fetchone():
                    return JSONResponse(content={"error": chat_text(current_user, "folder_name_exists")}, status_code=400)

                await cursor.execute(
                    """
                    INSERT INTO CHAT_FOLDERS (name, user_id, color, created_at, updated_at)
                    VALUES (?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                    """,
                    (name, current_user.id, color),
                )
                await conn.commit()
                return JSONResponse(content={"message": chat_text(current_user, "folder_created")}, status_code=201)
    except Exception as exc:
        logger.error("Error creating chat folder: %s", exc)
        return JSONResponse(content={"error": chat_text(current_user, "folder_create_failed")}, status_code=500)


@router.put("/api/chat-folders/order", status_code=204)
async def reorder_chat_folders(
    folder_ids: list[StrictInt] = Body(embed=True),
    current_user: User = Depends(get_current_user),
):
    if current_user is None:
        return unauthenticated_response()

    try:
        async with get_db_connection() as conn:
            # Validate and write the complete permutation under the same lock.
            await conn.execute("BEGIN IMMEDIATE")
            rows = await conn.execute_fetchall(
                "SELECT id FROM CHAT_FOLDERS WHERE user_id = ?", (current_user.id,)
            )
            if len(folder_ids) != len(rows) or set(folder_ids) != {row[0] for row in rows}:
                return JSONResponse(
                    content={"error": chat_text(current_user, "folder_update_failed")},
                    status_code=409,
                )

            await conn.executemany(
                "UPDATE CHAT_FOLDERS SET sort_order = ? WHERE id = ? AND user_id = ?",
                ((position, folder_id, current_user.id) for position, folder_id in enumerate(folder_ids)),
            )
            await conn.commit()
        return Response(status_code=204)
    except Exception as exc:
        logger.error("Error reordering chat folders: %s", exc)
        return JSONResponse(content={"error": chat_text(current_user, "folder_update_failed")}, status_code=500)


@router.put("/api/chat-folders/{folder_id}")
async def update_chat_folder(folder_id: int, request: Request, current_user: User = Depends(get_current_user)):
    if current_user is None:
        return unauthenticated_response()

    try:
        body = await request.json()
        name = body.get("name", "").strip()
        color = body.get("color", "#3B82F6")
        if not name:
            return JSONResponse(content={"error": chat_text(current_user, "folder_name_required")}, status_code=400)

        async with get_db_connection() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    "SELECT id FROM CHAT_FOLDERS WHERE id = ? AND user_id = ?",
                    (folder_id, current_user.id),
                )
                if not await cursor.fetchone():
                    return JSONResponse(content={"error": chat_text(current_user, "folder_not_found")}, status_code=404)

                await cursor.execute(
                    "SELECT id FROM CHAT_FOLDERS WHERE user_id = ? AND name = ? AND id != ?",
                    (current_user.id, name, folder_id),
                )
                if await cursor.fetchone():
                    return JSONResponse(content={"error": chat_text(current_user, "folder_name_exists")}, status_code=400)

                await cursor.execute(
                    """
                    UPDATE CHAT_FOLDERS
                    SET name = ?, color = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND user_id = ?
                    """,
                    (name, color, folder_id, current_user.id),
                )
                await conn.commit()
                return JSONResponse(content={"message": chat_text(current_user, "folder_updated")})
    except Exception as exc:
        logger.error("Error updating chat folder: %s", exc)
        return JSONResponse(content={"error": chat_text(current_user, "folder_update_failed")}, status_code=500)


@router.delete("/api/chat-folders/{folder_id}")
async def delete_chat_folder(folder_id: int, current_user: User = Depends(get_current_user)):
    if current_user is None:
        return unauthenticated_response()

    try:
        async with get_db_connection() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    "SELECT id, name FROM CHAT_FOLDERS WHERE id = ? AND user_id = ?",
                    (folder_id, current_user.id),
                )
                folder = await cursor.fetchone()
                if not folder:
                    return JSONResponse(content={"error": chat_text(current_user, "folder_not_found")}, status_code=404)

                await cursor.execute(
                    "UPDATE CONVERSATIONS SET folder_id = NULL WHERE folder_id = ?",
                    (folder_id,),
                )
                await cursor.execute(
                    "DELETE FROM CHAT_FOLDERS WHERE id = ? AND user_id = ?",
                    (folder_id, current_user.id),
                )
                await conn.commit()
                return JSONResponse(content={"message": chat_text(current_user, "folder_deleted", name=folder[1])})
    except Exception as exc:
        logger.error("Error deleting chat folder: %s", exc)
        return JSONResponse(content={"error": chat_text(current_user, "folder_delete_failed")}, status_code=500)


@router.post("/api/conversations/{conversation_id}/move-to-folder")
async def move_conversation_to_folder(
    conversation_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
):
    if current_user is None:
        return unauthenticated_response()

    try:
        body = await request.json()
        folder_id = body.get("folder_id")

        async with get_db_connection() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    "SELECT id FROM CONVERSATIONS WHERE id = ? AND user_id = ?",
                    (conversation_id, current_user.id),
                )
                if not await cursor.fetchone():
                    return JSONResponse(content={"error": chat_text(current_user, "conversation_not_found")}, status_code=404)
                if await is_scratchpad_conversation(conn, conversation_id):
                    return JSONResponse(
                        content={
                            "error": chat_text(current_user, SCRATCHPAD_UNAVAILABLE_CODE),
                            "error_code": SCRATCHPAD_UNAVAILABLE_CODE,
                        },
                        status_code=400,
                    )

                if folder_id is not None:
                    await cursor.execute(
                        "SELECT id FROM CHAT_FOLDERS WHERE id = ? AND user_id = ?",
                        (folder_id, current_user.id),
                    )
                    if not await cursor.fetchone():
                        return JSONResponse(content={"error": chat_text(current_user, "folder_not_found")}, status_code=404)

                await cursor.execute(
                    "UPDATE CONVERSATIONS SET folder_id = ? WHERE id = ? AND user_id = ?",
                    (folder_id, conversation_id, current_user.id),
                )
                await conn.commit()
                message = chat_text(current_user, "folder_moved" if folder_id else "folder_removed")
                return JSONResponse(content={"message": message})
    except Exception as exc:
        logger.error("Error moving conversation to folder: %s", exc)
        return JSONResponse(content={"error": chat_text(current_user, "folder_move_failed")}, status_code=500)
