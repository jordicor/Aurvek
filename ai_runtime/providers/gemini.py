from collections.abc import Mapping

from ai_runtime.dependencies import *
from ai_runtime.config import MAX_ADAPTER_TOOL_CALLS, _log_truncated_response
from ai_runtime.channel_turns import StaleChannelTurnError
from ai_runtime.errors import _provider_error_payload
from ai_runtime.persistence.messages import persistence_error_payload, persistence_result_payload, save_content_to_db
from ai_runtime.tooling.citations import build_citation_event
from ai_runtime.provider_health import record_provider_error_for_label, record_provider_success_for_label
from billing.usage_reservations import accumulate_ai_provider_call_usage
from billing.usage_reservations import BillingReservationError
from billing.hosted_search import prepare_hosted_search
from ai_runtime.reasoning import ReasoningSelection, parse_reasoning_selection
from ai_runtime.providers.gemini_capabilities import gemini_supports_temperature
from integrations.embed.models import EmbedError


def _gemini_thinking_config(
    reasoning_selection: ReasoningSelection | dict | str | None,
):
    """Build Gemini's SDK thinking config from an already validated selection."""

    if reasoning_selection is None:
        return None
    selection = parse_reasoning_selection(reasoning_selection)
    if selection.mode == "default":
        return None
    if selection.mode == "custom":
        return genai_types.ThinkingConfig(
            thinkingBudget=selection.budget_tokens,
            includeThoughts=True,
        )
    if selection.mode == "off":
        return genai_types.ThinkingConfig(thinkingBudget=0)
    if selection.mode == "auto":
        # Gemini 2.5 spells dynamic thinking as a budget of -1.
        return genai_types.ThinkingConfig(thinkingBudget=-1, includeThoughts=True)
    return genai_types.ThinkingConfig(thinkingLevel=selection.mode, includeThoughts=True)


def _serialize_gemini_content(content):
    """Keep signed Gemini parts JSON-safe while crossing the internal SSE boundary."""

    if hasattr(content, "model_dump"):
        # JSON mode base64-encodes bytes such as ``thoughtSignature`` so the
        # object survives the internal SSE envelope without lossy coercion.
        return content.model_dump(mode="json", by_alias=True, exclude_none=True)
    return content

async def call_gemini_api(messages, model, temperature, max_tokens, prompt, conversation_id, current_user, request, user_message=None, user_api_key=None, tools=None,
                          input_token_fallback=None,
                          pdf_error_metadata=None,
                          prompt_id=None, watchdog_config=None, watchdog_hint_active=False, watchdog_hint_eval_id=None,
                          llm_id=None, save_to_db: bool = True, web_search_mode=None, byok: bool = False,
                          pending_attachment_refs: Optional[list[str]] = None,
                          strip_device_action_blocks: bool = False,
                          billing_reservation_id: str | None = None,
                          reasoning_selection: ReasoningSelection | dict | str | None = None,
                          tool_choice: dict | None = None,
                          allow_parallel_tool_calls: bool = False):
    global stop_signals
    logger.info("Entering call_gemini_api")
    user_id = current_user.id
    error_yielded = False
    hosted_prompt_billing = web_search_mode == 'native' and str(model).startswith('gemini-2.5')
    if web_search_mode == 'native' and not hosted_prompt_billing:
        from integrations.applications.billing import current_application_operation
        if current_application_operation(user_id) is not None:
            raise EmbedError('application_search_connector_required', 403)

    # Determine API key: user's custom key or global
    api_key = user_api_key if user_api_key else gemini_key
    from integrations.applications.external_execution import gemini_http_options
    http_options = gemini_http_options()
    client = google_genai.Client(api_key=api_key, **({"http_options": http_options} if http_options else {}))
    if user_api_key:
        logger.info("Using user's custom Google AI API key")

    # Build config
    config = genai_types.GenerateContentConfig(
        system_instruction=prompt,
        max_output_tokens=max_tokens,
    )
    if gemini_supports_temperature(model):
        config.temperature = temperature
    thinking_config = _gemini_thinking_config(reasoning_selection)
    if thinking_config is not None:
        config.thinking_config = thinking_config

    # Add tools: google_search (native web search) and/or function declarations
    if web_search_mode == 'native':
        tools_list = [genai_types.Tool(google_search=genai_types.GoogleSearch())]
        if tools:
            tools_list.append(genai_types.Tool(function_declarations=tools))
            config.automatic_function_calling = genai_types.AutomaticFunctionCallingConfig(disable=True)
        config.tools = tools_list
        logger.info(f"[call_gemini_api] - Native web search enabled with google_search tool{f' + {len(tools)} function declarations' if tools else ''}")
    elif tools:
        config.tools = [genai_types.Tool(function_declarations=tools)]
        config.automatic_function_calling = genai_types.AutomaticFunctionCallingConfig(disable=True)
        logger.info(f"[call_gemini_api] - Initialized with {len(tools)} tool declarations")

    if tool_choice is not None:
        config.tool_config = genai_types.ToolConfig(
            function_calling_config=genai_types.FunctionCallingConfig(
                mode=tool_choice["type"].upper(),
            ),
        )

    # Build contents from messages (can be string or structured Content objects)
    contents = messages

    # Generate response
    content = ""
    input_tokens = output_tokens = total_tokens = 0
    function_calls_detected: list[dict] = []
    serialized_gemini_content = None
    last_chunk = None
    response_parts = []
    finish_reason_text = ""
    citations = []
    thinking_open = False
    search_usage = None
    search_usage_complete = False
    search_terminal_seen = False
    search_request_rejected = False
    search_grounded = False
    unresolved_search_billing = False

    try:
        if hosted_prompt_billing:
            # Gemini 2.5 bills a grounded prompt, regardless of its query count.
            search_usage = await prepare_hosted_search('gemini', user_id,
                byok=bool(byok or user_api_key), max_uses=1)
            await search_usage.claim()
        async for chunk in await client.aio.models.generate_content_stream(
            model=model,
            contents=contents,
            config=config,
        ):
            last_chunk = chunk
            if chunk.usage_metadata:
                input_tokens = chunk.usage_metadata.prompt_token_count or 0
                output_tokens = (chunk.usage_metadata.candidates_token_count or 0) + (
                    getattr(chunk.usage_metadata, "thoughts_token_count", None) or 0
                )
                total_tokens = chunk.usage_metadata.total_token_count or 0

            if stop_signals.get(conversation_id):
                logger.info("Stop signal received, exiting Gemini API call loop.")
                break

            if search_usage is not None:
                for candidate in chunk.candidates or []:
                    metadata = getattr(candidate, 'grounding_metadata', None)
                    if metadata is not None:
                        queries = getattr(metadata, 'web_search_queries', None) or []
                        groundings = getattr(metadata, 'grounding_chunks', None) or []
                        search_grounded = search_grounded or any(isinstance(query, str) and query.strip() for query in queries)
                        search_grounded = search_grounded or any(
                            getattr(getattr(item, 'web', None), 'uri', None) for item in groundings)
                    finish = getattr(candidate, 'finish_reason', None)
                    finish_text = getattr(finish, 'name', None) or str(finish or '')
                    search_terminal_seen = search_terminal_seen or bool(
                        finish_text and finish_text.upper() not in {'FINISH_REASON_UNSPECIFIED', '0'})
                search_usage.observe_usage(int(bool(search_grounded)))

            # Check for safety blocks
            if chunk.prompt_feedback and chunk.prompt_feedback.block_reason:
                content = "\n\n*Sorry, but I cannot provide a response to that request. Please try rephrasing your question.*"
                yield f"data: {orjson.dumps({'content': content}).decode()}\n\n"
                break

            # Check for function calls
            saw_content_parts = False
            if chunk.candidates:
                for candidate in chunk.candidates:
                    finish = getattr(candidate, "finish_reason", None)
                    if finish:
                        finish_reason_text = getattr(finish, "name", None) or str(finish)
                    if candidate.content and candidate.content.parts:
                        for part in candidate.content.parts:
                            saw_content_parts = True
                            response_parts.append(part)
                            if part.function_call:
                                if function_calls_detected and not allow_parallel_tool_calls:
                                    raise ValueError("Gemini returned multiple tool calls in one turn. Aurvek requires one tool call per turn; no tools were executed.")
                                if len(function_calls_detected) >= MAX_ADAPTER_TOOL_CALLS:
                                    raise ValueError(f"Gemini returned too many tool calls in one turn (maximum {MAX_ADAPTER_TOOL_CALLS}).")
                                fc = part.function_call
                                fc_name = str(getattr(fc, 'name', None) or '').strip()
                                if not fc_name:
                                    raise ValueError("Gemini returned a tool call without a function name.")
                                raw_args = getattr(fc, 'args', None)
                                if raw_args is None:
                                    parsed_args = {}
                                elif isinstance(raw_args, Mapping):
                                    parsed_args = dict(raw_args)
                                else:
                                    raise ValueError("Gemini returned invalid tool call arguments.")
                                function_calls_detected.append({
                                    'name': fc_name,
                                    'arguments': parsed_args,
                                    'id': getattr(fc, 'id', None) or '',
                                })
                                logger.info(f"[call_gemini_api] - Function call detected: {fc_name}")
                                continue
                            part_text = getattr(part, "text", None)
                            if not part_text:
                                continue
                            if getattr(part, "thought", False):
                                if not thinking_open:
                                    thinking_open = True
                                    yield f"data: {orjson.dumps({'type': 'thinking_start'}).decode()}\n\n"
                                yield f"data: {orjson.dumps({'thinking': part_text, 'type': 'thinking'}).decode()}\n\n"
                            else:
                                if thinking_open:
                                    thinking_open = False
                                    yield f"data: {orjson.dumps({'type': 'thinking_end'}).decode()}\n\n"
                                content += part_text
                                yield f"data: {orjson.dumps({'content': part_text}).decode()}\n\n"
            # SDK ``chunk.text`` is a convenience aggregate.  Once parts are
            # available, stream them above so thought parts never leak into answer text.
            if not saw_content_parts and chunk.text:
                if thinking_open:
                    thinking_open = False
                    yield f"data: {orjson.dumps({'type': 'thinking_end'}).decode()}\n\n"
                content += chunk.text
                yield f"data: {orjson.dumps({'content': chunk.text}).decode()}\n\n"
        else:
            # EOF alone is not a provider confirmation. Require a terminal
            # candidate and retain unknown/cancelled streams for reconciliation.
            search_usage_complete = search_terminal_seen

        # Preserve the complete model turn, including trailing thought signatures.
        if function_calls_detected:
            serialized_gemini_content = _serialize_gemini_content(
                genai_types.Content(role="model", parts=response_parts)
            )

        if not total_tokens:
            input_tokens = 0
            output_tokens = estimate_message_tokens(content)
            total_tokens = input_tokens + output_tokens

        if "MAX_TOKENS" in finish_reason_text.upper():
            _log_truncated_response("Gemini", model, conversation_id, llm_id, finish_reason_text, max_tokens)

        if finish_reason_text and finish_reason_text not in {"STOP", "MAX_TOKENS", "FINISH_REASON_UNSPECIFIED"}:
            raise ValueError(f"Gemini stopped generation ({finish_reason_text}).")

        # Extract grounding metadata for native web search (Phase 3)
        if web_search_mode == 'native' and last_chunk and last_chunk.candidates:
            candidate = last_chunk.candidates[0]
            grounding_meta = getattr(candidate, 'grounding_metadata', None)
            if grounding_meta:
                citations = []
                search_queries = grounding_meta.web_search_queries or []
                chunks = grounding_meta.grounding_chunks or []
                supports = grounding_meta.grounding_supports or []

                # Map grounding_supports (cited text segments) to their source chunks
                for support in supports:
                    seg = support.segment
                    chunk_indices = support.grounding_chunk_indices or []
                    for idx in chunk_indices:
                        if idx < len(chunks) and chunks[idx].web:
                            citations.append({
                                "url": chunks[idx].web.uri or "",
                                "title": chunks[idx].web.title or "",
                                "cited_text": seg.text or "",
                                "start_index": seg.start_index,
                                "end_index": seg.end_index,
                            })

                # Add source chunks not already cited inline
                cited_urls = {c["url"] for c in citations}
                for chunk in chunks:
                    if chunk.web and chunk.web.uri and chunk.web.uri not in cited_urls:
                        citations.append({"url": chunk.web.uri, "title": chunk.web.title or ""})

                # Google Search widget HTML (mandatory per ToS)
                widget_html = None
                sep = getattr(grounding_meta, 'search_entry_point', None)
                if sep:
                    widget_html = getattr(sep, 'rendered_content', None)

                if citations:
                    yield build_citation_event(citations, search_queries or None, widget_html)
                    logger.info(f"[call_gemini_api] - Native search: {len(citations)} citations from {len(search_queries)} queries")

    except EmbedError as e:
        yield f"data: {orjson.dumps({'error': e.code, 'error_code': e.code}).decode()}\n\n"
        error_yielded = True
    except BillingReservationError as e:
        yield f"data: {orjson.dumps({'error': str(e), 'error_code': 'hosted_search_billing_unavailable'}).decode()}\n\n"
        error_yielded = True
    except Exception as e:
        status = getattr(e, 'code', None) or getattr(e, 'status_code', None)
        search_request_rejected = status in {400, 401, 403, 404, 413, 422, 429}
        logger.error(f"[call_gemini_api] - Error calling Gemini API: {e}")
        await record_provider_error_for_label("Gemini", message=str(e), exception=e, model=model, byok=byok)
        yield f"data: {orjson.dumps(_provider_error_payload('Gemini', str(e), user_message, pdf_error_metadata, current_user, conversation_id)).decode()}\n\n"
        error_yielded = True
    finally:
        if search_usage is not None:
            unresolved_search_billing = not await search_usage.finish(
                complete=search_usage_complete, rejected=search_request_rejected)
        await client.aio.aclose()

    if thinking_open:
        yield f"data: {orjson.dumps({'type': 'thinking_end'}).decode()}\n\n"

    billing_input_tokens = input_tokens
    billing_output_tokens = output_tokens
    if (
        billing_reservation_id
        and save_to_db
        and (content or function_calls_detected or input_tokens or output_tokens)
    ):
        billing_input_tokens, billing_output_tokens = (
            await accumulate_ai_provider_call_usage(
                reservation_id=billing_reservation_id,
                user_id=user_id,
                reported_input_tokens=input_tokens,
                reported_output_tokens=output_tokens,
                input_payload=(prompt, messages),
                output_payload=(content, function_calls_detected),
                input_token_fallback=input_token_fallback,
                output_token_cap=max_tokens,
                llm_id=llm_id,
                model=model,
                prompt_id=prompt_id,
                byok=byok,
            )
        )

    if unresolved_search_billing:
        yield f"data: {orjson.dumps({'error': 'Hosted search usage could not be confirmed; its reservation is retained for reconciliation.', 'error_code': 'hosted_search_usage_unconfirmed'}).decode()}\n\n"
        return

    if error_yielded:
        return

    if not content.strip() and not function_calls_detected and not stop_signals.get(conversation_id):
        reason = finish_reason_text or "no finish reason"
        empty_msg = (
            f"Gemini reached the output limit ({max_tokens} tokens) before returning an answer. Increase the output limit or reduce the thinking level."
            if finish_reason_text == "MAX_TOKENS"
            else f"Gemini returned no answer ({reason})."
        )
        logger.warning(
            "Gemini response without text: model=%s conversation=%s finish=%s input_tokens=%s output_tokens=%s max_tokens=%s",
            model, conversation_id, reason, input_tokens, output_tokens, max_tokens,
        )
        await record_provider_error_for_label("Gemini", message=empty_msg, model=model, byok=byok)
        yield f"data: {orjson.dumps(_provider_error_payload('Gemini', empty_msg, user_message, pdf_error_metadata, current_user, conversation_id)).decode()}\n\n"
        return

    # Handle function calls (skip when save_to_db=False, i.e. Multi-AI mode)
    if function_calls_detected and save_to_db:
        await record_provider_success_for_label("Gemini", model=model, byok=byok)
        if stop_signals.get(conversation_id, False):
            return
        usage_payload = {'input_tokens': billing_input_tokens, 'output_tokens': billing_output_tokens}
        if len(function_calls_detected) == 1:
            fc0 = function_calls_detected[0]
            logger.info(f"[call_gemini_api] - Tool call: {fc0['name']}")
            logger.debug(f"[call_gemini_api] - Tool call args: {fc0['arguments']}")
            yield f"data: {orjson.dumps({'tool_call': {'name': fc0['name'], 'arguments': fc0['arguments'], 'id': fc0['id'], 'gemini_content': serialized_gemini_content, '_billing_usage': usage_payload}, 'pre_tool_content': content}).decode()}\n\n"
        else:
            logger.info(f"[call_gemini_api] - Parallel tool calls ({len(function_calls_detected)}): {[c['name'] for c in function_calls_detected]}")
            yield f"data: {orjson.dumps({'tool_calls': function_calls_detected, 'gemini_content': serialized_gemini_content, '_billing_usage': usage_payload, 'pre_tool_content': content}).decode()}\n\n"
        yield f"data: {orjson.dumps({'tool_call_pending': True}).decode()}\n\n"
        return

    if save_to_db:
        was_stopped = stop_signals.get(conversation_id, False)
        if not content.strip():
            if was_stopped:
                logger.info(f"User stopped stream before content for conversation {conversation_id}. Skipping save.")
            return
        else:
            try:
                await record_provider_success_for_label("Gemini", model=model, byok=byok)
                citations_data = orjson.dumps(citations).decode() if citations else None
                user_message_id, bot_message_id = await save_content_to_db(content, input_tokens, output_tokens, total_tokens, conversation_id, user_id, model, user_message=user_message,
                                                                            input_token_fallback=input_token_fallback,
                                                                            prompt_id=prompt_id, watchdog_config=watchdog_config, watchdog_hint_active=watchdog_hint_active, watchdog_hint_eval_id=watchdog_hint_eval_id,
                                                                            llm_id=llm_id, citations_json=citations_data, byok=byok, pending_attachment_refs=pending_attachment_refs,
                                                                            strip_device_action_blocks=strip_device_action_blocks,
                                                                            billing_reservation_id=billing_reservation_id,
                                                                            billing_only_accumulated_usage=bool(billing_reservation_id))
                persisted = persistence_result_payload(user_message_id, bot_message_id)
                yield f"data: {orjson.dumps(persisted).decode()}\n\n"
                if persisted.get("persistence_error"):
                    return
            except StaleChannelTurnError:
                raise
            except Exception:
                logger.exception("[call_gemini_api] - Error saving content to database")
                yield f"data: {orjson.dumps(persistence_error_payload()).decode()}\n\n"
                return

        yield content.strip()
    else:
        if content.strip():
            await record_provider_success_for_label("Gemini", model=model, byok=byok)
        yield f"data: {orjson.dumps({'token_info': True, 'input_tokens': input_tokens, 'output_tokens': output_tokens}).decode()}\n\n"
        yield "data: [DONE]\n\n"
