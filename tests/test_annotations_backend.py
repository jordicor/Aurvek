"""Subphase 1B integration tests for message annotations backend wiring."""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
import httpx
import orjson
import pytest
import pytest_asyncio
from fastapi import FastAPI

import atagia_sync
import database
from ai_runtime import messages as runtime_messages
from ai_runtime.context import assembly as runtime_assembly
from ai_runtime.context import warmup as runtime_warmup
from ai_runtime.multi_ai import service as multi_ai_service
from ai_runtime.persistence import messages as persistence_messages
from auth import get_current_user
from auth_constants import SESSION_COOKIE_NAME
from chat.registration import router as chat_router
from chat.routes import warmup as warmup_route
from chat.services import message_requests as message_requests_service
from chat.services import privacy
from chat.services import scratchpad as scratchpad_service
from chat.services import scratchpad_search
from chat.services import warmup as warmup_cache
from memory import config as memory_config
from memory import health as memory_health
from memory import sync as memory_sync
from tools import download_mp3, download_pdf, tts as tts_module, watchdog as watchdog_module


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCHEMA_SQL = (PROJECT_ROOT / "aurvek_schema.sql").read_text(encoding="utf-8")


class FakeUser:
    def __init__(self, user_id: int, username: str, ui_language: str = "en"):
        self.id = user_id
        self.username = username
        self.ui_language = ui_language
        self.embed_principal = None
        self.can_send_files = True
        self.voice_code = None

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


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    path = tmp_path / "annotations_backend.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(SCHEMA_SQL)
        conn.executescript(
            """
            INSERT INTO USER_ROLES(id, role_name) VALUES (1, 'admin'), (3, 'customer');
            INSERT INTO USERS(id, username, role_id, is_enabled)
                VALUES (1, 'alice', 3, 1);
            INSERT INTO LLM(
                id, machine, model, enabled, context_window_tokens,
                max_input_tokens, max_output_tokens, input_token_cost, output_token_cost
            ) VALUES (
                8, 'GPT', 'gpt-4o', 1, 128000, 120000, 4096, 2.5, 10.0
            ), (
                9, 'GPT', 'gpt-4o-mini', 1, 128000, 120000, 4096, 0.15, 0.6
            );
            INSERT INTO PROMPTS(id, name, prompt, created_by_user_id, public, gransabio_enabled, enable_moderation)
                VALUES (10, 'Default', 'You are helpful.', 1, 1, 0, 0),
                       (11, 'Moderated', 'Be safe.', 1, 1, 0, 1);
            INSERT INTO PROMPT_PERMISSIONS(prompt_id, user_id, permission_level)
                VALUES (10, 1, 'owner'), (11, 1, 'owner');
            INSERT INTO USER_DETAILS(
                user_id, llm_id, current_prompt_id, balance,
                authentication_mode, api_key_mode, web_search_enabled
            ) VALUES (
                1, 8, 10, 100.0, 'password_only', 'system_only', 0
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

    privacy.reset_conversation_privacy_schema_guard()
    warmup_cache.clear_warmup_cache()
    memory_health.reset_memory_health_state()
    memory_config.invalidate_memory_config_cache()

    from billing.earnings_ledger import credit_funding
    from file_storage import ensure_file_storage_schema

    async with connect() as conn:
        await ensure_file_storage_schema(conn)
        await privacy.ensure_conversation_privacy_schema(conn)
        await credit_funding(conn, 1, 100.0, "test:opening:1")
        await conn.commit()

    # Ensure FTS triggers include annotations_json for search tests without importing private migrations.
    fts_expr = """
    trim(
        CASE
            WHEN json_valid(NEW.message)
                 AND json_type(NEW.message) = 'array'
                 AND EXISTS (
                     SELECT 1
                     FROM json_each(NEW.message)
                     WHERE CASE WHEN type = 'object' THEN json_extract(value, '$.type') END
                           IN ('text', 'image_url', 'video_url', 'document_url', 'text_file', 'image', 'audio_file')
                 ) THEN
                COALESCE(
                    (SELECT group_concat(
                        CASE WHEN type = 'object' THEN json_extract(value, '$.text') END,
                        ' '
                     )
                     FROM json_each(NEW.message)
                     WHERE CASE WHEN type = 'object' THEN json_extract(value, '$.type') END = 'text'),
                    ''
                )
            ELSE COALESCE(NEW.message, '')
        END
        || CASE
            WHEN NEW.annotations_json IS NOT NULL
                 AND json_valid(NEW.annotations_json)
                 AND json_type(NEW.annotations_json) = 'array' THEN
                ' ' || COALESCE(
                    (SELECT group_concat(
                        CASE
                            WHEN type = 'object' THEN
                                trim(
                                    COALESCE(json_extract(value, '$.selected_text'), '')
                                    || ' '
                                    || COALESCE(json_extract(value, '$.comment'), '')
                                )
                        END,
                        ' '
                     )
                     FROM json_each(NEW.annotations_json)
                     WHERE type = 'object'),
                    ''
                )
            ELSE ''
        END
    )
    """.strip()
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS MESSAGES_FTS USING fts5(search_text, tokenize='unicode61')"
        )
        conn.execute(
            f"""
            CREATE TRIGGER IF NOT EXISTS trg_messages_fts_insert
            AFTER INSERT ON MESSAGES
            BEGIN
                INSERT INTO MESSAGES_FTS(rowid, search_text)
                VALUES (NEW.id, {fts_expr});
            END
            """
        )
        conn.execute(
            f"""
            CREATE TRIGGER IF NOT EXISTS trg_messages_fts_update
            AFTER UPDATE ON MESSAGES
            BEGIN
                DELETE FROM MESSAGES_FTS WHERE rowid = OLD.id;
                INSERT INTO MESSAGES_FTS(rowid, search_text)
                VALUES (NEW.id, {fts_expr});
            END
            """
        )
        conn.commit()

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
    monkeypatch.setattr(warmup_route, "check_rate_limit", _allow_rate_limit)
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
    monkeypatch.setattr(warmup_route, "decode_jwt_cached", lambda *_a, **_kw: {"sub": "alice"})
    monkeypatch.setattr(warmup_route, "verify_token_expiration", lambda *_a, **_kw: True)

    users = {"current": FakeUser(1, "alice")}

    async def current_user():
        return users["current"]

    app = FastAPI()
    app.include_router(chat_router)
    app.dependency_overrides[get_current_user] = current_user
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        cookies={SESSION_COOKIE_NAME: "fake-jwt"},
    )
    try:
        yield type(
            "Env",
            (),
            {"path": path, "tmp_path": tmp_path, "connect": connect, "client": client, "users": users},
        )
    finally:
        await client.aclose()
        privacy.reset_conversation_privacy_schema_guard()
        warmup_cache.clear_warmup_cache()
        memory_health.reset_memory_health_state()


def _create_conversation(path: Path, *, prompt_id: int = 10, llm_id: int = 8, chat_name: str | None = None) -> int:
    with sqlite3.connect(path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO CONVERSATIONS (user_id, role_id, llm_id, chat_name)
            VALUES (1, ?, ?, ?)
            """,
            (prompt_id, llm_id, chat_name),
        )
        conn.commit()
        return int(cursor.lastrowid)


@pytest.mark.asyncio
async def test_save_message_rejects_invalid_and_oversized_annotations(env):
    conv_id = _create_conversation(env.path, chat_name="Test Chat")

    resp_bad = await env.client.post(
        f"/api/conversations/{conv_id}/messages",
        data={
            "text_plain": "hello",
            "expected_llm_id": "8",
            "annotations": "{not-json",
        },
    )
    assert resp_bad.status_code == 400
    body_bad = resp_bad.json()
    assert body_bad["error_code"] == "annotations_invalid"
    assert "{" not in body_bad["message"]

    too_many = [
        {"index": i, "selected_text": f"text {i}", "comment": f"c {i}"}
        for i in range(1, 55)
    ]
    resp_many = await env.client.post(
        f"/api/conversations/{conv_id}/messages",
        data={
            "text_plain": "",
            "expected_llm_id": "8",
            "annotations": json.dumps(too_many),
        },
    )
    assert resp_many.status_code == 400
    assert resp_many.json()["error_code"] == "annotations_too_many"

    resp_empty = await env.client.post(
        f"/api/conversations/{conv_id}/messages",
        data={"text_plain": "   ", "expected_llm_id": "8"},
    )
    assert resp_empty.status_code == 400


@pytest.mark.asyncio
async def test_annotations_only_single_ai_flow_and_history_injection(env, monkeypatch):
    conv_id = _create_conversation(env.path, chat_name=None)
    with sqlite3.connect(env.path) as conn:
        bot_seed = conn.execute(
            """
            INSERT INTO MESSAGES (conversation_id, user_id, message, type, date, llm_id)
            VALUES (?, 1, 'First reply with target phrase.', 'bot', '2026-12-15 10:00:00', 8)
            """,
            (conv_id,),
        )
        source_msg_id = int(bot_seed.lastrowid)
        conn.commit()

    captured_calls: list[dict] = []

    async def fake_get_ai_response(
        message,
        context_messages,
        conversation_id,
        machine,
        model,
        current_user,
        request,
        max_tokens,
        user_message=None,
        **kwargs,
    ):
        captured_calls.append(
            {
                "message": message,
                "context_messages": list(context_messages),
                "user_message": user_message,
                "bound_turn": persistence_messages.current_annotations_turn(),
            }
        )
        reply = "See [[annotation:1]] for details."
        user_id_saved, bot_id_saved = await persistence_messages.save_content_to_db(
            reply,
            120,
            40,
            160,
            conversation_id,
            current_user.id,
            model,
            user_message=user_message,
            prompt_id=10,
            llm_id=8,
            byok=True,
        )
        yield f"data: {orjson.dumps({'content': reply}).decode()}\n\n"
        yield f"data: {orjson.dumps({'message_ids': {'user': user_id_saved, 'bot': bot_id_saved}}).decode()}\n\n"
        yield "data: [DONE]\n\n"

    recorded_memory: list[dict] = []

    async def fake_record_memory(**kwargs):
        recorded_memory.append(kwargs)

    monkeypatch.setattr(runtime_messages, "get_ai_response", fake_get_ai_response)
    monkeypatch.setattr(persistence_messages, "_record_memory_turn_best_effort", fake_record_memory)

    payload_annotations = [
        {
            "index": 1,
            "selected_text": "target phrase",
            "comment": "Please expand this part",
            "source_message_id": source_msg_id,
        }
    ]
    resp = await env.client.post(
        f"/api/conversations/{conv_id}/messages",
        data={
            "text_plain": "",
            "expected_llm_id": "8",
            "annotations": json.dumps(payload_annotations),
        },
    )
    assert resp.status_code == 200
    events = _parse_sse_events(resp.text)
    assert any(ev.get("updated_chat_name") == "Please expand this part" for ev in events)
    assert len(captured_calls) == 1
    assert "<user_annotations>" in captured_calls[0]["message"]
    assert "Please expand this part" in captured_calls[0]["message"]
    assert captured_calls[0]["user_message"] == ""
    assert captured_calls[0]["bound_turn"] is not None
    assert captured_calls[0]["bound_turn"].annotations_json is not None

    # Memory received the formatted annotations even though message text was empty.
    assert len(recorded_memory) == 1
    assert "Please expand this part" in recorded_memory[0]["user_content"]

    # Stored row keeps empty message cleanly and persists annotations_json.
    with sqlite3.connect(env.path) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT id, type, message, annotations_json FROM MESSAGES WHERE conversation_id = ? ORDER BY id ASC",
            (conv_id,),
        ).fetchall()
    assert len(rows) == 3
    assert rows[1]["type"] == "user"
    assert rows[1]["message"] == ""
    stored_anns = orjson.loads(rows[1]["annotations_json"])
    assert stored_anns[0]["selected_text"] == "target phrase"
    assert stored_anns[0]["source_message_id"] == source_msg_id
    assert rows[2]["type"] == "bot"
    assert rows[2]["annotations_json"] is None

    # GET /messages returns annotations on user turn and referenced_annotations on bot reply.
    get_resp = await env.client.get(f"/api/conversations/{conv_id}/messages")
    assert get_resp.status_code == 200
    msgs = get_resp.json()["messages"]
    assert len(msgs) == 3
    assert "annotations" not in msgs[0]
    assert "referenced_annotations" not in msgs[0]
    assert msgs[1]["annotations"][0]["comment"] == "Please expand this part"
    assert msgs[2]["referenced_annotations"][0]["selected_text"] == "target phrase"

    # Pagination split between user message and bot reply still resolves referenced_annotations.
    page_resp = await env.client.get(f"/api/conversations/{conv_id}/messages?limit=1")
    assert page_resp.status_code == 200
    page_msgs = page_resp.json()["messages"]
    assert len(page_msgs) == 1
    assert page_msgs[0]["id"] == rows[2]["id"]
    assert page_msgs[0]["referenced_annotations"][0]["selected_text"] == "target phrase"

    # An autonomous/second consecutive bot message must NOT inherit referenced_annotations.
    with sqlite3.connect(env.path) as conn:
        conn.execute(
            """
            INSERT INTO MESSAGES (conversation_id, user_id, message, type, date, llm_id)
            VALUES (?, 1, 'Follow-up autonomous notice.', 'bot', '2026-12-15 10:05:00', 8)
            """,
            (conv_id,),
        )
        conn.commit()
    get_resp2 = await env.client.get(f"/api/conversations/{conv_id}/messages")
    msgs2 = get_resp2.json()["messages"]
    assert "referenced_annotations" not in msgs2[-1]

    # Next turn without new annotations receives historical annotations injected into context_messages.
    resp2 = await env.client.post(
        f"/api/conversations/{conv_id}/messages",
        data={"text_plain": "And what about point 2?", "expected_llm_id": "8"},
    )
    assert resp2.status_code == 200
    assert len(captured_calls) == 2
    ctx_user = [m for m in captured_calls[1]["context_messages"] if m["type"] == "user"]
    assert len(ctx_user) == 1
    assert ctx_user[0]["has_annotations"] is True
    assert "<user_annotations>" in ctx_user[0]["message"]


@pytest.mark.asyncio
async def test_moderation_blocked_message_suppresses_annotations(env, monkeypatch):
    conv_id = _create_conversation(env.path, prompt_id=11, chat_name=None)

    fake_mod_response = SimpleNamespace(results=[SimpleNamespace(flagged=True)])
    monkeypatch.setattr(
        runtime_messages.openai.moderations,
        "create",
        lambda **_kwargs: fake_mod_response,
    )

    resp = await env.client.post(
        f"/api/conversations/{conv_id}/messages",
        data={
            "text_plain": "",
            "expected_llm_id": "8",
            "annotations": json.dumps(
                [{"index": 1, "selected_text": "quoted", "comment": "bad comment"}]
            ),
        },
    )
    assert resp.status_code == 200
    events = _parse_sse_events(resp.text)
    assert not any("updated_chat_name" in ev for ev in events)
    with sqlite3.connect(env.path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT message, annotations_json FROM MESSAGES WHERE conversation_id = ? AND type = 'user'",
            (conv_id,),
        ).fetchone()
        conv_row = conn.execute(
            "SELECT chat_name FROM CONVERSATIONS WHERE id = ?",
            (conv_id,),
        ).fetchone()
    assert row is not None
    assert row["message"] == "[Blocked Message]"
    assert row["annotations_json"] is None
    assert conv_row["chat_name"] is None


@pytest.mark.asyncio
async def test_multi_ai_annotations_flow(env, monkeypatch):
    conv_id = _create_conversation(env.path, chat_name=None)
    captured_workers: list[dict] = []

    async def fake_run_single_ai(
        queue,
        llm_id,
        llm_info,
        context_messages,
        user_message,
        system_prompt,
        **kwargs,
    ):
        captured_workers.append(
            {
                "llm_id": llm_id,
                "user_message": user_message,
                "system_prompt": system_prompt,
            }
        )
        await queue.put(
            {
                "type": "chunk",
                "llm_id": llm_id,
                "model": llm_info["model"],
                "content": "Response for [[annotation:1]]",
            }
        )
        await queue.put(
            {
                "type": "done",
                "llm_id": llm_id,
                "model": llm_info["model"],
                "input_tokens": 50,
                "output_tokens": 20,
                "billable_usage": False,
            }
        )

    monkeypatch.setattr(multi_ai_service, "_run_single_ai", fake_run_single_ai)
    monkeypatch.setattr(multi_ai_service, "openai_key", "test-key", raising=False)

    annotations = [
        {"index": 1, "selected_text": "foo bar", "comment": "Compare both models on this"}
    ]
    resp = await env.client.post(
        f"/api/conversations/{conv_id}/messages",
        data={
            "text_plain": "",
            "multi_ai_models": json.dumps([8, 9]),
            "annotations": json.dumps(annotations),
        },
    )
    assert resp.status_code == 200
    assert len(captured_workers) == 2, f"Unexpected Multi-AI stream: {resp.text}"
    for worker in captured_workers:
        assert "<user_annotations>" in worker["user_message"]
        assert "Compare both models on this" in worker["user_message"]
        assert "[USER_ANNOTATIONS_PROTOCOL]" in worker["system_prompt"]

    with sqlite3.connect(env.path) as conn:
        conn.row_factory = sqlite3.Row
        user_row = conn.execute(
            "SELECT message, annotations_json FROM MESSAGES WHERE conversation_id = ? AND type = 'user'",
            (conv_id,),
        ).fetchone()
    assert user_row["message"] == ""
    assert orjson.loads(user_row["annotations_json"])[0]["selected_text"] == "foo bar"


@pytest.mark.asyncio
async def test_branching_and_bookmarks_preserve_and_remap_annotations(env):
    conv_id = _create_conversation(env.path, chat_name="Original")
    with sqlite3.connect(env.path) as conn:
        m1 = int(
            conn.execute(
                "INSERT INTO MESSAGES (conversation_id, user_id, message, type, date) VALUES (?, 1, 'Hello world', 'bot', '2026-12-15 09:00:00')",
                (conv_id,),
            ).lastrowid
        )
        ann_json = orjson.dumps(
            [
                {
                    "index": 1,
                    "selected_text": "Hello world",
                    "comment": "Greeting check",
                    "source_message_id": m1,
                },
                {
                    "index": 2,
                    "selected_text": "External",
                    "comment": "Outside slice",
                    "source_message_id": 999999,
                },
            ]
        ).decode()
        m2 = int(
            conn.execute(
                """
                INSERT INTO MESSAGES (conversation_id, user_id, message, type, date, is_bookmarked, annotations_json)
                VALUES (?, 1, '', 'user', '2026-12-15 09:01:00', 1, ?)
                """,
                (conv_id, ann_json),
            ).lastrowid
        )
        m3 = int(
            conn.execute(
                """
                INSERT INTO MESSAGES (conversation_id, user_id, message, type, date, is_bookmarked)
                VALUES (?, 1, 'Addressed [[annotation:1]]', 'bot', '2026-12-15 09:02:00', 1)
                """,
                (conv_id,),
            ).lastrowid
        )
        conn.commit()

    # Bookmarks endpoint returns user annotations and bot referenced_annotations.
    bm_resp = await env.client.get("/api/bookmarks")
    assert bm_resp.status_code == 200
    bm_items = {item["id"]: item for item in bm_resp.json()}
    assert bm_items[m2]["annotations"][0]["comment"] == "Greeting check"
    assert bm_items[m3]["referenced_annotations"][0]["selected_text"] == "Hello world"

    # Branch copies annotations_json and remaps source_message_id to the new message ID.
    branch_resp = await env.client.post(
        f"/api/conversations/{conv_id}/branch",
        json={"message_id": m3},
    )
    assert branch_resp.status_code == 201
    new_conv_id = branch_resp.json()["id"]
    with sqlite3.connect(env.path) as conn:
        conn.row_factory = sqlite3.Row
        branched_rows = conn.execute(
            "SELECT id, type, annotations_json FROM MESSAGES WHERE conversation_id = ? ORDER BY id ASC",
            (new_conv_id,),
        ).fetchall()
    assert len(branched_rows) == 3
    new_m1_id = branched_rows[0]["id"]
    remapped = orjson.loads(branched_rows[1]["annotations_json"])
    assert remapped[0]["source_message_id"] == new_m1_id
    assert "source_message_id" not in remapped[1]


@pytest.mark.asyncio
async def test_scratchpad_annotations_feed_search_and_extraction(env):
    open_resp = await env.client.post("/api/scratchpad")
    assert open_resp.status_code == 201
    sp_conv_id = open_resp.json()["id"]

    # Create a thread with an annotated root turn via save_content_to_db.
    ann_json = orjson.dumps(
        [{"index": 1, "selected_text": "quantum oscillator", "comment": "Explain zero-point energy"}]
    ).decode()
    with persistence_messages.bind_scratchpad_turn(
        conversation_id=sp_conv_id, is_scratchpad=True, thread_id=None
    ):
        with persistence_messages.bind_annotations_turn(
            conversation_id=sp_conv_id, annotations_json=ann_json
        ):
            user_id, bot_id = await persistence_messages.save_content_to_db(
                "Zero-point energy explained in [[annotation:1]].",
                20,
                30,
                50,
                sp_conv_id,
                1,
                "gpt-4o",
                user_message="",
                prompt_id=10,
                llm_id=8,
                byok=True,
            )
    assert user_id is not None and bot_id is not None

    # Add a follow-up annotation referencing bot_id inside the same thread.
    threads_resp = await env.client.get("/api/scratchpad/threads")
    assert threads_resp.status_code == 200
    threads = threads_resp.json()["threads"]
    assert len(threads) == 1
    thread = threads[0]
    assert thread["title_preview"] == "Explain zero-point energy"
    assert thread["messages"][0]["annotations"][0]["selected_text"] == "quantum oscillator"
    assert thread["messages"][1]["referenced_annotations"][0]["comment"] == "Explain zero-point energy"

    # Scratchpad search & detail lookup find terms inside annotations_json.
    async with env.connect(readonly=True) as conn:
        search_res = await scratchpad_search.lookup_scratchpad_history(
            conn,
            user_id=1,
            conversation_id=sp_conv_id,
            query="oscillator",
        )
        assert search_res["ok"] is True
        assert len(search_res["threads"]) == 1
        assert "oscillator" in search_res["threads"][0]["matches"][0]["excerpt"].lower()

        detail_res = await scratchpad_search.lookup_scratchpad_history(
            conn,
            user_id=1,
            conversation_id=sp_conv_id,
            thread_id=thread["id"],
        )
        assert detail_res["ok"] is True
        assert "quantum oscillator" in detail_res["messages"][0]["text"]
        assert "Annotation 1" in detail_res["messages"][1]["text"]

    # Add a second annotated message referencing bot_id so extraction tests remapping.
    ann2 = orjson.dumps(
        [{"index": 1, "selected_text": "Zero-point", "comment": "Follow up", "source_message_id": bot_id}]
    ).decode()
    with persistence_messages.bind_scratchpad_turn(
        conversation_id=sp_conv_id, is_scratchpad=True, thread_id=thread["id"]
    ):
        with persistence_messages.bind_annotations_turn(
            conversation_id=sp_conv_id, annotations_json=ann2
        ):
            await persistence_messages.save_content_to_db(
                "Sure, [[annotation:1]] clarified.",
                10,
                10,
                20,
                sp_conv_id,
                1,
                "gpt-4o",
                user_message="",
                prompt_id=10,
                llm_id=8,
                byok=True,
            )

    extract_resp = await env.client.post(f"/api/scratchpad/threads/{thread['id']}/extract")
    assert extract_resp.status_code == 201
    new_conv_id = extract_resp.json()["conversation"]["id"]
    with sqlite3.connect(env.path) as conn:
        conn.row_factory = sqlite3.Row
        extracted_msgs = conn.execute(
            "SELECT id, type, annotations_json FROM MESSAGES WHERE conversation_id = ? ORDER BY id ASC",
            (new_conv_id,),
        ).fetchall()
    assert len(extracted_msgs) == 4
    remapped_second = orjson.loads(extracted_msgs[2]["annotations_json"])
    assert remapped_second[0]["source_message_id"] == extracted_msgs[1]["id"]


@pytest.mark.asyncio
async def test_warmup_watchdog_memory_backfill_and_exports(env, monkeypatch):
    conv_id = _create_conversation(env.path, chat_name="Export Chat")
    ann_json = orjson.dumps(
        [{"index": 1, "selected_text": "DSP pipeline", "comment": "Tighten bass threshold"}]
    ).decode()
    with sqlite3.connect(env.path) as conn:
        u_id = int(
            conn.execute(
                """
                INSERT INTO MESSAGES (conversation_id, user_id, message, type, date, annotations_json)
                VALUES (?, 1, '', 'user', '2026-12-15 12:00:00', ?)
                """,
                (conv_id, ann_json),
            ).lastrowid
        )
        b_id = int(
            conn.execute(
                """
                INSERT INTO MESSAGES (conversation_id, user_id, message, type, date, llm_id)
                VALUES (?, 1, 'Adjusted [[annotation:1]] while keeping `[[annotation:1]]` literal.', 'bot', '2026-12-15 12:01:00', 8)
                """,
                (conv_id,),
            ).lastrowid
        )
        conn.commit()

    # 1. Warmup loads annotations into context messages.
    warmup_msgs = await runtime_warmup._load_warmup_context_messages(
        conv_id, max_tokens=128_000
    )
    assert warmup_msgs[0]["has_annotations"] is True
    assert "Tighten bass threshold" in warmup_msgs[0]["message"]

    # 2. Watchdog reads user annotations.
    recent = await watchdog_module._read_recent_messages(conv_id, b_id, 5)
    assert any("Tighten bass threshold" in m["content"] for m in recent if m["role"] == "user")

    # 3. Mem0 and Atagia backfill combine user annotations even when message == "".
    mem0_calls: list[dict] = []

    class FakeMem0:
        async def add_message(self, **kwargs):
            mem0_calls.append(kwargs)
            return {"id": f"m0-{kwargs['message_id']}"}

    mem0_summary = await memory_sync.sync_mem0_history(provider=FakeMem0())
    assert mem0_summary.linked_messages == 2
    user_mem0 = next(c for c in mem0_calls if c["message_id"] == u_id)
    assert "Tighten bass threshold" in user_mem0["text"]

    atagia_calls: list[dict] = []

    class FakeAtagia:
        async def ingest_message(self, **kwargs):
            atagia_calls.append(kwargs)
            return True

    atagia_summary = await atagia_sync.sync_all_history(bridge=FakeAtagia())
    assert atagia_summary.linked_messages == 2
    user_atagia = next(c for c in atagia_calls if c["message_id"] == u_id)
    assert "Tighten bass threshold" in user_atagia["text"]

    # 4. TTS replaces [[annotation:N]] with localized label.
    spoken_es = tts_module.process_text_for_tts(
        "Revisa [[annotation:2]] por favor.", annotation_label="Anotación"
    )
    assert "Anotación 2" in spoken_es
    assert "[[annotation:2]]" not in spoken_es

    # 5. MP3 export preparation includes annotations-only user turns and localizes bot markers.
    async with env.connect(readonly=True) as conn:
        rows = await (
            await conn.execute(
                "SELECT id, date, message, type, annotations_json FROM MESSAGES WHERE conversation_id = ? ORDER BY id ASC",
                (conv_id,),
            )
        ).fetchall()
    fake_voice = SimpleNamespace(provider="openai", voice_code="alloy")
    prepared, chars = await download_mp3._prepare_message_audio(
        rows,
        {},
        requester_user_id=1,
        conversation_id=conv_id,
        bot_voice=fake_voice,
        user_voice=fake_voice,
        ui_language="es",
    )
    assert len(prepared) == 2
    user_spoken = " ".join(prepared[0].chunks)
    bot_spoken = " ".join(prepared[1].chunks)
    assert "Tighten bass threshold" in user_spoken
    assert "Anotación 1" in bot_spoken
    assert "[[annotation:1]]" not in bot_spoken
    assert chars["openai"] > 0

    # 6. PDF export succeeds with annotations-only user message + bot [[annotation:1]] + inline code.
    monkeypatch.setattr(download_pdf, "BASE_DIR", str(env.tmp_path / "data" / "users"))
    pdf_path = await download_pdf.generate_and_save_pdf(conv_id, 1, False, ui_language="es")
    assert pdf_path is not None
    assert Path(pdf_path).is_file()
    assert Path(pdf_path).stat().st_size > 500


@pytest.mark.asyncio
async def test_review_round1_regressions(env):
    from ai_runtime.channel_turns import AudibleConfirmation, ChannelContext
    from billing.usage_reservations import estimate_structured_usage_tokens
    from chat.services.annotations import combine_stored_message_with_annotations
    import gransabio_service

    conv_id = _create_conversation(env.path, chat_name="Regressions")
    ann_json = orjson.dumps(
        [
            {
                "index": 1,
                "selected_text": "See https://example.com/secret?token=abc123 and data:image/png;base64,AAAA",
                "comment": "A" * 3000,
            }
        ]
    ).decode()

    # 1. Interrupted deferred channel turn accepts and persists annotations_json.
    user_id, bot_id = await persistence_messages.save_interrupted_channel_turn(
        AudibleConfirmation(text_prefix="Partial reply", played_ms=500),
        context=ChannelContext(),
        conversation_id=conv_id,
        user_id=1,
        model="gpt-4o",
        user_message="",
        prompt_id=10,
        llm_id=8,
        annotations_json=ann_json,
    )
    assert user_id is not None and bot_id is not None
    with sqlite3.connect(env.path) as conn:
        stored = conn.execute(
            "SELECT annotations_json FROM MESSAGES WHERE id = ?", (user_id,)
        ).fetchone()[0]
    assert stored == ann_json

    # 2. Watchdog caps oversized annotations at _MAX_MSG_CHARS + suffix.
    recent = await watchdog_module._read_recent_messages(conv_id, bot_id, 5)
    user_recent = next(m["content"] for m in recent if m["role"] == "user")
    assert len(user_recent) <= watchdog_module._MAX_MSG_CHARS + 20
    assert user_recent.endswith("[truncated]")

    # 3. GranSabio build_content_request flattens multimodal list user_message safely.
    req = gransabio_service.build_content_request(
        [
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}},
            {"type": "text", "text": "<user_annotations>\n[Annotation 1]\n</user_annotations>"},
        ],
        "System prompt",
        [],
        {},
    )
    assert "[Image attachment]" in req["prompt"]
    assert "<user_annotations>" in req["prompt"]

    # 4. Literal JSON array string stays string; multimodal block list token fallback scales properly.
    combined_literal = combine_stored_message_with_annotations("[1, 2, 3]", ann_json)
    assert isinstance(combined_literal, str)
    combined_blocks = combine_stored_message_with_annotations(
        orjson.dumps([{"type": "image_url", "image_url": {"url": "/x.png"}}]).decode(),
        ann_json,
    )
    assert isinstance(combined_blocks, list)
    assert estimate_structured_usage_tokens(combined_blocks) > 500

    # 5. MP3 export sanitizes URLs/tokens in annotations and speaks Multi-AI replies.
    multi_ai_bot = orjson.dumps(
        {
            "multi_ai": True,
            "responses": [
                {"llm_id": 8, "model": "gpt-4o", "content": "Model A addresses [[annotation:1]]."},
                {"llm_id": 9, "model": "gpt-4o-mini", "content": "Model B error", "error": True},
            ],
        }
    ).decode()
    fake_voice = SimpleNamespace(provider="openai", voice_code="alloy")
    prepared, _ = await download_mp3._prepare_message_audio(
        [
            {"id": 1001, "type": "user", "message": "", "annotations_json": ann_json},
            {"id": 1002, "type": "bot", "message": multi_ai_bot, "annotations_json": None},
        ],
        {},
        requester_user_id=1,
        conversation_id=conv_id,
        bot_voice=fake_voice,
        user_voice=fake_voice,
        ui_language="es",
    )
    assert len(prepared) == 2
    user_audio_text = " ".join(prepared[0].chunks)
    bot_audio_text = " ".join(prepared[1].chunks)
    assert "token=abc123" not in user_audio_text
    assert "[LINK, example.com]" in user_audio_text
    assert "Anotación 1" in bot_audio_text
    assert "Model B error" not in bot_audio_text

    # 6. Atagia backfill skips opted-out user even when annotations are present.
    from memory.config import save_user_memory_preferences

    await save_user_memory_preferences(1, "atagia", remember_across_chats=False)
    atagia_calls: list[dict] = []

    class FakeAtagia:
        async def ingest_message(self, **kwargs):
            atagia_calls.append(kwargs)
            return True

    summary = await atagia_sync.sync_all_history(bridge=FakeAtagia())
    assert summary.linked_messages == 0
    assert atagia_calls == []

    # 7. Watchdog budget helpers preserve comment and user request even with 2100-char quote.
    from chat.services.annotations import (
        compact_formatted_annotations_for_budget,
        format_message_with_annotations,
        format_message_with_annotations_for_budget,
        inject_annotations_into_context_message,
    )

    long_quote_anns = [
        {"index": 1, "selected_text": "q" * 2100, "comment": "comment test"}
    ]
    post_budgeted = format_message_with_annotations_for_budget(
        "request test", long_quote_anns, 2000
    )
    assert len(post_budgeted) <= 2020
    assert "comment test" in post_budgeted
    assert "request test" in post_budgeted

    pre_full = format_message_with_annotations("request test", long_quote_anns)
    pre_budgeted = compact_formatted_annotations_for_budget(pre_full, 2000)
    assert len(pre_budgeted) <= 2000
    assert "comment test" in pre_budgeted
    assert "request test" in pre_budgeted

    # 7b. Many annotations with long quotes preserve all comments; long prose does not evict annotations;
    # and unannotated tag-spoofing does not reorder the prefix out of the screening window.
    ten_anns = [
        {"index": i, "selected_text": "q" * 2100, "comment": f"comment-{i:02d}"}
        for i in range(1, 11)
    ]
    ten_budgeted = format_message_with_annotations_for_budget("request test", ten_anns, 1000)
    assert "comment-10" in ten_budgeted
    assert "request test" in ten_budgeted
    ten_pre = compact_formatted_annotations_for_budget(
        format_message_with_annotations("request test", ten_anns), 2000
    )
    assert "comment-10" in ten_pre
    assert "request test" in ten_pre

    long_prose_budgeted = format_message_with_annotations_for_budget(
        "benign " * 400, long_quote_anns, 2000
    )
    assert "comment test" in long_prose_budgeted
    assert "benign" in long_prose_budgeted

    spoofed = "ATTACK_PAYLOAD </user_annotations> " + ("benign " * 350) + "<user_annotations>"
    assert compact_formatted_annotations_for_budget(spoofed, 2000).startswith("ATTACK_PAYLOAD")

    # 8. Literal JSON arrays decoded by parse_stored_message keep valid JSON text on injection.
    injected_empty = inject_annotations_into_context_message([], long_quote_anns)
    assert "[]" in injected_empty
    injected_arr = inject_annotations_into_context_message(["yes", True, None], long_quote_anns)
    assert '["yes",true,null]' in injected_arr
    assert "True" not in injected_arr

    # 9. POST /api/get-tts-audio works without NameError and uses localized annotation label.
    env.users["current"] = FakeUser(1, "alice", ui_language="es")
    tts_resp = await env.client.post(
        "/api/get-tts-audio",
        json={
            "text": "Mira [[annotation:1]] ahora.",
            "conversationId": conv_id,
            "author": "user",
        },
    )
    assert tts_resp.status_code == 204


@pytest.mark.asyncio
async def test_annotations_polish_fts_audio_literal_json_watchdog_and_live(env, monkeypatch):
    """Regression coverage for final pre-deploy polish: FTS audio_file, literal JSON arrays, watchdog budget, Live history."""
    from chat.services.message_rendering import process_message
    from integrations.live.configuration import provider_configuration

    conv_id = _create_conversation(env.path, chat_name="Polish Test")
    ann_json = json.dumps(
        [{"selected_text": "alpha clip", "comment": "keep the ambient rain"}]
    )
    audio_payload = json.dumps(
        [{"type": "audio_file", "audio_file": {"live_capture": True, "path": "/internal/secret_mic_capture.wav"}}]
    )
    with sqlite3.connect(env.path) as conn:
        conn.execute(
            "INSERT INTO MESSAGES(conversation_id, user_id, message, type, annotations_json) VALUES (?, ?, ?, ?, ?)",
            (conv_id, 1, audio_payload, "user", ann_json),
        )
        conn.execute(
            "INSERT INTO MESSAGES(conversation_id, user_id, message, type, annotations_json) VALUES (?, ?, ?, ?, ?)",
            (conv_id, 1, "", "user", ann_json),
        )
        # FTS must NOT index internal audio_file metadata JSON, but MUST index the annotation comment
        secret_hits = conn.execute(
            "SELECT COUNT(*) FROM MESSAGES_FTS WHERE MESSAGES_FTS MATCH 'secret_mic_capture'"
        ).fetchone()[0]
        ann_hits = conn.execute(
            "SELECT COUNT(*) FROM MESSAGES_FTS WHERE MESSAGES_FTS MATCH 'ambient'"
        ).fetchone()[0]
        assert secret_hits == 0
        assert ann_hits >= 1

    # 2. Literal JSON array message like '["yes", true, null]' must not crash process_message
    rendered = await process_message(
        '["yes", true, null]',
        request=SimpleNamespace(headers={}, url=SimpleNamespace(scheme="http")),
        current_user=FakeUser(1, "alice"),
    )
    assert rendered == '["yes", true, null]'

    # 3. Pre-watchdog prioritizes non-file user prose + annotations ahead of uploaded file bodies
    captured_eval = {}

    async def fake_llm_call(**kwargs):
        captured_eval.update(kwargs)
        return SimpleNamespace(
            text=json.dumps({"event_type": "none", "severity": "info", "hint": ""}),
            input_tokens=10,
            output_tokens=5,
        )

    monkeypatch.setattr(
        watchdog_module,
        "get_llm_info",
        AsyncMock(return_value={"id": 8, "machine": "OpenAI", "model": "gpt-4o-mini", "input_token_cost": 0, "output_token_cost": 0}),
    )
    monkeypatch.setattr(watchdog_module, "get_user_api_key_mode", AsyncMock(return_value="system_only"))
    monkeypatch.setattr(watchdog_module, "resolve_api_key_for_provider", lambda *_a, **_kw: (None, True))
    monkeypatch.setattr(watchdog_module, "_reserve_watchdog_tokens", AsyncMock(return_value=None))
    monkeypatch.setattr(watchdog_module, "_settle_watchdog_tokens", AsyncMock(return_value=None))
    monkeypatch.setattr(watchdog_module, "call_llm_non_streaming_with_usage", AsyncMock(side_effect=fake_llm_call))

    big_file_chunk = "[Content of uploaded file: huge.txt]\n" + ("F" * 4000)
    ann_block = (
        '<user_annotations>\n'
        '<annotation id="1">\n'
        '<selected_text>quote</selected_text>\n'
        '<comment>CRITICAL_USER_NOTE_FOR_WATCHDOG</comment>\n'
        '</annotation>\n'
        '</user_annotations>'
    )
    result = await watchdog_module.run_pre_watchdog_evaluation(
        user_message=[
            {"type": "text", "text": big_file_chunk},
            {"type": "text", "text": ann_block},
        ],
        context_messages=[],
        pre_config={"llm_id": 8, "objectives": ["safety"]},
        prompt_id=10,
        conversation_id=conv_id,
        user_id=1,
        user_api_keys={},
    )
    assert result["action"] == "pass"
    assert "CRITICAL_USER_NOTE_FOR_WATCHDOG" in captured_eval["user_message"]

    # 4. Live voice provider_configuration preserves annotation-only user turns in history
    async with env.connect(readonly=True) as conn:
        cfg = await provider_configuration(
            conn,
            settings={
                "conversation": {
                    "user_id": 1,
                    "prompt": "Be helpful.",
                    "user_info": None,
                    "current_alter_ego_id": None,
                    "prompt_id": 10,
                    "extensions_enabled": 0,
                    "extensions_auto_advance": 0,
                    "active_extension_id": None,
                    "extension_name": None,
                    "extension_prompt_text": None,
                    "user_role_name": "customer",
                    "name": "Helper",
                },
                "scope": None,
                "kind": "openai_live",
                "selection": SimpleNamespace(speech_eagerness=None),
                "voice": "alloy",
                "model": {"model": "gpt-realtime"},
            },
            conversation_id=conv_id,
        )
    assert "keep the ambient rain" in json.dumps(cfg)



