import asyncio
import inspect
import math
from contextlib import aclosing
from integrations.embed.models import EmbedError as ApplicationRuntimeError

from ai_runtime.dependencies import *
from llm_catalog import normalize_runtime_capability
from chat.services.message_requests import unavailable_model_response
from billing.usage_reservations import (
    ai_reservation_provider_started,
    BillingReservationError,
    InsufficientBalanceError,
    VariableBillingRates,
    estimate_customer_charge_from_api_cost,
    estimate_structured_billing_tokens,
    get_user_billing_availability,
    get_variable_billing_rates,
    refund_fixed_usage,
    reserve_ai_usage,
    revalidate_user_billing,
    extend_ai_reservation,
    settle_accumulated_ai_reservation_usage,
)
from storage_quota import StorageQuotaExceededError, platform_reply_quota_message
from tools import tools
from ai_runtime.attachments.media import format_image_for_provider, hydrate_image_for_context
from ai_runtime.attachments.pdf import (
    _decode_pdf_retry_token,
    _drop_pdf_blocks_from_context,
    _estimate_pdf_input_tokens_for_preflight,
    _extract_pdf_metadata_from_context_messages,
    _extract_pdf_metadata_from_saved_message,
    _merge_pdf_error_metadata,
    _messages_have_saved_pdfs,
    _pdf_upload_too_large_payload,
    _ranged_pdf_warning_text,
    _validate_pdf_retry_upload,
    format_pdf_for_provider,
    hydrate_pdf_for_context,
)
from ai_runtime.attachments.text_files import text_file_block_to_text_for_context
from ai_runtime.memory.context import _context_messages_for_memory_provider, _resolve_memory_context
from ai_runtime.perf_trace import ChatPerfTrace
from ai_runtime.reasoning import (
    ReasoningSelection,
    ReasoningValidationError,
    parse_reasoning_selection,
    resolve_and_validate,
)
from integrations.telephony.openai_realtime_billing import (
    OpenAIRealtimePreflight,
    calculate_openai_realtime_preflight,
)
from memory.health import get_user_memory_health_snapshot, should_surface_memory_health
from ai_runtime.billing import assert_billable_claude_system_key
from ai_runtime.config import (
    LIVE_VOICE_INPUT_ORIGINS,
    NATIVE_SEARCH_PROVIDERS,
    limit_live_voice_output,
    _log_output_limit_decision,
    _model_output_cap,
)
from ai_runtime.context.assembly import (
    apply_rate_limit,
    build_assistant_prompt_context,
    build_full_prompt_context,
    check_own_only_gransabio,
    run_input_moderation,
    update_chat_name_if_empty,
)
from ai_runtime.context.formatting import _format_messages_for_provider
from ai_runtime.context.history import (
    apply_no_memory_context_budget, deduplicate_history_attachments, expand_history_text_files,
    local_history_limits, mark_repeated_attachment, read_chat_history,
)
from ai_runtime.context.history_time import history_zone, time_guidance
from ai_runtime.context.message_provenance import (
    merge_internal_turn_context,
    prepare_trusted_input_context,
    render_current_input_context,
)
from ai_runtime.context.system import assemble_system_prompt, get_effective_blocks
from ai_runtime.context.warmup import (
    _build_warmup_cache_key_from_state,
    _copy_warmup_context_messages,
)
from ai_runtime.channel_turns import (
    ChannelContext,
    DuplicateChannelTurnError,
    StaleChannelTurnError,
    bind_channel_turn,
    channel_turn_registry,
    current_channel_turn,
)
from ai_runtime.persistence.messages import (
    _current_scratchpad_turn,
    ScratchpadTurnContext,
    bind_annotations_turn,
    bind_scratchpad_turn,
    current_annotations_turn,
    current_scratchpad_turn,
    persistence_error_payload,
    persistence_result_payload,
    save_content_to_db,
    save_interrupted_channel_turn,
)
from chat.services.annotations import (
    AnnotationValidationError,
    build_annotations_system_instruction,
    context_messages_have_annotations,
    extract_annotation_preview_text,
    format_message_with_annotations,
    has_annotations_column,
    parse_and_validate_annotations,
    serialize_annotations,
)
from chat.services.scratchpad import (
    SCRATCHPAD_UNAVAILABLE_CODE,
    ScratchpadError,
    is_scratchpad_conversation,
    validate_scratchpad_thread,
)
from integrations.embed.context import is_embed_request
from ai_runtime.providers.claude import call_claude_api
from ai_runtime.providers.gemini import call_gemini_api
from ai_runtime.providers.kimi import call_kimi_api
from ai_runtime.providers.minimax import call_minimax_api
from ai_runtime.providers.openai_chat import call_o1_api
from ai_runtime.providers.openai_responses import call_gpt_responses_api
from ai_runtime.providers.openrouter import call_openrouter_api
from ai_runtime.providers.xai import call_xai_responses_api
from ai_runtime.streaming import _stream_with_sse_keepalives
from ai_runtime.tooling.catalog import tools_in_app
from ai_runtime.tooling.execution import (
    APPLICATION_HTTP_TIMEOUT_SECONDS,
    MAX_HELP_LOOKUP_CALLS,
    MAX_NATIVE_SEARCH_ROUNDS,
    MAX_PARALLEL_TOOL_CALLS,
    MAX_SCRATCHPAD_SEARCH_ROUNDS,
    PARALLEL_SAFE_TOOLS,
    REPEATED_TOOL_CALL_RESULT,
    TOOL_CALL_SERIALIZATION_BYTES_PER_OUTPUT_TOKEN,
    TOOL_RESULT_MAX_BYTES,
    ToolLoop,
    _build_tool_batch_response_messages,
    _build_tool_response_messages,
    _resolve_tool_call_billing_usage,
    attach_tool_budget_notice,
    build_tool_call_budget_guidance,
    extract_tool_batch_from_event,
    finish_pending_realtime_tool_output,
    handle_function_call,
    truncate_tool_result_for_ai,
)
from ai_runtime.tooling.formatters import (
    tools_for_claude,
    tools_for_gemini,
    tools_for_openai,
    tools_for_openai_responses,
    tools_for_xai_responses,
)
from ai_runtime.watchdog.prompting import (
    _build_escalated_hint_block,
    _sanitize_watchdog_directive,
    prepare_pre_watchdog_and_model_prompt,
)
from ai_runtime.watchdog.takeover import watchdog_takeover_response
from integrations.telephony.tooling import phone_tools_for_context
from integrations.live.control import live_tools_for_context
from llm_catalog import normalize_capabilities


# --- Storage-quota skip signalling ------------------------------------------


def _sha1_hexdigest(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def _preflight_pdf_data(
    pdf_data: bytes,
    retry_payload: dict | None,
) -> tuple[int, str | None]:
    page_count = validate_pdf(pdf_data, enforce_page_limit=False)
    retry_error = (
        _validate_pdf_retry_upload(retry_payload, pdf_data, page_count)
        if retry_payload
        else None
    )
    return page_count, retry_error


def _prepare_pdf_data_for_message(
    pdf_data: bytes,
    *,
    range_requested: bool,
    page_start: int | None,
    page_end: int | None,
) -> tuple[bytes, str, int, int]:
    original_pdf_hash = _sha1_hexdigest(pdf_data)
    page_count = validate_pdf(
        pdf_data,
        enforce_page_limit=not range_requested,
    )
    original_page_count = page_count
    if range_requested:
        pdf_data, page_count, original_page_count = extract_pdf_page_range(
            pdf_data,
            page_start,
            page_end,
        )
    return (
        pdf_data,
        original_pdf_hash,
        page_count,
        original_page_count,
    )


def _encode_pdf_data_for_message(
    pdf_data: bytes,
    extract_text: bool,
) -> tuple[str, str | None]:
    pdf_b64 = base64.b64encode(pdf_data).decode("utf-8")
    extracted_text = extract_pdf_text_local(pdf_data) if extract_text else None
    return pdf_b64, extracted_text


# process_save_message runs the upload gate deep inside create_pending_* (via
# file_storage). When an inbound platform/device attachment is quota-rejected it
# is skipped rather than aborting the whole message, and the fact is stamped on
# the returned response as headers. serialize_user_billing_response copies
# raw_headers into its wrapper, so the Telegram/WhatsApp handlers recover the
# notice from either the streaming success response or the media-only 413.
STORAGE_QUOTA_SKIP_HEADER = "X-Storage-Quota-Exceeded"
STORAGE_QUOTA_USAGE_HEADER = "X-Storage-Quota-Usage-Bytes"
STORAGE_QUOTA_LIMIT_HEADER = "X-Storage-Quota-Limit-Bytes"


def _ingest_terminal_payload(user_message_id: int | None) -> dict:
    if user_message_id is None:
        return persistence_error_payload()
    return {
        "terminal": "queued_for_active_phone",
        "message_id": int(user_message_id),
    }


def _stale_channel_terminal_payload(*, persistence_error: bool = False) -> dict:
    payload = {"terminal": "stale_channel_turn"}
    if persistence_error:
        payload.update(persistence_error_payload())
    return payload


def _has_trusted_realtime_phone_bridge(context: ChannelContext) -> bool:
    """Accept the native route only with the server-created phone bridge."""

    bridge = context.provenance.get("native_audio_bridge")
    return bool(
        context.channel == "phone"
        and context.persistence == "deferred"
        and getattr(
            bridge,
            "_aurvek_internal_realtime_bridge",
            False,
        )
        is True
    )


async def _openai_realtime_customer_preflight(
    *,
    model: str,
    text_input_tokens: int,
    captured_pcmu_bytes: int,
    byok: bool,
    user_id: int,
    prompt_id: int | None,
) -> tuple[OpenAIRealtimePreflight, float, float]:
    """Convert Realtime raw bounds into customer input/output charges."""

    estimate = calculate_openai_realtime_preflight(
        model=model,
        text_input_tokens=text_input_tokens,
        captured_pcmu_bytes=captured_pcmu_bytes,
        byok=byok,
    )
    maximum_input_charge = await estimate_customer_charge_from_api_cost(
        user_id=user_id,
        prompt_id=prompt_id,
        api_cost=estimate.input_api_cost,
        maximum_tokens=estimate.markup_tokens,
    )
    maximum_output_rate = await estimate_customer_charge_from_api_cost(
        user_id=user_id,
        prompt_id=prompt_id,
        api_cost=estimate.output_api_cost_per_token,
        maximum_tokens=1,
    )
    return estimate, maximum_input_charge, maximum_output_rate


def _storage_quota_skip_headers(exc: StorageQuotaExceededError) -> dict[str, str]:
    return {
        STORAGE_QUOTA_SKIP_HEADER: "1",
        STORAGE_QUOTA_USAGE_HEADER: str(exc.usage_bytes),
        STORAGE_QUOTA_LIMIT_HEADER: str(exc.quota_bytes),
    }


def storage_quota_notice_from_response(response, *, translator=None) -> str | None:
    """Platform reply string if ``response`` carries the quota-skip header, else None.

    Lets the Telegram/WhatsApp handlers tell the user a file could not be
    received because their storage is full, without the header ever mattering to
    the web SSE consumer (which ignores it).
    """
    headers = getattr(response, "headers", None)
    if headers is None or headers.get(STORAGE_QUOTA_SKIP_HEADER) != "1":
        return None
    try:
        usage_bytes = int(headers.get(STORAGE_QUOTA_USAGE_HEADER) or 0)
        quota_bytes = int(headers.get(STORAGE_QUOTA_LIMIT_HEADER) or 0)
    except (TypeError, ValueError):
        return None
    return platform_reply_quota_message(usage_bytes, quota_bytes, translator=translator)


async def _load_prompt_runtime_policy(conn, prompt_id: int | None) -> dict:
    from integrations.realtime.configuration import CONFIG_COLUMNS, load_prompt_configuration
    if prompt_id is None:
        return dict.fromkeys(CONFIG_COLUMNS)
    return await load_prompt_configuration(conn, prompt_id)


def _stored_reasoning_selection(value) -> ReasoningSelection:
    if value is None:
        return ReasoningSelection()
    try:
        decoded = orjson.loads(value) if isinstance(value, (str, bytes)) else value
    except orjson.JSONDecodeError as exc:
        raise ReasoningValidationError("stored prompt reasoning is invalid") from exc
    return parse_reasoning_selection(decoded)


from integrations.applications.runtime import application_billing_turn


@application_billing_turn
async def process_save_message(
    request: Request | None,
    conversation_id: int,
    current_user: User,
    text_compressed: Optional[bytes] = None,  # bytes instead of UploadFile
    text_plain: Optional[str] = None,
    files: Optional[List[dict]] = None,  # dict with 'data', 'content_type', 'filename'
    full_response: bool = False,
    is_whatsapp: bool = False,
    reasoning_selection: ReasoningSelection | dict | str | None = None,
    thinking_budget_tokens: Optional[int] = None,
    user_api_keys: Optional[dict] = None,  # User's custom API keys
    prevalidated: bool = False,
    pdf_page_start: Optional[int] = None,
    pdf_page_end: Optional[int] = None,
    pdf_retry_token: Optional[str] = None,
    attachment_refs: Optional[list[str]] = None,
    strip_device_action_blocks: bool = False,
    expected_llm_id: Optional[int] = None,
    runtime_llm_id: Optional[int] = None,
    channel_context: ChannelContext | None = None,
    thread_id: Optional[int] = None,
    scratchpad_prompt_id: Optional[int] = None,
    scratchpad_prompt_explicit: bool = False,
    annotations: Optional[str | list[dict]] = None,
):
    """
    Pure business logic function for processing and saving messages.
    No FastAPI dependencies (Form, File, Depends).
    """
    logger.debug("enters into process_save_message")
    from chat.services.localization import chat_translator
    ui_translator = chat_translator(current_user)
    if channel_context is None:
        channel_context = ChannelContext(
            channel="whatsapp" if is_whatsapp else "web",
            persistence="immediate",
        )
    runtime_kind = "standard"
    live_control = None
    if runtime_llm_id is not None and channel_context.channel in {"web", "device"}:
        from integrations.live.control import LiveSessionControl
        control = channel_context.provenance.get("live_session_control")
        if isinstance(control, LiveSessionControl) and control.matches(
                channel_context, user_id=current_user.id, conversation_id=conversation_id):
            live_control = control
    if runtime_llm_id is not None:
        if channel_context.channel != "phone" and live_control is None:
            return JSONResponse(
                content={
                    "success": False,
                    "error_code": "runtime_model_override_forbidden",
                    "message": "A runtime model override requires an authorized real-time turn.",
                },
                status_code=403,
            )
        if isinstance(runtime_llm_id, bool):
            return JSONResponse(
                content={"success": False, "message": "Invalid runtime model."},
                status_code=400,
            )
        try:
            runtime_llm_id = int(runtime_llm_id)
        except (TypeError, ValueError):
            return JSONResponse(
                content={"success": False, "message": "Invalid runtime model."},
                status_code=400,
            )
        if runtime_llm_id <= 0:
            return JSONResponse(
                content={"success": False, "message": "Invalid runtime model."},
                status_code=400,
            )
    perf_trace = ChatPerfTrace.from_request(request)
    perf_trace.mark("process_start", conversation_id=conversation_id, user_id=current_user.id)

    files = list(files or [])
    try:
        attachment_refs = parse_attachment_refs_value(attachment_refs)
    except ValueError as exc:
        return JSONResponse(content={'success': False, 'message': str(exc)}, status_code=400)

    try:
        parsed_annotations = parse_and_validate_annotations(annotations)
    except AnnotationValidationError as exc:
        return JSONResponse(
            content={'success': False, 'error_code': exc.error_code, 'message': str(exc)},
            status_code=400,
        )
    annotations_json = serialize_annotations(parsed_annotations)

    if (files or attachment_refs) and not current_user.can_send_files:
        return JSONResponse(
            content={'error_code': 'file_uploads_disabled', 'success': False, 'message': 'File uploads are not enabled for your account'},
            status_code=403
        )

    if not prevalidated:
        guard_response = await validate_message_request(
            request=request,
            current_user=current_user,
            is_whatsapp=(is_whatsapp or channel_context.channel != "web"),
        )
        if guard_response is not None:
            return guard_response

    global stop_signals, MAX_TOKENS
    # NOTE: stop_signals reset is deferred until AFTER the DB query resolves
    # gransabio_enabled_early. GranSabio resets inside generate_via_gransabio()
    # after lock acquisition; non-GranSabio resets below after the query.

    # Process the received message
    # Maximum decompressed message size: 10MB (protection against zip bombs)
    MAX_DECOMPRESSED_SIZE = 10 * 1024 * 1024
    # Maximum compressed input size: 1MB
    MAX_COMPRESSED_SIZE = 1 * 1024 * 1024

    try:
        if text_plain is not None:
            logger.debug(f"text_plain: {text_plain}")

            # If plain text exists, use it
            user_message = text_plain
        elif text_compressed is not None:
            logger.debug(f"text_compressed (bytes): {len(text_compressed)} bytes")

            # Check compressed size before decompression
            if len(text_compressed) > MAX_COMPRESSED_SIZE:
                return JSONResponse(content={'error_code': 'compressed_message_too_large', 'success': False, 'message': 'Compressed message too large'}, status_code=400)

            # If no plain text, assume a compressed file was sent
            # Use decompressobj with max_length to prevent zip bombs
            decompressor = zlib.decompressobj()
            decompressed = decompressor.decompress(text_compressed, max_length=MAX_DECOMPRESSED_SIZE)

            # Check if there's more data (indicates zip bomb attempt)
            if decompressor.unconsumed_tail:
                return JSONResponse(content={'error_code': 'message_too_large', 'success': False, 'message': 'Decompressed message exceeds size limit'}, status_code=400)

            user_message = decompressed.decode('utf-8')
        elif parsed_annotations:
            user_message = ""
        else:
            raise ValueError("[process_save_message] - No message provided")

        # Reject empty messages when no files or annotations are attached
        if (not user_message or not user_message.strip()) and not files and not attachment_refs and not parsed_annotations:
            raise ValueError("Message content cannot be empty")

        formatted_user_text = format_message_with_annotations(user_message, parsed_annotations)
        message_size = len(formatted_user_text.encode('utf-8'))
        perf_trace.mark(
            "message_parsed",
            message_chars=len(user_message),
            message_bytes=message_size,
            file_count=len(files or []),
            attachment_ref_count=len(attachment_refs or []),
        )
    except zlib.error as e:
        logger.error(f"[process_save_message] - Decompression error: {e}")
        return JSONResponse(content={'success': False, 'message': 'Invalid compressed data'}, status_code=400)
    except Exception as e:
        logger.error(f"Error processing the message: {e}")
        return JSONResponse(content={'success': False, 'message': f'Failed to process message: {str(e)}'}, status_code=400)

    message_list_to_save = []
    message_list_to_send = []
    pending_attachment_refs: list[str] = []
    discardable_attachment_refs: list[str] = []
    # Set when an inbound attachment is dropped because it would exceed the
    # user's storage quota. The message keeps processing; the skip is surfaced
    # to platform handlers via response headers (or a 413 for a media-only
    # message where every attachment was rejected).
    storage_quota_skip: StorageQuotaExceededError | None = None

    async def _attachment_error_response(message: str, status_code: int = 400):
        await discard_pending_attachments(discardable_attachment_refs, "message_upload_aborted")
        return JSONResponse(content={'success': False, 'message': message}, status_code=status_code)

    async def _attachment_json_error_response(content: dict, status_code: int = 400, headers: dict | None = None):
        await discard_pending_attachments(discardable_attachment_refs, "message_upload_aborted")
        return JSONResponse(content=content, status_code=status_code, headers=headers)

    logger.debug("Before entering into get_db_connection")

    await ensure_conversation_privacy_schema()

    # Use read-only connection for SELECT queries
    async with get_db_connection(readonly=True) as conn_ro:
        from integrations.applications.runtime import resolve_turn_admission
        from integrations.embed.models import EmbedError

        try:
            channel_context = await resolve_turn_admission(
                conn_ro, conversation_id=conversation_id, user_id=current_user.id,
                channel_context=channel_context,
                has_attachments=bool(files or attachment_refs),
            )
        except EmbedError as exc:
            return JSONResponse(
                content={"success": False, "error_code": exc.code, "message": exc.code},
                status_code=exc.status_code,
            )
        logger.info("right after get_db_connection")
        # Consolidate SQL queries into one
        async with conn_ro.execute('''
            SELECT c.locked, c.llm_id, c.user_id, c.chat_name,
                   CASE WHEN c.role_id IS NULL THEN ud.current_prompt_id ELSE c.role_id END AS effective_prompt_id,
                   c.active_extension_id,
                   (
                       SELECT COALESCE(MAX(m.id), 0)
                       FROM messages m
                       WHERE m.conversation_id = c.id
                   ) AS last_message_id,
                   L.machine, L.model, COALESCE(L.input_token_cost, 0), COALESCE(L.output_token_cost, 0),
                   COALESCE(L.max_output_tokens, 0), L.capabilities_json,
                   COALESCE(ep.enable_moderation, 0) AS enable_moderation,
                   COALESCE(ep.is_paid, 0) AS is_paid,
                   COALESCE(ep.gransabio_enabled, 0) AS gransabio_enabled,
                   COALESCE(c.is_incognito, 0) AS is_incognito,
                   COALESCE(L.enabled, 1) AS llm_enabled,
                   u.chat_time_context_enabled, u.timezone_name,
                   L.max_input_tokens, L.context_window_tokens
            FROM conversations c
            LEFT JOIN USERS u ON u.id = c.user_id
            JOIN LLM L ON c.llm_id = L.id
            LEFT JOIN USER_DETAILS ud ON ud.user_id = c.user_id
            LEFT JOIN PROMPTS ep ON ep.id = COALESCE(c.role_id, ud.current_prompt_id)
            WHERE c.id = ?
        ''', (conversation_id,)) as cursor:
            conversation_row = await cursor.fetchone()
            if not conversation_row:
                return JSONResponse(content={'error_code': 'conversation_not_found', 'success': False, 'message': 'Conversation not found.'}, status_code=404)

            (
                is_locked,
                conversation_llm_id,
                conversation_user_id,
                chat_name,
                effective_prompt_id,
                active_extension_id,
                last_message_id,
                machine,
                model,
                input_token_cost,
                output_token_cost,
                llm_max_output_tokens,
                llm_capabilities_json,
                enable_moderation,
                prompt_is_paid,
                gransabio_enabled_col,
                conversation_incognito,
                llm_enabled,
                time_enabled,
                timezone_name,
                max_input_tokens,
                context_window_tokens,
            ) = conversation_row
            model_info = {"max_input_tokens": max_input_tokens, "context_window_tokens": context_window_tokens}
            conversation_model_fence_id = int(conversation_llm_id)
            perf_trace.mark(
                "conversation_loaded",
                llm_id=conversation_llm_id,
                machine=machine,
                model=model,
                prompt_id=effective_prompt_id,
                incognito=bool(conversation_incognito),
            )

        conversation_incognito = bool(conversation_incognito)
        conversation_scratchpad = await is_scratchpad_conversation(conn_ro, conversation_id)
        if not conversation_scratchpad and scratchpad_prompt_explicit:
            return await _attachment_json_error_response(
                {
                    "success": False,
                    "error_code": SCRATCHPAD_UNAVAILABLE_CODE,
                    "message": ui_translator.t(f"chat_errors.{SCRATCHPAD_UNAVAILABLE_CODE}"),
                },
                status_code=400,
            )

        if conversation_scratchpad:
            role_cursor = await conn_ro.execute(
                "SELECT role_id FROM CONVERSATIONS WHERE id = ?",
                (conversation_id,),
            )
            role_row = await role_cursor.fetchone()
            if role_row is None or role_row[0] is None:
                # Never hijack a promptless scratchpad with USER_DETAILS.current_prompt_id.
                effective_prompt_id = None
                enable_moderation = 0
                prompt_is_paid = 0
                gransabio_enabled_col = 0
            else:
                effective_prompt_id = int(role_row[0])

        if is_locked:
            logger.info(f"Ignored message to conversation ID {conversation_id}, Locked state: {is_locked}")
            return JSONResponse(content={'error_code': 'conversation_locked', 'success': False, 'message': 'Conversation is locked.'}, status_code=403)

        if not full_response and current_user.id != conversation_user_id:
            logger.info(f"You cannot save messages to another user's conversation. current_user.id: {current_user.id}, conversation_user_id: {conversation_user_id}")
            return JSONResponse(content={'success': False, 'message': 'You cannot save messages to another user\'s conversation.'}, status_code=403)

        if thread_id is not None and not conversation_scratchpad:
            return await _attachment_json_error_response(
                {
                    "success": False,
                    "error_code": SCRATCHPAD_UNAVAILABLE_CODE,
                    "message": ui_translator.t(f"chat_errors.{SCRATCHPAD_UNAVAILABLE_CODE}"),
                },
                status_code=400,
            )

        if conversation_scratchpad:
            if (
                channel_context.application is not None
                or getattr(current_user, "embed_principal", None) is not None
                or (request is not None and is_embed_request(request))
            ):
                return await _attachment_json_error_response(
                    {
                        "success": False,
                        "error_code": "access_denied",
                        "message": ui_translator.t("chat_errors.access_denied"),
                    },
                    status_code=403,
                )
            validated_sp_thread: dict | None = None
            if thread_id is not None:
                try:
                    validated_sp_thread = await validate_scratchpad_thread(
                        conn_ro,
                        thread_id=thread_id,
                        conversation_id=conversation_id,
                        user_id=current_user.id,
                    )
                except ScratchpadError as exc:
                    return await _attachment_json_error_response(
                        {
                            "success": False,
                            "error_code": exc.code,
                            "message": ui_translator.t(f"chat_errors.{exc.code}"),
                        },
                        status_code=exc.status_code,
                    )
            if scratchpad_prompt_explicit:
                effective_prompt_id = int(scratchpad_prompt_id) if scratchpad_prompt_id is not None else None
            elif validated_sp_thread is not None:
                effective_prompt_id = (
                    int(validated_sp_thread["prompt_id"])
                    if validated_sp_thread.get("prompt_id") is not None
                    else None
                )

            if effective_prompt_id is None:
                enable_moderation = 0
                prompt_is_paid = 0
                gransabio_enabled_col = 0
            else:
                sp_prompt_cur = await conn_ro.execute(
                    """
                    SELECT COALESCE(enable_moderation, 0),
                           COALESCE(is_paid, 0),
                           COALESCE(gransabio_enabled, 0),
                           forced_llm_id,
                           allowed_llms
                    FROM PROMPTS
                    WHERE id = ?
                    """,
                    (effective_prompt_id,),
                )
                sp_prompt_row = await sp_prompt_cur.fetchone()
                if sp_prompt_row is None:
                    return await _attachment_json_error_response(
                        {
                            "success": False,
                            "error_code": "prompt_not_found",
                            "message": ui_translator.t("chat_errors.prompt_not_found"),
                        },
                        status_code=404,
                    )
                if channel_context.application is None:
                    from prompts import can_user_access_prompt
                    if not await can_user_access_prompt(current_user, effective_prompt_id, await conn_ro.cursor()):
                        return await _attachment_json_error_response(
                            {"success": False, "error_code": "prompt_access_denied", "message": "Access denied to this prompt."},
                            status_code=403,
                        )
                enable_moderation = sp_prompt_row[0]
                prompt_is_paid = sp_prompt_row[1]
                gransabio_enabled_col = sp_prompt_row[2]
                sp_forced_llm_id = int(sp_prompt_row[3]) if sp_prompt_row[3] is not None else None
                sp_allowed_llms = None
                if sp_prompt_row[4]:
                    try:
                        parsed_allowed = orjson.loads(sp_prompt_row[4])
                        if isinstance(parsed_allowed, list):
                            sp_allowed_llms = [int(x) for x in parsed_allowed if isinstance(x, (int, str)) and str(x).isdigit()]
                    except orjson.JSONDecodeError:
                        sp_allowed_llms = None
                if sp_forced_llm_id is not None and int(conversation_llm_id) != sp_forced_llm_id:
                    return await _attachment_json_error_response(
                        {
                            "success": False,
                            "error_code": "conversation_model_changed",
                            "message": ui_translator.t("chat_errors.conversation_model_changed"),
                            "llm_id": int(conversation_llm_id),
                            "model": model,
                        },
                        status_code=409,
                    )
                if sp_forced_llm_id is None and sp_allowed_llms and int(conversation_llm_id) not in sp_allowed_llms:
                    return await _attachment_json_error_response(
                        {
                            "success": False,
                            "error_code": "conversation_model_changed",
                            "message": ui_translator.t("chat_errors.conversation_model_changed"),
                            "llm_id": int(conversation_llm_id),
                            "model": model,
                        },
                        status_code=409,
                    )
            if bool(gransabio_enabled_col) or machine == "GranSabio":
                return await _attachment_json_error_response(
                    {
                        "success": False,
                        "error_code": SCRATCHPAD_UNAVAILABLE_CODE,
                        "message": ui_translator.t(f"chat_errors.{SCRATCHPAD_UNAVAILABLE_CODE}"),
                    },
                    status_code=400,
                )

        if effective_prompt_id and not conversation_scratchpad and channel_context.application is None:
            from prompts import can_user_access_prompt
            if not await can_user_access_prompt(current_user, effective_prompt_id, await conn_ro.cursor()):
                return await _attachment_json_error_response(
                    {"success": False, "error_code": "prompt_access_denied", "message": "Access denied to this prompt."},
                    status_code=403,
                )

        # Browser sends are bound to the exact provider/model identity that was
        # visible when the user pressed Send. Recheck inside the consolidated
        # business-logic read so a concurrent tab cannot switch the provider
        # after the route-level admission check. Direct platform integrations
        # intentionally omit this optional precondition.
        if (
            not channel_context.ingest_only
            and expected_llm_id is not None
            and conversation_model_fence_id != int(expected_llm_id)
        ):
            return JSONResponse(
                content={
                    'success': False,
                    'error_code': 'conversation_model_changed',
                    'message': 'The AI model changed in another session. Review it and send again.',
                    'llm_id': int(conversation_llm_id),
                    'model': model,
                },
                status_code=409,
            )

        if not channel_context.ingest_only and runtime_llm_id is None and not llm_enabled:
            return unavailable_model_response(conversation_llm_id, model)

        if (
            not channel_context.ingest_only
            and runtime_llm_id is None
            and "web" not in normalize_runtime_capability(
                machine, model, capabilities=orjson.loads(llm_capabilities_json or "{}")
            )["channels"]
        ):
            return JSONResponse(
                content={
                    "success": False,
                    "error_code": "model_voice_only",
                    "message": "This model only supports real-time voice. Choose a chat model.",
                },
                status_code=422,
            )

        prompt_runtime_policy = await _load_prompt_runtime_policy(
            conn_ro,
            effective_prompt_id,
        )
        if runtime_llm_id is not None:
            from integrations.realtime.configuration import RealtimeConfigurationError, resolve_selection
            from integrations.embed.models import EmbedError
            try:
                if live_control is not None:
                    await live_control.session.check_access(generation=True)
                    if not live_control.matches(channel_context, user_id=current_user.id, conversation_id=conversation_id):
                        raise EmbedError("live_configuration_changed", 409)
                selection = await resolve_selection(conn_ro, prompt_id=effective_prompt_id,
                    conversation_llm_id=conversation_model_fence_id,
                    channel=("device" if channel_context.channel == "device" else
                             "live" if live_control is not None else "phone"),
                    configuration=prompt_runtime_policy)
                runtime_model = selection.backend if channel_context.persistence == "delegation" else selection.model
                if runtime_model is None or runtime_model["id"] != runtime_llm_id:
                    raise EmbedError("realtime_model_changed", 409)
                if live_control is not None and not selection.matches(live_control.session.settings["selection"]):
                    raise EmbedError("live_configuration_changed", 409)
            except (RealtimeConfigurationError, EmbedError) as exc:
                return JSONResponse(content={"success": False, "error_code": exc.code,
                    "message": "The real-time configuration is unavailable or changed. Review the assistant settings and reconnect."},
                    status_code=getattr(exc, "status_code", 409))
            runtime_kind = (
                runtime_model["capabilities"].get("runtime") or {}
            ).get("kind")
            if (
                runtime_kind == "openai_realtime"
                and not channel_context.ingest_only
                and not _has_trusted_realtime_phone_bridge(channel_context)
            ):
                return JSONResponse(
                    content={
                        "success": False,
                        "error_code": "native_phone_runtime_required",
                        "message": "This phone model must use its native realtime runtime.",
                    },
                    status_code=422,
                )
            if runtime_kind not in {"standard", "openai_realtime"}:
                return JSONResponse(
                    content={
                        "success": False,
                        "error_code": "phone_runtime_model_unavailable",
                        "message": "The phone runtime model is unavailable.",
                    },
                    status_code=409,
                )
            if (
                not runtime_model["enabled"]
                or runtime_model["machine"] in {"GPTSub", "GranSabio", "O1"}
            ):
                return JSONResponse(
                    content={
                        "success": False,
                        "error_code": "phone_runtime_model_unavailable",
                        "message": "The phone runtime model is unavailable.",
                    },
                    status_code=409,
                )
            # From this point onward the existing provider, token budgeting,
            # billing and persistence path must use the authorized runtime model.
            model_info = runtime_model
            conversation_llm_id = int(runtime_model["id"])
            machine = runtime_model["machine"]
            model = runtime_model["model"]
            input_token_cost = runtime_model["input_token_cost"]
            output_token_cost = runtime_model["output_token_cost"]
            llm_max_output_tokens = int(runtime_model.get("max_output_tokens") or 0)
            llm_capabilities_json = orjson.dumps(
                runtime_model["capabilities"]
            ).decode("utf-8")
            perf_trace.mark(
                "phone_runtime_model_resolved",
                conversation_llm_id=conversation_model_fence_id,
                runtime_llm_id=conversation_llm_id,
                machine=machine,
                model=model,
            )
        elif not channel_context.ingest_only:
            # A non-default prompt selection is authoritative for ordinary
            # turns. ``default`` deliberately leaves the caller's per-turn
            # choice untouched.
            try:
                forced_selection = _stored_reasoning_selection(
                    prompt_runtime_policy["forced_reasoning_json"]
                )
            except ReasoningValidationError as exc:
                return JSONResponse(
                    content={
                        "success": False,
                        "error_code": "invalid_reasoning_selection",
                        "message": str(exc),
                    },
                    status_code=422,
                )
            if (
                prompt_runtime_policy["forced_reasoning_json"] is not None
                and prompt_runtime_policy["forced_llm_id"] is None
            ):
                return JSONResponse(
                    content={
                        "success": False,
                        "error_code": "invalid_prompt_reasoning",
                        "message": "Forced reasoning requires a forced prompt model.",
                    },
                    status_code=409,
                )
            if forced_selection.mode != "default":
                forced_llm_id = prompt_runtime_policy["forced_llm_id"]
                if (
                    forced_llm_id is None
                    or int(forced_llm_id) != conversation_model_fence_id
                ):
                    return JSONResponse(
                        content={
                            "success": False,
                            "error_code": "invalid_prompt_reasoning",
                            "message": "Forced reasoning does not match the conversation model.",
                        },
                        status_code=409,
                    )
                reasoning_selection = forced_selection

        if not channel_context.ingest_only:
            try:
                try:
                    llm_capabilities = (
                        orjson.loads(llm_capabilities_json)
                        if llm_capabilities_json
                        else {}
                    )
                except (orjson.JSONDecodeError, TypeError):
                    llm_capabilities = {}
                if not isinstance(llm_capabilities, dict):
                    llm_capabilities = {}
                if machine == "GPTSub":
                    account_capabilities = None
                    try:
                        from subscription_auth.reasoning import user_model_reasoning_capabilities

                        account_capabilities = await user_model_reasoning_capabilities(
                            current_user.id,
                            model,
                        )
                    except Exception:
                        logger.warning(
                            "Could not resolve GPTSub reasoning capabilities for user_id=%s",
                            current_user.id,
                            exc_info=True,
                        )
                    llm_capabilities = {
                        **llm_capabilities,
                        "reasoning": account_capabilities or {"behavior": "unknown"},
                    }
                reasoning_selection = resolve_and_validate(
                    reasoning_selection,
                    llm_capabilities,
                    legacy_thinking_budget_tokens=thinking_budget_tokens,
                )
            except ReasoningValidationError as exc:
                return JSONResponse(
                    content={
                        "success": False,
                        "error_code": "invalid_reasoning_selection",
                        "message": str(exc),
                    },
                    status_code=422,
                )

        # GPTSub is deliberately text-only. Reject both direct uploads and pending
        # attachment references immediately after the ownership check, before the
        # backend loads, hashes, parses, or persists any file content.
        if machine == "GPTSub" and (files or attachment_refs):
            discardable_attachment_refs.extend(attachment_refs)
            return await _attachment_error_response(
                'ChatGPT subscription models currently support text messages only.'
            )

        MAX_FILES_PER_MESSAGE = 16
        if len(files) + len(attachment_refs) > MAX_FILES_PER_MESSAGE:
            return JSONResponse(
                content={'success': False, 'message': f'Maximum {MAX_FILES_PER_MESSAGE} files per message.'},
                status_code=400,
            )

        if attachment_refs:
            try:
                files.extend(
                    await load_pending_attachment_files(
                        attachment_refs=attachment_refs,
                        user_id=current_user.id,
                        conversation_id=conversation_id,
                    )
                )
                discardable_attachment_refs.extend(attachment_refs)
            except ValueError as exc:
                return JSONResponse(content={'success': False, 'message': str(exc)}, status_code=400)

        logger.debug(f"text en process_save_message: {user_message}")

        input_tokens = estimate_message_tokens(formatted_user_text)
        pdf_pages_in_request = 0
        pdf_range_requested_preflight = pdf_page_start is not None or pdf_page_end is not None
        pdf_file_count = 0
        pdf_filename_for_retry = None
        pdf_file_hash_for_retry = None
        pdf_retry_payload = None
        skip_context_pdfs_for_retry = False

        if files:
            pdf_file_count = sum(1 for f in files if f['content_type'] == 'application/pdf')
            pdf_filename_for_retry = next(
                (f.get('filename') for f in files if f['content_type'] == 'application/pdf'),
                None,
            )
            if pdf_file_count == 1:
                retry_pdf = next((f for f in files if f['content_type'] == 'application/pdf'), None)
                if retry_pdf:
                    pdf_file_hash_for_retry = await asyncio.to_thread(
                        _sha1_hexdigest,
                        retry_pdf['data'],
                    )

        if pdf_range_requested_preflight:
            if pdf_file_count != 1:
                return await _attachment_error_response('Page range retry supports one PDF at a time.')
            if pdf_page_start is None or pdf_page_end is None:
                return await _attachment_error_response('Both PDF page start and end are required.')
            pdf_retry_payload = _decode_pdf_retry_token(pdf_retry_token, current_user, conversation_id)
            if not pdf_retry_payload:
                return await _attachment_error_response('PDF range retry expired. Please resend the original PDF and wait for the range prompt again.')

        if files:
            priced_uploads = set()
            distinct_text_files = 0
            for f in files:
                if len(files) > 1 and not f["content_type"].startswith("image/"):
                    # A direct upload has no blob ID yet. Compare the actual bytes.
                    key = (f["content_type"] == "application/pdf", f["data"])
                    if key in priced_uploads:
                        continue
                    priced_uploads.add(key)
                if is_text_file(f['content_type'], f['filename']):
                    distinct_text_files += 1
                    if distinct_text_files > MAX_TEXT_FILES_PER_MESSAGE:
                        return await _attachment_json_error_response({
                            "success": False,
                            "error_code": "text_file_limit",
                            "limit": MAX_TEXT_FILES_PER_MESSAGE,
                            "message": ui_translator.t("chat_errors.text_file_limit", count=MAX_TEXT_FILES_PER_MESSAGE),
                        }, status_code=400)
                    input_tokens += int(len(f['data']) / 4 * 1.1 + 0.5)
                elif f['content_type'] == 'application/pdf':
                    if len(f['data']) > MAX_PDF_SIZE_MB * 1024 * 1024:
                        return await _attachment_error_response(f'PDF exceeds {MAX_PDF_SIZE_MB}MB limit.')
                    try:
                        page_count_for_cost, retry_validation_error = await asyncio.to_thread(
                            _preflight_pdf_data,
                            f['data'],
                            pdf_retry_payload if pdf_range_requested_preflight else None,
                        )
                        if pdf_range_requested_preflight:
                            if retry_validation_error:
                                return await _attachment_error_response(retry_validation_error)
                            range_start = int(pdf_page_start)
                            range_end = int(pdf_page_end)
                            if range_start < 1 or range_end < range_start or range_end > page_count_for_cost:
                                return await _attachment_error_response(f'PDF page range exceeds document length ({page_count_for_cost} pages)')
                            page_count_for_cost = range_end - range_start + 1
                            if page_count_for_cost > MAX_PDF_PAGES:
                                return await _attachment_json_error_response(
                                    _pdf_upload_too_large_payload(
                                        f'PDF page range exceeds {MAX_PDF_PAGES} page limit ({page_count_for_cost} pages)',
                                        pdf_file_count,
                                        page_count_for_cost,
                                        filename=f.get('filename'),
                                        current_user=current_user,
                                        conversation_id=conversation_id,
                                        retry_file_hash=pdf_file_hash_for_retry,
                                    ),
                                    status_code=400
                                )
                        elif page_count_for_cost > MAX_PDF_PAGES:
                            return await _attachment_json_error_response(
                                _pdf_upload_too_large_payload(
                                    f'PDF exceeds {MAX_PDF_PAGES} page limit ({page_count_for_cost} pages)',
                                    pdf_file_count,
                                    page_count_for_cost,
                                    filename=f.get('filename') if pdf_file_count == 1 else None,
                                    current_user=current_user,
                                    conversation_id=conversation_id,
                                    retry_file_hash=pdf_file_hash_for_retry,
                                ),
                                status_code=400
                            )
                    except ValueError as e:
                        return await _attachment_json_error_response(
                            {'success': False, 'message': str(e), 'error_code': 'pdf_validation_error'},
                            status_code=400,
                        )
                    pdf_pages_in_request += page_count_for_cost
                    if pdf_pages_in_request > MAX_PDF_PAGES:
                        return await _attachment_json_error_response(
                            _pdf_upload_too_large_payload(
                                f'PDF page total exceeds {MAX_PDF_PAGES} page limit ({pdf_pages_in_request} pages)',
                                pdf_file_count,
                                pdf_pages_in_request,
                                filename=pdf_filename_for_retry if pdf_file_count == 1 else None,
                                current_user=current_user,
                                conversation_id=conversation_id,
                                retry_file_hash=pdf_file_hash_for_retry,
                            ),
                            status_code=400
                        )
                    input_tokens += _estimate_pdf_input_tokens_for_preflight(page_count_for_cost, machine)
            skip_context_pdfs_for_retry = bool(
                pdf_range_requested_preflight
                and pdf_retry_payload
                and pdf_retry_payload.get("allow_skip_context_pdfs")
            )

        annotations_col_exists = await has_annotations_column(conn_ro)
        if parsed_annotations and not annotations_col_exists:
            return await _attachment_json_error_response(
                {"success": False, "error_code": "persistence_error",
                 "message": "Annotations storage is not initialized yet."},
                status_code=503,
            )

        history_limit = None
        time_zone = None
        warmup_hit = False
        if conversation_scratchpad:
            context_messages_dicts = [] if thread_id is None else await read_chat_history(
                conn_ro, conversation_id, max_tokens=None, thread_id=int(thread_id),
                annotations_available=annotations_col_exists,
            )
        elif channel_context.ingest_only:
            context_messages_dicts = []
        else:
            limits = await local_history_limits(
                current_user.id, effective_prompt_id, [conversation_llm_id],
                specialized=bool(gransabio_enabled_col and not channel_context.bypass_gransabio)
                or channel_context.application is not None,
            )
            if limits is not None:
                history_limit = limits[conversation_llm_id]
                if time_enabled:
                    time_zone = history_zone(timezone_name)
            warmup_key = _build_warmup_cache_key_from_state(
                {"llm_id": conversation_llm_id, "effective_prompt_id": effective_prompt_id,
                 "active_extension_id": active_extension_id, "last_message_id": last_message_id,
                 "is_incognito": conversation_incognito},
                current_user.id, conversation_id,
            )
            context_messages_dicts = _copy_warmup_context_messages(
                get_warmup_snapshot(warmup_key), history_limit,
            )
            if context_messages_dicts is None:
                context_messages_dicts = await read_chat_history(
                    conn_ro, conversation_id, max_tokens=history_limit,
                    annotations_available=annotations_col_exists,
                )
            else:
                warmup_hit = True
                mark_warmup_consumed()

        if skip_context_pdfs_for_retry:
            context_messages_dicts = _drop_pdf_blocks_from_context(context_messages_dicts)
        history_blobs = await deduplicate_history_attachments(
            conn_ro, context_messages_dicts, current_user.id, conversation_id, uploads=files,
            preflight_pdfs=history_limit is None and pdf_file_count > 0 and not pdf_range_requested_preflight,
        )
        perf_trace.mark("history_loaded", warmup_hit=warmup_hit, context_messages=len(context_messages_dicts))

        # Local history still has to fit the final prompt and tools. Only validate
        # its PDFs after that selection, before hydration and provider dispatch.
        stored_pdfs = _extract_pdf_metadata_from_context_messages(context_messages_dicts)
        if history_limit is None and stored_pdfs:
            pages = stored_pdfs["pages"]
            if pages + pdf_pages_in_request > MAX_PDF_PAGES:
                return await _attachment_json_error_response(
                    _pdf_upload_too_large_payload(
                        f'PDF page total exceeds {MAX_PDF_PAGES} page limit ({pages + pdf_pages_in_request} pages including conversation context)',
                        pdf_file_count, pdf_pages_in_request,
                        context_pdf_count=stored_pdfs["pdf_count"], context_pages=pages,
                        filename=pdf_filename_for_retry if pdf_file_count == 1 else None,
                        current_user=current_user, conversation_id=conversation_id,
                        retry_file_hash=pdf_file_hash_for_retry,
                    ),
                    status_code=400,
                )
            input_tokens += _estimate_pdf_input_tokens_for_preflight(pages, machine)

        from integrations.applications.external_execution import (
            current as external_execution,
        )
        external_operation = external_execution()
        if external_operation is not None and (machine not in {"GPT", "Claude", "Gemini", "xAI", "OpenRouter"} or gransabio_enabled_col or prompt_is_paid):
            raise ApplicationRuntimeError("external_execution_unsupported_chat_configuration", 409)
        billing_availability = (
            {"available": 0.0}
            if channel_context.ingest_only
            else await get_user_billing_availability(current_user.id)
        )
        current_balance = billing_availability["available"]
        billing_preflight_amount = 0.0
        model_output_cap, output_limit_fallback_used = _model_output_cap(llm_max_output_tokens)
        if channel_context.input_origin in LIVE_VOICE_INPUT_ORIGINS:
            model_output_cap = limit_live_voice_output(model_output_cap)

        # GranSabio early detection
        gransabio_enabled_early = (
            bool(gransabio_enabled_col)
            and not channel_context.bypass_gransabio
            and not conversation_scratchpad
        )

        # Reset stop_signals for non-GranSabio (deferred until after DB query).
        # GranSabio resets inside generate_via_gransabio() after lock acquisition.
        # A delegated stop/revocation during the awaited preflight cannot be
        # cleared by the ordinary new-turn reset. Native requests are unchanged.
        from integrations.embed.activity import check_embed_generation_active
        await check_embed_generation_active()
        if not gransabio_enabled_early:
            stop_signals[conversation_id] = False

        if gransabio_enabled_early:
            # own_only guard (must be here, not just in save_message wrapper,
            # because Telegram/WhatsApp webhooks call process_save_message directly)
            own_only_error = await check_own_only_gransabio(current_user.id, conversation_id)
            if own_only_error:
                return await _attachment_error_response(own_only_error, status_code=403)
            if files:
                return await _attachment_error_response('File attachments are not supported with GranSabio mode. Send text only.')
            is_byok = False
            if current_balance <= 0:
                return await _attachment_error_response('Insufficient balance.', status_code=402)
            billing_preflight_amount = min(current_balance, 1e-12)
            output_tokens = model_output_cap
            _log_output_limit_decision(
                source="single_gransabio",
                conversation_id=conversation_id,
                llm_id=conversation_llm_id,
                machine=machine,
                model=model,
                max_output_tokens=llm_max_output_tokens,
                fallback_used=output_limit_fallback_used,
                final_limit=int(output_tokens),
                balance_limited=False,
                current_balance=current_balance,
            )
        else:
            pdf_redirect_will_happen = machine in ("GPT", "xAI") and (
                pdf_file_count > 0 or (history_limit is None and bool(stored_pdfs))
            )
            defer_pdf_routing = (
                machine in ("GPT", "xAI") and history_limit is not None
                and not pdf_file_count and bool(stored_pdfs)
            )

            # Determine if this call will use BYOK (user's own API key)
            from common import resolve_api_key_for_provider, get_user_api_key_mode, API_KEY_MODE_SYSTEM_ONLY, BYOK_MIN_BALANCE_PAID_PROMPT
            preflight_provider = "OpenRouter" if pdf_redirect_will_happen else machine
            if defer_pdf_routing:
                # Resolve the actual key mode and reserve funds after selecting history.
                is_byok = False
            elif channel_context.ingest_only:
                is_byok = True
            elif machine == "GPTSub":
                # GPTSub uses the user's ChatGPT subscription: text inference is free and
                # requires no API key, so it skips the resolver entirely and falls through
                # to the free-BYOK path (no balance for a free prompt). The authoritative
                # fail-closed gate (link + kill-switch) is checked here so continuations,
                # which read this preflight byok value, bill at zero. Ships together with
                # the injection guard in get_ai_response.
                try:
                    from subscription_auth import gptsub_allowed
                except ImportError:
                    return await _attachment_error_response('This option is not available right now.')
                if not await gptsub_allowed(current_user, model=model):
                    return await _attachment_error_response('This option is not available right now.')
                if files:
                    return await _attachment_error_response(
                        'ChatGPT subscription models currently support text messages only.'
                    )
                is_byok = True
            else:
                preflight_key, preflight_use_system = resolve_api_key_for_provider(
                    user_api_keys or {},
                    await get_user_api_key_mode(current_user.id),
                    preflight_provider,
                )
                if (
                    pdf_redirect_will_happen
                    and not preflight_key
                    and preflight_use_system
                    and not openrouter_key
                ):
                    return await _attachment_error_response('PDF files with this model require OpenRouter integration. Use Claude, Gemini, or select an OpenRouter model directly.')
                if not preflight_key and not preflight_use_system:
                    return await _attachment_error_response(f'API key required for {preflight_provider}.')
                is_byok = preflight_key is not None

            if external_operation is not None or defer_pdf_routing:
                # External execution holds its own budget. With a historical PDF,
                # pricing depends on whether the selected history needs OpenRouter.
                output_tokens = model_output_cap
                billing_preflight_amount = 0.0
            elif is_byok:
                # BYOK: no API cost to platform. Only need balance for paid prompt markup.
                if (prompt_is_paid and not channel_context.ingest_only
                        and current_balance < BYOK_MIN_BALANCE_PAID_PROMPT):
                    return await _attachment_error_response('Insufficient balance for creator markup.', status_code=402)
                if prompt_is_paid and not channel_context.ingest_only:
                    billing_preflight_amount = BYOK_MIN_BALANCE_PAID_PROMPT
                # For free prompts with BYOK, no balance needed at all
                output_tokens = model_output_cap
                logger.debug(f"BYOK mode: max_tokens={output_tokens}, Balance: {current_balance}")
                _log_output_limit_decision(
                    source="single_byok",
                    conversation_id=conversation_id,
                    llm_id=conversation_llm_id,
                    machine=machine,
                    model=model,
                    max_output_tokens=llm_max_output_tokens,
                    fallback_used=output_limit_fallback_used,
                    final_limit=int(output_tokens),
                    balance_limited=False,
                    current_balance=current_balance,
                )
            else:
                input_cost = (input_tokens / 1000000) * input_token_cost

                guard_error = assert_billable_claude_system_key(
                    machine=machine,
                    model=model,
                    llm_id=conversation_llm_id,
                    is_byok=is_byok,
                    input_token_cost=input_token_cost,
                    output_token_cost=output_token_cost,
                )
                if guard_error:
                    logger.error(guard_error)
                    return await _attachment_error_response(guard_error, status_code=500)

                if input_token_cost == 0 and output_token_cost == 0:
                    # Free model: no API cost. Only need balance for paid prompt markup.
                    if prompt_is_paid and current_balance < BYOK_MIN_BALANCE_PAID_PROMPT:
                        return await _attachment_error_response('Insufficient balance for creator markup.', status_code=402)
                    if prompt_is_paid:
                        billing_preflight_amount = BYOK_MIN_BALANCE_PAID_PROMPT
                    output_tokens = model_output_cap
                    total_cost = 0
                    logger.debug(f"Free model: max_tokens={output_tokens}, Balance: {current_balance}")
                    _log_output_limit_decision(
                        source="single_free",
                        conversation_id=conversation_id,
                        llm_id=conversation_llm_id,
                        machine=machine,
                        model=model,
                        max_output_tokens=llm_max_output_tokens,
                        fallback_used=output_limit_fallback_used,
                        final_limit=int(output_tokens),
                        balance_limited=False,
                        current_balance=current_balance,
                    )
                else:
                    # Validate output_token_cost to prevent division by zero
                    if output_token_cost is None or output_token_cost <= 0:
                        logger.error(f"Invalid output_token_cost ({output_token_cost}) for LLM {conversation_llm_id}")
                        return await _attachment_error_response('LLM configuration error: invalid token cost', status_code=500)

                    max_affordable_tokens = int(((current_balance - input_cost) / output_token_cost) * 1000000)
                    output_tokens = int(min(model_output_cap, max(0, max_affordable_tokens)))  # Ensure non-negative
                    if output_tokens < 1:
                        return await _attachment_error_response('Insufficient balance to send the message.', status_code=402)
                    output_cost = (output_tokens / 1000000) * output_token_cost
                    total_cost = input_cost + output_cost
                    billing_preflight_amount = total_cost

                    if total_cost >= current_balance:
                        return await _attachment_error_response('Insufficient balance to send the message.', status_code=402)

                    logger.debug(f"Total cost: {total_cost}, Balance: {current_balance}")
                    _log_output_limit_decision(
                        source="single_paid",
                        conversation_id=conversation_id,
                        llm_id=conversation_llm_id,
                        machine=machine,
                        model=model,
                        max_output_tokens=llm_max_output_tokens,
                        fallback_used=output_limit_fallback_used,
                        final_limit=int(output_tokens),
                        balance_limited=max_affordable_tokens < model_output_cap,
                        current_balance=current_balance,
                    )

        perf_trace.mark(
            "preflight_done",
            llm_id=conversation_llm_id,
            machine=machine,
            model=model,
            output_tokens=int(output_tokens),
            byok=bool(is_byok),
        )

    if files:
        logger.debug("Has files")
        sent_blobs = set()

        def include_upload(blob_id: int) -> bool:
            # Save every occurrence, but send each file just once.
            previous = history_blobs.pop(blob_id, None)
            if previous is not None:
                mark_repeated_attachment(previous)
            if blob_id in sent_blobs:
                return False
            sent_blobs.add(blob_id)
            return True

        MAX_IMAGES_PER_MESSAGE = 10     # Reasonable per-message upload limit

        # Classify files by type
        images = []
        pdfs = []
        text_files = []
        for f in files:
            if f['content_type'] == 'application/pdf':
                pdfs.append(f)
            elif f['content_type'].startswith('image/'):
                images.append(f)
            elif is_text_file(f['content_type'], f['filename']):
                text_files.append(f)
            else:
                return await _attachment_error_response(f"Unsupported file type: {f['content_type']}")

        # Validate and process PDFs
        if len(pdfs) > MAX_PDFS_PER_MESSAGE:
            return await _attachment_error_response(f'Maximum {MAX_PDFS_PER_MESSAGE} PDFs per message.')

        pdf_range_requested = pdf_page_start is not None or pdf_page_end is not None
        if pdf_range_requested:
            if len(pdfs) != 1:
                return await _attachment_error_response('Page range retry supports one PDF at a time.')
            if pdf_page_start is None or pdf_page_end is None:
                return await _attachment_error_response('Both PDF page start and end are required.')

        pdf_pages_in_request = 0
        for pdf in pdfs:
            if len(pdf['data']) > MAX_PDF_SIZE_MB * 1024 * 1024:
                return await _attachment_error_response(f'PDF exceeds {MAX_PDF_SIZE_MB}MB limit.')
            try:
                pdf_data = pdf['data']
                filename = pdf['filename'] or 'document.pdf'
                existing_ref = pdf.get('attachment_ref')
                existing_attachment = pdf.get('attachment_record')
                (
                    pdf_data,
                    original_pdf_hash,
                    page_count,
                    original_page_count,
                ) = await asyncio.to_thread(
                    _prepare_pdf_data_for_message,
                    pdf_data,
                    range_requested=pdf_range_requested,
                    page_start=pdf_page_start,
                    page_end=pdf_page_end,
                )
                if pdf_range_requested:
                    name_root, name_ext = os.path.splitext(filename)
                    filename = f"{name_root or 'document'}_pages_{pdf_page_start}-{pdf_page_end}{name_ext or '.pdf'}"
                    logger.info(
                        "[process_save_message] PDF page range selected: %s pages %s-%s of %s",
                        filename,
                        pdf_page_start,
                        pdf_page_end,
                        original_page_count,
                    )
            except ValueError as exc:
                return await _attachment_error_response(str(exc))

            if existing_ref and existing_attachment and not pdf_range_requested:
                blob_id = existing_attachment["blob_id"]
                pending_attachment_refs.append(existing_ref)
                discardable_attachment_refs.append(existing_ref)
                save_block = attachment_record_to_block(existing_attachment, data=pdf_data)
            else:
                try:
                    pending_pdf = await create_pending_pdf_attachment(
                        user_id=current_user.id,
                        conversation_id=conversation_id,
                        data=pdf_data,
                        filename=filename,
                        page_count=page_count,
                        declared_mime=pdf.get('content_type') or 'application/pdf',
                    )
                except StorageQuotaExceededError as exc:
                    # Over quota: skip this PDF but keep processing the rest of
                    # the message. The blob was already pruned by file_storage.
                    storage_quota_skip = exc
                    continue
                except Exception as exc:
                    logger.error("[process_save_message] Could not save PDF attachment: %s", exc)
                    return await _attachment_error_response('Failed to save PDF.', status_code=500)
                pending_attachment_refs.append(pending_pdf.public_id)
                discardable_attachment_refs.append(pending_pdf.public_id)
                if existing_ref:
                    discardable_attachment_refs.append(existing_ref)
                save_block = pending_pdf.block
                blob_id = pending_pdf.blob_id
            message_list_to_save.append(save_block)
            if not include_upload(blob_id):
                continue
            pdf_pages_in_request += page_count
            if pdf_pages_in_request > MAX_PDF_PAGES:
                return await _attachment_error_response(
                    f'PDF page total exceeds {MAX_PDF_PAGES} page limit ({pdf_pages_in_request} pages)'
                )
            pdf_b64, extracted_text = await asyncio.to_thread(
                _encode_pdf_data_for_message, pdf_data, machine == "O1",
            )
            _, content_to_send = format_pdf_for_provider(
                machine, "", pdf_b64, filename, page_count, extracted_text
            )
            if pdf_range_requested:
                save_block["document_url"]["retry_source_hash"] = original_pdf_hash
                save_block["document_url"]["retry_source_pages"] = original_page_count
            if pdf_range_requested:
                message_list_to_send.append({
                    "type": "text",
                    "text": _ranged_pdf_warning_text(
                        filename,
                        page_start=pdf_page_start,
                        page_end=pdf_page_end,
                        source_page_count=original_page_count,
                    ),
                })
            message_list_to_send.append(content_to_send)

        # Validate and process text files
        if text_files:
            for tf in text_files:
                size_mb = len(tf['data']) / (1024 * 1024)
                if size_mb > MAX_TEXT_FILE_SIZE_MB:
                    return await _attachment_error_response(f"Text file '{tf['filename']}' exceeds {MAX_TEXT_FILE_SIZE_MB}MB limit")

                try:
                    text_content = await asyncio.to_thread(
                        decode_text_file,
                        tf['data'],
                        tf['filename'],
                    )
                except ValueError as e:
                    return await _attachment_error_response(str(e))

                filename = tf['filename'] or 'unnamed.txt'
                line_count = text_content.count('\n') + 1
                existing_ref = tf.get('attachment_ref')
                existing_attachment = tf.get('attachment_record')

                if existing_ref and existing_attachment:
                    blob_id = existing_attachment["blob_id"]
                    pending_attachment_refs.append(existing_ref)
                    discardable_attachment_refs.append(existing_ref)
                    message_list_to_save.append(attachment_record_to_block(existing_attachment, data=tf['data']))
                else:
                    try:
                        pending_text = await create_pending_text_attachment(
                            user_id=current_user.id,
                            conversation_id=conversation_id,
                            text_content=text_content,
                            filename=filename,
                            declared_mime=tf.get('content_type') or 'text/plain',
                        )
                    except StorageQuotaExceededError as exc:
                        # Over quota: skip this text file, keep processing the rest.
                        storage_quota_skip = exc
                        continue
                    except Exception as exc:
                        logger.error("[process_save_message] Could not save text attachment: %s", exc)
                        return await _attachment_error_response('Failed to save text file.', status_code=500)
                    pending_attachment_refs.append(pending_text.public_id)
                    discardable_attachment_refs.append(pending_text.public_id)
                    message_list_to_save.append(pending_text.block)
                    blob_id = pending_text.blob_id

                if not include_upload(blob_id):
                    continue
                content_to_send = {
                    "type": "text",
                    "text": f"[Content of uploaded file: {filename} ({line_count} lines)]\n\n{text_content}"
                }
                message_list_to_send.append(content_to_send)

        # Validate and process images
        if len(images) > MAX_IMAGES_PER_MESSAGE:
            return await _attachment_error_response(f'Maximum {MAX_IMAGES_PER_MESSAGE} images per message.')

        for file_item in images:
            image_data = file_item['data']
            filename = file_item.get('filename', 'image.jpg')
            existing_ref = file_item.get('attachment_ref')
            existing_attachment = file_item.get('attachment_record')

            if existing_ref and existing_attachment:
                image_media_type = (
                    existing_attachment.get('mime_detected')
                    or existing_attachment.get('declared_mime')
                    or file_item.get('content_type')
                    or 'image/webp'
                )
                w = h = None
                actual_format = image_media_type
            else:
                # Validate + compress in thread (does NOT block event loop)
                try:
                    image_data, image_media_type, w, h, actual_format, was_compressed = await asyncio.to_thread(
                        validate_and_compress_image, image_data, filename
                    )
                except ValueError as e:
                    return await _attachment_error_response(str(e))

            # Post-compression size check
            if len(image_data) > MAX_API_IMAGE_SIZE_MB * 1024 * 1024:
                return await _attachment_error_response('Image is too large. Please use a smaller or lower-resolution image.')

            logger.debug(
                f"[process_save_message] Image processed: {filename}, "
                f"{actual_format}, {w}x{h}, {len(image_data)} bytes, provider={machine}"
            )

            if existing_ref and existing_attachment:
                blob_id = existing_attachment["blob_id"]
                pending_attachment_refs.append(existing_ref)
                discardable_attachment_refs.append(existing_ref)
                save_block = attachment_record_to_block(existing_attachment, data=image_data)
            else:
                try:
                    pending_image = await create_pending_image_attachment(
                        user_id=current_user.id,
                        conversation_id=conversation_id,
                        data=image_data,
                        filename=filename,
                        mime_detected=image_media_type,
                        declared_mime=file_item.get('content_type'),
                        width=w,
                        height=h,
                    )
                except StorageQuotaExceededError as exc:
                    # Over quota: skip this image, keep processing the rest.
                    storage_quota_skip = exc
                    continue
                except Exception as e:
                    logger.error(f"[process_save_message] Could not save image: {e}")
                    return await _attachment_error_response('Failed to save image.', status_code=500)
                pending_attachment_refs.append(pending_image.public_id)
                discardable_attachment_refs.append(pending_image.public_id)
                save_block = pending_image.block
                blob_id = pending_image.blob_id

            message_list_to_save.append(save_block)
            if not include_upload(blob_id):
                continue
            image1_data = base64.b64encode(image_data).decode("utf-8")
            # Format for provider (in thread -- xAI may need Pillow JPEG conversion)
            # NOTE: image_media_type here is the Pillow-detected/compression-derived type,
            # NOT the client-reported MIME. This is correct and intentional.
            try:
                _, image_content_to_send = await asyncio.to_thread(
                    format_image_for_provider,
                    machine, "", image1_data, image_media_type
                )
            except ValueError:
                return await _attachment_error_response(f'Unsupported AI provider for images: {machine}')

            message_list_to_send.append(image_content_to_send)

        if user_message:
            message_list_to_save.append({
                "type": "text",
                "text": user_message,
            })
        if formatted_user_text:
            message_list_to_send.append({
                "type": "text",
                "text": formatted_user_text,
            })

        if storage_quota_skip is not None and not message_list_to_send:
            # Media-only message whose every attachment was quota-rejected:
            # nothing is left to answer, so fail the whole request (413). The
            # skip headers let platform handlers reply "storage full". The body
            # uses the platform wording: this 413 is only reached by inbound
            # platform media (web uploads reject earlier, in the complete
            # endpoint), so "delete some files" web phrasing would be wrong.
            return await _attachment_json_error_response(
                {
                    'success': False,
                    'message': platform_reply_quota_message(
                        storage_quota_skip.usage_bytes,
                        storage_quota_skip.quota_bytes,
                    ),
                },
                status_code=413,
                headers=_storage_quota_skip_headers(storage_quota_skip),
            )

        message_to_save = (
            orjson.dumps(message_list_to_save).decode()
            if message_list_to_save
            else user_message
        )
    else:
        logger.debug("NO has file")
        message_to_save = user_message
        message_list_to_send = formatted_user_text

    current_time = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")

    # --- Start of Moderation API Integration ---
    # Per-prompt moderation setting (enable_moderation from PROMPTS table)
    message_flagged = False
    if enable_moderation:
        logger.debug("Enters in moderation api (prompt has moderation enabled)")
        # Prepare input for the moderation API
        if isinstance(message_list_to_send, list):
            moderation_input = []
            for item in message_list_to_send:
                if 'type' in item:
                    if item['type'] == 'text':
                        moderation_input.append({"type": "text", "text": item['text']})
                    elif item['type'] == 'image_url':
                        moderation_input.append({
                            "type": "image_url",
                            "image_url": {
                                "url": item['image_url']['url']
                            }
                        })
                    elif item['type'] == 'image':
                        # Claude format — convert to OpenAI format for moderation
                        source = item.get('source', {})
                        if source.get('type') == 'base64':
                            moderation_input.append({
                                "type": "image_url",
                                "image_url": {
                                    "url": f"data:{source['media_type']};base64,{source['data']}"
                                }
                            })
                    elif item['type'] in ('document_url', 'document', 'document_bytes', 'file'):
                        pass  # PDF content cannot be moderated via OpenAI moderation API
        else:
            # message_list_to_send is text
            moderation_input = [{"type": "text", "text": message_list_to_send}]

        try:
            response = openai.moderations.create(
                model="omni-moderation-latest",
                input=moderation_input,
            )
            # Handle the response
            results = response.results
            # Check if any of the inputs are flagged
            for result in results:
                if result.flagged:
                    logger.info("Flagged Message")
                    # Message is flagged
                    message_flagged = True
                    break
            # If none are flagged, proceed
        except Exception as e:
            logger.error(f"[process_save_message] - Error calling moderation API: {e}")
            await discard_pending_attachments(discardable_attachment_refs, "moderation_error")
            return JSONResponse(content={'success': False, 'message': f'Failed to process message: {str(e)}'}, status_code=400)
    # --- End of Moderation API Integration ---

    if enable_moderation:
        logger.info("Moderation check completed")


    # Don't save user message here; we'll do it after getting AI response

    updated_chat_name = None

    if chat_name is None and not conversation_scratchpad and not message_flagged:
        try:
            # Try to load message_to_save as JSON
            message_list = orjson.loads(message_to_save)
            if isinstance(message_list, list) and message_list and all(
                isinstance(m, dict) and isinstance(m.get("type"), str) for m in message_list
            ):
                # Find the first element that is type 'text'
                message_text = next((str(m.get('text', '')) for m in message_list if m.get('type') == 'text'), '')
            else:
                message_text = message_to_save
        except (orjson.JSONDecodeError, TypeError, ValueError):
            # If not valid JSON, use message_to_save directly
            message_text = message_to_save

        # Keep a useful title while bounding its stored length.
        message_text = re.sub(r'<[^>]+>', '', message_text)
        message_text = message_text[:120]

        updated_chat_name = message_text.strip()

        if not updated_chat_name and parsed_annotations:
            updated_chat_name = extract_annotation_preview_text(parsed_annotations, 120)

        if not updated_chat_name and message_list_to_save:
            for block in message_list_to_save:
                btype = block.get('type', '')
                if btype == 'text_file':
                    updated_chat_name = block.get('text_file', {}).get('filename', '')[:120]
                    break
                elif btype == 'document_url':
                    updated_chat_name = block.get('document_url', {}).get('filename', '')[:120]
                    break
                elif btype == 'image_url':
                    updated_chat_name = 'Image'
                    break

        # Update conversation name in database
        async with conversation_write_lock(conversation_id):
            async with get_db_connection() as conn_rw:
                transaction_started = False
                try:
                    await conn_rw.execute('BEGIN IMMEDIATE')
                    transaction_started = True
                    await conn_rw.execute(
                        'UPDATE conversations SET chat_name = ? WHERE id = ?',
                        (updated_chat_name, conversation_id)
                    )
                    await conn_rw.commit()
                except sqlite3.OperationalError as exc:
                    if transaction_started:
                        try:
                            await conn_rw.rollback()
                        except Exception:
                            pass
                    if is_lock_error(exc):
                        logger.warning(
                            "[process_save_message] - Could not update chat_name due to lock (conversation_id=%s)",
                            conversation_id,
                        )
                    else:
                        logger.error(f"[process_save_message] - Error updating chat_name: {exc}")
                except Exception as exc:
                    if transaction_started:
                        try:
                            await conn_rw.rollback()
                        except Exception:
                            pass
                    logger.error(f"[process_save_message] - Unexpected error updating chat_name: {exc}")

    async def _recover_stale_as_ingest(
        *,
        recovery_user_message,
        recovery_attachment_refs,
        suppress_annotations: bool = False,
    ) -> dict:
        recovery_callback = channel_context.recover_stale_context
        if recovery_callback is None:
            return _stale_channel_terminal_payload()
        try:
            recovered_context = recovery_callback(channel_context)
            if inspect.isawaitable(recovered_context):
                recovered_context = await recovered_context
            if recovered_context is None or not recovered_context.ingest_only:
                return _stale_channel_terminal_payload()
            with bind_channel_turn(recovered_context):
                user_message_id, _ = await save_content_to_db(
                    None,
                    0,
                    0,
                    0,
                    conversation_id,
                    current_user.id,
                    model,
                    user_message=recovery_user_message,
                    prompt_id=effective_prompt_id,
                    llm_id=conversation_llm_id,
                    pending_attachment_refs=recovery_attachment_refs,
                    suppress_annotations=suppress_annotations,
                )
            if user_message_id is None:
                return _stale_channel_terminal_payload(persistence_error=True)
            return _ingest_terminal_payload(user_message_id)
        except StaleChannelTurnError:
            logger.info(
                "Channel foreground changed again while recovering conversation %s",
                conversation_id,
            )
            return _stale_channel_terminal_payload()
        except Exception:
            logger.exception(
                "Could not recover stale channel turn for conversation %s",
                conversation_id,
            )
            return _stale_channel_terminal_payload(persistence_error=True)

    async def _stream_response_impl():
        yield ": stream-ready\n\n"
        for event in perf_trace.pop_sse():
            yield event

        if updated_chat_name:
            yield f"data: {orjson.dumps({'updated_chat_name': updated_chat_name}).decode()}\n\n"

        # Save the user's message and handle the flagged case
        if message_flagged:
            await discard_pending_attachments(pending_attachment_refs, "moderation_blocked")
            blocked_message = "[Blocked Message]"
            rejection_message = ui_translator.t("chat_errors.moderation_blocked")
            try:
                user_message_id, bot_message_id = await save_content_to_db(
                    rejection_message,
                    0,
                    0,
                    0,
                    conversation_id,
                    current_user.id,
                    model,
                    user_message=blocked_message,
                    prompt_id=effective_prompt_id,
                    llm_id=conversation_llm_id,
                    persistence_only=True,
                    suppress_annotations=True,
                )
            except StaleChannelTurnError:
                payload = await _recover_stale_as_ingest(
                    recovery_user_message=blocked_message,
                    recovery_attachment_refs=None,
                    suppress_annotations=True,
                )
                yield f"data: {orjson.dumps(payload).decode()}\n\n"
                return

            if channel_context.ingest_only:
                yield f"data: {orjson.dumps(_ingest_terminal_payload(user_message_id)).decode()}\n\n"
                return

            # Yield the rejection message
            yield f"data: {orjson.dumps({'content': rejection_message}).decode()}\n\n"
            yield f"data: {orjson.dumps(persistence_result_payload(user_message_id, bot_message_id)).decode()}\n\n"
        else:
            if channel_context.ingest_only:
                try:
                    user_message_id, _ = await save_content_to_db(
                        None,
                        0,
                        0,
                        0,
                        conversation_id,
                        current_user.id,
                        model,
                        user_message=message_to_save,
                        prompt_id=effective_prompt_id,
                        llm_id=conversation_llm_id,
                        pending_attachment_refs=pending_attachment_refs,
                    )
                    yield f"data: {orjson.dumps(_ingest_terminal_payload(user_message_id)).decode()}\n\n"
                except StaleChannelTurnError:
                    payload = await _recover_stale_as_ingest(
                        recovery_user_message=message_to_save,
                        recovery_attachment_refs=pending_attachment_refs,
                    )
                    yield f"data: {orjson.dumps(payload).decode()}\n\n"
                finally:
                    await discard_pending_attachments(
                        discardable_attachment_refs, "ingest_only_finished"
                    )
                return

            # Proceed to get AI response
            try:
                response_stream = get_ai_response(
                    message_list_to_send,
                    context_messages_dicts,
                    conversation_id,
                    machine,
                    model,
                    current_user,
                    request,
                    output_tokens,
                    user_message=message_to_save,
                    input_token_fallback=input_tokens,
                    history_limit=history_limit,
                    history_time_zone=time_zone,
                    model_info=model_info,
                    reasoning_selection=reasoning_selection,
                    user_api_keys=user_api_keys,
                    llm_id=conversation_llm_id,
                    byok=is_byok,
                    pending_attachment_refs=pending_attachment_refs,
                    perf_trace=perf_trace,
                    strip_device_action_blocks=strip_device_action_blocks,
                    billing_preflight_amount=billing_preflight_amount,
                    prompt_is_paid=bool(prompt_is_paid),
                    input_token_cost_per_million=input_token_cost,
                    output_token_cost_per_million=output_token_cost,
                    allow_gransabio=not channel_context.bypass_gransabio and not conversation_scratchpad,
                    internal_turn_context=channel_context.provenance.get(
                        "internal_turn_context"
                    ),
                    runtime_kind=runtime_kind,
                    thread_id=thread_id,
                    scratchpad_prompt_id=effective_prompt_id if conversation_scratchpad else None,
                    scratchpad_prompt_resolved=conversation_scratchpad,
                )
                async for chunk in _stream_with_sse_keepalives(response_stream):
                    yield chunk
            except StaleChannelTurnError:
                payload = await _recover_stale_as_ingest(
                    recovery_user_message=message_to_save,
                    recovery_attachment_refs=pending_attachment_refs,
                )
                yield f"data: {orjson.dumps(payload).decode()}\n\n"
                return
            except asyncio.CancelledError:
                logger.info("Client disconnected")
                raise
            finally:
                await discard_pending_attachments(discardable_attachment_refs, "stream_finished")

    channel_handle = None
    if channel_context.persistence == "deferred":
        try:
            channel_handle = await channel_turn_registry.register(channel_context)
        except DuplicateChannelTurnError as exc:
            await discard_pending_attachments(
                discardable_attachment_refs, "duplicate_channel_turn"
            )
            return JSONResponse(
                content={"success": False, "error_code": "duplicate_channel_turn", "message": str(exc)},
                status_code=409,
            )

        fallback_user_message = (
            "[Blocked Message]" if message_flagged else message_to_save
        )
        fallback_attachments = None if message_flagged else pending_attachment_refs

        async def persist_interruption(confirmation, on_database_commit):
            return await save_interrupted_channel_turn(
                confirmation,
                context=channel_context,
                conversation_id=conversation_id,
                user_id=current_user.id,
                model=model,
                user_message=fallback_user_message,
                prompt_id=effective_prompt_id,
                llm_id=conversation_llm_id,
                pending_attachment_refs=fallback_attachments,
                on_database_commit=on_database_commit,
                persistence_only=bool(message_flagged),
                annotations_json=None if message_flagged else annotations_json,
                suppress_annotations=bool(message_flagged),
            )

        channel_handle.register_interruption_fallback(persist_interruption)

    async def stream_response():
        try:
            if channel_handle is not None:
                channel_handle.bind_owner_task()
            with bind_channel_turn(channel_context, channel_handle):
                with bind_scratchpad_turn(
                    conversation_id=conversation_id,
                    is_scratchpad=conversation_scratchpad,
                    thread_id=thread_id,
                    prompt_id=effective_prompt_id if conversation_scratchpad else None,
                    has_prompt_override=bool(conversation_scratchpad and scratchpad_prompt_explicit),
                ):
                    with bind_annotations_turn(
                        conversation_id=conversation_id,
                        annotations_json=None if message_flagged else annotations_json,
                    ):
                        async for chunk in _stream_response_impl():
                            yield chunk
        finally:
            if channel_handle is not None:
                await channel_handle.close_unfinished(
                    "Provider ended before publishing or persisting the channel turn"
                )
                await channel_turn_registry.unregister(
                    channel_handle.key, channel_handle
                )

    quota_skip_headers = (
        _storage_quota_skip_headers(storage_quota_skip)
        if storage_quota_skip is not None
        else None
    )
    return StreamingResponse(
        stream_response(),
        media_type='text/event-stream',
        headers=quota_skip_headers,
    )

async def _settle_or_refund_ai_reservation(
    *,
    reservation_id: str,
    user_id: int,
    input_cost_per_million: float,
    output_cost_per_million: float,
    prompt_id: int | None,
    byok: bool,
) -> None:
    """Capture accumulated provider usage or release a genuinely unused hold.

    A failed settlement must remain active for stale reconciliation. Refunding
    it here could discard exact provider cost already accumulated by a
    multi-response runtime such as OpenAI Realtime.
    """
    try:
        captured = await settle_accumulated_ai_reservation_usage(
            reservation_id=reservation_id,
            user_id=user_id,
            input_cost_per_million=input_cost_per_million,
            output_cost_per_million=output_cost_per_million,
            prompt_id=prompt_id,
            byok=byok,
        )
    except BillingReservationError:
        logger.exception(
            "Could not capture unfinished AI usage %s",
            reservation_id,
        )
        return

    if captured:
        return
    try:
        if await ai_reservation_provider_started(
            reservation_id=reservation_id,
            user_id=user_id,
        ):
            return
    except BillingReservationError:
        logger.exception(
            "Could not inspect unfinished AI provider usage %s",
            reservation_id,
        )
        return
    try:
        await refund_fixed_usage(reservation_id)
    except BillingReservationError:
        logger.exception(
            "Could not release unfinished AI reservation %s",
            reservation_id,
        )


async def get_ai_response(
    message,
    context_messages,
    conversation_id,
    machine,
    model,
    current_user,
    request,
    max_tokens,
    temperature=0.7,
    user_message=None,
    input_token_fallback=None,
    history_limit: int | None = None,
    history_time_zone=None,
    model_info: dict | None = None,
    reasoning_selection: ReasoningSelection | None = None,
    thinking_budget_tokens=None,
    user_api_keys: Optional[dict] = None,
    llm_id=None,
    save_to_db: bool = True,
    byok: bool = False,
    pending_attachment_refs: Optional[list[str]] = None,
    perf_trace: ChatPerfTrace | None = None,
    strip_device_action_blocks: bool = False,
    billing_preflight_amount: float = 0.0,
    prompt_is_paid: bool = False,
    input_token_cost_per_million: float | None = None,
    output_token_cost_per_million: float | None = None,
    allow_gransabio: bool = True,
    internal_turn_context: str | None = None,
    runtime_kind: str = "standard",
    thread_id: int | None = None,
    scratchpad_prompt_id: int | None = None,
    scratchpad_prompt_resolved: bool = False,
):
    if runtime_kind not in {"standard", "openai_realtime"}:
        raise ValueError("Unsupported AI runtime kind")
    bound_input_turn = current_channel_turn()
    if bound_input_turn is not None and bound_input_turn.context.input_origin in LIVE_VOICE_INPUT_ORIGINS:
        max_tokens = limit_live_voice_output(max_tokens)
    current_input_context = render_current_input_context(
        bound_input_turn.context if bound_input_turn is not None else None
    )
    if (
        bound_input_turn is not None
        and bound_input_turn.context.input_origin != "web.message"
    ):
        logger.info(
            "[trusted_input] conversation_id=%s origin=%s perception=%s",
            conversation_id,
            bound_input_turn.context.input_origin,
            bound_input_turn.context.input_perception,
        )
    logger.info(f"*** Enters {machine}")
    logger.debug(f"Parameters received: conversation_id={conversation_id}, model={model}, max_tokens={max_tokens}")
    #logger.info(f"message en get_ai_response: {message}")

    user_id = current_user.id
    async def _revalidate_application_provider_call():
        from integrations.live.control import revalidate_live_delegation
        await revalidate_live_delegation(bound_input_turn.context if bound_input_turn else None,
                                         user_id=user_id, conversation_id=conversation_id)
        from integrations.applications.billing import (
            current_application_operation, revalidate_application_operation,
        )
        operation = current_application_operation(user_id)
        if operation is not None:
            await revalidate_application_operation(operation)

    ai_reservation_id = None
    ai_reserved_maximum = 0.0
    realtime_tool_pending = False
    tool_loop = None
    scratchpad_turn_token = None
    conversation_scratchpad = False
    logger.debug(f"User ID: {user_id}")
    if perf_trace:
        event = perf_trace.sse(
            "get_ai_response_start",
            machine=machine,
            model=model,
            context_messages=len(context_messages or []),
        )
        if event:
            yield event

    try:
        # Use read-only connection for SELECT queries
        await ensure_conversation_privacy_schema()
        async with get_db_connection(readonly=True) as conn_ro:
            async with conn_ro.cursor() as cursor_ro:
                # Get prompt and other details
                await cursor_ro.execute("""
                    SELECT
                        c.role_id,
                        p.prompt,
                        CASE
                            WHEN c.role_id IS NULL THEN ud.current_prompt_id
                            ELSE c.role_id
                        END AS effective_role_id,
                        u.user_info,
                        ud.current_alter_ego_id,
                        COALESCE(p.disable_web_search, 0) AS disable_web_search,
                        COALESCE(p.force_web_search, 0) AS force_web_search,
                        COALESCE(ud.web_search_enabled, 1) AS user_web_search_enabled,
                        COALESCE(ud.web_search_mode, 'native') AS web_search_mode,
                        COALESCE(p.extensions_enabled, 0) AS extensions_enabled,
                        COALESCE(p.extensions_auto_advance, 0) AS extensions_auto_advance,
                        COALESCE(p.extensions_free_selection, 1) AS extensions_free_selection,
                        c.active_extension_id,
                        pe.name AS extension_name,
                        pe.prompt_text AS extension_prompt_text,
                        COALESCE(p.gransabio_enabled, 0) AS gransabio_enabled,
                        p.gransabio_config AS gransabio_config,
                        COALESCE(c.is_incognito, 0) AS is_incognito
                    FROM CONVERSATIONS c
                    LEFT JOIN PROMPTS p ON c.role_id = p.id
                    LEFT JOIN USER_DETAILS ud ON ud.user_id = ?
                    LEFT JOIN USERS u ON u.id = ?
                    LEFT JOIN PROMPT_EXTENSIONS pe ON c.active_extension_id = pe.id
                        AND pe.prompt_id = COALESCE(c.role_id, ud.current_prompt_id)
                    WHERE c.id = ? AND c.user_id = ?
                """, (user_id, user_id, conversation_id, user_id))

                result = await cursor_ro.fetchone()

                if result:
                    (conversation_role_id, prompt, effective_role_id, user_info,
                     current_alter_ego_id, disable_web_search, force_web_search,
                     user_web_search_enabled, web_search_mode, extensions_enabled,
                     extensions_auto_advance, extensions_free_selection,
                     active_extension_id, extension_name,
                     extension_prompt_text,
                     gransabio_enabled, gransabio_config_raw,
                     conversation_incognito) = result
                    conversation_incognito = bool(conversation_incognito)
                    conversation_scratchpad = await is_scratchpad_conversation(conn_ro, conversation_id)
                    if conversation_scratchpad:
                        if scratchpad_prompt_resolved:
                            effective_role_id = (
                                int(scratchpad_prompt_id) if scratchpad_prompt_id is not None else None
                            )
                        elif conversation_role_id is None:
                            effective_role_id = None
                        extensions_enabled = False
                        extensions_auto_advance = False
                        active_extension_id = None
                        extension_name = None
                        extension_prompt_text = None
                        if effective_role_id != conversation_role_id:
                            if effective_role_id is None:
                                prompt = None
                                disable_web_search = False
                                force_web_search = False
                                gransabio_enabled = False
                                gransabio_config_raw = None
                            else:
                                await cursor_ro.execute(
                                    """SELECT prompt, gransabio_enabled, gransabio_config,
                                              force_web_search, disable_web_search
                                       FROM PROMPTS WHERE id = ?""",
                                    (effective_role_id,),
                                )
                                sp_eff_row = await cursor_ro.fetchone()
                                if sp_eff_row:
                                    prompt = sp_eff_row[0]
                                    gransabio_enabled = bool(sp_eff_row[1]) if sp_eff_row[1] else False
                                    gransabio_config_raw = sp_eff_row[2]
                                    force_web_search = bool(sp_eff_row[3]) if sp_eff_row[3] else False
                                    disable_web_search = bool(sp_eff_row[4]) if sp_eff_row[4] else False
                                else:
                                    prompt = None
                                    disable_web_search = False
                                    force_web_search = False
                                    gransabio_enabled = False
                                    gransabio_config_raw = None
                    existing_turn = current_scratchpad_turn()
                    if existing_turn is None or existing_turn.conversation_id != int(conversation_id):
                        scratchpad_turn_token = _current_scratchpad_turn.set(
                            ScratchpadTurnContext(
                                conversation_id=int(conversation_id),
                                is_scratchpad=conversation_scratchpad,
                                requested_thread_id=int(thread_id) if thread_id is not None else None,
                                prompt_id=effective_role_id if conversation_scratchpad else None,
                                has_prompt_override=bool(conversation_scratchpad and scratchpad_prompt_resolved),
                            )
                        )

                    if conversation_role_id is None and effective_role_id and not conversation_scratchpad:
                        # Update conversation role_id if needed
                        async with get_db_connection() as conn_rw:
                            async with conn_rw.cursor() as cursor_rw:
                                await cursor_rw.execute("UPDATE CONVERSATIONS SET role_id = ? WHERE id = ?", (effective_role_id, conversation_id))
                                await conn_rw.commit()
                        logger.info(f"Conversation updated with role_id: {effective_role_id}")

                        # Get prompt AND reload all prompt-dependent flags for the effective prompt
                        # (fixes pre-existing bug: COALESCE defaults were used instead of actual values)
                        await cursor_ro.execute(
                            """SELECT prompt, gransabio_enabled, gransabio_config,
                                      force_web_search, disable_web_search,
                                      extensions_enabled, extensions_auto_advance,
                                      extensions_free_selection, enable_moderation
                               FROM PROMPTS WHERE id = ?""",
                            (effective_role_id,)
                        )
                        eff_row = await cursor_ro.fetchone()
                        if eff_row:
                            prompt = eff_row[0] or prompt
                            gransabio_enabled = bool(eff_row[1]) if eff_row[1] else False
                            gransabio_config_raw = eff_row[2]
                            force_web_search = bool(eff_row[3]) if eff_row[3] else False
                            disable_web_search = bool(eff_row[4]) if eff_row[4] else False
                            extensions_enabled = bool(eff_row[5]) if eff_row[5] else False
                            extensions_auto_advance = bool(eff_row[6]) if eff_row[6] else False
                            extensions_free_selection = bool(eff_row[7]) if eff_row[7] else True
                        logger.info(f"Effective prompt flags reloaded for role_id={effective_role_id}")

                    # Determine user privilege level for system prompt blocks
                    if await current_user.is_admin:
                        user_level = "admin"
                    elif await current_user.is_user:
                        user_level = "user"
                    else:
                        user_level = "customer"

                    # Check if user has selected an alter-ego
                    from integrations.embed.runtime import is_embed_conversation

                    embed_interview = await is_embed_conversation(conversation_id)
                    assistant_context = await build_assistant_prompt_context(
                        conn_ro, user_id=user_id, conversation_id=conversation_id,
                        prompt=prompt, user_info=user_info,
                        current_alter_ego_id=current_alter_ego_id,
                        effective_role_id=effective_role_id,
                        extensions_enabled=extensions_enabled,
                        extensions_auto_advance=extensions_auto_advance,
                        active_extension_id=active_extension_id,
                        extension_name=extension_name,
                        extension_prompt_text=extension_prompt_text,
                        embedded=embed_interview,
                    )
                    prompt_base = assistant_context["prompt_base"]
                    has_extensions = assistant_context["has_extensions"]
                    ann_turn = current_annotations_turn()
                    has_current_annotations = bool(
                        ann_turn is not None
                        and ann_turn.conversation_id == int(conversation_id)
                        and ann_turn.annotations_json
                    )
                    annotations_instruction = build_annotations_system_instruction(
                        has_current_annotations=has_current_annotations,
                        has_history_annotations=context_messages_have_annotations(context_messages),
                    )
                    internal_turn_context = merge_internal_turn_context(
                        internal_turn_context,
                        assistant_context["internal_turn_context"],
                        current_input_context,
                        annotations_instruction,
                    )
                    _, pre_watchdog_prompt_context = (
                        prepare_pre_watchdog_and_model_prompt(
                            prompt_base or "",
                            internal_turn_context,
                        )
                    )

                    # --- Watchdog: read config and pending hint ---
                    watchdog_config = None
                    prompt_id = effective_role_id
                    watchdog_hint_block = ""
                    watchdog_hint_active = False
                    watchdog_hint_eval_id = None
                    watchdog_enabled = False
                    raw_watchdog_config = None
                    pre_watchdog_config = None
                    post_watchdog_config = None

                    if effective_role_id and not conversation_scratchpad:
                        await cursor_ro.execute("SELECT watchdog_config FROM PROMPTS WHERE id = ?", (effective_role_id,))
                        wd_row = await cursor_ro.fetchone()
                        if wd_row and wd_row[0]:
                            try:
                                raw_watchdog_config = orjson.loads(wd_row[0])
                                post_watchdog_config = extract_post_watchdog_config(raw_watchdog_config)
                                pre_watchdog_config = extract_pre_watchdog_config(raw_watchdog_config)
                                watchdog_config = post_watchdog_config  # For passing to streaming functions
                            except orjson.JSONDecodeError:
                                watchdog_config = None

                        # --- PRE-WATCHDOG CHECK ---
                        if pre_watchdog_config and pre_watchdog_config.get("enabled"):
                            try:
                                pre_freq = pre_watchdog_config.get("frequency", 1)
                                # Count user turns for frequency check
                                await cursor_ro.execute(
                                    "SELECT COUNT(*) FROM MESSAGES WHERE conversation_id = ? AND type = 'user'",
                                    (conversation_id,)
                                )
                                pre_turn_row = await cursor_ro.fetchone()
                                pre_turn_count = (pre_turn_row[0] if pre_turn_row else 0) + 1  # +1 for current message
                                if pre_turn_count % pre_freq == 0:
                                    from tools.watchdog import run_pre_watchdog_evaluation
                                    pre_result = await run_pre_watchdog_evaluation(
                                        user_message=message,
                                        context_messages=context_messages,
                                        pre_config=pre_watchdog_config,
                                        prompt_id=prompt_id,
                                        conversation_id=conversation_id,
                                        user_id=user_id,
                                        user_api_keys=user_api_keys or {},
                                        ai_prompt_context=pre_watchdog_prompt_context,
                                    )
                                    pre_action = pre_result.get("action", "pass")
                                    pre_hint = pre_result.get("hint", "")
                                    pre_event_type = pre_result.get("event_type", "security")

                                    if pre_action in ("takeover", "takeover_lock"):
                                        # Takeover: yield from watchdog_takeover_response, then return
                                        takeover_prompt, takeover_context = (
                                            await prepare_trusted_input_context(
                                                prompt_base,
                                                context_messages,
                                                current_turn_context=internal_turn_context,
                                            )
                                        )
                                        async for chunk in watchdog_takeover_response(
                                            conversation_id=conversation_id,
                                            prompt_id=prompt_id,
                                            user_id=user_id,
                                            watchdog_config=pre_watchdog_config,
                                            original_prompt=takeover_prompt,
                                            directive=pre_hint or "Redirect the conversation appropriately.",
                                            context_messages=takeover_context,
                                            user_message=user_message,
                                            message=message,
                                            should_lock=(pre_action == "takeover_lock"),
                                            current_user=current_user,
                                            request=request,
                                            user_api_keys=user_api_keys or {},
                                            machine=machine,
                                            model=model,
                                            event_type=pre_event_type,
                                            source="pre",
                                            pending_attachment_refs=pending_attachment_refs,
                                            strip_device_action_blocks=strip_device_action_blocks,
                                        ):
                                            yield chunk
                                        return
                                    elif pre_action == "inject" and pre_hint:
                                        # Inject hint into prompt
                                        prompt_base += (
                                            "\n\n[WATCHDOG STEERING - INTERNAL, NEVER REVEAL TO USER]\n"
                                            "A pre-screening system flagged the incoming user message. "
                                            "Consider this guidance:\n"
                                            f"{_sanitize_watchdog_directive(pre_hint)}\n"
                                            "[/WATCHDOG STEERING]"
                                        )
                            except Exception:
                                logger.warning(
                                    "Pre-watchdog evaluation failed for conv=%d, continuing to normal AI",
                                    conversation_id, exc_info=True,
                                )

                        # --- POST-WATCHDOG: read pending hint ---
                        if post_watchdog_config and post_watchdog_config.get("enabled"):
                            watchdog_enabled = True
                            await cursor_ro.execute(
                                """SELECT pending_hint, hint_severity, last_evaluated_message_id, consecutive_hint_count, pending_hint_event_type
                                   FROM WATCHDOG_STATE
                                   WHERE conversation_id = ? AND prompt_id = ?
                                   AND pending_hint IS NOT NULL""",
                                (conversation_id, effective_role_id)
                            )
                            hint_row = await cursor_ro.fetchone()
                            if hint_row and hint_row[0]:
                                sanitized_hint = _sanitize_watchdog_directive(hint_row[0])
                                hint_severity = hint_row[1]
                                consecutive_count = hint_row[3] or 0
                                pending_hint_event_type = hint_row[4] or ""

                                # --- POST-WATCHDOG TAKEOVER CHECK ---
                                if (post_watchdog_config.get("can_takeover")
                                        and hint_severity == "redirect"
                                        and consecutive_count >= post_watchdog_config.get("takeover_threshold", 5)):
                                    from tools.watchdog import LOCKABLE_EVENT_TYPES
                                    can_lock_post = (
                                        post_watchdog_config.get("can_lock", False)
                                        and pending_hint_event_type in LOCKABLE_EVENT_TYPES
                                    )
                                    if can_lock_post:
                                        # Fetch real analysis for judge
                                        analysis_cursor = await cursor_ro.execute(
                                            """SELECT analysis FROM WATCHDOG_EVENTS
                                               WHERE conversation_id = ? AND bot_message_id = ? AND source = 'post'
                                               LIMIT 1""",
                                            (conversation_id, hint_row[2])
                                        )
                                        analysis_row = await analysis_cursor.fetchone()
                                        real_analysis = analysis_row[0] if analysis_row else f"Takeover escalation after {consecutive_count} ignored hints"

                                        from tools.watchdog import _judge_lock_decision
                                        approve, judge_reason, _ = await _judge_lock_decision(
                                            conversation_id, effective_role_id, pending_hint_event_type, real_analysis
                                        )
                                        if not approve:
                                            can_lock_post = False
                                            logger.info("Lock Judge rejected takeover lock for conv=%d: %s", conversation_id, judge_reason)
                                    takeover_prompt, takeover_context = (
                                        await prepare_trusted_input_context(
                                            prompt_base,
                                            context_messages,
                                            current_turn_context=internal_turn_context,
                                        )
                                    )
                                    async for chunk in watchdog_takeover_response(
                                        conversation_id=conversation_id,
                                        prompt_id=prompt_id,
                                        user_id=user_id,
                                        watchdog_config=post_watchdog_config,
                                        original_prompt=takeover_prompt,
                                        directive=sanitized_hint,
                                        context_messages=takeover_context,
                                        user_message=user_message,
                                        message=message,
                                        should_lock=can_lock_post,
                                        current_user=current_user,
                                        request=request,
                                        user_api_keys=user_api_keys or {},
                                        machine=machine,
                                        model=model,
                                        event_type=pending_hint_event_type,
                                        source="post",
                                        pending_attachment_refs=pending_attachment_refs,
                                        strip_device_action_blocks=strip_device_action_blocks,
                                    ):
                                        yield chunk
                                    return

                                # Normal hint injection (existing behavior)
                                watchdog_hint_block = _build_escalated_hint_block(
                                    sanitized_hint, hint_severity, consecutive_count
                                )
                                watchdog_hint_active = True
                                watchdog_hint_eval_id = hint_row[2]

                    # Assemble full_prompt via global system prompt blocks
                    blocks = await get_effective_blocks(embedded=embed_interview)
                    variables = {
                        "user_level": user_level,
                        "current_datetime_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                    }
                    full_prompt = assemble_system_prompt(blocks, variables, prompt_base,
                                                        watchdog_enabled, watchdog_hint_block)
                    if perf_trace:
                        event = perf_trace.sse("memory_context_start")
                        if event:
                            yield event
                    memory_decision = await _resolve_memory_context(
                        full_prompt,
                        user_id=user_id,
                        conversation_id=conversation_id,
                        message=message,
                        prompt_id=prompt_id,
                        incognito=conversation_incognito,
                        skip_memory=conversation_scratchpad,
                    )
                    if perf_trace:
                        event = perf_trace.sse(
                            "memory_context_done",
                            memory_provider=memory_decision.provider,
                            memory_active=memory_decision.active,
                            memory_reason=memory_decision.reason,
                            prompt_chars=len(memory_decision.full_prompt or ""),
                        )
                        if event:
                            yield event
                    full_prompt = memory_decision.full_prompt
                    context_messages = _context_messages_for_memory_provider(
                        context_messages,
                        memory_decision,
                    )
                    if bound_input_turn is not None and bound_input_turn.context.application is not None:
                        from integrations.applications.handoff import handoff_context_message
                        from integrations.applications.service import ApplicationService
                        from integrations.embed.identity import get_embed_store
                        handoff_note = await handoff_context_message(
                            conn_ro, ApplicationService(get_embed_store()), user_id, conversation_id)
                        if handoff_note is not None:
                            context_messages = [*context_messages, handoff_note]
                        if bound_input_turn.context.application.capabilities.get("tools"):
                            from integrations.applications.http_tools import ApplicationHTTPToolService
                            tool_history = await ApplicationHTTPToolService(
                                ApplicationService(get_embed_store())).history_context(bound_input_turn.context.application)
                            context_messages = [*context_messages, *tool_history]
                    turn_time = datetime.now(timezone.utc)
                    prompt_before_history = full_prompt
                    turn_before_history = internal_turn_context
                    if history_limit is not None and context_messages:
                        context_messages = await expand_history_text_files(
                            context_messages, current_user, conversation_id, history_limit,
                        )
                        if history_time_zone and memory_decision.provider == "none" and not embed_interview:
                            internal_turn_context = merge_internal_turn_context(
                                internal_turn_context, time_guidance(history_time_zone, turn_time),
                            )
                        else:
                            history_time_zone = None
                    full_prompt, context_messages = (
                        await prepare_trusted_input_context(
                            full_prompt,
                            context_messages,
                            current_turn_context=internal_turn_context,
                            connection=conn_ro,
                        )
                    )
                    memory_health = get_user_memory_health_snapshot(
                        memory_decision.provider,
                        enabled=(
                            memory_decision.provider != "none"
                            and memory_decision.reason not in ("disabled_by_user", "scratchpad_disabled")
                        ),
                    )
                    if should_surface_memory_health(memory_health):
                        yield f"data: {orjson.dumps({'type': 'memory_health', 'memory_health': memory_health}).decode()}\n\n"
                    has_pdfs_in_message = isinstance(message, list) and any(
                        isinstance(block, dict) and block.get("type") in ("file", "document_bytes")
                        for block in message
                    )
                    pdf_search_tool = None
                    filtered_tools = None
                    if not (gransabio_enabled and allow_gransabio):
                        # Filter tools based on web search settings
                        # Priority: disable_web_search > force_web_search > user preference > mode selection
                        filtered_tools = list(tools)
                        bound_channel = current_channel_turn()
                        if bound_channel is not None:
                            filtered_tools.extend(
                                phone_tools_for_context(bound_channel.context)
                            )
                            filtered_tools.extend(live_tools_for_context(
                                bound_channel.context, user_id=current_user.id,
                                conversation_id=conversation_id))
                        if not bool(getattr(current_user, "can_generate_images", False)):
                            filtered_tools = [
                                tool
                                for tool in filtered_tools
                                if tool.get("function", {}).get("name")
                                not in {"generateImage", "generateVideo"}
                            ]
                        if disable_web_search or (not force_web_search and not user_web_search_enabled):
                            web_search_mode = None
                        elif force_web_search and web_search_mode in (None, "", "none"):
                            web_search_mode = "native"
                        if web_search_mode == "native" and (
                            runtime_kind == "openai_realtime" or machine not in NATIVE_SEARCH_PROVIDERS
                        ):
                            web_search_mode = "perplexity"

                        # Filter advanceExtension tool: only include when extensions + auto_advance are active
                        if not (extensions_enabled and extensions_auto_advance and has_extensions):
                            filtered_tools = [t for t in filtered_tools if t.get("function", {}).get("name") != "advanceExtension"]

                        from integrations.applications.tools import application_tool_catalog, application_search_catalog
                        application_tool_context, filtered_tools = await application_tool_catalog(
                            current_user.id, conversation_id, filtered_tools)
                        if application_tool_context is not None and not (
                                application_tool_context.capabilities.get("tools")
                                and application_tool_context.capabilities.get("web_search")):
                            web_search_mode = None

                        if web_search_mode != "perplexity":
                            # Native search is unavailable on a PDF redirect. Only retain
                            # a connector already authorized by the application catalog.
                            if (web_search_mode == "native" and machine in ("GPT", "xAI")
                                    and (has_pdfs_in_message or _messages_have_saved_pdfs(context_messages))):
                                pdf_search_tool = next((t for t in filtered_tools
                                    if t["function"]["name"] == "query_perplexity"), None)
                            filtered_tools = [t for t in filtered_tools if t["function"]["name"] != "query_perplexity"]

                        web_search_mode, filtered_tools = await application_search_catalog(
                            current_user.id, conversation_id, machine, model, web_search_mode,
                            application_tool_context, filtered_tools, tools)

                        is_external_channel = (
                            bound_channel is not None
                            and bound_channel.context.input_origin != "web.message"
                        )
                        allow_scratchpad_search = bool(
                            conversation_scratchpad
                            and application_tool_context is None
                            and not is_external_channel
                        )
                        if conversation_scratchpad:
                            # Scratchpad is non-deletable and thread-isolated: never lock it
                            # permanently or read across all threads via dream_of_consciousness.
                            filtered_tools = [
                                t
                                for t in filtered_tools
                                if t.get("function", {}).get("name")
                                not in {"zipItDrEvil", "dream_of_consciousness"}
                            ]
                        if not allow_scratchpad_search:
                            filtered_tools = [
                                t
                                for t in filtered_tools
                                if t.get("function", {}).get("name") != "search_scratchpad_history"
                            ]

                    application_scope = (bound_input_turn.context.application if bound_input_turn else None)
                    if application_scope is not None or not memory_decision.active:
                        budget_tools = None if machine in ("O1", "GPTSub") else filtered_tools
                        if pdf_search_tool and web_search_mode == "native":
                            budget_tools = [*filtered_tools, pdf_search_tool]
                        context_messages = await apply_no_memory_context_budget(
                            context_messages,
                            llm_id=llm_id,
                            prompt_id=prompt_id,
                            full_prompt=full_prompt,
                            current_message=message,
                            tools=budget_tools,
                            output_tokens=max_tokens,
                            history_limit=history_limit,
                            model_info=model_info,
                            machine=machine if history_limit is not None else None,
                            time_zone=history_time_zone,
                            now=turn_time,
                            current_tokens=input_token_fallback if history_limit is not None else None,
                        )
                        if history_limit is not None and not context_messages:
                            full_prompt = merge_internal_turn_context(prompt_before_history, turn_before_history)
                    if perf_trace:
                        event = perf_trace.sse(
                            "prompt_context_ready",
                            prompt_chars=len(full_prompt or ""),
                            context_messages=len(context_messages or []),
                            memory_provider=memory_decision.provider,
                            web_search_mode=web_search_mode,
                        )
                        if event:
                            yield event

                else:
                    logger.error(f"[get_ai_response] - No conversation found with id {conversation_id} for user {user_id}")
                    return

                # ========================================
                # PDF redirect: GPT/xAI -> OpenRouter
                # ========================================
                # When PDFs are present, redirect GPT/xAI calls through OpenRouter
                # BEFORE message formatting so the entire pipeline uses OpenRouter format
                current_pdf_error_metadata = _extract_pdf_metadata_from_saved_message(user_message)
                context_pdf_error_metadata = _extract_pdf_metadata_from_context_messages(context_messages)
                has_pdfs_in_context = bool(context_pdf_error_metadata)
                pdf_error_metadata = _merge_pdf_error_metadata(
                    current_pdf_error_metadata,
                    context_pdf_error_metadata,
                )
                if pdf_error_metadata:
                    current_pdf_count = int((current_pdf_error_metadata or {}).get("pdf_count") or 0)
                    context_pdf_count = int((context_pdf_error_metadata or {}).get("pdf_count") or 0)
                    if history_limit is not None and context_pdf_error_metadata:
                        pages = context_pdf_error_metadata["pages"]
                        if pdf_error_metadata["pages"] > MAX_PDF_PAGES:
                            current_pdf = current_pdf_error_metadata or {}
                            payload = _pdf_upload_too_large_payload(
                                f"PDF page total exceeds {MAX_PDF_PAGES} page limit ({pdf_error_metadata['pages']} pages including conversation context)",
                                current_pdf_count, current_pdf.get("pages", 0), context_pdf_count, pages,
                                filename=current_pdf.get("filename"), current_user=current_user,
                                conversation_id=conversation_id,
                                retry_file_hash=current_pdf.get("retry_source_hash") or current_pdf.get("file_hash"),
                            )
                            yield f"data: {orjson.dumps(payload).decode()}\n\n"
                            return
                        input_token_fallback = int(input_token_fallback or 0) + _estimate_pdf_input_tokens_for_preflight(pages, machine)
                    pdf_error_metadata["current_pdf_count"] = current_pdf_count
                    pdf_error_metadata["context_pdf_count"] = context_pdf_count
                    pdf_error_metadata["range_retry_available"] = current_pdf_count == 1
                    if current_pdf_count == 1:
                        pdf_error_metadata["retry_filename"] = current_pdf_error_metadata.get("filename")
                        pdf_error_metadata["retry_pages"] = current_pdf_error_metadata.get("pages")
                        pdf_error_metadata["retry_file_hash"] = (
                            current_pdf_error_metadata.get("retry_source_hash")
                            or current_pdf_error_metadata.get("file_hash")
                        )
                        pdf_error_metadata["retry_source_pages"] = (
                            current_pdf_error_metadata.get("retry_source_pages")
                            or current_pdf_error_metadata.get("pages")
                        )

                pdf_redirect_active = False

                if (has_pdfs_in_message or has_pdfs_in_context) and machine in ("GPT", "xAI"):
                    pdf_redirect_active = True
                    original_machine = machine
                    original_model = model

                    machine = "OpenRouter"
                    openrouter_model_id = OPENROUTER_MODEL_MAP.get(
                        original_model,
                        f"openai/{original_model}" if original_machine == "GPT" else f"x-ai/{original_model}"
                    )
                    # Keep original model for billing, pass remapped model via api_model
                    # (api_model is set after kwargs construction below)

                    if web_search_mode == "native":
                        web_search_mode = "perplexity" if pdf_search_tool else None
                        if pdf_search_tool:
                            filtered_tools.append(pdf_search_tool)

                    logger.info(f"PDF redirect: {original_machine}/{original_model} -> OpenRouter/{openrouter_model_id}")

                # Prepare messages in correct format for LLM
                api_messages = []

                if machine == "Gemini":
                    # Build structured Gemini contents (system prompt sent via config)
                    gemini_contents = []
                    for msg in context_messages:
                        role = "user" if msg['type'] == 'user' else "model"
                        msg_content = msg['message']
                        if isinstance(msg_content, list):
                            parts = []
                            for block in msg_content:
                                if block.get("type") == "text":
                                    parts.append(genai_types.Part.from_text(text=block["text"]))
                                elif block.get("type") == "image_url":
                                    hydrated_block = await hydrate_image_for_context(
                                        block,
                                        "Gemini",
                                        current_user,
                                        conversation_id=conversation_id,
                                    )
                                    if hydrated_block is None:
                                        continue
                                    token_url = hydrated_block["image_url"]["url"]
                                    if token_url.startswith("data:"):
                                        header, b64_data = token_url.split(",", 1)
                                        mime = header.split(":")[1].split(";")[0]
                                        parts.append(genai_types.Part.from_bytes(data=base64.b64decode(b64_data), mime_type=mime))
                                    else:
                                        base_url = block["image_url"]["url"]
                                        mime = "image/webp"
                                        if base_url.lower().endswith(".png"):
                                            mime = "image/png"
                                        elif base_url.lower().endswith(".jpg") or base_url.lower().endswith(".jpeg"):
                                            mime = "image/jpeg"
                                        parts.append(genai_types.Part.from_uri(file_uri=token_url, mime_type=mime))
                                elif block.get("type") == "document_url":
                                    hydrated = await hydrate_pdf_for_context(block, "Gemini", current_user, conversation_id=conversation_id)
                                    if hydrated is not None:
                                        parts.append(genai_types.Part.from_bytes(
                                            data=base64.b64decode(hydrated["data"]),
                                            mime_type="application/pdf"
                                        ))
                                elif block.get("type") == "text_file":
                                    parts.append(genai_types.Part.from_text(text=await text_file_block_to_text_for_context(block, current_user, conversation_id=conversation_id)))
                            if parts:
                                gemini_contents.append(genai_types.Content(role=role, parts=parts))
                        else:
                            gemini_contents.append(genai_types.Content(role=role, parts=[genai_types.Part.from_text(text=str(msg_content))]))

                    # Add new user message
                    if isinstance(message, list):
                        parts = []
                        for block in message:
                            if block.get("type") == "text":
                                parts.append(genai_types.Part.from_text(text=block["text"]))
                            elif block.get("type") == "image_url":
                                url = block["image_url"]["url"]
                                if url.startswith("data:"):
                                    # New message: base64 data URL -> use from_bytes
                                    header, b64_data = url.split(",", 1)
                                    mime = header.split(":")[1].split(";")[0]
                                    parts.append(genai_types.Part.from_bytes(data=base64.b64decode(b64_data), mime_type=mime))
                                else:
                                    # Token URL -> use from_uri
                                    mime = "image/webp"
                                    if url.lower().endswith(".png"):
                                        mime = "image/png"
                                    elif url.lower().endswith(".jpg") or url.lower().endswith(".jpeg"):
                                        mime = "image/jpeg"
                                    parts.append(genai_types.Part.from_uri(file_uri=url, mime_type=mime))
                            elif block.get("type") == "document_bytes":
                                parts.append(genai_types.Part.from_bytes(
                                    data=base64.b64decode(block["data"]),
                                    mime_type=block["mime_type"]
                                ))
                        gemini_contents.append(genai_types.Content(role="user", parts=parts))
                    else:
                        gemini_contents.append(genai_types.Content(role="user", parts=[genai_types.Part.from_text(text=str(message))]))

                    api_messages = gemini_contents

                elif machine == "O1":
                    # The provider receives ``full_prompt`` separately as a
                    # privileged developer message.
                    combined_message_content = str(message)
                    for msg in context_messages:
                        msg_content = msg['message']
                        if isinstance(msg_content, list):
                            text_parts = []
                            for block in msg_content:
                                if isinstance(block, dict):
                                    if block.get("type") == "text":
                                        text_parts.append(block["text"])
                                    elif block.get("type") == "document_url":
                                        hydrated = await hydrate_pdf_for_context(block, "O1", current_user, conversation_id=conversation_id)
                                        if hydrated is not None:
                                            text_parts.append(hydrated["text"])
                                    elif block.get("type") == "text_file":
                                        text_parts.append(await text_file_block_to_text_for_context(block, current_user, conversation_id=conversation_id))
                                    elif block.get("type") == "image_url":
                                        text_parts.append("[An image was shared]")
                            msg_content = "\n".join(text_parts) if text_parts else str(msg_content)
                        api_messages.append({"role": "user" if msg['type'] == 'user' else 'assistant', "content": msg_content})
                    api_messages.append({"role": "user", "content": combined_message_content})

                else:
                    # Existing logic for GPT and Claude
                    for i, msg in enumerate(context_messages):
                        content = msg['message']
                        if isinstance(content, list):
                            # Hydrate image and PDF blocks with fresh data
                            hydrated = []
                            for block in content:
                                if block.get("type") == "image_url":
                                    result = await hydrate_image_for_context(
                                        block,
                                        machine,
                                        current_user,
                                        conversation_id=conversation_id,
                                    )
                                    if result is not None:
                                        hydrated.append(result)
                                elif block.get("type") == "document_url":
                                    result = await hydrate_pdf_for_context(block, machine, current_user, conversation_id=conversation_id)
                                    if result is not None:
                                        hydrated.append(result)
                                elif block.get("type") == "text_file":
                                    hydrated.append({"type": "text", "text": await text_file_block_to_text_for_context(block, current_user, conversation_id=conversation_id)})
                                else:
                                    hydrated.append(block)
                            api_messages.append({"role": "user" if msg['type'] == 'user' else "assistant", "content": hydrated})
                        else:
                            if i == len(context_messages) - 2 and msg['type'] == 'user' and machine == "Claude":
                                content = [{"type": "text", "text": content, "cache_control": {"type": "ephemeral"}}]
                            else:
                                content = [{"type": "text", "text": content}]
                            api_messages.append({"role": "user" if msg['type'] == 'user' else "assistant", "content": content})
                    # Add new user message
                    if machine == "Claude":
                        if isinstance(message, list):
                            api_messages.append({
                                "role": "user",
                                "content": message
                            })
                        else:
                            api_messages.append({
                                "role": "user",
                                "content": [{"type": "text", "text": message, "cache_control": {"type": "ephemeral"}}]
                            })
                    else:
                        if isinstance(message, list):
                            api_messages.append({
                                "role": "user",
                                "content": message
                            })
                        else:
                            api_messages.append({
                                "role": "user",
                                "content": [{"type": "text", "text": message}]
                            })

                #logger.debug(f"get_ai_response -> Prepared messages for API: {api_messages}")
                if perf_trace:
                    event = perf_trace.sse(
                        "provider_messages_ready",
                        machine=machine,
                        api_messages=len(api_messages or []),
                    )
                    if event:
                        yield event

                # =============================================================
                # GranSabio routing - intercept before normal provider routing
                # =============================================================
                if gransabio_enabled and allow_gransabio:
                    if conversation_scratchpad:
                        yield f"data: {orjson.dumps({'error_code': SCRATCHPAD_UNAVAILABLE_CODE, 'error': 'GranSabio is not available in the scratchpad.'}).decode()}\n\n"
                        return
                    from gransabio_service import generate_via_gransabio
                    from gransabio_config import get_gransabio_config

                    # Runtime fail-fast: catch incompatible flags
                    if force_web_search:
                        yield f"data: {orjson.dumps({'error_code': 'configuration_error', 'error': 'Configuration conflict: force_web_search is incompatible with GranSabio. Disable one of them in the prompt settings.'}).decode()}\n\n"
                        return

                    admin_config = await get_gransabio_config()

                    if admin_config.get("gransabio_enabled") != "true":
                        yield f"data: {orjson.dumps({'error_code': 'configuration_error', 'error': 'GranSabio is disabled globally by admin.'}).decode()}\n\n"
                        return

                    # Parse gransabio_config with error handling
                    try:
                        prompt_config = orjson.loads(gransabio_config_raw) if gransabio_config_raw else {}
                        if not isinstance(prompt_config, dict):
                            prompt_config = {}
                    except orjson.JSONDecodeError:
                        logger.error(f"Invalid GranSabio config JSON for prompt {prompt_id}")
                        yield f"data: {orjson.dumps({'error_code': 'configuration_error', 'error': 'Invalid GranSabio configuration for this prompt (corrupted JSON). Contact admin.'}).decode()}\n\n"
                        return

                    if not await revalidate_user_billing(
                        current_user.id,
                        billing_preflight_amount,
                    ):
                        yield f"data: {orjson.dumps({'error_code': 'insufficient_balance', 'error': 'Insufficient balance'}).decode()}\n\n"
                        return

                    async for chunk in generate_via_gransabio(
                        message=message, context_messages=context_messages,
                        conversation_id=conversation_id, current_user=current_user,
                        full_prompt=full_prompt, prompt_config=prompt_config,
                        admin_config=admin_config, user_message=user_message,
                        save_to_db=save_to_db, llm_id=llm_id, prompt_id=prompt_id,
                        byok=False, watchdog_config=watchdog_config,
                        watchdog_hint_active=watchdog_hint_active,
                        watchdog_hint_eval_id=watchdog_hint_eval_id,
                        max_tokens=max_tokens,
                        strip_device_action_blocks=strip_device_action_blocks,
                    ):
                        yield chunk
                    return  # Don't fall through -- generate_via_gransabio handles its own DB saving

                # =============================================================
                # Native Tool Calling - Tools are passed directly to each AI
                # No more semantic router intermediate step
                # =============================================================

                # Select appropriate API function based on machine
                # Use global 'tools' list which contains all registered tools
                # (generateImage, generateVideo, QR codes, perplexity, time, etc.)

                if runtime_kind == "openai_realtime":
                    if machine != "GPT":
                        raise ValueError(
                            "OpenAI Realtime requires an OpenAI model"
                        )
                    from ai_runtime.providers.openai_realtime_phone import (
                        call_openai_realtime_phone_api,
                    )

                    api_func = call_openai_realtime_phone_api
                    provider_tools = tools_for_openai_responses(
                        filtered_tools,
                        None,
                    )
                elif machine == "Gemini":
                    api_func = call_gemini_api
                    provider_tools = tools_for_gemini(filtered_tools)
                elif machine == "O1":
                    api_func = call_o1_api
                    provider_tools = None  # O1 models don't support tools yet
                elif machine == "GPT":
                    api_func = call_gpt_responses_api
                    provider_tools = tools_for_openai_responses(filtered_tools, web_search_mode)
                elif machine == "Claude":
                    api_func = call_claude_api
                    provider_tools = tools_for_claude(filtered_tools)
                elif machine == "xAI":
                    api_func = call_xai_responses_api
                    provider_tools = tools_for_xai_responses(filtered_tools, web_search_mode)
                elif machine == "OpenRouter":
                    api_func = call_openrouter_api
                    provider_tools = tools_for_openai(filtered_tools)
                elif machine == "MiniMax":
                    api_func = call_minimax_api
                    provider_tools = tools_for_openai(filtered_tools)
                elif machine == "Kimi":
                    api_func = call_kimi_api
                    provider_tools = tools_for_openai(filtered_tools)
                elif machine == "GPTSub":
                    # ChatGPT-subscription provider. Private module, imported lazily so
                    # a public checkout without it degrades cleanly.
                    try:
                        from subscription_auth import call_gptsub_api
                    except ImportError:
                        logger.error("GPTSub provider module unavailable")
                        yield f"data: {orjson.dumps({'error_code': 'provider_unavailable', 'error': 'This option is temporarily unavailable.'}).decode()}\n\n"
                        return
                    if call_gptsub_api is None:
                        logger.error("GPTSub provider failed to initialize")
                        yield f"data: {orjson.dumps({'error_code': 'provider_unavailable', 'error': 'This option is temporarily unavailable.'}).decode()}\n\n"
                        return
                    api_func = call_gptsub_api
                    provider_tools = None  # Chat-only: no Aurvek tools through GPTSub
                else:
                    raise ValueError(f"Unknown machine type: {machine}")

                if (
                    allow_scratchpad_search
                    and provider_tools
                    and any(
                        t.get("function", {}).get("name") == "search_scratchpad_history"
                        for t in filtered_tools
                    )
                ):
                    scratchpad_guidance = (
                        "SCRATCHPAD MODE:\n"
                        "- This conversation is an isolated quick-question scratchpad; each new thread starts with no prior history.\n"
                        "- Do NOT assume you lack context if the user refers to an earlier question or topic from this scratchpad: call `search_scratchpad_history` to check.\n"
                        "- Do NOT call `search_scratchpad_history` for self-contained questions with no reference to earlier threads."
                    )
                    full_prompt = (
                        f"{full_prompt}\n\n{scratchpad_guidance}"
                        if full_prompt
                        else scratchpad_guidance
                    )

                is_live_voice = (
                    bound_channel is not None
                    and bound_channel.context.input_origin in LIVE_VOICE_INPUT_ORIGINS
                )
                callable_tool_names = frozenset(
                    name
                    for tool in filtered_tools
                    if (name := tool.get("function", {}).get("name"))
                )
                app_max_tool_rounds = 1
                app_parallel_safe_http_tools: frozenset[str] = frozenset()
                if application_tool_context is not None and runtime_kind == "standard":
                    from integrations.applications.tools import (
                        _services as _app_tool_services,
                        application_tool_rounds,
                    )
                    app_max_tool_rounds = await application_tool_rounds(application_tool_context)
                    if (
                        app_max_tool_rounds > 1
                        and not is_live_voice
                        and any(name.startswith("app_http_") for name in callable_tool_names)
                    ):
                        from integrations.applications.http_tools import ApplicationHTTPToolService
                        app_parallel_safe_http_tools = await ApplicationHTTPToolService(
                            await _app_tool_services()
                        ).parallel_safe_tool_names(application_tool_context)

                allow_parallel_first_turn = False
                if runtime_kind == "standard" and provider_tools and callable_tool_names:
                    parallelizable_names = (
                        callable_tool_names & (PARALLEL_SAFE_TOOLS | app_parallel_safe_http_tools)
                        if (application_tool_context is not None and app_max_tool_rounds > 1 and not is_live_voice)
                        else callable_tool_names & PARALLEL_SAFE_TOOLS
                        if (application_tool_context is None and not is_live_voice)
                        else frozenset()
                    )
                    allow_parallel_first_turn = bool(parallelizable_names)
                    tool_limits_guidance = build_tool_call_budget_guidance(
                        callable_tool_names,
                        application_scoped=application_tool_context is not None,
                        app_max_tool_rounds=app_max_tool_rounds,
                        parallelizable_names=parallelizable_names,
                        is_live_voice=is_live_voice,
                    )
                    if tool_limits_guidance:
                        full_prompt = (
                            f"{full_prompt}\n\n{tool_limits_guidance}"
                            if full_prompt
                            else tool_limits_guidance
                        )

                # Build kwargs for API call
                kwargs = {
                    "messages": api_messages,
                    "model": model,
                    "temperature": temperature,
                    "max_tokens": max_tokens,
                    "prompt": full_prompt,
                    "conversation_id": conversation_id,
                    "current_user": current_user,
                    "request": request,
                    "user_message": user_message,
                    "input_token_fallback": input_token_fallback,
                    "pdf_error_metadata": pdf_error_metadata,
                    "prompt_id": prompt_id,
                    "watchdog_config": watchdog_config,
                    "watchdog_hint_active": watchdog_hint_active,
                    "watchdog_hint_eval_id": watchdog_hint_eval_id,
                    "llm_id": llm_id,
                    "save_to_db": save_to_db,
                    "web_search_mode": web_search_mode,
                    "byok": byok,
                    "pending_attachment_refs": pending_attachment_refs,
                    "strip_device_action_blocks": strip_device_action_blocks,
                    "reasoning_selection": reasoning_selection,
                }
                if runtime_kind == "openai_realtime":
                    kwargs["realtime_bridge"] = (
                        bound_channel.context.provenance.get(
                            "native_audio_bridge"
                        )
                        if bound_channel is not None
                        else None
                    )

                # Add tools if available for this provider
                if provider_tools:
                    kwargs["tools"] = provider_tools
                if allow_parallel_first_turn and machine not in ("O1", "GPTSub"):
                    kwargs["allow_parallel_tool_calls"] = True
                if perf_trace:
                    event = perf_trace.sse(
                        "tools_ready",
                        machine=machine,
                        provider_tool_count=len(provider_tools or []),
                        web_search_mode=web_search_mode,
                    )
                    if event:
                        yield event

                # PDF redirect: pass remapped model while preserving BYOK when
                # the user provided an OpenRouter key.
                if pdf_redirect_active:
                    kwargs["api_model"] = openrouter_model_id

                # ===========================================
                # Resolve which API key to use based on mode
                # ===========================================
                from common import BYOK_MIN_BALANCE_PAID_PROMPT, resolve_api_key_for_provider, get_user_api_key_mode

                if machine == "GPTSub":
                    # GPTSub resolves its own credential INTERNALLY (per user,
                    # keyed by current_user.id). That credential is
                    # never placed in resolved_key / user_api_key / kwargs, which is what
                    # makes the execution.py -> Anthropic credential leak structurally
                    # impossible. Both resolved_key and use_system MUST be defined here:
                    # they are read later by the billing derivations and the
                    # tool-continuation call. The dispatch branch above already guarded
                    # the module import, so a direct import here cannot raise ImportError.
                    from subscription_auth import gptsub_allowed
                    resolved_key = None
                    use_system = False
                    is_gptsub = True
                    kwargs["byok"] = True
                    # Defense-in-depth: also pin the local byok so the finally-settle and
                    # tool-continuation (which read the local byok, not kwargs) bill zero
                    # for GPTSub even if is_byok were ever derived differently upstream.
                    byok = True
                    # Authoritative fail-closed gate for the main chat path. gptsub_allowed
                    # already covers the kill-switch, so no separate flag read is needed.
                    if not await gptsub_allowed(current_user, model=model):
                        yield f"data: {orjson.dumps({'error_code': 'provider_unavailable', 'error': 'This option is not available right now.'}).decode()}\n\n"
                        return
                else:
                    is_gptsub = False
                    if runtime_kind == "openai_realtime":
                        # The call-scoped WebSocket is authenticated before a
                        # canonical turn enters this runtime.  It deliberately
                        # uses the server credential selected by telephony, so
                        # a later per-turn BYOK choice would only misattribute
                        # billing without changing the connected provider.
                        resolved_key, use_system = None, True
                        byok = False
                    else:
                        api_key_mode = await get_user_api_key_mode(current_user.id)
                        resolved_key, use_system = resolve_api_key_for_provider(
                            user_api_keys or {},
                            api_key_mode,
                            machine
                        )

                    byok = bool(resolved_key)
                    if resolved_key:
                        kwargs["user_api_key"] = resolved_key
                        kwargs["byok"] = True
                        logger.info(f"Using user's custom {machine} API key")
                    elif use_system:
                        if pdf_redirect_active and not openrouter_key:
                            yield f"data: {orjson.dumps({'error_code': 'api_keys_required', 'error': 'PDF files with this model require OpenRouter integration.'}).decode()}\n\n"
                            return
                        kwargs["byok"] = False
                        logger.info(f"Using system {machine} API key")
                    else:
                        # own_only mode without configured key - should have been caught earlier
                        # but double-check here for security
                        logger.error(f"User {current_user.id} in own_only mode without API key for {machine}")
                        yield f"data: {orjson.dumps({'error_code': 'api_keys_required', 'error': 'API key required', 'action': 'configure_api_keys'}).decode()}\n\n"
                        return

                if input_token_cost_per_million is None or output_token_cost_per_million is None:
                    if llm_id is not None:
                        cost_cursor = await conn_ro.execute(
                            "SELECT input_token_cost, output_token_cost FROM LLM WHERE id = ?",
                            (llm_id,),
                        )
                    else:
                        cost_cursor = await conn_ro.execute(
                            "SELECT input_token_cost, output_token_cost FROM LLM WHERE model = ?",
                            (model,),
                        )
                    cost_row = await cost_cursor.fetchone()
                    if not cost_row:
                        yield f"data: {orjson.dumps({'error_code': 'configuration_error', 'error': 'LLM cost configuration is missing'}).decode()}\n\n"
                        return
                    input_token_cost_per_million = float(cost_row[0] or 0)
                    output_token_cost_per_million = float(cost_row[1] or 0)

                provider_input_tokens = max(
                    estimate_structured_billing_tokens(
                        full_prompt,
                        api_messages,
                        provider_tools,
                    ),
                    max(0, int(input_token_fallback or 0)),
                )
                if runtime_kind == "openai_realtime":
                    realtime_bridge = kwargs.get("realtime_bridge")
                    captured_pcmu_bytes = getattr(
                        realtime_bridge,
                        "captured_input_pcmu_bytes",
                        None,
                    )
                    if (
                        isinstance(captured_pcmu_bytes, bool)
                        or not isinstance(captured_pcmu_bytes, int)
                        or captured_pcmu_bytes <= 0
                    ):
                        raise ValueError(
                            "OpenAI Realtime captured audio size is unavailable"
                        )
                    _, maximum_input_charge, maximum_output_rate = (
                        await _openai_realtime_customer_preflight(
                            model=model,
                            text_input_tokens=provider_input_tokens,
                            captured_pcmu_bytes=captured_pcmu_bytes,
                            byok=bool(resolved_key) or is_gptsub,
                            user_id=current_user.id,
                            prompt_id=prompt_id,
                        )
                    )
                    # Tool continuations may contain mixed text/audio usage.
                    # Holding both sides at the audio-output customer rate is
                    # deliberately conservative until exact response usage is
                    # accumulated by the provider adapter.
                    billing_rates = VariableBillingRates(
                        input_per_token=maximum_output_rate,
                        output_per_token=maximum_output_rate,
                    )
                else:
                    billing_rates = await get_variable_billing_rates(
                        user_id=current_user.id,
                        prompt_id=prompt_id,
                        input_cost_per_million=input_token_cost_per_million,
                        output_cost_per_million=output_token_cost_per_million,
                        byok=bool(resolved_key) or is_gptsub,
                    )
                fresh_availability = await get_user_billing_availability(
                    current_user.id
                )
                if (prompt_is_paid and (byok or not (input_token_cost_per_million or output_token_cost_per_million))
                        and fresh_availability["available"] < BYOK_MIN_BALANCE_PAID_PROMPT):
                    yield f"data: {orjson.dumps({'error_code': 'insufficient_balance', 'error': 'Insufficient balance for creator markup.'}).decode()}\n\n"
                    return
                if machine == "Claude" and web_search_mode == "native":
                    # Server-side search may make three pause_turn continuations.
                    # Client tools finish the request with tool_use instead.
                    maximum_input_charge = (
                        provider_input_tokens * 4 * billing_rates.input_per_token
                    )
                    maximum_output_rate = (
                        6 * billing_rates.input_per_token
                        + 4 * billing_rates.output_per_token
                    )
                elif runtime_kind != "openai_realtime":
                    maximum_input_charge = (
                        provider_input_tokens * billing_rates.input_per_token
                    )
                    maximum_output_rate = billing_rates.output_per_token

                available_for_output = (
                    fresh_availability["available"] - maximum_input_charge
                )
                if available_for_output < -1e-12:
                    yield f"data: {orjson.dumps({'error_code': 'insufficient_balance', 'error': 'Insufficient balance'}).decode()}\n\n"
                    return
                if maximum_output_rate > 0:
                    affordable_output = math.floor(
                        max(0.0, available_for_output) / maximum_output_rate
                    )
                    max_tokens = min(max_tokens, affordable_output)
                if max_tokens < 1:
                    yield f"data: {orjson.dumps({'error_code': 'insufficient_balance', 'error': 'Insufficient balance'}).decode()}\n\n"
                    return
                billing_preflight_amount = (
                    maximum_input_charge + max_tokens * maximum_output_rate
                )
                kwargs["max_tokens"] = max_tokens
                if (
                    machine == "Claude"
                    and reasoning_selection is not None
                    and reasoning_selection.mode == "custom"
                    and reasoning_selection.budget_tokens >= max_tokens
                ):
                    yield f"data: {orjson.dumps({'error': 'Claude reasoning budget must be lower than the available output-token limit', 'error_code': 'invalid_reasoning_selection'}).decode()}\n\n"
                    return
                if perf_trace:
                    event = perf_trace.sse(
                        "provider_call_start",
                        machine=machine,
                        model=model,
                        byok=bool(resolved_key) or is_gptsub,
                        use_system_key=bool(use_system and not resolved_key),
                    )
                    if event:
                        yield event
                    if machine in ("GPT", "GPTSub"):
                        kwargs["perf_trace"] = perf_trace

                # Call the API and collect response
                # Watch for tool_call / tool_calls in the response stream
                collected_tool_calls: list[dict] = []
                collected_turn_metadata: dict = {}
                pre_tool_content = ""  # Text the model generated before calling tools
                first_stream_failed = False
                first_stream_multiple_events = False

                _IMAGE_DL_ERROR_PATTERNS = ("unable to download", "could not download", "error downloading", "failed to fetch image")
                _retried_base64 = False

                def _is_perf_trace_chunk(c):
                    if not isinstance(c, str) or not c.startswith("data: "):
                        return False
                    try:
                        chunk_data = orjson.loads(c[6:].strip())
                    except orjson.JSONDecodeError:
                        return False
                    return chunk_data.get("type") == "perf_trace"

                if not await revalidate_user_billing(
                    current_user.id,
                    billing_preflight_amount,
                ):
                    yield f"data: {orjson.dumps({'error_code': 'insufficient_balance', 'error': 'Insufficient balance'}).decode()}\n\n"
                    return

                try:
                    ai_reserved_maximum = billing_preflight_amount
                    ai_reservation_id = await reserve_ai_usage(
                        user_id=current_user.id,
                        maximum_amount=billing_preflight_amount,
                    )
                except InsufficientBalanceError:
                    yield f"data: {orjson.dumps({'error_code': 'insufficient_balance', 'error': 'Insufficient balance'}).decode()}\n\n"
                    return
                except BillingReservationError:
                    logger.exception("Could not reserve AI usage")
                    yield f"data: {orjson.dumps({'error_code': 'billing_unavailable', 'error': 'AI billing is temporarily unavailable'}).decode()}\n\n"
                    return
                kwargs["billing_reservation_id"] = ai_reservation_id
                billing_preflight_amount = 0.0

                # Peek at first chunk to detect image download errors
                first_chunk = None
                prefetched_chunks = []
                await _revalidate_application_provider_call()
                api_stream = api_func(**kwargs)
                async for chunk in api_stream:
                    if _is_perf_trace_chunk(chunk):
                        prefetched_chunks.append(chunk)
                        continue
                    first_chunk = chunk
                    break

                # Check if first chunk indicates an image download error
                if first_chunk and isinstance(first_chunk, str) and first_chunk.startswith("data: "):
                    try:
                        data = orjson.loads(first_chunk[6:].strip())
                        error_msg = str(data.get("error", "")).lower()
                        if any(p in error_msg for p in _IMAGE_DL_ERROR_PATTERNS):
                            _retried_base64 = True
                            logger.warning("[get_ai_response] Image download error detected, retrying with base64")
                            api_messages_b64 = await _format_messages_for_provider(
                                context_messages, message, full_prompt, machine,
                                current_user=current_user, force_base64=True,
                                conversation_id=conversation_id,
                            )
                            kwargs["messages"] = api_messages_b64
                            first_chunk = None
                            prefetched_chunks = []
                            await _revalidate_application_provider_call()
                            api_stream = api_func(**kwargs)
                            async for chunk in api_stream:
                                if _is_perf_trace_chunk(chunk):
                                    prefetched_chunks.append(chunk)
                                    continue
                                first_chunk = chunk
                                break
                    except (orjson.JSONDecodeError, KeyError):
                        pass

                # Process first_chunk through the same logic as remaining chunks
                def _parse_stream_sse_event(c):
                    if not isinstance(c, str) or not c.startswith("data: "):
                        return None
                    try:
                        parsed = orjson.loads(c[6:].strip())
                    except orjson.JSONDecodeError:
                        return None
                    return parsed if isinstance(parsed, dict) else None

                def _consume_first_stream_chunk(chunk) -> bool:
                    """Returns True if the chunk was an internal tool marker (do not yield)."""
                    nonlocal collected_tool_calls, collected_turn_metadata, pre_tool_content
                    nonlocal first_stream_failed, first_stream_multiple_events
                    chunk_data = _parse_stream_sse_event(chunk)
                    if chunk_data is None:
                        return False
                    if chunk_data.get("error") or chunk_data.get("persistence_error") or chunk_data.get("terminal"):
                        first_stream_failed = True
                    extracted = extract_tool_batch_from_event(chunk_data)
                    if extracted is not None:
                        if collected_tool_calls:
                            first_stream_multiple_events = True
                        else:
                            collected_tool_calls, collected_turn_metadata, pre_tool_content = extracted
                            logger.info(
                                f"[get_ai_response] - Collected {len(collected_tool_calls)} tool call(s): "
                                f"{[c.get('name') for c in collected_tool_calls]}, pre_tool_content length: {len(pre_tool_content)}"
                            )
                        return True
                    if chunk_data.get("tool_call_pending"):
                        return True
                    return False

                for chunk in (prefetched_chunks + ([first_chunk] if first_chunk is not None else [])):
                    if _consume_first_stream_chunk(chunk):
                        continue
                    yield chunk

                async for chunk in api_stream:
                    if _consume_first_stream_chunk(chunk):
                        continue
                    # Yield normal content to frontend
                    yield chunk

                if first_stream_failed:
                    collected_tool_calls = []
                elif first_stream_multiple_events:
                    yield f"data: {orjson.dumps({'error': 'multiple_tool_calls_unsupported', 'error_code': 'multiple_tool_calls_unsupported'}).decode()}\n\n"
                    return

                # If one or more tool calls were collected, handle them. Native lookups
                # and opt-in application assistants can batch read-only calls and chain
                # bounded rounds through this same path.
                tool_spent_amount = 0.0
                tool_call_input_fallback = provider_input_tokens

                def _tool_round_chunk(chunk):
                    return tool_loop.observe(chunk) if tool_loop is not None else chunk

                while collected_tool_calls:
                    if stop_signals.get(conversation_id, False):
                        return
                    realtime_tool_pending = runtime_kind == "openai_realtime"
                    offered_tool_names = {
                        tool.get('function', {}).get('name') for tool in filtered_tools
                    }
                    if any(tc.get('name') not in offered_tool_names for tc in collected_tool_calls):
                        error_code = ("application_tool_denied" if application_tool_context is not None
                                      else "tool_not_available")
                        yield f"data: {orjson.dumps({'error': error_code, 'error_code': error_code}).decode()}\n\n"
                        return

                    if len(collected_tool_calls) > 1:
                        allowed_parallel_names = (
                            (PARALLEL_SAFE_TOOLS | app_parallel_safe_http_tools)
                            if (application_tool_context is not None and app_max_tool_rounds > 1)
                            else PARALLEL_SAFE_TOOLS
                            if application_tool_context is None
                            else frozenset()
                        )
                        if (
                            runtime_kind != "standard"
                            or is_live_voice
                            or not all(tc.get("name") in allowed_parallel_names for tc in collected_tool_calls)
                        ):
                            yield f"data: {orjson.dumps({'error': 'multiple_tool_calls_unsupported', 'error_code': 'multiple_tool_calls_unsupported'}).decode()}\n\n"
                            return

                    rejected_results: dict[int, str] = {}
                    if application_tool_context is not None:
                        from integrations.applications.tools import InvalidApplicationToolArguments, authorize_application_tool
                        from integrations.embed.models import EmbedError
                        for idx, tc in enumerate(collected_tool_calls):
                            try:
                                await authorize_application_tool(
                                    current_user.id, conversation_id,
                                    tc['name'], tc['arguments'],
                                    offered_tools=filtered_tools,
                                )
                            except InvalidApplicationToolArguments as exc:
                                if runtime_kind != "standard" or not tc["name"].startswith("app_http_"):
                                    yield f"data: {orjson.dumps({'error': exc.code}).decode()}\n\n"
                                    return
                                rejected_results[idx] = orjson.dumps({
                                    "ok": False, "error_code": exc.code,
                                    "schema_path": exc.schema_path,
                                    "instruction": "No action was taken. Correct the "
                                                   "arguments using the offered schema. Omit unused optional fields.",
                                }).decode()
                            except EmbedError as exc:
                                yield f"data: {orjson.dumps({'error': exc.code}).decode()}\n\n"
                                return
                        if tool_loop is None and runtime_kind == "standard" and app_max_tool_rounds > 1:
                            tool_loop = ToolLoop(
                                app_max_tool_rounds,
                                allow_parallel=bool(
                                    callable_tool_names & (PARALLEL_SAFE_TOOLS | app_parallel_safe_http_tools)
                                ),
                            )
                    elif (tool_loop is None and runtime_kind == "standard"
                          and not is_live_voice):
                        batch_names = {tc["name"] for tc in collected_tool_calls}
                        if (
                            "query_perplexity" in batch_names
                            or (conversation_scratchpad and "search_scratchpad_history" in batch_names)
                        ):
                            if batch_names == {"search_scratchpad_history"}:
                                tool_loop = ToolLoop(MAX_SCRATCHPAD_SEARCH_ROUNDS)
                            else:
                                tool_loop = ToolLoop(MAX_NATIVE_SEARCH_ROUNDS)
                            # Native chat continuations may research further; other
                            # actions keep their existing single-call behavior.
                            continuation_names = {"query_perplexity"}
                            if allow_scratchpad_search:
                                continuation_names.add("search_scratchpad_history")
                            filtered_tools = [tool for tool in filtered_tools
                                if tool.get("function", {}).get("name") in continuation_names]
                            provider_tools = [tool for tool in provider_tools or []
                                if (tool.get("name") or tool.get("function", {}).get("name")) in continuation_names]

                    is_single_call = len(collected_tool_calls) == 1
                    single_tool_call = collected_tool_calls[0]
                    function_name = single_tool_call['name']
                    function_arguments = single_tool_call['arguments']
                    is_single_transfer = is_single_call and function_name == "transfer_to_assistant"
                    application_tool_budget = None
                    if (
                        (application_tool_context is not None or tool_loop is not None or not is_single_call)
                        and not is_single_transfer
                    ):
                        from ai_runtime.tooling.context_budget import prepare_application_tool_budget
                        # Later calls keep this reply's earlier call/result pairs intact.
                        application_tool_budget = await prepare_application_tool_budget(
                            api_messages,
                            single_tool_call if is_single_call else collected_tool_calls,
                            machine=machine, full_prompt=full_prompt, llm_id=llm_id, prompt_id=prompt_id,
                            max_tokens=max_tokens, provider_tools=provider_tools,
                            allow_history_trim=tool_loop is None or tool_loop.rounds == 0,
                            turn_metadata=None if is_single_call else collected_turn_metadata,
                        )
                    billing_source = single_tool_call if is_single_call else collected_turn_metadata
                    initial_tool_input_tokens, initial_tool_output_tokens = (
                        _resolve_tool_call_billing_usage(
                            billing_source,
                            input_fallback=tool_call_input_fallback,
                            output_cap=max_tokens,
                            pre_tool_content=pre_tool_content,
                            tool_calls=collected_tool_calls,
                        )
                    )
                    collected_turn_metadata.pop("_billing_usage", None)
                    initial_tool_total_tokens = (
                        initial_tool_input_tokens + initial_tool_output_tokens
                    )

                    second_input_tokens = (
                        provider_input_tokens + len(collected_tool_calls) * TOOL_RESULT_MAX_BYTES + 2_048
                    )
                    if application_tool_budget is not None:
                        # The tool call(s) (including signed reasoning) are known.
                        # Budget the bounded results without double-counting output serialization.
                        second_input_tokens = application_tool_budget.maximum_input_tokens(
                            full_prompt, provider_tools)
                        second_call_maximum = (
                            second_input_tokens * billing_rates.input_per_token
                            + max_tokens * billing_rates.output_per_token
                        )
                    elif machine == "Claude" and web_search_mode == "native":
                        second_call_maximum = (
                            second_input_tokens
                            * 4
                            * billing_rates.input_per_token
                            + max_tokens
                            * (
                                6 * billing_rates.input_per_token
                                + 4 * billing_rates.output_per_token
                                + 4
                                * TOOL_CALL_SERIALIZATION_BYTES_PER_OUTPUT_TOKEN
                                * billing_rates.input_per_token
                            )
                        )
                    else:
                        second_call_maximum = (
                            second_input_tokens * billing_rates.input_per_token
                            + max_tokens
                            * (
                                billing_rates.output_per_token
                                + TOOL_CALL_SERIALIZATION_BYTES_PER_OUTPUT_TOKEN
                                * billing_rates.input_per_token
                            )
                        )
                    first_call_actual_upper = (
                        initial_tool_input_tokens * billing_rates.input_per_token
                        + initial_tool_output_tokens
                        * billing_rates.output_per_token
                    )
                    # Finished calls of this reply count at their known usage.
                    tool_spent_amount += first_call_actual_upper
                    additional_hold = max(
                        0.0,
                        tool_spent_amount
                        + second_call_maximum
                        - ai_reserved_maximum,
                    )

                    async def _extend_for_tool_follow_up() -> str | None:
                        nonlocal ai_reserved_maximum
                        if not ai_reservation_id or additional_hold <= 0:
                            return None
                        try:
                            await extend_ai_reservation(
                                reservation_id=ai_reservation_id,
                                user_id=current_user.id,
                                additional_amount=additional_hold,
                            )
                            ai_reserved_maximum += additional_hold
                        except InsufficientBalanceError:
                            return "Insufficient balance for the tool follow-up"
                        except BillingReservationError:
                            logger.exception("Could not extend AI tool-call billing")
                            return "AI billing is temporarily unavailable"
                        return None

                    async def _stream_lookup_follow_up(*, http_deadline: float | None = None):
                        """Answer or continue a permitted tool/search chain after a lookup."""
                        if stop_signals.get(conversation_id, False):
                            return
                        chaining = tool_loop is not None and tool_loop.offers_tools()
                        closing_tools = []
                        if (not chaining and bound_channel is not None and live_tools_for_context(
                                bound_channel.context, user_id=user_id,
                                conversation_id=conversation_id)):
                            candidates = [tool for tool in filtered_tools
                                if tool.get("function", {}).get("name") == "end_live_session"]
                            if candidates:
                                scope, catalog = await application_tool_catalog(
                                    user_id, conversation_id, candidates)
                                if scope != application_tool_context:
                                    raise ApplicationRuntimeError("application_scope_mismatch", 403)
                                if live_tools_for_context(bound_channel.context, user_id=user_id,
                                                          conversation_id=conversation_id):
                                    closing_tools = [tool for tool in catalog
                                        if tool.get("function", {}).get("name") == "end_live_session"]
                        closing_provider_tools = [tool for tool in (provider_tools or [])
                            if (tool.get("name") or tool.get("function", {}).get("name")) == "end_live_session"]
                        second_kwargs = dict(kwargs, messages=api_messages, web_search_mode=None)
                        second_kwargs.pop("allow_parallel_tool_calls", None)
                        if chaining:
                            second_kwargs["tools"] = tool_loop.offered(provider_tools)
                            second_kwargs.pop("tool_choice", None)
                            if (
                                machine not in ("O1", "GPTSub")
                                and tool_loop.allow_parallel_for_machine(machine)
                            ):
                                second_kwargs["allow_parallel_tool_calls"] = True
                        elif closing_tools and closing_provider_tools:
                            second_kwargs["tools"] = closing_provider_tools
                            second_kwargs.pop("tool_choice", None)
                        else:
                            closing_tools = []
                            if machine in ("Claude", "Gemini"):
                                # Keep signed tool-use history valid without allowing another action.
                                second_kwargs["tools"] = provider_tools
                                second_kwargs["tool_choice"] = {"type": "none"}
                            else:
                                second_kwargs.pop("tools", None)
                        if machine in ("OpenRouter", "MiniMax", "Kimi"):
                            if api_messages and api_messages[0].get("role") == "system":
                                api_messages.pop(0)
                        if not await revalidate_user_billing(user_id, billing_preflight_amount):
                            yield 'data: {"error_code":"insufficient_balance","error":"Insufficient balance"}\n\n'
                            return
                        await _revalidate_application_provider_call()
                        if stop_signals.get(conversation_id, False):
                            return

                        next_batch: tuple[list[dict], dict, str] | None = None
                        failed = False
                        multiple_tool_events = False
                        try:
                            async with asyncio.timeout_at(http_deadline):
                                async with aclosing(api_func(**second_kwargs)) as stream:
                                    async for chunk in stream:
                                        data = _parse_stream_sse_event(chunk) or {}
                                        failed |= bool(data.get("error") or data.get("persistence_error")
                                                       or data.get("terminal"))
                                        extracted = extract_tool_batch_from_event(data)
                                        if extracted is not None:
                                            multiple_tool_events |= next_batch is not None
                                            next_batch = extracted
                                            continue
                                        if data.get("tool_call_pending"):
                                            continue
                                        yield chunk
                        except TimeoutError:
                            yield 'data: {"error":"The assistant reached its time limit. Check your saved work before starting anything again."}\n\n'
                            return
                        # Drain provider usage before rejecting a failed or unauthorized action.
                        if failed or next_batch is None:
                            return
                        next_calls, next_meta, next_content = next_batch
                        if chaining and not multiple_tool_events and next_calls:
                            # The chain runs the next call(s) through this same path.
                            tool_loop.capture_batch(next_calls, next_meta, next_content)
                            return
                        next_tool = next_calls[0] if len(next_calls) == 1 else None
                        if (multiple_tool_events or not closing_tools or not isinstance(next_tool, dict)
                                or next_tool.get("name") != "end_live_session"):
                            code = "application_tool_denied" if application_tool_context else "tool_not_available"
                            yield f"data: {orjson.dumps({'error': code, 'error_code': code}).decode()}\n\n"
                            return
                        if application_tool_context is not None:
                            from integrations.applications.tools import authorize_application_tool
                            scope = await authorize_application_tool(user_id, conversation_id,
                                next_tool["name"], next_tool.get("arguments"), offered_tools=closing_tools)
                            if scope != application_tool_context:
                                raise ApplicationRuntimeError("application_scope_mismatch", 403)
                        if not await revalidate_user_billing(user_id, billing_preflight_amount):
                            yield 'data: {"error_code":"insufficient_balance","error":"Insufficient balance"}\n\n'
                            return
                        call_input, call_output = _resolve_tool_call_billing_usage(
                            next_tool, input_fallback=second_input_tokens,
                            output_cap=max_tokens, pre_tool_content=next_content)
                        # Both adapters have accumulated usage into the same reservation.
                        # The closing handler commits it without a third model call.
                        async for chunk in handle_function_call(
                            "end_live_session", next_tool.get("arguments"), api_messages,
                            model, temperature, max_tokens, next_content, conversation_id,
                            current_user, request, call_input, call_output, call_input + call_output,
                            None, user_id, machine, full_prompt, user_message,
                            input_token_fallback=input_token_fallback, user_api_key=resolved_key,
                            api_model=openrouter_model_id if pdf_redirect_active else None,
                            pdf_error_metadata=pdf_error_metadata, prompt_id=prompt_id,
                            watchdog_config=watchdog_config, watchdog_hint_active=watchdog_hint_active,
                            watchdog_hint_eval_id=watchdog_hint_eval_id, llm_id=llm_id, byok=byok,
                            reasoning_selection=reasoning_selection,
                            pending_attachment_refs=pending_attachment_refs,
                            strip_device_action_blocks=strip_device_action_blocks,
                            billing_preflight_amount=billing_preflight_amount,
                            billing_reservation_id=ai_reservation_id,
                            billing_first_call_accumulated=bool(ai_reservation_id), tool_call=next_tool,
                        ):
                            yield chunk

                    if stop_signals.get(conversation_id, False):
                        return

                    logger.info(
                        f"[get_ai_response] - Processing {len(collected_tool_calls)} tool call(s): "
                        f"{[tc['name'] for tc in collected_tool_calls]}"
                    )

                    use_batch_lookup_path = (
                        not is_single_call
                        or 0 in rejected_results
                        or function_name in {"query_perplexity", "lookup_platform_help"}
                    )

                    if not use_batch_lookup_path:
                        # Single non-lookup tool call (media, phone, handoff, scratchpad single, app_http single, etc.)
                        if tool_loop is not None and not tool_loop.start_round(single_tool_call, pre_tool_content):
                            repeated_result = attach_tool_budget_notice(
                                REPEATED_TOOL_CALL_RESULT,
                                used=tool_loop.rounds,
                                max_calls=tool_loop.max_rounds,
                                remaining=tool_loop.remaining(),
                            )
                            follow_up_error = await _extend_for_tool_follow_up()
                            if follow_up_error:
                                yield f"data: {orjson.dumps({'error': follow_up_error}).decode()}\n\n"
                                return
                            if application_tool_budget is not None:
                                api_messages[:] = application_tool_budget.result_messages(repeated_result)
                            else:
                                _build_tool_response_messages(api_messages, single_tool_call, repeated_result, machine)
                            if pre_tool_content:
                                yield "data: " + orjson.dumps({'content': '\n\n'}).decode() + "\n\n"
                            async for chunk in _stream_lookup_follow_up():
                                yield _tool_round_chunk(chunk)
                        else:
                            async for chunk in handle_function_call(
                                function_name,
                                function_arguments,
                                api_messages,
                                model,
                                temperature,
                                max_tokens,
                                pre_tool_content,  # Text model generated before tool call
                                conversation_id,
                                current_user,
                                request,
                                initial_tool_input_tokens,
                                initial_tool_output_tokens,
                                initial_tool_total_tokens,
                                None,
                                user_id,
                                machine,
                                full_prompt,
                                user_message,
                                input_token_fallback=input_token_fallback,
                                user_api_key=resolved_key,
                                api_model=openrouter_model_id if pdf_redirect_active else None,
                                pdf_error_metadata=pdf_error_metadata,
                                prompt_id=prompt_id,
                                watchdog_config=watchdog_config,
                                watchdog_hint_active=watchdog_hint_active,
                                watchdog_hint_eval_id=watchdog_hint_eval_id,
                                llm_id=llm_id,
                                byok=byok,
                                reasoning_selection=reasoning_selection,
                                pending_attachment_refs=pending_attachment_refs,
                                strip_device_action_blocks=strip_device_action_blocks,
                                billing_preflight_amount=billing_preflight_amount,
                                billing_reservation_id=ai_reservation_id,
                                billing_first_call_accumulated=bool(ai_reservation_id),
                                billing_followup_hold_amount=additional_hold,
                                tool_call=single_tool_call,
                                application_tool_budget=application_tool_budget,
                                provider_tools=provider_tools,
                                api_func_override=(
                                    api_func
                                    if runtime_kind == "openai_realtime"
                                    else None
                                ),
                                tool_loop=tool_loop,
                            ):
                                yield _tool_round_chunk(chunk)
                            if tool_loop is not None and tool_loop.next_calls:
                                # The follow-up that chose the next call(s) first extended
                                # the hold by additional_hold.
                                ai_reserved_maximum += additional_hold
                    else:
                        # === PARALLEL / BATCHED LOOKUP & REJECTED CALL FLOW ===
                        tool_caps = (
                            {
                                "query_perplexity": MAX_NATIVE_SEARCH_ROUNDS,
                                "search_scratchpad_history": MAX_SCRATCHPAD_SEARCH_ROUNDS,
                                "lookup_platform_help": MAX_HELP_LOOKUP_CALLS,
                            }
                            if application_tool_context is None
                            else None
                        )
                        round_base = tool_loop.rounds if tool_loop is not None else 0
                        if tool_loop is not None:
                            planned = tool_loop.plan_batch(
                                collected_tool_calls,
                                pre_tool_content,
                                per_turn_limit=MAX_PARALLEL_TOOL_CALLS,
                                tool_caps=tool_caps,
                            )
                        else:
                            ephemeral_cap = (
                                MAX_HELP_LOOKUP_CALLS
                                if (not is_single_call and application_tool_context is None)
                                else 1
                            )
                            planned = ToolLoop(ephemeral_cap).plan_batch(
                                collected_tool_calls,
                                pre_tool_content,
                                per_turn_limit=min(MAX_PARALLEL_TOOL_CALLS, ephemeral_cap),
                                tool_caps=tool_caps,
                            )

                        final_results: list[str | None] = [synth for _, synth in planned]
                        for idx, rej_text in rejected_results.items():
                            if final_results[idx] is None:
                                final_results[idx] = rej_text

                        exec_indices = [
                            idx for idx, res in enumerate(final_results) if res is None
                        ]
                        exec_names = {
                            collected_tool_calls[idx]["name"] for idx in exec_indices
                        }

                        # Validate single-call empty queries immediately before extending holds
                        if len(exec_indices) == 1 and is_single_call:
                            only_tc = collected_tool_calls[exec_indices[0]]
                            only_args = only_tc["arguments"]
                            if only_tc["name"] == "query_perplexity":
                                q = only_args.get("query", "") if isinstance(only_args, dict) else str(only_args)
                                if not isinstance(q, str) or not q.strip():
                                    logger.warning("[get_ai_response] - Perplexity second pass: empty query")
                                    yield f"data: {orjson.dumps({'error_code': 'web_search_failed', 'error': 'Web search query was empty'}).decode()}\n\n"
                                    return
                            elif only_tc["name"] == "lookup_platform_help":
                                q = only_args.get("query", "") if isinstance(only_args, dict) else str(only_args)
                                if not isinstance(q, str) or not q.strip():
                                    yield f"data: {orjson.dumps({'error_code': 'web_search_failed', 'error': 'Platform help query was empty'}).decode()}\n\n"
                                    return

                        has_paid_or_remote_exec = any(
                            name == "query_perplexity" or name.startswith("app_http_")
                            for name in exec_names
                        )
                        followup_hold_done = False
                        if has_paid_or_remote_exec or not exec_indices:
                            follow_up_error = await _extend_for_tool_follow_up()
                            if follow_up_error:
                                yield f"data: {orjson.dumps({'error': follow_up_error}).decode()}\n\n"
                                return
                            followup_hold_done = True

                        # Pre-resolve shared read-only lookups once before concurrent execution
                        help_user_role = "customer"
                        help_context = application_tool_context
                        help_tools = filtered_tools
                        if "lookup_platform_help" in exec_names:
                            role_cursor = await conn_ro.execute(
                                "SELECT role_id FROM USERS WHERE id = ?", (current_user.id,)
                            )
                            user_row = await role_cursor.fetchone()
                            live_role_id = user_row['role_id'] if user_row else None
                            roles_cursor = await conn_ro.execute("SELECT id, role_name FROM USER_ROLES")
                            role_rows = await roles_cursor.fetchall()
                            role_map = {r['id']: r['role_name'].lower() for r in role_rows}
                            help_user_role = role_map.get(live_role_id, 'customer')
                            if help_context is not None:
                                from integrations.embed.models import EmbedError
                                help_context, help_tools = await application_tool_catalog(
                                    current_user.id, conversation_id, filtered_tools
                                )
                                if help_context is None or help_context.app_id != application_tool_context.app_id:
                                    raise EmbedError("application_scope_mismatch", 403)

                        http_deadline = None
                        app_http_operation = None
                        if any(name.startswith("app_http_") for name in exec_names):
                            from integrations.applications.billing import (
                                current_application_operation,
                                revalidate_application_operation,
                            )
                            from integrations.embed.models import EmbedError
                            if not await revalidate_user_billing(current_user.id, billing_preflight_amount):
                                yield f"data: {orjson.dumps({'error': 'Insufficient balance'}).decode()}\n\n"
                                return
                            app_http_operation = current_application_operation(current_user.id)
                            if app_http_operation is None:
                                yield f"data: {orjson.dumps({'error': 'application_funding_required'}).decode()}\n\n"
                                return
                            try:
                                await revalidate_application_operation(app_http_operation)
                            except EmbedError as exc:
                                yield f"data: {orjson.dumps({'error': exc.code}).decode()}\n\n"
                                return
                            http_deadline = asyncio.get_running_loop().time() + APPLICATION_HTTP_TIMEOUT_SECONDS

                        searching_emitted = False
                        if "query_perplexity" in exec_names:
                            searching_emitted = True
                            yield f"data: {orjson.dumps({'searching': True}).decode()}\n\n"

                        async def _run_batch_item(item_idx: int) -> str:
                            tc = collected_tool_calls[item_idx]
                            name = tc["name"]
                            args = tc["arguments"]

                            if name == "query_perplexity":
                                from tools.perplexity import get_billed_perplexity_result
                                query = args.get("query", "") if isinstance(args, dict) else str(args)
                                if not isinstance(query, str) or not query.strip():
                                    raise ValueError("Web search query was empty")
                                logger.debug(f"[get_ai_response] - Perplexity query [{item_idx}]: {query[:100]}")
                                result_text = await get_billed_perplexity_result(
                                    query,
                                    user_id=current_user.id,
                                    prompt_id=prompt_id,
                                )
                                logger.info(f"[get_ai_response] - Perplexity result [{item_idx}] length: {len(result_text)}")
                                return result_text

                            if name == "lookup_platform_help":
                                from tools.platform_help import log_help_query, lookup_platform_help
                                query = args.get("query", "") if isinstance(args, dict) else str(args)
                                category = args.get("category") if isinstance(args, dict) else None
                                help_locale = args.get("locale", "en") if isinstance(args, dict) else "en"
                                english_query = args.get("english_query") if isinstance(args, dict) else None
                                if not isinstance(query, str) or not query.strip():
                                    raise ValueError("Platform help query was empty")
                                logger.info(f"[get_ai_response] - Platform help lookup [{item_idx}] (category={category})")
                                avail_names = {tool['function']['name'] for tool in help_tools}
                                if len(exec_indices) == 1:
                                    help_res, results_count, top_article = await lookup_platform_help(
                                        conn_ro, query, category, help_user_role,
                                        locale=help_locale, english_query=english_query,
                                        application_context=help_context,
                                        available_tools=avail_names,
                                    )
                                else:
                                    async with get_db_connection(readonly=True) as task_conn_ro:
                                        help_res, results_count, top_article = await lookup_platform_help(
                                            task_conn_ro, query, category, help_user_role,
                                            locale=help_locale, english_query=english_query,
                                            application_context=help_context,
                                            available_tools=avail_names,
                                        )
                                asyncio.create_task(log_help_query(
                                    query, user_message, category, results_count, top_article,
                                    prompt_id,
                                ))
                                return help_res

                            if name == "search_scratchpad_history":
                                from chat.services.scratchpad import is_scratchpad_conversation
                                from chat.services.scratchpad_search import lookup_scratchpad_history
                                sp_args = args if isinstance(args, dict) else {}
                                bound_sp = current_scratchpad_turn()
                                active_tid = (
                                    bound_sp.requested_thread_id
                                    if (bound_sp is not None and bound_sp.conversation_id == conversation_id)
                                    else None
                                )
                                try:
                                    async with get_db_connection(readonly=True) as task_conn_ro:
                                        if not await is_scratchpad_conversation(task_conn_ro, conversation_id):
                                            lookup_result = {"ok": False, "error": "scratchpad_unavailable"}
                                        else:
                                            lookup_result = await lookup_scratchpad_history(
                                                task_conn_ro,
                                                user_id=user_id,
                                                conversation_id=conversation_id,
                                                current_thread_id=active_tid,
                                                query=sp_args.get("query"),
                                                thread_id=sp_args.get("thread_id"),
                                                limit=sp_args.get("limit"),
                                            )
                                except Exception as exc:
                                    logger.error(f"[search_scratchpad_history] Error [{item_idx}]: {exc}")
                                    lookup_result = {"ok": False, "error": "scratchpad_search_failed"}
                                return orjson.dumps(lookup_result).decode()

                            if name.startswith("app_http_") and application_tool_context is not None:
                                import hashlib
                                from integrations.applications.http_tools import ApplicationHTTPToolService
                                from integrations.applications.tools import _services as _app_tool_services
                                from integrations.embed.models import EmbedError
                                call_ref = tc.get("id") or f"round-{round_base + 1}-idx-{item_idx}"
                                operation_id = hashlib.sha256(
                                    (app_http_operation.operation_id + ":" + name + ":" + str(call_ref)).encode()
                                ).hexdigest()
                                try:
                                    async with asyncio.timeout_at(http_deadline):
                                        http_res = await ApplicationHTTPToolService(
                                            await _app_tool_services()
                                        ).run_http_tool(
                                            application_tool_context, name, args, operation_id,
                                            principal=getattr(current_user, "embed_principal", None),
                                        )
                                except TimeoutError:
                                    http_res = {
                                        "ok": False,
                                        "error_code": "tool_operation_ambiguous",
                                        "instruction": "Explain that the operation could not be confirmed. Do not claim success or repeat it.",
                                    }
                                except EmbedError as exc:
                                    http_res = {
                                        "ok": False,
                                        "error_code": exc.code,
                                        "instruction": "Explain that the operation could not be confirmed. Do not claim success or repeat it.",
                                    }
                                return orjson.dumps(http_res).decode()

                            raise ValueError(f"Unsupported parallel tool '{name}'")

                        if exec_indices:
                            if stop_signals.get(conversation_id, False):
                                if searching_emitted:
                                    yield f"data: {orjson.dumps({'searching': False}).decode()}\n\n"
                                return
                            if len(exec_indices) == 1:
                                try:
                                    outcomes = [await _run_batch_item(exec_indices[0])]
                                except Exception as exc:
                                    outcomes = [exc]
                            else:
                                outcomes = await asyncio.gather(
                                    *(_run_batch_item(idx) for idx in exec_indices),
                                    return_exceptions=True,
                                )

                            if stop_signals.get(conversation_id, False):
                                if searching_emitted:
                                    yield f"data: {orjson.dumps({'searching': False}).decode()}\n\n"
                                return

                            # Re-raise turn-fatal control exceptions immediately
                            for outcome in outcomes:
                                if isinstance(outcome, (StaleChannelTurnError, ApplicationRuntimeError)):
                                    if searching_emitted:
                                        yield f"data: {orjson.dumps({'searching': False}).decode()}\n\n"
                                    raise outcome

                            billing_failure = next(
                                (o for o in outcomes if isinstance(o, (InsufficientBalanceError, BillingReservationError))),
                                None,
                            )
                            all_failed = all(isinstance(o, Exception) for o in outcomes)
                            if billing_failure is not None or all_failed:
                                first_err = billing_failure or next(o for o in outcomes if isinstance(o, Exception))
                                first_idx = exec_indices[outcomes.index(first_err)]
                                failed_name = collected_tool_calls[first_idx]["name"]
                                logger.error(f"[get_ai_response] - Tool '{failed_name}' failed: {first_err}")
                                if searching_emitted:
                                    yield f"data: {orjson.dumps({'searching': False}).decode()}\n\n"
                                if failed_name == "query_perplexity":
                                    yield f"data: {orjson.dumps({'error': f'Web search failed: {first_err}'}).decode()}\n\n"
                                else:
                                    yield f"data: {orjson.dumps({'error': f'Tool {failed_name} failed: {first_err}'}).decode()}\n\n"
                                return

                            for item_idx, outcome in zip(exec_indices, outcomes):
                                if isinstance(outcome, Exception):
                                    failed_name = collected_tool_calls[item_idx]["name"]
                                    logger.warning(f"[get_ai_response] - Partial batch failure for '{failed_name}' [{item_idx}]: {outcome}")
                                    final_results[item_idx] = orjson.dumps({
                                        "ok": False,
                                        "error_code": "web_search_failed" if failed_name == "query_perplexity" else "tool_failed",
                                        "instruction": (
                                            "This lookup failed and returned no data. Do not claim it succeeded; "
                                            "answer using the other results and note what could not be checked."
                                        ),
                                    }).decode()
                                else:
                                    final_results[item_idx] = outcome

                        if searching_emitted:
                            yield f"data: {orjson.dumps({'searching': False}).decode()}\n\n"

                        resolved_results = [str(r or "") for r in final_results]
                        if tool_loop is not None and resolved_results:
                            resolved_results[-1] = attach_tool_budget_notice(
                                resolved_results[-1],
                                used=tool_loop.rounds,
                                max_calls=tool_loop.max_rounds,
                                remaining=tool_loop.remaining(),
                            )

                        if application_tool_budget is not None:
                            api_messages[:] = application_tool_budget.result_messages(
                                resolved_results[0] if is_single_call else resolved_results
                            )
                        else:
                            _build_tool_batch_response_messages(
                                api_messages,
                                collected_tool_calls,
                                resolved_results,
                                machine,
                                turn_metadata=None if is_single_call else collected_turn_metadata,
                            )

                        if not followup_hold_done:
                            follow_up_error = await _extend_for_tool_follow_up()
                            if follow_up_error:
                                yield f"data: {orjson.dumps({'error': follow_up_error}).decode()}\n\n"
                                return

                        if pre_tool_content:
                            yield "data: " + orjson.dumps({'content': '\n\n'}).decode() + "\n\n"

                        async for chunk in _stream_lookup_follow_up(http_deadline=http_deadline):
                            yield _tool_round_chunk(chunk)

                    if tool_loop is None:
                        break
                    collected_tool_calls, collected_turn_metadata, pre_tool_content = tool_loop.take_next_batch()
                    if stop_signals.get(conversation_id, False):
                        # Stop ends the chain; the reply keeps what it produced.
                        collected_tool_calls = []
                    tool_call_input_fallback = second_input_tokens

    except ApplicationRuntimeError as exc:
        yield f"data: {orjson.dumps({'error': exc.code, 'error_code': exc.code}).decode()}\n\n"
    except StaleChannelTurnError:
        raise
    except ValueError as ve:
        logger.error(f"[get_ai_response] - Database connection error: {ve}")
        tool_loop = None  # The terminal event below is the turn's outcome.
        yield f"data: {orjson.dumps({'terminal': 'persistence_error', **persistence_error_payload()}).decode()}\n\n"
    except Exception as e:
        logger.error(f"[get_ai_response] - Error getting response from {machine}: {e}")
        logger.error(f"[get_ai_response] - Traceback: {traceback.format_exc()}")
        tool_loop = None  # The terminal event below is the turn's outcome.
        yield f"data: {orjson.dumps({'terminal': 'persistence_error', **persistence_error_payload()}).decode()}\n\n"
    finally:
        if realtime_tool_pending:
            await finish_pending_realtime_tool_output(api_func)
        if ai_reservation_id:
            await _settle_or_refund_ai_reservation(
                reservation_id=ai_reservation_id,
                user_id=current_user.id,
                input_cost_per_million=float(
                    input_token_cost_per_million or 0.0
                ),
                output_cost_per_million=float(
                    output_token_cost_per_million or 0.0
                ),
                prompt_id=prompt_id,
                byok=byok,
            )
        import sys
        reply = tool_loop.visible_text() if tool_loop is not None else ""
        if (tool_loop is not None and tool_loop.unfinished() and sys.exc_info()[0] is None
                and (reply or user_message is not None)):
            # A refusal can end a chain after its actions ran. Keep the turn with
            # the text produced so far, or with only the user message. Its usage
            # was settled above from the reservation.
            user_message_id, bot_message_id = await save_content_to_db(
                reply or None, 0, 0, 0, conversation_id, user_id, model, user_message=user_message,
                prompt_id=prompt_id, llm_id=llm_id, pending_attachment_refs=pending_attachment_refs,
                strip_device_action_blocks=strip_device_action_blocks, persistence_only=True)
            if user_message_id and bot_message_id:
                persisted = persistence_result_payload(user_message_id, bot_message_id)
            elif user_message_id or bot_message_id:
                persisted = {"message_ids": {"user": user_message_id, "bot": bot_message_id}}
                turn = current_scratchpad_turn()
                if turn is not None and turn.resolved_thread is not None:
                    persisted["thread_id"] = turn.resolved_thread["id"]
                    persisted["thread"] = dict(turn.resolved_thread)
            else:
                persisted = persistence_result_payload(user_message_id, bot_message_id)
            yield f"data: {orjson.dumps(persisted).decode()}\n\n"
        # A transfer tool has no second provider call. Only after the source
        # transcript and every reservation are committed can its session move.
        if sys.exc_info()[0] is None:
            from integrations.applications.tool_handoff import complete_tool_handoff
            from integrations.embed.models import EmbedError
            try:
                transferred = await complete_tool_handoff(current_user.id, conversation_id)
                if transferred is not None:
                    yield f"data: {orjson.dumps({'application_handoff': transferred}).decode()}\n\n"
            except EmbedError as exc:
                yield f"data: {orjson.dumps({'application_handoff_failed': {'code': exc.code}}).decode()}\n\n"
        if scratchpad_turn_token is not None:
            try:
                _current_scratchpad_turn.reset(scratchpad_turn_token)
            except ValueError:
                _current_scratchpad_turn.set(None)
