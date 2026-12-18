"""Application admission shared by native web and non-browser channels.

Channel attribution is a snapshot, never a credential. Re-resolve live scope
before starting each turn; persistence/settlement can retain that admitted scope.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import wraps
from inspect import signature
from typing import TYPE_CHECKING, Any

from integrations.applications.models import ApplicationContext
from integrations.embed.models import EmbedError

if TYPE_CHECKING:
    from ai_runtime.channel_turns import ChannelContext, TurnKey
    from integrations.applications.service import ApplicationService

_SCOPE_FIELDS = (
    "app_id", "subject", "user_id", "context_id", "assistant_id",
    "prompt_id", "conversation_id",
)


@dataclass(frozen=True, slots=True)
class _TurnAdmission:
    """Server-verified admission result scoped strictly to one active turn."""
    user_id: int
    conversation_id: int
    channel: str
    input_origin: str | None
    persistence: str
    input_perception: str | None
    ingest_only: bool
    has_attachments: bool
    required_capability: str
    application: ApplicationContext | None
    application_channel: Any = None
    operation_id: str | None = None
    native_audio_bridge: Any = None
    turn_key: TurnKey | None = None
    owner_task: asyncio.Task | None = field(default_factory=asyncio.current_task, repr=False)


_turn_admission: ContextVar[_TurnAdmission | None] = ContextVar(
    "application_turn_admission",
    default=None,
)


@contextmanager
def _bind_turn_admission(admission: _TurnAdmission | None):
    token = _turn_admission.set(admission)
    try:
        yield admission
    finally:
        _turn_admission.reset(token)


def _match_turn_admission(
    *,
    conversation_id: int,
    user_id: int,
    channel_context: ChannelContext,
    has_attachments: bool,
    required_capability: str,
) -> ChannelContext | None:
    """Reuse this turn's server-resolved admission when every scope input matches."""
    admitted = _turn_admission.get()
    # A child task inherits ContextVars and can outlive this turn. It must
    # perform fresh admission instead of retaining the parent's authorization.
    if admitted is None or admitted.owner_task is not asyncio.current_task():
        return None
    if (
        admitted.user_id != int(user_id)
        or admitted.conversation_id != int(conversation_id)
        or admitted.channel != channel_context.channel
        or admitted.input_origin != channel_context.input_origin
        or admitted.persistence != channel_context.persistence
        or admitted.input_perception != channel_context.input_perception
        or admitted.ingest_only != channel_context.ingest_only
        or admitted.turn_key != channel_context.turn_key
        or admitted.application_channel is not channel_context.application_channel
        or admitted.native_audio_bridge is not channel_context.provenance.get("native_audio_bridge")
    ):
        return None
    if has_attachments and not admitted.has_attachments:
        return None
    supplied = channel_context.application
    if admitted.application is None:
        if supplied is not None:
            raise EmbedError("application_scope_mismatch", 403)
        return channel_context
    if (
        required_capability != admitted.required_capability
        and not admitted.application.capabilities.get(required_capability, False)
    ):
        raise EmbedError("application_capability_denied", 403)
    if supplied is not None and any(
        getattr(supplied, key) != getattr(admitted.application, key) for key in _SCOPE_FIELDS
    ):
        raise EmbedError("application_scope_mismatch", 403)
    from .billing import current_application_operation
    operation = current_application_operation(user_id)
    if admitted.operation_id is not None:
        if operation is None or operation.operation_id != admitted.operation_id:
            return None
    from .activity import check_application_admission
    check_application_admission(conversation_id, operation)
    resolved = admitted.application
    if operation is not None:
        if operation.scope.conversation_id != conversation_id:
            raise EmbedError("application_scope_mismatch", 403)
        resolved = replace(resolved, payer_user_id=operation.payer_user_id)
    return replace(channel_context, application=resolved)


async def resolve_turn_admission(
    connection: Any,
    *,
    conversation_id: int,
    user_id: int,
    channel_context: ChannelContext,
    has_attachments: bool = False,
    required_capability: str = "text",
    service: ApplicationService | None = None,
) -> ChannelContext:
    """Reuse an active turn's server-verified admission or perform fresh admission."""
    if service is None:
        reused = _match_turn_admission(
            conversation_id=conversation_id,
            user_id=user_id,
            channel_context=channel_context,
            has_attachments=has_attachments,
            required_capability=required_capability,
        )
        if reused is not None:
            return reused
    return await admit_application_turn(
        connection,
        conversation_id=conversation_id,
        user_id=user_id,
        channel_context=channel_context,
        has_attachments=has_attachments,
        required_capability=required_capability,
        service=service,
    )


async def authorize_application_read(
    connection: Any,
    conversation_id: int,
    user_id: int,
    *,
    service: ApplicationService | None = None,
) -> ApplicationContext | None:
    """Revalidate a durable application binding before exposing native resources."""
    if service is None:
        from integrations.applications.service import ApplicationService
        from integrations.embed.identity import get_embed_store

        service = ApplicationService(get_embed_store())
    return await service.authorize_runtime_conversation(
        connection, user_id, conversation_id,
    )


async def admit_application_turn(
    connection: Any,
    *,
    conversation_id: int,
    user_id: int,
    channel_context: ChannelContext,
    has_attachments: bool = False,
    required_capability: str = "text",
    service: ApplicationService | None = None,
) -> ChannelContext:
    """Validate durable ownership and return immutable, server-resolved scope."""
    resolved = await authorize_application_read(
        connection, conversation_id, user_id, service=service,
    )
    supplied = channel_context.application
    if supplied is not None:
        # A channel may retain attribution across turns, but cannot move it to
        # another app/context/assistant or attach it to an ordinary native chat.
        if resolved is None or any(
            getattr(supplied, key) != getattr(resolved, key) for key in _SCOPE_FIELDS
        ):
            raise EmbedError("application_scope_mismatch", 403)
    if resolved is None:
        return channel_context
    if (not resolved.capabilities.get("text", False)
            or not resolved.capabilities.get(required_capability, False)):
        raise EmbedError("application_capability_denied", 403)
    if channel_context.channel in {'web', 'device'}:
        native_voice = (channel_context.input_origin in {'web.live_voice', 'device.live_voice'}
                        and channel_context.persistence == 'delegation'
                        and channel_context.input_perception == 'transcript_only'
                        and getattr(channel_context.provenance.get('native_audio_bridge'),
                                    '_aurvek_internal_realtime_bridge', False))
        live_voice = native_voice or (channel_context.input_origin == 'web.live_voice'
                      and channel_context.persistence == 'deferred'
                      and channel_context.input_perception == 'transcript_only')
        if ((has_attachments and not resolved.capabilities.get('attachments')) or channel_context.ingest_only
                or (channel_context.channel == 'device' and not native_voice)
                or (channel_context.input_perception != 'text' and not live_voice)
                or (live_voice and not all(resolved.capabilities.get(key)
                                          for key in ('voice', 'stt', 'tts')))):
            raise EmbedError('application_capability_denied', 403)
    elif channel_context.channel in {'phone', 'whatsapp', 'telegram'}:
        from .channels import get_application_channel_service
        admission = channel_context.application_channel
        if admission is None:
            raise EmbedError('application_channel_required', 403)
        await get_application_channel_service().revalidate(
            connection, admission, require_current_route=channel_context.channel != 'phone',
            require_current_identity=True,
            capability=channel_context.channel)
        if (has_attachments and not resolved.capabilities.get('attachments')
                or channel_context.input_perception != 'text' and not resolved.capabilities.get('stt')):
            raise EmbedError('application_capability_denied', 403)
    else:
        raise EmbedError('application_capability_denied', 403)
    from .billing import current_application_operation
    operation = current_application_operation(user_id)
    from .activity import check_application_admission
    check_application_admission(conversation_id, operation)
    if operation is not None:
        if operation.scope.conversation_id != conversation_id:
            raise EmbedError("application_scope_mismatch", 403)
        resolved = replace(resolved, payer_user_id=operation.payer_user_id)
    return replace(channel_context, application=resolved)


def application_billing_turn(function):
    """Admit app funding before canonical preflight, including direct callers.

    Native requests keep their existing route-level guard. An app request owns
    one frozen operation through both preflight and the deferred response body.
    """
    parameters = signature(function)

    @wraps(function)
    async def guarded(*args, **kwargs):
        from ai_runtime.channel_turns import ChannelContext
        from billing.usage_reservations import serialize_user_billing_response
        from fastapi.responses import JSONResponse
        from .billing import admit_application_billing, current_application_operation
        from .activity import (
            begin_application_admission, bind_application_admission,
            end_application_operation,
        )

        values = parameters.bind(*args, **kwargs)
        user = values.arguments["current_user"]
        conversation_id = values.arguments["conversation_id"]
        context = values.arguments.get("channel_context")
        from integrations.live.control import live_control_for_context
        if (values.arguments.get("runtime_llm_id") is not None
                and (context is None or context.channel != "phone")
                and live_control_for_context(context, user_id=user.id, conversation_id=conversation_id) is None):
            # Preserve the canonical syntactic rejection before database access.
            return await function(*args, **kwargs)
        operation = current_application_operation(user.id)
        admission = None
        try:
            if operation is not None:
                if operation.scope.conversation_id != conversation_id:
                    raise EmbedError("application_scope_mismatch", 403)
                return await function(*args, **kwargs)
            # Use the canonical runtime's connection factory; no independent
            # connection to another database during isolated runtime tests.
            connect = function.__globals__["get_db_connection"]
            has_attachments = bool(values.arguments.get("files") or values.arguments.get("attachment_refs"))
            async with connect(readonly=True) as connection:
                context = values.arguments.get("channel_context") or ChannelContext(
                    channel="whatsapp" if values.arguments.get("is_whatsapp") else "web")
                context = await admit_application_turn(
                    connection, conversation_id=conversation_id, user_id=user.id,
                    channel_context=context,
                    has_attachments=has_attachments,
                )
                if context.application is not None:
                    admission = begin_application_admission(context.application)
            if context.application is None:
                turn_admission = _TurnAdmission(
                    user_id=int(user.id),
                    conversation_id=int(conversation_id),
                    channel=context.channel,
                    input_origin=context.input_origin,
                    persistence=context.persistence,
                    input_perception=context.input_perception,
                    ingest_only=context.ingest_only,
                    has_attachments=has_attachments,
                    required_capability="text",
                    application=None,
                    application_channel=context.application_channel,
                    native_audio_bridge=context.provenance.get("native_audio_bridge"),
                    turn_key=context.turn_key,
                )
                with _bind_turn_admission(turn_admission):
                    return await function(*args, **kwargs)
            from .background_context import current_background
            background = current_background()
            if background is not None:
                if not background.matches(context.application) or background.prepare_message is None:
                    raise EmbedError("application_scope_mismatch", 403)
                values.arguments["text_plain"] = await background.prepare_message(context.application)
            operation = await admit_application_billing(context.application)
            if background is not None:
                from .background import associate_native_operation
                from integrations.embed.identity import get_embed_store
                await associate_native_operation(get_embed_store(), background, operation)
            from .external_execution import guarded_response
            if operation.mode == "external" and (context.channel != "web"
                    or context.input_perception != "text" or context.ingest_only
                    or values.arguments.get("files") or values.arguments.get("attachment_refs")
                    or function.__module__ != "ai_runtime.messages"):
                raise EmbedError("external_execution_text_only", 409)
            bind_application_admission(admission, operation)
            admitted_context = replace(context, application=operation.scope)
            values.arguments["channel_context"] = admitted_context
            turn_admission = _TurnAdmission(
                user_id=int(user.id),
                conversation_id=int(conversation_id),
                channel=admitted_context.channel,
                input_origin=admitted_context.input_origin,
                persistence=admitted_context.persistence,
                input_perception=admitted_context.input_perception,
                ingest_only=admitted_context.ingest_only,
                has_attachments=has_attachments,
                required_capability="text",
                application=operation.scope,
                application_channel=admitted_context.application_channel,
                operation_id=operation.operation_id,
                native_audio_bridge=admitted_context.provenance.get("native_audio_bridge"),
                turn_key=admitted_context.turn_key,
            )
            with _bind_turn_admission(turn_admission):
                return await serialize_user_billing_response(
                    user.id, guarded_response(operation, function(*values.args, **values.kwargs),
                                              request=values.arguments.get("request")), application_operation=operation)
        except EmbedError as exc:
            return JSONResponse({"success": False, "error_code": exc.code, "message": exc.code},
                                status_code=exc.status_code)
        finally:
            end_application_operation(admission)

    @wraps(function)
    async def queued(*args, **kwargs):
        from .activity import priority_admission
        from .billing import current_application_operation
        values = parameters.bind(*args, **kwargs)
        if current_application_operation(values.arguments["current_user"].id) is not None:
            return await guarded(*args, **kwargs)
        async with priority_admission(values.arguments["conversation_id"]):
            return await guarded(*args, **kwargs)

    return queued
