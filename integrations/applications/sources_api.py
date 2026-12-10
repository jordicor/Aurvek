"""Server source access; a reference never grants permission by itself."""
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import Field

from integrations.embed.identity import get_embed_store
from integrations.embed.models import AppConfig, DelegatedRequest
from .api import ApplicationRoute
from .authentication import application_backend_client
from .models import CONTRACT_VERSION, ConversationId, ExternalReference
from .sources import ApplicationSourceService
from .prepared_context import ApplicationPreparedContextService, PreparedContextUpdate


class ConversationSourceBody(DelegatedRequest):
    conversation_id: ConversationId
    context_ref: ExternalReference | None


class SourceListBody(ConversationSourceBody):
    kind: Literal["messages", "attachments", "generated_media", "handoffs"] = "messages"
    limit: int = Field(default=50, ge=1, le=100, strict=True)
    cursor: str | None = Field(default=None, max_length=1024)


class SourceContentBody(ConversationSourceBody):
    source_ref: str = Field(min_length=3, max_length=192, pattern=r"^(attachment|generated|phone_audio):[A-Za-z0-9_-]+$")


class ConversationSnapshotBody(ConversationSourceBody):
    mode: Literal["snapshot", "revision"] = "snapshot"


router = APIRouter(prefix="/api/applications/v1", route_class=ApplicationRoute)


@router.post("/conversation-sources")
async def conversation_sources(body: SourceListBody, app: AppConfig = Depends(application_backend_client)):
    store = get_embed_store()
    identity = await store.inspect_identity(app.app_id, body.delegated_credential)
    return await ApplicationSourceService(store).list_sources(identity, body.conversation_id, body.context_ref,
        kind=body.kind, limit=body.limit, cursor=body.cursor)


@router.post("/conversation-snapshot")
async def conversation_snapshot(body: ConversationSnapshotBody, app: AppConfig = Depends(application_backend_client)):
    store = get_embed_store()
    identity = await store.inspect_identity(app.app_id, body.delegated_credential)
    return await ApplicationSourceService(store).conversation_snapshot(
        identity, body.conversation_id, body.context_ref, mode=body.mode)


@router.post("/source-content")
async def source_content(body: SourceContentBody, app: AppConfig = Depends(application_backend_client)):
    store = get_embed_store()
    identity = await store.inspect_identity(app.app_id, body.delegated_credential)
    return await ApplicationSourceService(store).source_content(identity, body.conversation_id, body.context_ref, body.source_ref)


class PreparedContextBody(DelegatedRequest, PreparedContextUpdate):
    pass


class PreparedContextRoute(ApplicationRoute):
    # Full coverage can contain 5,000 message revisions plus an 8 MiB note.
    # Keep other private operations on their existing 32 KiB limit.
    max_body_bytes = 10 * 1024 * 1024


prepared_router = APIRouter(route_class=PreparedContextRoute)


@prepared_router.post("/conversation-prepared-context")
async def conversation_prepared_context(body: PreparedContextBody, app: AppConfig = Depends(application_backend_client)):
    store = get_embed_store()
    identity = await store.inspect_identity(app.app_id, body.delegated_credential)
    update = PreparedContextUpdate.model_validate(body.model_dump(exclude={"delegated_credential"}))
    result = await ApplicationPreparedContextService(store).update(identity, update)
    return {"contract_version": CONTRACT_VERSION, **result}


@router.post("/conversation-prepared-context-status")
async def conversation_prepared_context_status(body: ConversationSourceBody,
                                              app: AppConfig = Depends(application_backend_client)):
    store = get_embed_store()
    identity = await store.inspect_identity(app.app_id, body.delegated_credential)
    result = await ApplicationPreparedContextService(store).status(identity, body.conversation_id, body.context_ref)
    return {"contract_version": CONTRACT_VERSION, **result}


router.include_router(prepared_router)
