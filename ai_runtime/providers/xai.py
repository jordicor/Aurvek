from integrations.applications.external_execution import provider_request
from integrations.embed.models import EmbedError

from ai_runtime.dependencies import *
from ai_runtime.config import MAX_ADAPTER_TOOL_CALLS, _log_truncated_response
from ai_runtime.errors import _extract_human_error_message, _human_exception_error, _provider_error_payload
from ai_runtime.persistence.messages import persistence_error_payload, persistence_result_payload, save_content_to_db
from ai_runtime.providers.openai_chat import _chat_reasoning_effort, call_llm_api
from ai_runtime.providers.openai_responses import _convert_messages_for_responses_api
from ai_runtime.provider_health import record_provider_error_for_label, record_provider_success_for_label
from billing.usage_reservations import accumulate_ai_provider_call_usage
from ai_runtime.reasoning import ReasoningSelection, parse_reasoning_selection


def _xai_reasoning_payload(
    reasoning_selection: ReasoningSelection | dict | str | None,
) -> dict | None:
    """Translate only the reasoning fields documented by the xAI API."""

    if reasoning_selection is None:
        return None
    selection = parse_reasoning_selection(reasoning_selection)
    if selection.mode == "default":
        return None
    effort = "none" if selection.mode == "off" else selection.mode
    return {"effort": effort}

async def call_xai_api(messages, model, temperature, max_tokens, prompt, conversation_id, current_user, request, user_message=None, user_api_key=None, tools=None,
                       input_token_fallback=None,
                       pdf_error_metadata=None,
                       prompt_id=None, watchdog_config=None, watchdog_hint_active=False, watchdog_hint_eval_id=None,
                       llm_id=None, save_to_db: bool = True, web_search_mode=None, byok: bool = False,
                       pending_attachment_refs: Optional[list[str]] = None,
                       strip_device_action_blocks: bool = False,
                       billing_reservation_id: str | None = None,
                       reasoning_selection: ReasoningSelection | dict | str | None = None,
                       allow_parallel_tool_calls: bool = False):
    api_url = "https://api.x.ai/v1/chat/completions"
    api_key = user_api_key or xai_key  # Use user's key if provided
    reasoning_effort = _chat_reasoning_effort(reasoning_selection)

    async for chunk in call_llm_api(
        messages,
        model,
        temperature,
        max_tokens,
        prompt,
        conversation_id,
        current_user,
        request,
        api_url,
        api_key,
        "xAI (Grok)",
        user_message=user_message,
        input_token_fallback=input_token_fallback,
        pdf_error_metadata=pdf_error_metadata,
        tools=tools,
        prompt_id=prompt_id,
        watchdog_config=watchdog_config,
        watchdog_hint_active=watchdog_hint_active,
        watchdog_hint_eval_id=watchdog_hint_eval_id,
        llm_id=llm_id,
        save_to_db=save_to_db,
        web_search_mode=web_search_mode,
        byok=byok,
        extra_body={"reasoning_effort": reasoning_effort} if reasoning_effort is not None else None,
        pending_attachment_refs=pending_attachment_refs,
        strip_device_action_blocks=strip_device_action_blocks,
        billing_reservation_id=billing_reservation_id,
        allow_parallel_tool_calls=allow_parallel_tool_calls,
    ):
        yield chunk


async def call_xai_responses_api(messages, model, temperature, max_tokens, prompt, conversation_id, current_user, request, user_message=None, user_api_key=None, tools=None,
                                  input_token_fallback=None,
                                  pdf_error_metadata=None,
                                  prompt_id=None, watchdog_config=None, watchdog_hint_active=False, watchdog_hint_eval_id=None,
                                  llm_id=None, save_to_db: bool = True, web_search_mode=None, byok: bool = False,
                                  pending_attachment_refs: Optional[list[str]] = None,
                                  strip_device_action_blocks: bool = False,
                                  billing_reservation_id: str | None = None,
                                  reasoning_selection: ReasoningSelection | dict | str | None = None,
                                  allow_parallel_tool_calls: bool = False):
    """
    xAI Responses API call function. Replaces call_xai_api for all xAI/Grok calls.
    Uses /v1/responses endpoint with semantic SSE events instead of Chat Completions.

    Key differences from OpenAI's call_gpt_responses_api:
    - System prompt goes as first item in input array (no 'instructions' parameter)
    - Citations come as response.citations (flat URL list) + inline [[N]](url) markdown
    - x_search tool available for X/Twitter search alongside web_search

    Emits the same SSE format as other providers for frontend compatibility.
    """
    global stop_signals
    logger.info("enters call_xai_responses_api")

    from integrations.applications.billing import current_application_operation
    from integrations.embed.models import EmbedError
    if current_application_operation(current_user.id) is not None and any(
            item.get("type") in {"web_search", "x_search"} for item in (tools or [])):
        raise EmbedError("application_search_connector_required", 403)

    error_yielded = False
    stream_interruption: BaseException | None = None
    deferred_error_event = None
    api_url = "https://api.x.ai/v1/responses"
    api_key = user_api_key or xai_key

    user_id = current_user.id

    # Convert Chat Completions message format to Responses API format
    messages = _convert_messages_for_responses_api(messages)

    # Build request body
    data = {
        "model": model,
        "input": messages,
        "stream": True,
        "store": False,
    }
    reasoning = _xai_reasoning_payload(reasoning_selection)
    if reasoning is not None:
        data["reasoning"] = reasoning

    # xAI does NOT support 'instructions' — system prompt goes as first item in input
    if prompt:
        data["input"].insert(0, {"role": "system", "content": prompt})

    data["temperature"] = temperature

    if max_tokens:
        data["max_output_tokens"] = max_tokens

    # Shallow copy to avoid mutating the caller's list if server tools are appended later
    if tools:
        data["tools"] = list(tools)
        data["tool_choice"] = "auto"
        data["parallel_tool_calls"] = bool(allow_parallel_tool_calls)
        data["include"] = ["reasoning.encrypted_content"]

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }

    content = ""
    input_tokens = output_tokens = total_tokens = 0
    citations = []
    truncated = False
    thinking_open = False
    response_output_items: list[dict] = []
    response_completed = False
    tool_stream_invalid = False
    tool_seen = False
    multiple_tool_calls = False
    too_many_tool_calls = False
    tracked_calls: list[dict] = []

    def _track_function_event(event, item=None) -> dict | None:
        # Match events to their call entry; never concatenate deltas belonging to another call.
        nonlocal tool_seen, multiple_tool_calls, too_many_tool_calls, tool_stream_invalid
        item = item or {}
        out_idx = event.get("output_index")
        item_id = item.get("id") or event.get("item_id")
        call_id = item.get("call_id") or event.get("call_id")
        name = item.get("name") or ""
        identity = (out_idx, item_id, call_id)

        matches = []
        for entry in tracked_calls:
            previous = (entry["output_index"], entry["item_id"], entry["call_id"])
            if any(old is not None and new is not None and old == new for old, new in zip(previous, identity)):
                matches.append(entry)

        if not matches and all(v is None for v in identity) and event.get("type") != "response.output_item.added":
            if len(tracked_calls) == 1:
                matches.append(tracked_calls[0])
            elif len(tracked_calls) > 1:
                tool_stream_invalid = True
                return None

        if len(matches) > 1:
            if not allow_parallel_tool_calls:
                multiple_tool_calls = True
            else:
                tool_stream_invalid = True
            return None

        if len(matches) == 1:
            entry = matches[0]
            previous = (entry["output_index"], entry["item_id"], entry["call_id"])
            if ((name and entry["name"] and name != entry["name"])
                    or any(old is not None and new is not None and old != new for old, new in zip(previous, identity))):
                if not allow_parallel_tool_calls:
                    multiple_tool_calls = True
                else:
                    tool_stream_invalid = True
                return None
            if out_idx is not None:
                entry["output_index"] = out_idx
            if item_id:
                entry["item_id"] = item_id
            if call_id:
                entry["call_id"] = call_id
            if name:
                entry["name"] = name
            tool_seen = True
            return entry

        if tool_seen and not allow_parallel_tool_calls:
            multiple_tool_calls = True
            return None
        tool_seen = True
        if len(tracked_calls) >= MAX_ADAPTER_TOOL_CALLS:
            too_many_tool_calls = True
            return None
        entry = {
            "output_index": out_idx,
            "item_id": item_id,
            "call_id": call_id,
            "name": name,
            "arguments": "",
            "output_item": None,
        }
        tracked_calls.append(entry)
        return entry

    logger.info(f"call_xai_responses_api -> model: {model}, tools: {len(tools) if tools else 0}")

    # Grok models may need extra time for reasoning
    timeout_seconds = 300
    timeout = aiohttp.ClientTimeout(total=timeout_seconds, connect=10)

    async with aiohttp.ClientSession(timeout=timeout) as session:
        try:
            async with provider_request(session, api_url, headers=headers, json=data) as response:
                if response.status == 200:
                    buffer = ""
                    raw_remainder = b""

                    async for chunk in response.content.iter_any():
                        if stop_signals.get(conversation_id):
                            logger.info("Stop signal received, exiting xAI Responses API call loop.")
                            break

                        raw_remainder += chunk
                        try:
                            chunk_str = raw_remainder.decode("utf-8")
                            raw_remainder = b""
                        except UnicodeDecodeError:
                            for trim in range(1, 4):
                                try:
                                    chunk_str = raw_remainder[:-trim].decode("utf-8")
                                    raw_remainder = raw_remainder[-trim:]
                                    break
                                except UnicodeDecodeError:
                                    continue
                            else:
                                continue

                        buffer += chunk_str

                        while "\n\n" in buffer:
                            event_block, buffer = buffer.split("\n\n", 1)

                            event_type = None
                            data_str = None
                            for line in event_block.split("\n"):
                                line = line.strip()
                                if line.startswith("event: "):
                                    event_type = line[7:]
                                elif line.startswith("data: "):
                                    data_str = line[6:]

                            if not data_str or data_str == "[DONE]":
                                continue

                            try:
                                event_data = orjson.loads(data_str)
                            except orjson.JSONDecodeError as e:
                                logger.warning(f"[call_xai_responses_api] JSON decode warning: {e}")
                                tool_stream_invalid = True
                                continue

                            etype = event_type or event_data.get("type", "")
                            # Failure/incomplete events can still report real partial usage.
                            response_usage = (event_data.get("response") or {}).get("usage") or {}
                            input_tokens = response_usage.get("input_tokens", input_tokens)
                            output_tokens = response_usage.get("output_tokens", output_tokens)
                            total_tokens = input_tokens + output_tokens

                            # --- Text streaming ---
                            if etype in ("response.output_text.delta", "response.text.delta"):
                                delta = event_data.get("delta", "")
                                if delta:
                                    if thinking_open:
                                        thinking_open = False
                                        yield f"data: {orjson.dumps({'type': 'thinking_end'}).decode()}\n\n"
                                    content += delta
                                    yield f"data: {orjson.dumps({'content': delta}).decode()}\n\n"

                            elif etype in {
                                "response.reasoning_summary_text.delta",
                                "response.reasoning.delta",
                                "response.reasoning_text.delta",
                            }:
                                delta = event_data.get("delta", "")
                                if delta:
                                    if not thinking_open:
                                        thinking_open = True
                                        yield f"data: {orjson.dumps({'type': 'thinking_start'}).decode()}\n\n"
                                    yield f"data: {orjson.dumps({'thinking': delta, 'type': 'thinking'}).decode()}\n\n"

                            elif etype in {
                                "response.reasoning_summary_text.done",
                                "response.reasoning.done",
                                "response.reasoning_text.done",
                            } and thinking_open:
                                thinking_open = False
                                yield f"data: {orjson.dumps({'type': 'thinking_end'}).decode()}\n\n"

                            # --- Web search status ---
                            elif etype == "response.web_search_call.in_progress":
                                yield f"data: {orjson.dumps({'searching': True}).decode()}\n\n"

                            elif etype == "response.web_search_call.searching":
                                pass

                            elif etype == "response.web_search_call.completed":
                                yield f"data: {orjson.dumps({'searching': False}).decode()}\n\n"

                            # --- Function call handling ---
                            elif etype in {"response.output_item.added", "response.output_item.done"}:
                                item = event_data.get("item", {})
                                if isinstance(item, dict):
                                    if etype == "response.output_item.added":
                                        response_output_items.append(item)
                                    if item.get("type") == "function_call":
                                        entry = _track_function_event({**event_data, "type": etype}, item)
                                        if entry is not None:
                                            entry["output_item"] = item
                                            if item.get("arguments") is not None:
                                                entry["arguments"] = item["arguments"]

                            elif etype in {"response.function_call_arguments.delta", "response.function_call_arguments.done"}:
                                entry = _track_function_event(event_data)
                                if entry is not None:
                                    if etype.endswith(".delta"):
                                        entry["arguments"] += event_data.get("delta", "")
                                    elif "arguments" in event_data:
                                        entry["arguments"] = event_data["arguments"]
                                    if entry["output_item"] is not None:
                                        entry["output_item"]["arguments"] = entry["arguments"]

                            # --- Citations (xAI sends url_citation annotations like OpenAI) ---
                            elif etype == "response.output_text.annotation.added":
                                annotation = event_data.get("annotation", {})
                                if annotation.get("type") == "url_citation":
                                    citations.append({
                                        "url": annotation.get("url", ""),
                                        "title": annotation.get("title", ""),
                                        "start_index": annotation.get("start_index"),
                                        "end_index": annotation.get("end_index"),
                                    })

                            # --- Completion ---
                            elif etype == "response.completed":
                                resp = event_data.get("response", {})
                                final_output = resp.get("output")
                                if isinstance(final_output, list):
                                    response_output_items = final_output
                                    function_items = [(index, item) for index, item in enumerate(final_output)
                                                      if isinstance(item, dict) and item.get("type") == "function_call"]
                                    if tool_seen and not function_items:
                                        tool_stream_invalid = True
                                    if len(function_items) > 1 and not allow_parallel_tool_calls:
                                        tool_seen = multiple_tool_calls = True
                                    elif len(function_items) > MAX_ADAPTER_TOOL_CALLS:
                                        tool_seen = too_many_tool_calls = True
                                    elif function_items:
                                        if tracked_calls and len(function_items) != len(tracked_calls):
                                            tool_stream_invalid = True
                                        for index, item in function_items:
                                            entry = _track_function_event({"output_index": index}, item)
                                            if entry is not None:
                                                entry["output_item"] = item
                                                entry["name"] = item.get("name") or entry["name"]
                                                entry["arguments"] = item.get("arguments", entry["arguments"])
                                incomplete_reason = (resp.get("incomplete_details") or {}).get("reason")
                                if not truncated and (resp.get("status") == "incomplete" or incomplete_reason in {"max_output_tokens", "max_tokens"}):
                                    truncated = True
                                    _log_truncated_response(
                                        "xAI Responses",
                                        model,
                                        conversation_id,
                                        llm_id,
                                        incomplete_reason or resp.get("status") or "incomplete",
                                        max_tokens,
                                    )
                                response_completed = (etype == "response.completed"
                                                      and resp.get("status") in {None, "completed"}
                                                      and not resp.get("error") and not incomplete_reason and not truncated)
                                usage = resp.get("usage", {})
                                input_tokens = usage.get("input_tokens", input_tokens)
                                output_tokens = usage.get("output_tokens", output_tokens)
                                total_tokens = input_tokens + output_tokens

                                # Extract citations from response.citations (flat URL list)
                                flat_citations = resp.get("citations", [])
                                for url in flat_citations:
                                    if not any(c["url"] == url for c in citations):
                                        citations.append({"url": url, "title": ""})

                                # Also extract structured annotations from output items
                                for output_item in resp.get("output", []):
                                    if output_item.get("type") == "message":
                                        for part in output_item.get("content", []):
                                            for ann in part.get("annotations", []):
                                                if ann.get("type") == "url_citation":
                                                    url = ann.get("url", "")
                                                    if not any(c["url"] == url and c.get("start_index") == ann.get("start_index") for c in citations):
                                                        citations.append({
                                                            "url": url,
                                                            "title": ann.get("title", ""),
                                                            "start_index": ann.get("start_index"),
                                                            "end_index": ann.get("end_index"),
                                                        })

                            # --- Errors ---
                            elif etype in {"response.failed", "error"}:
                                error_info = (event_data.get("response") or {}).get("error") or event_data.get("error") or event_data
                                error_msg = error_info.get("message", "Unknown API error")
                                error_code = error_info.get("code") or error_info.get("type")
                                if isinstance(error_code, str) and error_code.strip() and error_code.strip() not in error_msg:
                                    error_msg = f"{error_code.strip()}: {error_msg}"
                                logger.error(f"[call_xai_responses_api] Response failed: {error_msg}")
                                await record_provider_error_for_label("xAI (Grok)", message=error_msg, model=model, byok=byok)
                                yield f"data: {orjson.dumps(_provider_error_payload('xAI (Grok)', error_msg, user_message, pdf_error_metadata, current_user, conversation_id)).decode()}\n\n"
                                error_yielded = True

                            elif etype == "response.incomplete":
                                resp = event_data.get("response", {})
                                reason = (resp.get("incomplete_details") or {}).get("reason") or "incomplete"
                                if not truncated:
                                    truncated = True
                                    _log_truncated_response("xAI Responses", model, conversation_id, llm_id, reason, max_tokens)

                            # --- Refusal ---
                            elif etype == "response.refusal.delta":
                                delta = event_data.get("delta", "")
                                if delta:
                                    content += delta
                                    yield f"data: {orjson.dumps({'content': delta}).decode()}\n\n"

                    tool_stream_invalid |= bool(raw_remainder or buffer.strip())

                else:
                    error_body = await response.text()
                    raw_log = f"[call_xai_responses_api] Error: status {response.status}. Body: {error_body}"
                    logger.error(raw_log)
                    human_msg = _extract_human_error_message(error_body, response.status, "xAI (Grok)")
                    await record_provider_error_for_label(
                        "xAI (Grok)",
                        message=human_msg,
                        status_code=response.status,
                        model=model,
                        byok=byok,
                    )
                    yield f"data: {orjson.dumps(_provider_error_payload('xAI (Grok)', human_msg, user_message, pdf_error_metadata, current_user, conversation_id)).decode()}\n\n"
                    error_yielded = True

        except (asyncio.CancelledError, GeneratorExit) as exc:
            stream_interruption = exc
        except asyncio.TimeoutError as exc:
            error_message = f"[call_xai_responses_api] Request timed out after {timeout_seconds}s for model {model}"
            logger.error(error_message)
            human_msg = _human_exception_error(exc, "xAI (Grok)")
            await record_provider_error_for_label("xAI (Grok)", message=human_msg, exception=exc, model=model, byok=byok)
            deferred_error_event = f"data: {orjson.dumps(_provider_error_payload('xAI (Grok)', human_msg, user_message, pdf_error_metadata, current_user, conversation_id)).decode()}\n\n"
            error_yielded = True

        except aiohttp.ClientError as exc:
            error_message = f"[call_xai_responses_api] Network error: {str(exc)}"
            logger.error(error_message)
            human_msg = _human_exception_error(exc, "xAI (Grok)")
            await record_provider_error_for_label("xAI (Grok)", message=human_msg, exception=exc, model=model, byok=byok)
            deferred_error_event = f"data: {orjson.dumps(_provider_error_payload('xAI (Grok)', human_msg, user_message, pdf_error_metadata, current_user, conversation_id)).decode()}\n\n"
            error_yielded = True

        except EmbedError as exc:
            # Application accounting refused or revoked the call: not a provider fault.
            logger.warning(f"[call_xai_responses_api] Application refused the call: {exc.code}")
            deferred_error_event = f"data: {orjson.dumps({'error': exc.code, 'error_code': exc.code}).decode()}\n\n"
            error_yielded = True

        except Exception as exc:
            error_message = f"[call_xai_responses_api] Unexpected error: {str(exc)}"
            logger.error(error_message)
            human_msg = _human_exception_error(exc, "xAI (Grok)")
            await record_provider_error_for_label("xAI (Grok)", message=human_msg, exception=exc, model=model, byok=byok)
            deferred_error_event = f"data: {orjson.dumps(_provider_error_payload('xAI (Grok)', human_msg, user_message, pdf_error_metadata, current_user, conversation_id)).decode()}\n\n"
            error_yielded = True

    try:
        if thinking_open and stream_interruption is None:
            yield f"data: {orjson.dumps({'type': 'thinking_end'}).decode()}\n\n"

        # Emit citations if any were collected
        if citations and stream_interruption is None:
            yield f"data: {orjson.dumps({'type': 'web_search_citations', 'citations': citations}).decode()}\n\n"
    finally:
        # Closing an SSE consumer must not discard usage already received.
        billing_input_tokens = input_tokens
        billing_output_tokens = output_tokens
        if (
            billing_reservation_id
            and save_to_db
            and (content or tool_seen or input_tokens or output_tokens)
        ):
            billing_input_tokens, billing_output_tokens = (
                await accumulate_ai_provider_call_usage(
                    reservation_id=billing_reservation_id,
                    user_id=current_user.id,
                    reported_input_tokens=input_tokens,
                    reported_output_tokens=output_tokens,
                    input_payload=messages,
                    output_payload=(
                        (content, tracked_calls[0]["name"], tracked_calls[0]["arguments"])
                        if len(tracked_calls) == 1
                        else (content, [(c["name"], c["arguments"]) for c in tracked_calls])
                        if tracked_calls
                        else (content, "", "")
                    ),
                    input_token_fallback=input_token_fallback,
                    output_token_cap=max_tokens,
                    llm_id=llm_id,
                    model=model,
                    prompt_id=prompt_id,
                    byok=byok,
                )
            )

    if stream_interruption is not None:
        raise stream_interruption

    # Report exceptions only after accounting for the received output.
    if deferred_error_event is not None:
        yield deferred_error_event

    # Bill the received output before rejecting an unsafe or incomplete call.
    if tool_seen and save_to_db:
        tool_error = None
        parsed_calls: list[dict] = []
        seen_call_ids = [c["call_id"] for c in tracked_calls]
        if multiple_tool_calls:
            tool_error = "multiple_tool_calls_unsupported"
        elif too_many_tool_calls:
            tool_error = "too_many_tool_calls"
        elif (error_yielded or tool_stream_invalid or not response_completed or truncated
              or not tracked_calls
              or any(
                  not c["name"] or not c["call_id"]
                  or (c["output_item"] or {}).get("status") not in {None, "completed"}
                  for c in tracked_calls
              )
              or len(set(seen_call_ids)) != len(seen_call_ids)
              or stop_signals.get(conversation_id, False)):
            tool_error = "tool_call_incomplete"
        else:
            for c in tracked_calls:
                try:
                    parsed_args = orjson.loads(c["arguments"])
                    if not isinstance(parsed_args, dict):
                        tool_error = "invalid_tool_arguments"
                        break
                    parsed_calls.append({
                        "name": c["name"],
                        "arguments": parsed_args,
                        "id": c["call_id"],
                    })
                except (orjson.JSONDecodeError, TypeError):
                    tool_error = "invalid_tool_arguments"
                    break
        if tool_error:
            if not error_yielded:
                await record_provider_error_for_label("xAI (Grok)", message=tool_error, model=model, byok=byok)
                yield f"data: {orjson.dumps({'error': tool_error, 'error_code': tool_error}).decode()}\n\n"
            return

        await record_provider_success_for_label("xAI (Grok)", model=model, byok=byok)
        if stop_signals.get(conversation_id, False):
            return
        usage_payload = {'input_tokens': billing_input_tokens, 'output_tokens': billing_output_tokens}
        if len(parsed_calls) == 1:
            call0 = parsed_calls[0]
            logger.info(f"[call_xai_responses_api] Tool call detected: {call0['name']}")
            logger.debug(f"[call_xai_responses_api] Tool call args: {call0['arguments']}")
            yield f"data: {orjson.dumps({'tool_call': {'name': call0['name'], 'arguments': call0['arguments'], 'id': call0['id'], 'response_output_items': response_output_items, '_billing_usage': usage_payload}, 'pre_tool_content': content}).decode()}\n\n"
        else:
            logger.info(f"[call_xai_responses_api] Parallel tool calls ({len(parsed_calls)}): {[c['name'] for c in parsed_calls]}")
            yield f"data: {orjson.dumps({'tool_calls': parsed_calls, 'response_output_items': response_output_items, '_billing_usage': usage_payload, 'pre_tool_content': content}).decode()}\n\n"
        yield f"data: {orjson.dumps({'tool_call_pending': True}).decode()}\n\n"
        return

    # Normal response - save to database
    if save_to_db:
        was_stopped = stop_signals.get(conversation_id, False)
        if not content.strip():
            if was_stopped:
                logger.info(f"User stopped stream before content for conversation {conversation_id}. Skipping save.")
            else:
                logger.warning(f"Empty bot response for conversation {conversation_id}, user {current_user.id}. "
                               f"Provider: xai_responses. Not saving to DB.")
                if not error_yielded:
                    await record_provider_error_for_label("xAI (Grok)", message="empty response", model=model, byok=byok)
                    empty_msg = "The AI returned an empty response. Please try again."
                    yield f"data: {orjson.dumps(_provider_error_payload('xAI (Grok)', empty_msg, user_message, pdf_error_metadata, current_user, conversation_id)).decode()}\n\n"
            return
        else:
            if not error_yielded:
                await record_provider_success_for_label("xAI (Grok)", model=model, byok=byok)
            citations_data = orjson.dumps(citations).decode() if citations else None
            user_message_id, bot_message_id = await save_content_to_db(content, input_tokens, output_tokens, total_tokens, conversation_id, current_user.id, model, user_message=user_message,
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

        yield content.strip()
    else:
        if content.strip() and not error_yielded:
            await record_provider_success_for_label("xAI (Grok)", model=model, byok=byok)
        elif not error_yielded:
            await record_provider_error_for_label("xAI (Grok)", message="empty response", model=model, byok=byok)
            empty_msg = "The AI returned an empty response. Please try again."
            yield f"data: {orjson.dumps(_provider_error_payload('xAI (Grok)', empty_msg, user_message, pdf_error_metadata, current_user, conversation_id)).decode()}\n\n"
            yield "data: [DONE]\n\n"
            return
        yield f"data: {orjson.dumps({'token_info': True, 'input_tokens': input_tokens, 'output_tokens': output_tokens}).decode()}\n\n"
        yield "data: [DONE]\n\n"
