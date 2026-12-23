from __future__ import annotations

import asyncio
import hashlib
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import orjson

from ai_runtime.attachments.pdf import _estimate_pdf_input_tokens_for_preflight, _pdf_page_total_from_messages
from ai_runtime.attachments.text_files import text_file_block_to_text_for_context
from ai_runtime.context.formatting import (
    filter_invalid_context_messages, flatten_multi_ai_context, parse_stored_message,
)
from ai_runtime.context.history_time import history_labels, label_message
from ai_runtime.dependencies import custom_unescape, estimate_message_tokens, get_llm_info, logger
from chat.services.annotations import deserialize_annotations, inject_annotations_into_context_message
from file_storage import extract_attachment_refs_from_message
from memory.config import get_active_memory_provider, resolve_no_memory_context_max_tokens


async def local_history_limits(
    user_id: int, prompt_id: int | None, model_ids, *, specialized: bool = False,
) -> dict[int, int] | None:
    """External memory and specialized runtimes keep their own history policy."""
    if specialized or await get_active_memory_provider() != "none":
        return None
    return {
        mid: (await resolve_no_memory_context_max_tokens(
            user_id=user_id, prompt_id=prompt_id, llm_id=mid,
        ))[0]
        for mid in model_ids
    }


async def read_chat_history(
    conn, conversation_id: int, *, max_tokens: int | None, annotations_available: bool,
    thread_id: int | None = None,
) -> list[dict]:
    """Read a contiguous suffix with one indexed cursor, before per-model formatting."""
    if max_tokens == 0:
        return []
    condition = "conversation_id = ?"
    params = [conversation_id]
    if thread_id is not None:
        condition += " AND thread_id = ?"
        params.append(thread_id)
    elif max_tokens is None:
        # Preserve the lookback used by external memory and specialized runtimes.
        condition += " AND date >= ?"
        params.append((datetime.now(timezone.utc) - timedelta(days=60)).strftime("%Y-%m-%d %H:%M:%S.%f"))
    annotations = "annotations_json" if annotations_available else "NULL"
    sql = f"SELECT id, message, type, {annotations}, date FROM MESSAGES WHERE {condition} ORDER BY id DESC"
    selected = []
    used = 0
    async with conn.execute(sql, params) as cursor:
        while rows := await cursor.fetchmany(64):
            for message_id, raw, role, raw_annotations, date in rows:
                content = parse_stored_message(custom_unescape(raw))
                annotated = role == "user" and bool(deserialize_annotations(raw_annotations))
                if annotated:
                    content = inject_annotations_into_context_message(content, raw_annotations)
                item = {"id": int(message_id), "type": role, "message": content, "has_annotations": annotated}
                valid = filter_invalid_context_messages(flatten_multi_ai_context([item]))
                if not valid:
                    continue
                item = valid[0]
                if max_tokens is not None:
                    # Count only the inline text until repeated attachments are resolved.
                    if isinstance(item["message"], list):
                        used += 4 + sum(
                            estimate_message_tokens(part["text"]) for part in item["message"]
                            if isinstance(part, dict) and part.get("type") == "text"
                        )
                    else:
                        used += estimate_context_message_tokens(item)
                    if used > max_tokens:
                        selected.reverse()
                        return selected
                    item["date"] = date
                selected.append(item)
    selected.reverse()
    return selected


def mark_repeated_attachment(block: dict) -> None:
    block.clear()
    block.update(type="text", text="[Repeated attachment. See the latest copy.]")


async def deduplicate_history_attachments(
    conn, messages: list[dict], user_id: int, conversation_id: int, *,
    uploads: list[dict] | None = None, preflight_pdfs: bool = False,
) -> dict[int, dict]:
    """Keep the newest copy in the per-turn history, before opening or pricing files."""
    attachments = []
    for item in reversed(messages):
        if item["type"] != "user" or not isinstance(item["message"], list):
            continue
        for block in reversed(item["message"]):
            if isinstance(block, dict):
                for ref in extract_attachment_refs_from_message(block):
                    if isinstance(ref, str):
                        attachments.append((item["id"], ref, block))
    if not attachments or (len(attachments) == 1 and not uploads):
        return {}

    # Some runtimes check the PDF page limit before direct uploads get a blob ID.
    current_pdfs = set()
    if preflight_pdfs and any(block["type"] == "document_url" for _, _, block in attachments):
        for upload in uploads or ():
            if upload["content_type"] == "application/pdf":
                record = upload.get("attachment_record")
                digest = record["sha256"] if record else (
                    await asyncio.to_thread(hashlib.sha256, upload["data"])
                ).hexdigest()
                current_pdfs.add((digest, len(upload["data"])))

    # Public references differ on every upload. Blob IDs never leave the server.
    refs = orjson.dumps([ref for _, ref, _ in attachments]).decode()
    # Drive the lookup from this suffix, not from all attachments owned by the user.
    async with conn.execute(
        """SELECT a.message_id, a.public_id, a.blob_id, b.kind, b.sha256, b.size_bytes
           FROM json_each(?) AS refs CROSS JOIN FILE_ATTACHMENTS a ON a.public_id = refs.value
           JOIN FILE_BLOBS b ON b.id = a.blob_id AND b.status = 'ready'
           WHERE a.user_id = ? AND a.conversation_id = ? AND a.status = 'active'""",
        (refs, user_id, conversation_id),
    ) as cursor:
        blobs = {
            (mid, ref): (blob_id, kind == "pdf" and (digest, size) in current_pdfs)
            for mid, ref, blob_id, kind, digest, size in await cursor.fetchall()
        }
    latest = {}
    for mid, ref, block in attachments:
        if (mid, ref) not in blobs:
            continue
        blob_id, in_request = blobs[mid, ref]
        if in_request or blob_id in latest:
            mark_repeated_attachment(block)
        else:
            latest[blob_id] = block
    return latest


def _text_for_token_estimate(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return orjson.dumps(value).decode("utf-8")
    except Exception:
        return str(value)


def _image_tokens(content: Any) -> int:
    if not isinstance(content, list):
        return 0
    # Approximate the same 4 KiB media weight used for binary content in usage estimates.
    return 1_100 * sum(
        isinstance(part, dict) and part.get("type") in ("image", "image_url")
        for part in content
    )


def estimate_context_message_tokens(message: dict[str, Any], machine: str | None = None) -> int:
    role_overhead = 4
    content = message.get("message") if isinstance(message, dict) else message
    tokens = role_overhead + estimate_message_tokens(_text_for_token_estimate(content)) + _image_tokens(content)
    if machine and isinstance(content, list):
        tokens += _estimate_pdf_input_tokens_for_preflight(_pdf_page_total_from_messages([message]), machine)
    return tokens


async def expand_history_text_files(
    messages: list[dict], current_user, conversation_id: int, max_tokens: int,
) -> list[dict]:
    """Expand newest files first. Never open older files once a turn no longer fits."""
    if not any(
        isinstance(part, dict) and part.get("type") == "text_file"
        for item in messages if isinstance(item.get("message"), list)
        for part in item["message"]
    ):
        return messages
    remaining = max_tokens
    for index in range(len(messages) - 1, -1, -1):
        item = messages[index]
        content = item["message"]
        if isinstance(content, list):
            for pos, block in enumerate(content):
                if isinstance(block, dict) and block.get("type") == "text_file":
                    text = await text_file_block_to_text_for_context(block, current_user, conversation_id)
                    content[pos] = {"type": "text", "text": text}
        remaining -= estimate_context_message_tokens(item)
        if remaining < 0:
            return messages[index + 1:]
        if not remaining:
            return messages[index:]
    return messages


def trim_context_messages_by_token_budget(
    context_messages: list[dict[str, Any]],
    *,
    max_context_tokens: int,
    machine: str | None = None,
    time_zone: ZoneInfo | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    if max_context_tokens <= 0 or not context_messages:
        return []

    labels = history_labels(context_messages, time_zone, now or datetime.now(timezone.utc)) if time_zone else {}
    selected: list[dict[str, Any]] = []
    used = 0
    for i in range(len(context_messages) - 1, -1, -1):
        message = context_messages[i]
        if "date" in message:
            message = label_message(message, labels.get(i, ""))
        message_tokens = estimate_context_message_tokens(message, machine)
        if used + message_tokens > max_context_tokens:
            break
        selected.append(message)
        used += message_tokens

    # Truncation can start halfway through a block. Charge its full opening date too.
    while selected and time_zone:
        first = len(context_messages) - len(selected)
        original = context_messages[first]
        if "date" not in original:
            break
        opening = label_message(original, labels.get(first, ""), time_zone)
        used -= estimate_context_message_tokens(selected[-1], machine)
        if used + estimate_context_message_tokens(opening, machine) <= max_context_tokens:
            selected[-1] = opening
            break
        selected.pop()
    selected.reverse()
    return selected


async def model_input_token_limit(
    llm_id: int | str | None, *, output_tokens: int = 0, info: dict | None = None,
) -> int | None:
    if info is None and llm_id is not None:
        info = await get_llm_info(int(llm_id))
    if not info:
        return None
    max_input = int(info.get("max_input_tokens") or 0)
    window = int(info.get("context_window_tokens") or 0)
    limits = []
    if max_input > 0:
        limits.append(max_input)
    if window > 0:
        limits.append(max(0, window - max(0, int(output_tokens))))
    return min(limits, default=None)


async def apply_no_memory_context_budget(
    context_messages: list[dict[str, Any]],
    *,
    llm_id: int | str | None,
    prompt_id: int | str | None,
    full_prompt: str,
    current_message: Any,
    tools: list | None = None,
    output_tokens: int = 0,
    history_limit: int | None = None,
    model_info: dict | None = None,
    machine: str | None = None,
    time_zone: ZoneInfo | None = None,
    now: datetime | None = None,
    current_tokens: int | None = None,
) -> list[dict[str, Any]]:
    if not context_messages or history_limit == 0:
        return []
    if history_limit is None:
        history_limit, _ = await resolve_no_memory_context_max_tokens(
            llm_id=llm_id, prompt_id=prompt_id,
        )
    prompt_tokens = estimate_message_tokens(full_prompt or "")
    if current_tokens is None:
        current_tokens = estimate_message_tokens(_text_for_token_estimate(current_message))
    elif machine:
        current_tokens += _image_tokens(current_message)
    tool_tokens = estimate_message_tokens(_text_for_token_estimate(tools)) if tools else 0
    input_limit = await model_input_token_limit(llm_id, output_tokens=output_tokens, info=model_info)
    effective_budget = history_limit
    if input_limit is not None:
        effective_budget = min(
            history_limit,
            max(0, input_limit - prompt_tokens - current_tokens - tool_tokens),
        )

    trimmed = trim_context_messages_by_token_budget(
        context_messages,
        max_context_tokens=effective_budget,
        machine=machine,
        time_zone=time_zone,
        now=now,
    )
    if len(trimmed) != len(context_messages or []):
        logger.info(
            "[context_limit] llm_id=%s prompt_id=%s "
            "configured_budget=%s input_limit=%s effective_budget=%s "
            "messages_before=%s messages_after=%s",
            llm_id,
            prompt_id,
            history_limit,
            input_limit,
            effective_budget,
            len(context_messages or []),
            len(trimmed),
        )
    return trimmed
