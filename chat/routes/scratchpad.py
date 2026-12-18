"""Scratchpad endpoints: open the user's single scratchpad and read its threads."""

from typing import Optional

from fastapi import APIRouter, Body, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import database
from auth import get_current_user, unauthenticated_response
from integrations.embed.context import is_embed_request
from models import User

from chat.routes.messages import build_message_payloads
from chat.services.conversations import load_conversation_payload
from chat.services.localization import chat_error, chat_translator
from chat.services.privacy import ensure_conversation_privacy_schema
from chat.services.scratchpad import (
    SCRATCHPAD_CHAT_NAME,
    THREAD_SORT_RECENT_ACTIVITY,
    ScratchpadError,
    delete_scratchpad_thread,
    ensure_scratchpad_conversation,
    enrich_scratchpad_conversation_payload,
    extract_scratchpad_thread,
    get_scratchpad_conversation,
    get_scratchpad_conversation_id,
    list_scratchpad_prompts,
    load_scratchpad_thread_page,
    set_scratchpad_prompt,
)

router = APIRouter()


class ExtractScratchpadThreadRequest(BaseModel):
    chat_name: Optional[str] = None
    folder_id: Optional[int] = None


class UpdateScratchpadPromptRequest(BaseModel):
    prompt_id: Optional[int] = None


def _error(
    current_user,
    code: str,
    status_code: int,
    extra: dict | None = None,
) -> JSONResponse:
    content = {"error": chat_error(current_user, code), "error_code": code}
    if extra:
        content.update(extra)
    return JSONResponse(content=content, status_code=status_code)


def _guard(request: Request, current_user: User | None) -> JSONResponse | None:
    """Reject anonymous and embedded/application callers."""
    if current_user is None:
        return unauthenticated_response()
    if is_embed_request(request) or getattr(current_user, "embed_principal", None) is not None:
        return _error(current_user, "access_denied", 403)
    return None


@router.get("/api/scratchpad")
async def get_scratchpad(request: Request, current_user: User = Depends(get_current_user)):
    """Report whether the scratchpad exists, without creating it."""
    if (denied := _guard(request, current_user)) is not None:
        return denied
    scratchpad = await get_scratchpad_conversation(current_user.id)
    if scratchpad is None:
        return JSONResponse(content={"exists": False})
    return JSONResponse(
        content={"exists": True, "conversation": {**scratchpad, "is_scratchpad": True}}
    )


@router.post("/api/scratchpad")
async def open_scratchpad(
    request: Request,
    current_user: User = Depends(get_current_user),
    llm_id: Optional[int] = Body(None, embed=True),
):
    """Return the user's scratchpad, creating it on first use.

    ``llm_id`` (the client's selected model) only applies on creation.
    """
    if (denied := _guard(request, current_user)) is not None:
        return denied
    try:
        conversation_id, created = await ensure_scratchpad_conversation(
            current_user, llm_id=llm_id
        )
    except ScratchpadError as exc:
        return _error(current_user, exc.code, exc.status_code)
    except ValueError as exc:
        return _error(current_user, getattr(exc, "code", None) or "request_failed", 404)

    async with database.get_db_connection(readonly=True) as conn:
        cursor = await conn.cursor()
        payload = await load_conversation_payload(
            cursor,
            conversation_id=conversation_id,
            user_id=current_user.id,
            default_name=SCRATCHPAD_CHAT_NAME,
        )
        await enrich_scratchpad_conversation_payload(cursor, payload)
        available_prompts = (
            await list_scratchpad_prompts(conn, current_user)
            if payload is not None
            else []
        )
    if payload is None:
        return _error(current_user, "conversation_not_found", 404)
    payload["created"] = created
    payload["available_prompts"] = available_prompts
    return JSONResponse(content=payload, status_code=201 if created else 200)


@router.patch("/api/scratchpad/prompt")
async def update_scratchpad_prompt(
    request: Request,
    body: UpdateScratchpadPromptRequest,
    current_user: User = Depends(get_current_user),
):
    """Switch the active prompt used by the user's scratchpad."""
    if (denied := _guard(request, current_user)) is not None:
        return denied
    try:
        payload = await set_scratchpad_prompt(current_user, prompt_id=body.prompt_id)
    except ScratchpadError as exc:
        return _error(current_user, exc.code, exc.status_code, extra=exc.extra)
    return JSONResponse(content=payload, status_code=200)


@router.get("/api/scratchpad/threads")
async def get_scratchpad_threads(
    request: Request,
    current_user: User = Depends(get_current_user),
    sort: str = Query(THREAD_SORT_RECENT_ACTIVITY),
    limit: int = Query(20, ge=1, le=50),
    before_sort_ts: Optional[str] = Query(None),
    before_thread_id: Optional[int] = Query(None),
    around_message_id: Optional[int] = Query(None),
    thread_id: Optional[int] = Query(None),
):
    """Return one page of whole threads with their rendered messages."""
    if (denied := _guard(request, current_user)) is not None:
        return denied

    await ensure_conversation_privacy_schema()
    async with database.get_db_connection(readonly=True) as conn:
        conversation_id = await get_scratchpad_conversation_id(conn, current_user.id)
        if conversation_id is None:
            return _error(current_user, "conversation_not_found", 404)
        try:
            page = await load_scratchpad_thread_page(
                conn,
                conversation_id=conversation_id,
                sort=sort,
                limit=limit,
                before_sort_ts=before_sort_ts,
                before_thread_id=before_thread_id,
                around_message_id=around_message_id,
                thread_id=thread_id,
            )
        except ScratchpadError as exc:
            return _error(current_user, exc.code, exc.status_code)

    message_rows = page.pop("message_rows")
    messages = await build_message_payloads(
        message_rows,
        request=request,
        current_user=current_user,
        conversation_id=conversation_id,
        owner_user_id=current_user.id,
    )
    by_thread: dict[int, list[dict]] = {}
    for message in messages:
        by_thread.setdefault(int(message["thread_id"]), []).append(message)
    for thread in page["threads"]:
        thread["messages"] = by_thread.get(thread["id"], [])
    page["conversation_id"] = conversation_id
    return JSONResponse(content=page)


@router.post("/api/scratchpad/threads/{thread_id}/extract")
async def extract_thread_to_conversation(
    thread_id: int,
    request: Request,
    body: Optional[ExtractScratchpadThreadRequest] = Body(default=None),
    current_user: User = Depends(get_current_user),
):
    """Move a scratchpad thread into a new normal conversation."""
    if (denied := _guard(request, current_user)) is not None:
        return denied

    try:
        result = await extract_scratchpad_thread(
            current_user,
            thread_id=thread_id,
            chat_name=body.chat_name if body is not None else None,
            folder_id=body.folder_id if body is not None else None,
            default_chat_name=chat_translator(current_user).t("chat_ui.new_chat.action"),
        )
    except ScratchpadError as exc:
        return _error(current_user, exc.code, exc.status_code, extra=exc.extra)
    return JSONResponse(content=result, status_code=201)


@router.delete("/api/scratchpad/threads/{thread_id}")
async def remove_scratchpad_thread(
    thread_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
):
    """Delete an active scratchpad thread or an extracted-thread marker."""
    if (denied := _guard(request, current_user)) is not None:
        return denied

    try:
        result = await delete_scratchpad_thread(current_user, thread_id=thread_id)
    except ScratchpadError as exc:
        return _error(current_user, exc.code, exc.status_code, extra=exc.extra)
    return JSONResponse(content=result, status_code=200)
