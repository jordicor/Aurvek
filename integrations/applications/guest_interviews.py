"""Persist confirmed guest voice turns in the guest's own native interview."""
from __future__ import annotations

import json
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import Field, field_validator

from integrations.embed.api import PrivateRoute
from integrations.embed.identity import get_embed_store
from integrations.embed.models import AppConfig, DelegatedRequest, EmbedError, EmbedPrincipal, StrictModel
from integrations.embed.store import _digest, _json, _one

from .accounts import ApplicationAccountService
from .authentication import application_backend_client
from .models import CONTRACT_VERSION, ConversationId
from .schema import INTERVIEW_BINDING_SQL, matches_interview_binding


class GuestTurn(StrictModel):
    role: Literal["user", "agent"]
    content: str = Field(min_length=1)

    @field_validator("content")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Empty turn")
        return value


class GuestSync(DelegatedRequest):
    external_project_id: str = Field(pattern=r"^guest-[0-9a-f]{64}$")
    conversation_id: ConversationId
    session_ref: str = Field(pattern=r"^[0-9a-f]{64}$")
    turns: list[GuestTurn] = Field(max_length=8192)


class GuestRoute(PrivateRoute):
    contract_version = CONTRACT_VERSION
    # A cumulative two-hour session can include a single uninterrupted answer.
    max_body_bytes = 2 * 1024 * 1024


router = APIRouter(route_class=GuestRoute)


async def _guest(connection, store, app_id: str, body: GuestSync) -> EmbedPrincipal:
    session = await _one(connection, """SELECT * FROM EMBED_DELEGATED_SESSIONS
        WHERE app_id=? AND credential_hash=?""", (app_id, _digest(body.delegated_credential)))
    if not session:
        raise EmbedError("unauthenticated")
    # The adopted application's runtime binding checks access to the actual prompt.
    principal = await store._principal(connection, session, check_prompt=False)
    account = await ApplicationAccountService(store)._binding(
        connection, app_id, body.external_project_id, principal)
    if not account["created_here"] or account["user_id"] != principal.user_id:
        raise EmbedError("not_found", 404)

    # This is an operator grant for a restricted account, never a caller's preference.
    allowed = await _one(connection, """SELECT 1 FROM EMBED_APPS a
        JOIN APPLICATION_ACCOUNT_POLICIES p USING(app_id)
        JOIN EMBED_MEMBERSHIPS m USING(app_id)
        WHERE a.app_id=? AND m.subject=?
          AND json_extract(a.config_json,'$.capabilities.guest_interviews')=1
          AND json_extract(p.config_json,'$.capabilities.guest_interviews')=1
          AND json_extract(m.capabilities_json,'$.guest_interviews')=1""", (app_id, principal.subject))
    if not allowed:
        raise EmbedError("application_capability_denied", 403)
    restricted = await _one(connection, """SELECT 1 FROM USER_DETAILS d
        JOIN USERS u ON u.id=d.user_id JOIN USER_ROLES r ON r.id=u.role_id
        WHERE d.user_id=? AND lower(r.role_name)='customer' AND u.password IS NULL
          AND d.all_prompts_access=0 AND d.public_prompts_access=0 AND d.can_change_password=0
          AND d.authentication_mode='magic_link_only'""", (principal.user_id,))
    if not restricted:
        raise EmbedError("not_found", 404)

    interview = await store._binding(connection, principal, project=body.external_project_id,
                                     conversation_id=body.conversation_id)
    context = interview.get("_application_context")
    binding = await _one(connection, INTERVIEW_BINDING_SQL, (body.conversation_id,))
    if not context or not binding or not matches_interview_binding(binding, interview):
        raise EmbedError("not_found", 404)
    if not context.capabilities.get("text"):
        raise EmbedError("application_capability_denied", 403)
    native = await _one(connection, "SELECT * FROM CONVERSATIONS WHERE id=? AND user_id=?",
                        (body.conversation_id, principal.user_id))
    if not native or any(native.get(key) for key in (
            "is_incognito", "hidden_from_history", "purge_on_close", "is_scratchpad")):
        raise EmbedError("not_found", 404)
    if native.get("locked"):
        raise EmbedError("conversation_locked", 409)
    return principal


async def sync_guest_interview(store, app_id: str, body: GuestSync) -> dict:
    """Append only a confirmed suffix. An empty request reopens the native conversation."""
    async with store.transaction() as connection:
        principal = await _guest(connection, store, app_id, body)
        # Longer than a caller-supplied OperationId. Store native row IDs and a digest, never a transcript copy.
        operation_id = f"guest:{body.external_project_id}:{body.session_ref}"
        operation = (app_id, principal.subject, operation_id)
        receipt = await _one(connection, """SELECT conversation_id,request_hash,result_json FROM APPLICATION_OPERATIONS
            WHERE app_id=? AND subject=? AND operation_id=?""", operation)
        ids = json.loads(receipt["result_json"]) if receipt else []
        history = {}
        if ids or not body.turns:
            sql = "SELECT id,type,message FROM MESSAGES WHERE conversation_id=? AND user_id=?"
            params = [body.conversation_id, principal.user_id]
            if body.turns:
                sql += " AND id IN (SELECT value FROM json_each(?))"
                params.append(receipt["result_json"])
            async with connection.execute(sql + " ORDER BY id", params) as cursor:
                history = {row["id"]: {"role": "user" if row["type"] == "user" else "agent",
                                      "content": row["message"]} for row in await cursor.fetchall()}
        stored = [history[mid] for mid in ids if mid in history]
        if receipt and (receipt["conversation_id"] != body.conversation_id or len(stored) != len(ids)
                        or receipt["request_hash"] != _digest(_json(stored))):
            # A native edit or deletion must never be silently undone by an old delivery.
            raise EmbedError("operation_conflict", 409)
        result = {"contract_version": CONTRACT_VERSION, "conversation_id": body.conversation_id}
        if not body.turns:
            return {**result, "history": list(history.values()), "session_turns": stored, "saved": len(ids)}

        turns = [turn.model_dump() for turn in body.turns]
        if any(a != b for a, b in zip(stored, turns)):
            raise EmbedError("operation_conflict", 409)
        if len(turns) > len(ids):
            for turn in turns[len(ids):]:
                kind = "user" if turn["role"] == "user" else "bot"
                cursor = await connection.execute("""INSERT INTO MESSAGES(conversation_id,user_id,message,type)
                    VALUES (?,?,?,?)""", (body.conversation_id, principal.user_id, turn["content"], kind))
                ids.append(cursor.lastrowid)
                if kind == "user":
                    await connection.execute("""INSERT INTO MESSAGE_INPUT_PROVENANCE(message_id,origin,perception)
                        VALUES (?,'web.live_voice','transcript_only')""", (cursor.lastrowid,))
            await connection.execute("UPDATE CONVERSATIONS SET last_activity=CURRENT_TIMESTAMP WHERE id=?",
                                     (body.conversation_id,))
            await connection.execute("""INSERT INTO APPLICATION_OPERATIONS
                (app_id,subject,operation_id,request_hash,conversation_id,result_json) VALUES (?,?,?,?,?,?)
                ON CONFLICT(app_id,subject,operation_id) DO UPDATE SET
                    request_hash=excluded.request_hash,result_json=excluded.result_json""",
                (*operation, _digest(_json(turns)), body.conversation_id, _json(ids)))
        return {**result, "saved": len(ids)}


@router.post("/guest-interviews/sync")
async def sync(body: GuestSync, app: AppConfig = Depends(application_backend_client)) -> dict:
    return await sync_guest_interview(get_embed_store(), app.app_id, body)
