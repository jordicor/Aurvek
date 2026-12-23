import sqlite3

import pytest

from tests.test_scratchpad_phase2 import env as chat_env


@pytest.mark.asyncio
async def test_folder_order_is_account_scoped_and_new_folders_append(chat_env):
    client = chat_env.client
    with sqlite3.connect(chat_env.path) as conn:
        conn.executescript("""
            INSERT INTO CHAT_FOLDERS(id, user_id, name, created_at) VALUES
                (1, 1, 'Ideas', '2026-01-02'), (2, 1, 'Work', '2026-01-01'),
                (3, 1, 'Travel', '2026-01-02'), (4, 2, 'Private', '2026-01-01');
        """)

    async def folder_ids():
        response = await client.get("/api/chat-folders")
        return [folder["id"] for folder in response.json()["folders"]]

    assert await folder_ids() == [2, 1, 3]
    url = "/api/chat-folders/order"
    assert (await client.put(url, json={"folder_ids": [3, 2, 1]})).status_code == 204
    assert await folder_ids() == [3, 2, 1]
    assert (await client.post("/api/chat-folders", json={"name": "New"})).status_code == 201
    for invalid in ([1, 2, 3], [1, 2, 3, 4], [1, 2, 3, 3], [1, 2, 3, 5, 5]):
        assert (await client.put(url, json={"folder_ids": invalid})).status_code == 409
    assert await folder_ids() == [3, 2, 1, 5]
    with sqlite3.connect(chat_env.path) as conn:
        assert conn.execute("SELECT sort_order FROM CHAT_FOLDERS WHERE user_id = 2").fetchone() == (None,)
