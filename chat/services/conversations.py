import orjson

from log_config import logger
from llm_catalog import normalize_runtime_capability
from prompts import can_user_access_prompt


async def create_conversation_core(
    user_id: int,
    cursor,
    current_user,
    prompt_id: int | None = None,
    folder_id: int | None = None,
    strict_prompt_access: bool = False,
    llm_id: int | None = None,
    inherit_default_prompt: bool = True,
) -> int:
    """Create a conversation using user defaults and return its ID."""
    await cursor.execute(
        "SELECT llm_id, current_prompt_id FROM USER_DETAILS WHERE user_id = ?",
        (user_id,),
    )
    user_details = await cursor.fetchone()
    if not user_details:
        raise ValueError("User details not found")

    effective_llm_id = llm_id if llm_id is not None else user_details[0]
    effective_prompt_id = prompt_id if prompt_id is not None else (
        user_details[1] if inherit_default_prompt else None
    )

    if effective_prompt_id:
        if current_user:
            if not await can_user_access_prompt(current_user, effective_prompt_id, cursor):
                if strict_prompt_access:
                    raise PermissionError("Access denied to this prompt")
                effective_prompt_id = None
        else:
            await cursor.execute("SELECT id FROM PROMPTS WHERE id = ?", (effective_prompt_id,))
            if not await cursor.fetchone():
                effective_prompt_id = None

    default_extension_id = None
    if effective_prompt_id:
        await cursor.execute(
            """
            SELECT forced_llm_id, allowed_llms, extensions_enabled
            FROM PROMPTS
            WHERE id = ?
            """,
            (effective_prompt_id,),
        )
        prompt_row = await cursor.fetchone()
        if prompt_row:
            if prompt_row[0]:
                effective_llm_id = prompt_row[0]
                logger.info(
                    "[FORCED_LLM] Prompt %s has forced_llm_id=%s, overriding user default",
                    effective_prompt_id,
                    effective_llm_id,
                )
            elif prompt_row[1]:
                allowed_ids = orjson.loads(prompt_row[1])
                if allowed_ids and (
                    effective_llm_id is None or int(effective_llm_id) not in allowed_ids
                ):
                    effective_llm_id = allowed_ids[0]
                    logger.info(
                        "[ALLOWED_LLMS] Selected LLM not in allowed list for prompt %s, using first allowed: %s",
                        effective_prompt_id,
                        effective_llm_id,
                    )

            if prompt_row[2]:
                await cursor.execute(
                    """
                    SELECT id
                    FROM PROMPT_EXTENSIONS
                    WHERE prompt_id = ? AND is_default = 1
                    LIMIT 1
                    """,
                    (effective_prompt_id,),
                )
                ext = await cursor.fetchone()
                if not ext:
                    await cursor.execute(
                        """
                        SELECT id
                        FROM PROMPT_EXTENSIONS
                        WHERE prompt_id = ?
                        ORDER BY display_order
                        LIMIT 1
                        """,
                        (effective_prompt_id,),
                    )
                    ext = await cursor.fetchone()
                if ext:
                    default_extension_id = ext[0]

    await cursor.execute(
        "SELECT COALESCE(enabled, 1), machine, model FROM LLM WHERE id = ?",
        (effective_llm_id,),
    )
    llm_row = await cursor.fetchone()
    if not llm_row:
        raise ValueError("LLM model not found")
    if not bool(llm_row[0]):
        raise ValueError("This AI model is no longer available. Choose an available model to start a new chat.")
    if "web" not in normalize_runtime_capability(llm_row[1], llm_row[2])["channels"]:
        raise ValueError("This model only supports real-time voice. Choose a chat model.")
    # GPTSub (ChatGPT subscription) models need an active per-user link. This is a
    # UX write-gate; the authoritative fail-closed gate runs at inference time.
    # Never preserve an unlinked GPTSub default: no-op/default inheritance is still
    # a new conversation write and must validate this account's exact model catalog.
    if llm_row[1] == "GPTSub":
        try:
            from subscription_auth import gptsub_allowed
        except ImportError:
            gptsub_allowed = None
        if gptsub_allowed is None or not await gptsub_allowed(
            current_user, model=llm_row[2]
        ):
            raise ValueError("This model requires connecting your ChatGPT subscription")

    await cursor.execute(
        """
        INSERT INTO CONVERSATIONS (user_id, llm_id, role_id, folder_id, active_extension_id, last_activity)
        VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        RETURNING id
        """,
        (user_id, effective_llm_id, effective_prompt_id, folder_id, default_extension_id),
    )
    row = await cursor.fetchone()
    return row[0]


async def load_conversation_payload(
    cursor,
    *,
    conversation_id: int,
    user_id: int,
    default_name: str,
) -> dict | None:
    """Return the open-conversation payload used by the chat client.

    Requires the conversation privacy schema (callers ensure it first).
    """
    await cursor.execute(
        """
        SELECT c.chat_name, c.last_activity, c.llm_id, c.role_id, c.active_extension_id,
               COALESCE(c.locked, 0),
               COALESCE(c.is_incognito, 0), COALESCE(c.hidden_from_history, 0),
               COALESCE(c.purge_on_close, 0), COALESCE(c.is_scratchpad, 0),
               l.machine, l.model,
               p.name, p.forced_llm_id, p.allowed_llms, p.hide_llm_name,
               COALESCE(p.extensions_enabled, 0), COALESCE(p.is_paid, 0),
               COALESCE(p.disable_web_search, 0), COALESCE(p.force_web_search, 0),
               COALESCE(p.extensions_free_selection, 1)
        FROM CONVERSATIONS c
        LEFT JOIN LLM l ON l.id = c.llm_id
        LEFT JOIN PROMPTS p ON p.id = c.role_id
        WHERE c.id = ? AND c.user_id = ?
        """,
        (conversation_id, user_id),
    )
    row = await cursor.fetchone()
    if not row:
        return None

    prompt_id = row[3]
    active_extension_id = row[4]
    extensions_enabled = bool(row[16])
    payload = {
        "id": conversation_id,
        "name": row[0] or default_name,
        "machine": row[10],
        "prompt_name": row[12],
        "locked": bool(row[5]),
        "llm_id": row[2],
        "llm_model": row[11],
        "prompt_id": prompt_id,
        "forced_llm_id": row[13],
        "hide_llm_name": bool(row[15]) if row[15] else False,
        "allowed_llms": orjson.loads(row[14]) if row[14] else None,
        "extensions_enabled": extensions_enabled,
        "is_paid": bool(row[17]),
        "web_search_allowed": not bool(row[18]),
        "web_search_forced": bool(row[19]),
        "last_activity": row[1],
        "is_incognito": bool(row[6]),
        "hidden_from_history": bool(row[7]),
        "purge_on_close": bool(row[8]),
        "is_scratchpad": bool(row[9]),
    }
    if not extensions_enabled:
        return payload

    active_extension = None
    extensions = []
    if prompt_id:
        if active_extension_id:
            await cursor.execute(
                "SELECT id, name, slug, description FROM PROMPT_EXTENSIONS WHERE id = ?",
                (active_extension_id,),
            )
            ext_row = await cursor.fetchone()
            if ext_row:
                active_extension = {
                    "id": ext_row[0],
                    "name": ext_row[1],
                    "slug": ext_row[2],
                    "description": ext_row[3] or "",
                }
        await cursor.execute(
            """
            SELECT id, name, slug, description
            FROM PROMPT_EXTENSIONS
            WHERE prompt_id = ?
            ORDER BY display_order
            """,
            (prompt_id,),
        )
        extensions = [
            {"id": ext[0], "name": ext[1], "slug": ext[2], "description": ext[3] or ""}
            for ext in await cursor.fetchall()
        ]
    payload["active_extension"] = active_extension
    payload["extensions"] = extensions
    payload["extensions_free_selection"] = bool(row[20])
    return payload
