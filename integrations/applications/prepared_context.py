"""Application-delivered context, bound to an exact native conversation prefix.

The authenticated host application owns preparation and funding. This service
validates and stores its delivery; the native consumer owns model admission.
"""
from __future__ import annotations

import hashlib
import json
from typing import Annotated

from pydantic import Field, model_validator

from integrations.embed.models import EmbedError, StrictModel
from integrations.embed.store import _digest, _json, _one
from .models import CONTRACT_VERSION, ConversationId, ExternalReference, OperationId
from .service import ApplicationService
from .sources import ApplicationSourceService, SNAPSHOT_VERSION, SNAPSHOT_MAX_BYTES, SNAPSHOT_MAX_MESSAGES, _revision

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class CoveredMessage(StrictModel):
    message_id: ConversationId
    revision: Digest


class PreparedContext(StrictModel):
    """The application attests preparation; Aurvek checks identity and freshness."""
    artifact_ref: str = Field(min_length=1, max_length=256)
    artifact_sha256: Digest
    text: str = Field(min_length=1, max_length=SNAPSHOT_MAX_BYTES)
    source_revision: Digest
    messages: list[CoveredMessage] = Field(min_length=1, max_length=SNAPSHOT_MAX_MESSAGES)

    @model_validator(mode="after")
    def complete_prefix(self):
        ids = [item.message_id for item in self.messages]
        if ids != sorted(set(ids)):
            raise ValueError("Coverage must contain unique ordered message IDs")
        if hashlib.sha256(self.text.encode("utf-8")).hexdigest() != self.artifact_sha256:
            raise ValueError("Prepared artifact content hash differs")
        if len(self.text.encode("utf-8")) > SNAPSHOT_MAX_BYTES:
            raise ValueError("Prepared context transport limit exceeded")
        return self


class PreparedContextUpdate(StrictModel):
    conversation_id: ConversationId
    context_ref: ExternalReference | None
    operation_id: OperationId
    expected_version: int = Field(ge=0, strict=True)
    prepared: PreparedContext | None


class ApplicationPreparedContextService:
    def __init__(self, store):
        self.store = store
        self.applications = ApplicationService(store)
        self.sources = ApplicationSourceService(store)

    async def _validate_prefix(self, connection, scope, context_ref, prepared):
        """Use the source exporter's projection and digest, not a second reader."""
        last_id = prepared.messages[-1].message_id
        from chat.services.annotations import has_annotations_column
        has_ann = await has_annotations_column(connection)
        ann_bytes_expr = "+COALESCE(LENGTH(CAST(annotations_json AS BLOB)),0)" if has_ann else ""
        ann_select = ",annotations_json" if has_ann else ""
        size = await _one(connection, f"""SELECT COUNT(*) AS message_count,
            COALESCE(SUM(LENGTH(CAST(message AS BLOB)){ann_bytes_expr}),0) AS content_bytes
            FROM MESSAGES WHERE conversation_id=? AND user_id=? AND id<=?""",
            (scope.conversation_id, scope.user_id, last_id))
        if size["message_count"] != len(prepared.messages):
            raise EmbedError("prepared_context_source_changed", 409)
        if size["content_bytes"] > SNAPSHOT_MAX_BYTES:
            raise EmbedError("source_snapshot_too_large", 413)
        cursor = await connection.execute(f"""SELECT id,message,type,date,llm_id{ann_select} FROM MESSAGES
            WHERE conversation_id=? AND user_id=? AND id<=? ORDER BY id""",
            (scope.conversation_id, scope.user_id, last_id))
        revisions, exported_bytes = [], 0
        while rows := await cursor.fetchmany(400):
            records = [dict(row) for row in rows]
            projected = await self.sources._messages(connection, scope, records)
            for original, item in zip(records, projected, strict=True):
                if original.get("annotations_json") is None:
                    original.pop("annotations_json", None)
                revision = _revision({"stored": original, "source": item})
                expected = prepared.messages[len(revisions)]
                if original["id"] != expected.message_id or revision != expected.revision:
                    raise EmbedError("prepared_context_source_changed", 409)
                item["revision"] = revision
                exported_bytes += len(json.dumps(item, ensure_ascii=False,
                    separators=(",", ":")).encode("utf-8"))
                if exported_bytes > SNAPSHOT_MAX_BYTES:
                    raise EmbedError("source_snapshot_too_large", 413)
                revisions.append(revision)
        identity = {"contract_version": CONTRACT_VERSION, "snapshot_version": SNAPSHOT_VERSION,
            "app_id": scope.app_id, "subject": scope.subject,
            "conversation_id": scope.conversation_id, "context_id": scope.context_id,
            "context_ref": context_ref, "assistant_id": scope.assistant_id,
            "kind": "messages", "message_count": size["message_count"],
            "content_bytes": size["content_bytes"], "complete": True}
        if _revision({**identity, "message_revisions": revisions}) != prepared.source_revision:
            raise EmbedError("prepared_context_source_changed", 409)

    async def status(self, identity, conversation_id: int, context_ref: str | None) -> dict:
        """Return the authorized CAS version, never prepared text or freshness."""
        async with self.store.connection(readonly=True) as connection:
            await connection.execute("BEGIN")
            scope = await self.sources._scope(connection, identity, conversation_id, context_ref)
            row = await _one(connection, "SELECT prepared_context_json FROM APPLICATION_CONVERSATIONS "
                "WHERE conversation_id=?", (scope.conversation_id,))
            stored = json.loads(row["prepared_context_json"]) if row["prepared_context_json"] else None
            prepared = (stored or {}).get("prepared") or {}
            return {"conversation_id": scope.conversation_id, "version": stored["version"] if stored else 0,
                "artifact_ref": prepared.get("artifact_ref"), "artifact_sha256": prepared.get("artifact_sha256")}

    async def update(self, identity, body: PreparedContextUpdate) -> dict:
        digest = _digest(_json({"kind": "prepared_context", "body": body.model_dump()}))
        async with self.store.transaction() as connection:
            scope = await self.sources._scope(connection, identity, body.conversation_id, body.context_ref)
            key = (scope.app_id, scope.subject, body.operation_id)
            prior = await _one(connection, """SELECT request_hash,result_json FROM APPLICATION_OPERATIONS
                WHERE app_id=? AND subject=? AND operation_id=?""", key)
            if prior:
                if prior["request_hash"] != digest:
                    raise EmbedError("idempotency_conflict", 409)
                # This is the immutable delivery receipt, not a freshness claim.
                return json.loads(prior["result_json"])
            row = await _one(connection, "SELECT prepared_context_json FROM APPLICATION_CONVERSATIONS "
                "WHERE conversation_id=?", (scope.conversation_id,))
            stored = json.loads(row["prepared_context_json"]) if row["prepared_context_json"] else None
            version = stored["version"] if stored else 0
            if version != body.expected_version:
                raise EmbedError("version_conflict", 409)
            if body.prepared is not None:
                await self._validate_prefix(connection, scope, body.context_ref, body.prepared)
            value = {"version": version + 1, "prepared": body.prepared.model_dump() if body.prepared else None}
            receipt = {"conversation_id": scope.conversation_id, "version": value["version"],
                "artifact_ref": body.prepared.artifact_ref if body.prepared else None,
                "artifact_sha256": body.prepared.artifact_sha256 if body.prepared else None,
                "source_revision": body.prepared.source_revision if body.prepared else None,
                "covered_message_count": len(body.prepared.messages) if body.prepared else 0}
            await connection.execute("UPDATE APPLICATION_CONVERSATIONS SET prepared_context_json=? "
                "WHERE conversation_id=?", (_json(value), scope.conversation_id))
            await connection.execute("INSERT INTO APPLICATION_OPERATIONS VALUES (?,?,?,?,?,?)",
                (*key, digest, scope.conversation_id, _json(receipt)))
            return receipt

    async def load(self, connection, *, conversation_id: int, user_id: int) -> dict | None:
        """Read only with current application authorization and prefix validation.

        The caller must admit the delivered text plus every subsequent confirmed
        message to its own model. A delivery receipt alone never proves that fit.
        """
        scope = await self.applications.authorize_runtime_conversation(connection, user_id, conversation_id)
        if scope is None:
            raise EmbedError("not_found", 404)
        if not scope.capabilities.get("text"):
            raise EmbedError("application_capability_denied", 403)
        row = await _one(connection, """SELECT b.prepared_context_json,p.context_ref
            FROM APPLICATION_CONVERSATIONS b JOIN APPLICATION_PARTICIPANTS p
            USING(app_id,context_id,subject) WHERE b.conversation_id=?""", (conversation_id,))
        stored = json.loads(row["prepared_context_json"]) if row["prepared_context_json"] else None
        if stored is None or stored["prepared"] is None:
            return None
        prepared = PreparedContext.model_validate(stored["prepared"])
        await self._validate_prefix(connection, scope, row["context_ref"], prepared)
        return {"version": stored["version"], **prepared.model_dump()}
