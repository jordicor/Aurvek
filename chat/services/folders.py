"""Folder listing shared by the initial chat page and sidebar refreshes."""


async def list_chat_folders(cursor, user_id: int, blocked_ids: list[int]) -> list[dict]:
    excluded = ",".join("?" for _ in blocked_ids)
    application_filter = f"AND c.id NOT IN ({excluded})" if blocked_ids else ""
    # Unranked folders keep their original order and follow any manually sorted folders.
    await cursor.execute(
        f"""
        SELECT cf.id, cf.name, cf.color, cf.created_at, cf.updated_at,
               COUNT(c.id) AS conversation_count
        FROM CHAT_FOLDERS cf
        LEFT JOIN CONVERSATIONS c
          ON cf.id = c.folder_id AND c.user_id = cf.user_id
         AND COALESCE(c.hidden_from_history, 0) = 0
         AND COALESCE(c.is_scratchpad, 0) = 0
         {application_filter}
        WHERE cf.user_id = ?
        GROUP BY cf.id
        ORDER BY cf.sort_order ASC NULLS LAST, cf.created_at, cf.id
        """,
        (*blocked_ids, user_id),
    )
    return [dict(row) for row in await cursor.fetchall()]
