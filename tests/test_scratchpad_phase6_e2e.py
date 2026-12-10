"""Phase 6 end-to-end lifecycle test exercising Phases 1-5 of Scratchpad Chat together."""

from __future__ import annotations

import hashlib
import sqlite3
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock

import aiosqlite
import httpx
import orjson
import pytest
import pytest_asyncio
from fastapi import FastAPI

import atagia_sync
import common
import database
import file_storage
from ai_runtime import messages as runtime_messages
from ai_runtime.context import assembly as runtime_assembly
from ai_runtime.memory import context as memory_context
from ai_runtime.memory import recording as memory_recording
from ai_runtime.persistence import messages as persistence_messages
from ai_runtime.tooling import execution as runtime_execution
from auth import get_current_user
from auth_constants import SESSION_COOKIE_NAME
from chat.registration import router as chat_router
from chat.services import message_requests as message_requests_service
from chat.services import privacy
from chat.services import scratchpad as scratchpad_service
from chat.services import warmup as warmup_cache
from chat.services.search import build_fts_query, execute_search
from memory import config as memory_config
from memory import health as memory_health


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCHEMA_SQL = (PROJECT_ROOT / "aurvek_schema.sql").read_text(encoding="utf-8")

_FTS_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS MESSAGES_FTS USING fts5(
    search_text,
    tokenize = 'unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS trg_messages_fts_insert AFTER INSERT ON MESSAGES BEGIN
    INSERT INTO MESSAGES_FTS(rowid, search_text) VALUES (new.id, COALESCE(new.message, ''));
END;
CREATE TRIGGER IF NOT EXISTS trg_messages_fts_update AFTER UPDATE OF message ON MESSAGES BEGIN
    DELETE FROM MESSAGES_FTS WHERE rowid = old.id;
    INSERT INTO MESSAGES_FTS(rowid, search_text) VALUES (new.id, COALESCE(new.message, ''));
END;
CREATE TRIGGER IF NOT EXISTS trg_messages_fts_delete AFTER DELETE ON MESSAGES BEGIN
    DELETE FROM MESSAGES_FTS WHERE rowid = old.id;
END;
"""


class FakeUser:
    def __init__(self, user_id: int, username: str):
        self.id = user_id
        self.username = username
        self.ui_language = "es"
        self.embed_principal = None
        self.can_send_files = True
        self.can_generate_images = True

    @property
    def is_admin(self):
        async def value():
            return False

        return value()

    @property
    def is_user(self):
        async def value():
            return True

        return value()


def _parse_sse_events(body: str) -> list[dict]:
    events: list[dict] = []
    for line in body.splitlines():
        if not line.startswith("data: "):
            continue
        raw = line[6:].strip()
        if not raw or raw == "[DONE]":
            continue
        try:
            parsed = orjson.loads(raw)
        except orjson.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            events.append(parsed)
    return events


def _seed_blob_attachment(
    conn,
    *,
    blobs_dir: Path,
    user_id: int,
    conversation_id: int,
    message_id: int,
    public_id: str,
    payload: bytes,
    filename: str = "spec.txt",
) -> Path:
    sha = hashlib.sha256(payload).hexdigest()
    storage_key = f"blobs/{sha[:2]}/{sha[2:4]}/{sha}.txt"
    blob_path = blobs_dir / storage_key
    blob_path.parent.mkdir(parents=True, exist_ok=True)
    blob_path.write_bytes(payload)
    blob_id = int(
        conn.execute(
            """
            INSERT INTO FILE_BLOBS (sha256, size_bytes, kind, mime_detected, storage_key, status)
            VALUES (?, ?, 'text', 'text/plain', ?, 'ready')
            ON CONFLICT(storage_key) DO UPDATE SET status = 'ready'
            RETURNING id
            """,
            (sha, len(payload), storage_key),
        ).fetchone()[0]
    )
    conn.execute(
        """
        INSERT INTO FILE_ATTACHMENTS (
            public_id, blob_id, user_id, conversation_id, message_id,
            attachment_type, original_filename, display_name, declared_mime, status
        )
        VALUES (?, ?, ?, ?, ?, 'text', ?, ?, 'text/plain', 'active')
        """,
        (public_id, blob_id, user_id, conversation_id, message_id, filename, filename),
    )
    return blob_path


@pytest_asyncio.fixture
async def e2e_env(tmp_path, monkeypatch):
    path = tmp_path / "sp_e2e.db"
    users_root = tmp_path / "u"
    blobs_root = tmp_path / "b"
    users_root.mkdir(parents=True, exist_ok=True)
    blobs_root.mkdir(parents=True, exist_ok=True)

    with sqlite3.connect(path) as conn:
        conn.executescript(SCHEMA_SQL)
        conn.executescript(_FTS_SQL)
        conn.executescript(
            """
            INSERT INTO USER_ROLES(id, role_name) VALUES (1, 'admin'), (3, 'customer');
            INSERT INTO USERS(id, username, role_id, is_enabled) VALUES (1, 'alice', 3, 1);
            INSERT INTO LLM(
                id, machine, model, enabled, context_window_tokens,
                max_input_tokens, max_output_tokens, input_token_cost, output_token_cost
            ) VALUES (
                8, 'GPT', 'gpt-4o', 1, 128000, 120000, 4096, 2.5, 10.0
            );
            INSERT INTO USER_DETAILS(
                user_id, llm_id, current_prompt_id, balance,
                authentication_mode, api_key_mode, web_search_enabled
            ) VALUES (
                1, 8, NULL, 100.0, 'password_only', 'system_only', 0
            );
            """
        )

    @asynccontextmanager
    async def connect(readonly=False):
        async with aiosqlite.connect(path, timeout=5) as conn:
            conn.row_factory = aiosqlite.Row
            await conn.execute("PRAGMA foreign_keys = ON")
            await conn.execute("PRAGMA busy_timeout = 5000")
            yield conn

    original = database.get_db_connection
    for module in list(sys.modules.values()):
        if getattr(module, "get_db_connection", None) is original:
            monkeypatch.setattr(module, "get_db_connection", connect)

    monkeypatch.setattr(common, "users_directory", str(users_root))
    monkeypatch.setattr(file_storage, "FILE_BLOB_ROOT", blobs_root)

    privacy.reset_conversation_privacy_schema_guard()
    file_storage.reset_file_storage_schema_guard()
    warmup_cache.clear_warmup_cache()
    memory_health.reset_memory_health_state()
    memory_config.invalidate_memory_config_cache()

    from billing.earnings_ledger import credit_funding

    async with connect() as conn:
        await file_storage.ensure_file_storage_schema(conn)
        await privacy.ensure_conversation_privacy_schema(conn)
        await credit_funding(conn, 1, 100.0, "test:e2e:1")
        await conn.commit()

    async def _allow_rate_limit(*_args, **_kwargs):
        return True

    async def _noop_async(*_args, **_kwargs):
        return None

    import rediscfg

    monkeypatch.setattr(rediscfg, "check_rate_limit", _allow_rate_limit)
    monkeypatch.setattr(rediscfg, "increment_metric", _noop_async)
    monkeypatch.setattr(rediscfg, "increment_user_activity", _noop_async)
    monkeypatch.setattr(runtime_messages, "check_rate_limit", _allow_rate_limit)
    monkeypatch.setattr(runtime_assembly, "check_rate_limit", _allow_rate_limit)
    if hasattr(message_requests_service, "check_rate_limit"):
        monkeypatch.setattr(message_requests_service, "check_rate_limit", _allow_rate_limit)
    if hasattr(message_requests_service, "increment_metric"):
        monkeypatch.setattr(message_requests_service, "increment_metric", _noop_async)
    if hasattr(message_requests_service, "increment_user_activity"):
        monkeypatch.setattr(message_requests_service, "increment_user_activity", _noop_async)
    monkeypatch.setattr(persistence_messages, "record_chat_turn", _noop_async)
    monkeypatch.setattr(message_requests_service, "decode_jwt_cached", lambda *_a, **_kw: {"sub": "alice"})
    monkeypatch.setattr(message_requests_service, "verify_token_expiration", lambda *_a, **_kw: True)
    monkeypatch.setattr(message_requests_service, "get_active_pause", _noop_async)

    app = FastAPI()
    app.include_router(chat_router)
    app.dependency_overrides[get_current_user] = lambda: FakeUser(1, "alice")
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        cookies={SESSION_COOKIE_NAME: "fake-jwt"},
    )
    try:
        yield type(
            "E2EEnv",
            (),
            {
                "path": path,
                "connect": connect,
                "client": client,
                "users_root": users_root,
                "blobs_root": blobs_root,
            },
        )
    finally:
        await client.aclose()
        privacy.reset_conversation_privacy_schema_guard()
        file_storage.reset_file_storage_schema_guard()
        warmup_cache.clear_warmup_cache()
        memory_health.reset_memory_health_state()
        memory_config.invalidate_memory_config_cache()


@pytest.mark.asyncio
async def test_scratchpad_full_e2e_lifecycle(e2e_env, monkeypatch):
    """Exercise Phases 1 through 5 in one cohesive user journey."""
    memory_retrieve_spy = AsyncMock(return_value=[])
    memory_record_spy = AsyncMock(return_value=None)
    monkeypatch.setattr(memory_context, "retrieve_memory_context", memory_retrieve_spy, raising=False)
    monkeypatch.setattr(memory_recording, "record_turn_memory", memory_record_spy, raising=False)

    provider_calls: list[dict] = []
    script_state = {"mode": "plain", "reply": "", "tool_round": 0}

    async def scripted_gpt_api(
        messages, model, temperature, max_tokens, prompt, conversation_id, current_user, request,
        user_message=None, input_token_fallback=None, prompt_id=None, llm_id=None,
        save_to_db=True, billing_reservation_id=None, **kwargs,
    ):
        tool_outputs = [
            m.get("output")
            for m in messages
            if isinstance(m, dict) and m.get("type") == "function_call_output"
        ]
        provider_calls.append(
            {
                "conversation_id": conversation_id,
                "messages": list(messages),
                "tool_outputs": tool_outputs,
                "prompt": prompt,
            }
        )
        if script_state["mode"] == "tool_search" and script_state["tool_round"] == 0:
            script_state["tool_round"] = 1
            yield (
                "data: "
                + orjson.dumps(
                    {
                        "tool_call": {
                            "id": "call_e2e_sp_1",
                            "name": "search_scratchpad_history",
                            "arguments": {"query": "cobalt_port"},
                            "input_tokens": 20,
                            "output_tokens": 10,
                        },
                        "pre_tool_content": "",
                    }
                ).decode()
                + "\n\n"
            )
            return

        reply_text = script_state["reply"]
        if script_state["mode"] == "tool_search":
            parsed = orjson.loads(tool_outputs[-1])
            assert parsed["ok"] is True
            assert any("7443" in m["excerpt"] for t in parsed["threads"] for m in t["matches"])
            reply_text = "Earlier you asked about cobalt_port: use port 7443."

        yield f"data: {orjson.dumps({'content': reply_text}).decode()}\n\n"
        if save_to_db:
            uid, bid = await persistence_messages.save_content_to_db(
                reply_text,
                12,
                10,
                22,
                conversation_id,
                current_user.id,
                model,
                user_message=user_message,
                prompt_id=prompt_id,
                llm_id=llm_id,
                billing_reservation_id=billing_reservation_id,
            )
            yield f"data: {orjson.dumps(persistence_messages.persistence_result_payload(uid, bid)).decode()}\n\n"

    monkeypatch.setattr(runtime_messages, "call_gpt_responses_api", scripted_gpt_api)
    monkeypatch.setattr(runtime_execution, "call_gpt_responses_api", scripted_gpt_api)

    # 1) POST /api/scratchpad creates the single scratchpad (201, is_scratchpad=1, hidden_from_history=0).
    opened = await e2e_env.client.post("/api/scratchpad")
    assert opened.status_code == 201, opened.text
    sp_data = opened.json()
    sp_id = sp_data["id"]
    assert sp_data["is_scratchpad"] is True
    assert sp_data["hidden_from_history"] is False
    assert sp_data["created"] is True
    reopened = await e2e_env.client.post("/api/scratchpad")
    assert reopened.status_code == 200
    assert reopened.json()["id"] == sp_id
    assert reopened.json()["created"] is False
    assert (await e2e_env.client.get("/api/conversations", params={"user_id": 1})).json() == []

    # 2) New question (thread_id=None) -> zero prior history, creates T1, emits thread_id/thread, memory untouched.
    script_state.update({"mode": "plain", "reply": "Answer one about alpha_topic."})
    r1 = await e2e_env.client.post(
        f"/api/conversations/{sp_id}/messages",
        data={"text_plain": "Question one about alpha_topic", "expected_llm_id": "8"},
    )
    assert r1.status_code == 200, r1.text
    e1 = next(e for e in _parse_sse_events(r1.text) if "message_ids" in e)
    t1 = e1["thread_id"]
    assert e1["thread"]["id"] == t1
    assert len(provider_calls[-1]["messages"]) == 1
    assert memory_retrieve_spy.await_count == 0
    assert memory_record_spy.await_count == 0
    await atagia_sync.ensure_atagia_sync_schema()
    assert await atagia_sync._count_unlinked_messages() == 0

    # Set distinct baseline timestamps so ordering assertions are deterministic.
    with sqlite3.connect(e2e_env.path) as conn:
        conn.execute(
            "UPDATE SCRATCHPAD_THREADS SET created_at = '2026-03-01 09:00:00', last_activity = '2026-03-01 09:00:00' WHERE id = ?",
            (t1,),
        )
        conn.execute("UPDATE MESSAGES SET date = '2026-03-01 09:00:00' WHERE thread_id = ?", (t1,))

    # 3) Follow-up on T1 -> only T1 context sent, last_activity advances, created_at preserved.
    script_state.update({"mode": "plain", "reply": "Follow-up answer on alpha_topic."})
    r1b = await e2e_env.client.post(
        f"/api/conversations/{sp_id}/messages",
        data={"text_plain": "More details on alpha_topic", "thread_id": str(t1), "expected_llm_id": "8"},
    )
    assert r1b.status_code == 200, r1b.text
    assert len(provider_calls[-1]["messages"]) == 3  # T1 user + T1 bot + new user
    with sqlite3.connect(e2e_env.path) as conn:
        t1_dates = conn.execute(
            "SELECT created_at, last_activity FROM SCRATCHPAD_THREADS WHERE id = ?", (t1,)
        ).fetchone()
        assert t1_dates[0] == "2026-03-01 09:00:00"
        assert t1_dates[1] >= "2026-03-01 09:00:00"
        conn.execute(
            "UPDATE SCRATCHPAD_THREADS SET last_activity = '2026-03-01 09:05:00' WHERE id = ?",
            (t1,),
        )

    # 4) Second new question (thread_id=None) -> zero context from T1, creates T2.
    script_state.update({"mode": "plain", "reply": "Use cobalt_port 7443 for the proxy."})
    r2 = await e2e_env.client.post(
        f"/api/conversations/{sp_id}/messages",
        data={"text_plain": "What port for cobalt_port proxy?", "expected_llm_id": "8"},
    )
    assert r2.status_code == 200, r2.text
    e2 = next(e for e in _parse_sse_events(r2.text) if "message_ids" in e)
    t2 = e2["thread_id"]
    assert t2 != t1
    assert len(provider_calls[-1]["messages"]) == 1
    assert "alpha_topic" not in orjson.dumps(provider_calls[-1]["messages"]).decode()
    with sqlite3.connect(e2e_env.path) as conn:
        conn.execute(
            "UPDATE SCRATCHPAD_THREADS SET created_at = '2026-03-01 10:00:00', last_activity = '2026-03-01 10:00:00' WHERE id = ?",
            (t2,),
        )
        conn.execute("UPDATE MESSAGES SET date = '2026-03-01 10:00:00' WHERE thread_id = ?", (t2,))

    # 5) Retake T1 -> recent_activity orders [T2, T1] while chronological orders [T1, T2] with real timestamps.
    script_state.update({"mode": "plain", "reply": "Third turn on alpha_topic."})
    r1c = await e2e_env.client.post(
        f"/api/conversations/{sp_id}/messages",
        data={"text_plain": "Retaking alpha_topic", "thread_id": str(t1), "expected_llm_id": "8"},
    )
    assert r1c.status_code == 200, r1c.text
    with sqlite3.connect(e2e_env.path) as conn:
        conn.execute(
            "UPDATE SCRATCHPAD_THREADS SET last_activity = '2026-03-01 11:00:00' WHERE id = ?",
            (t1,),
        )

    feed_recent = (await e2e_env.client.get("/api/scratchpad/threads", params={"sort": "recent_activity"})).json()
    feed_chrono = (await e2e_env.client.get("/api/scratchpad/threads", params={"sort": "chronological"})).json()
    assert [t["id"] for t in feed_recent["threads"]] == [t2, t1]
    assert [t["id"] for t in feed_chrono["threads"]] == [t1, t2]
    assert feed_chrono["threads"][0]["messages"][0]["date"] == "2026-03-01 09:00:00"

    # 6) New question triggering search_scratchpad_history via ToolLoop -> retrieves T2 via FTS5, persists as T3.
    script_state.update({"mode": "tool_search", "reply": "", "tool_round": 0})
    r3 = await e2e_env.client.post(
        f"/api/conversations/{sp_id}/messages",
        data={"text_plain": "Remind me of the cobalt_port number", "expected_llm_id": "8"},
    )
    assert r3.status_code == 200, r3.text
    e3 = next(e for e in _parse_sse_events(r3.text) if "message_ids" in e)
    t3 = e3["thread_id"]
    t3_bot_msg_id = e3["message_ids"]["bot"]
    assert t3 not in (t1, t2)

    # 7) Bookmark message in T3 -> /api/messages/search & /api/bookmarks expose is_scratchpad=True + jump works.
    bm_add = await e2e_env.client.post(
        f"/api/conversations/{sp_id}/bookmark",
        json={"message_id": t3_bot_msg_id, "action": "add"},
    )
    assert bm_add.status_code == 200

    search_resp = await e2e_env.client.get("/api/messages/search", params={"q": "7443"})
    assert search_resp.status_code == 200
    search_items = search_resp.json()["items"]
    assert len(search_items) >= 2
    assert all(item["is_scratchpad"] is True for item in search_items)
    assert all(item["chat_name"] == "Cajón de sastre" for item in search_items)

    bm_list = (await e2e_env.client.get("/api/bookmarks")).json()
    assert len(bm_list) == 1
    assert bm_list[0]["id"] == t3_bot_msg_id
    assert bm_list[0]["is_scratchpad"] is True
    assert bm_list[0]["chat_name"] == "Cajón de sastre"

    jump = (await e2e_env.client.get("/api/scratchpad/threads", params={"around_message_id": t3_bot_msg_id})).json()
    assert jump["target_thread_id"] == t3
    assert any(t["id"] == t3 for t in jump["threads"])

    # 8) Attach a generated image + blob attachment to T1, extract T1 -> normal chat, zero FTS5 dupes,
    #    T1 marker in scratchpad, replying to T1 returns 409, and extracted chat is eligible for memory sync.
    user_prefix, old_seg, src_dir = scratchpad_service._conversation_files_location("alice", sp_id)
    src_dir.mkdir(parents=True, exist_ok=True)
    img_t1 = src_dir / "t1_chart.png"
    img_t1.write_bytes(b"IMG1" * 64)
    with sqlite3.connect(e2e_env.path) as conn:
        t1_first_id = int(
            conn.execute(
                "SELECT id FROM MESSAGES WHERE conversation_id = ? AND thread_id = ? ORDER BY id ASC LIMIT 1",
                (sp_id, t1),
            ).fetchone()[0]
        )
        conn.execute(
            "UPDATE MESSAGES SET message = ? WHERE id = ?",
            (
                orjson.dumps(
                    [
                        {"type": "text", "text": f"alpha_topic_extract_token ![c](users/{user_prefix}/{old_seg}/t1_chart.png)"},
                        {"type": "text_file", "text_file": {"attachment_ref": "att_e2e_t1", "filename": "spec.txt"}},
                    ]
                ).decode(),
                t1_first_id,
            ),
        )
        _seed_blob_attachment(
            conn,
            blobs_dir=e2e_env.blobs_root,
            user_id=1,
            conversation_id=sp_id,
            message_id=t1_first_id,
            public_id="att_e2e_t1",
            payload=b"spec-payload",
        )
        conn.execute(
            "INSERT INTO GENERATED_MEDIA_FILES (user_id, conversation_id, kind, rel_path, size_bytes) VALUES (1, ?, 'image', ?, 256)",
            (sp_id, f"{user_prefix}/{old_seg}/t1_chart.png"),
        )

    ext = await e2e_env.client.post(
        f"/api/scratchpad/threads/{t1}/extract",
        json={"chat_name": "Alpha Deep Dive"},
    )
    assert ext.status_code == 201, ext.text
    ext_body = ext.json()
    dest_conv_id = ext_body["conversation"]["id"]
    assert ext_body["conversation"]["is_scratchpad"] is False
    assert ext_body["messages_moved"] == 6
    assert not img_t1.exists()
    _, new_seg, dst_dir = scratchpad_service._conversation_files_location("alice", dest_conv_id)
    assert (dst_dir / "t1_chart.png").is_file()

    # Normal sidebar now shows ONLY the extracted chat; FTS5 has zero duplicates; Atagia sees moved messages.
    sidebar = (await e2e_env.client.get("/api/conversations", params={"user_id": 1})).json()
    assert [c["id"] for c in sidebar] == [dest_conv_id]
    async with e2e_env.connect(readonly=True) as conn_ro:
        fts_hits = await execute_search(
            conn_ro, user_id=1, fts_query=build_fts_query("alpha_topic_extract_token"), limit=10, offset=0
        )
    assert len(fts_hits) == 1
    assert fts_hits[0]["conversation_id"] == dest_conv_id
    assert fts_hits[0]["is_scratchpad"] is False
    assert await atagia_sync._count_unlinked_messages() == 6

    # Replying to extracted T1 is rejected with 409 scratchpad_thread_extracted.
    reply_ext = await e2e_env.client.post(
        f"/api/conversations/{sp_id}/messages",
        data={"text_plain": "Late reply", "thread_id": str(t1), "expected_llm_id": "8"},
    )
    assert reply_ext.status_code == 409
    assert reply_ext.json()["error_code"] == "scratchpad_thread_extracted"

    # 9) Delete destination chat -> marker degrades gracefully to snapshot name + deleted flag.
    del_dest = await e2e_env.client.delete(f"/api/conversations/{dest_conv_id}")
    assert del_dest.status_code == 200
    feed_after_dest_del = (await e2e_env.client.get("/api/scratchpad/threads", params={"thread_id": t1})).json()
    t1_marker = next(t for t in feed_after_dest_del["threads"] if t["id"] == t1)
    assert t1_marker["extracted"] is True
    assert t1_marker["extracted_to_conversation_id"] is None
    assert t1_marker["extracted_chat_name"] == "Alpha Deep Dive"
    assert t1_marker["extracted_target_deleted"] is True

    # 10) Delete active Thread 2 and extracted marker T1 -> Thread 3 remains intact.
    assert (await e2e_env.client.delete(f"/api/scratchpad/threads/{t2}")).status_code == 200
    assert (await e2e_env.client.delete(f"/api/scratchpad/threads/{t1}")).status_code == 200

    final_feed = (await e2e_env.client.get("/api/scratchpad/threads")).json()
    assert [t["id"] for t in final_feed["threads"]] == [t3]
    assert len(final_feed["threads"][0]["messages"]) == 2
