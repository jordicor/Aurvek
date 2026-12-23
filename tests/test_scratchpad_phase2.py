"""Phase 2 of the scratchpad chat: thread isolation, warmup safety, transactional persistence, memory exclusion."""

from __future__ import annotations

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
import database
from ai_runtime import messages as runtime_messages
from ai_runtime.context import assembly as runtime_assembly
from ai_runtime.context import warmup as runtime_warmup
from ai_runtime.memory import context as memory_context
from ai_runtime.memory import recording as memory_recording
from ai_runtime.persistence import messages as persistence_messages
from auth import get_current_user
from auth_constants import SESSION_COOKIE_NAME
from chat.registration import router as chat_router
from chat.routes import warmup as warmup_route
from chat.services import message_requests as message_requests_service
from chat.services import privacy
from chat.services import scratchpad as scratchpad_service
from chat.services import warmup as warmup_cache
from memory import config as memory_config
from memory import health as memory_health
from memory import sync as memory_sync


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCHEMA_SQL = (PROJECT_ROOT / "aurvek_schema.sql").read_text(encoding="utf-8")


class FakeUser:
    def __init__(self, user_id: int, username: str, embed_principal=None):
        self.id = user_id
        self.username = username
        self.ui_language = "en"
        self.embed_principal = embed_principal
        self.can_send_files = True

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


def _seed_thread(conn, conversation_id, user_id, created, last_activity, title):
    cursor = conn.execute(
        """
        INSERT INTO SCRATCHPAD_THREADS (conversation_id, user_id, title_preview, created_at, last_activity)
        VALUES (?, ?, ?, ?, ?)
        """,
        (conversation_id, user_id, title, created, last_activity),
    )
    return int(cursor.lastrowid)


def _seed_message(conn, conversation_id, user_id, thread_id, kind, text, date):
    cursor = conn.execute(
        """
        INSERT INTO MESSAGES (conversation_id, user_id, message, type, date, thread_id)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (conversation_id, user_id, text, kind, date, thread_id),
    )
    return int(cursor.lastrowid)


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    path = tmp_path / "scratchpad_phase2.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(SCHEMA_SQL)
        conn.executescript(
            """
            INSERT INTO USER_ROLES(id, role_name) VALUES (1, 'admin'), (3, 'customer');
            INSERT INTO USERS(id, username, role_id, is_enabled)
                VALUES (1, 'alice', 3, 1), (2, 'bob', 3, 1);
            INSERT INTO LLM(
                id, machine, model, enabled, context_window_tokens,
                max_input_tokens, max_output_tokens, input_token_cost, output_token_cost
            ) VALUES (
                8, 'GPT', 'gpt-4o', 1, 128000, 120000, 4096, 2.5, 10.0
            );
            INSERT INTO PROMPTS(id, name, prompt, created_by_user_id, gransabio_enabled)
                VALUES (10, 'Default', 'You are helpful.', 1, 0),
                       (11, 'GranSabioPrompt', 'GS prompt', 1, 1);
            INSERT INTO PROMPT_PERMISSIONS(prompt_id, user_id, permission_level)
                VALUES (10, 1, 'owner'), (11, 1, 'owner');
            INSERT INTO USER_DETAILS(
                user_id, llm_id, current_prompt_id, balance,
                authentication_mode, api_key_mode, web_search_enabled
            ) VALUES (
                1, 8, NULL, 100.0, 'password_only', 'system_only', 0
            ), (
                2, 8, NULL, 100.0, 'password_only', 'system_only', 0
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
        await credit_funding(conn, 2, 100.0, "test:opening:2")
        await conn.commit()

    # Keep rate limit and post-commit wellbeing/redis side effects deterministic.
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
        yield type("Env", (), {"path": path, "connect": connect, "client": client, "users": users})
    finally:
        await client.aclose()
        privacy.reset_conversation_privacy_schema_guard()
        warmup_cache.clear_warmup_cache()
        memory_health.reset_memory_health_state()
        memory_config.invalidate_memory_config_cache()


def _install_fake_gpt_provider(monkeypatch, captured_calls: list[dict], reply_text: str = "Fake AI reply"):
    """Stub GPT provider so it captures context_messages and calls the real save_content_to_db."""

    async def fake_gpt_api(
        messages,
        model,
        temperature,
        max_tokens,
        prompt,
        conversation_id,
        current_user,
        request,
        user_message=None,
        input_token_fallback=None,
        prompt_id=None,
        llm_id=None,
        save_to_db=True,
        billing_reservation_id=None,
        **kwargs,
    ):
        captured_calls.append(
            {
                "conversation_id": conversation_id,
                "api_messages": list(messages),
                "user_message": user_message,
                "prompt_text": prompt,
            }
        )
        yield f"data: {orjson.dumps({'content': reply_text}).decode()}\n\n"
        if save_to_db:
            user_msg_id, bot_msg_id = await persistence_messages.save_content_to_db(
                reply_text,
                12,
                8,
                20,
                conversation_id,
                current_user.id,
                model,
                user_message=user_message,
                input_token_fallback=input_token_fallback,
                prompt_id=prompt_id,
                llm_id=llm_id,
                billing_reservation_id=billing_reservation_id,
                pending_attachment_refs=kwargs.get("pending_attachment_refs"),
            )
            persisted = persistence_messages.persistence_result_payload(user_msg_id, bot_msg_id)
            yield f"data: {orjson.dumps(persisted).decode()}\n\n"

    monkeypatch.setattr(runtime_messages, "call_gpt_responses_api", fake_gpt_api)


# ---------------------------------------------------------------------------
# 2.2 & 2.3: New question isolation, follow-up isolation, SSE thread metadata
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_new_question_and_followup_isolate_context_and_persist_threads(env, monkeypatch):
    scratchpad_id, _ = await scratchpad_service.ensure_scratchpad_conversation(FakeUser(1, "alice"))
    with sqlite3.connect(env.path) as conn:
        thread_a = _seed_thread(
            conn, scratchpad_id, 1, "2026-01-01 10:00:00", "2026-01-01 10:00:00", "Thread A"
        )
        thread_b = _seed_thread(
            conn, scratchpad_id, 1, "2026-01-02 10:00:00", "2026-01-02 10:00:00", "Thread B"
        )
        _seed_message(conn, scratchpad_id, 1, thread_a, "user", "Alpha question", "2026-01-01 10:00:00")
        _seed_message(conn, scratchpad_id, 1, thread_a, "bot", "Alpha answer", "2026-01-01 10:00:05")
        _seed_message(conn, scratchpad_id, 1, thread_b, "user", "Beta secret", "2026-01-02 10:00:00")
        _seed_message(conn, scratchpad_id, 1, thread_b, "bot", "Beta reply", "2026-01-02 10:00:05")

    captured: list[dict] = []
    _install_fake_gpt_provider(monkeypatch, captured, reply_text="Fresh answer")

    # 1) Brand-new question (no thread_id): provider must receive 0 prior history messages.
    resp = await env.client.post(
        f"/api/conversations/{scratchpad_id}/messages",
        data={"text_plain": "What time is it in Madrid?", "expected_llm_id": "8"},
    )
    assert resp.status_code == 200, resp.text
    events = _parse_sse_events(resp.text)
    assert len(captured) == 1
    # api_messages for GPT Responses contains only the current user message (no history from A or B).
    serialized_first = orjson.dumps(captured[0]["api_messages"]).decode()
    assert "Alpha" not in serialized_first
    assert "Beta" not in serialized_first
    assert "Madrid" in serialized_first
    assert len(captured[0]["api_messages"]) == 1

    persisted_event = next(e for e in events if "message_ids" in e)
    new_thread_id = persisted_event["thread_id"]
    assert new_thread_id not in (thread_a, thread_b)
    assert persisted_event["thread"]["id"] == new_thread_id
    assert persisted_event["thread"]["created_at"] == persisted_event["thread"]["last_activity"]
    assert persisted_event["thread"]["title_preview"] == "What time is it in Madrid?"

    with sqlite3.connect(env.path) as conn:
        msg_rows = conn.execute(
            "SELECT type, thread_id FROM MESSAGES WHERE id IN (?, ?) ORDER BY id",
            (persisted_event["message_ids"]["user"], persisted_event["message_ids"]["bot"]),
        ).fetchall()
        assert msg_rows == [("user", new_thread_id), ("bot", new_thread_id)]
        assert conn.execute(
            "SELECT chat_name FROM CONVERSATIONS WHERE id = ?", (scratchpad_id,)
        ).fetchone() == ("Scratchpad",)

    # 2) Follow-up on Thread A: provider sees ONLY Thread A's messages (never B or new_thread_id).
    resp_followup = await env.client.post(
        f"/api/conversations/{scratchpad_id}/messages",
        data={
            "text_plain": "Tell me more about Alpha",
            "expected_llm_id": "8",
            "thread_id": str(thread_a),
        },
    )
    assert resp_followup.status_code == 200, resp_followup.text
    followup_events = _parse_sse_events(resp_followup.text)
    assert len(captured) == 2
    serialized_second = orjson.dumps(captured[1]["api_messages"]).decode()
    assert "Alpha question" in serialized_second
    assert "Alpha answer" in serialized_second
    assert "Tell me more about Alpha" in serialized_second
    assert "Beta" not in serialized_second
    assert "Madrid" not in serialized_second
    assert len(captured[1]["api_messages"]) == 3  # Alpha user, Alpha bot, follow-up user

    followup_persisted = next(e for e in followup_events if "message_ids" in e)
    assert followup_persisted["thread_id"] == thread_a
    assert followup_persisted["thread"]["created_at"] == "2026-01-01 10:00:00"
    assert followup_persisted["thread"]["last_activity"] > "2026-01-01 10:00:00"

    with sqlite3.connect(env.path) as conn:
        row_a = conn.execute(
            "SELECT created_at, last_activity FROM SCRATCHPAD_THREADS WHERE id = ?",
            (thread_a,),
        ).fetchone()
        assert row_a[0] == "2026-01-01 10:00:00"
        assert row_a[1] == followup_persisted["thread"]["last_activity"]
        assert conn.execute(
            "SELECT COUNT(*) FROM MESSAGES WHERE conversation_id = ? AND thread_id = ?",
            (scratchpad_id, thread_a),
        ).fetchone() == (4,)

        # update_chat_name_if_empty must also refuse to rename a scratchpad even if NULL.
        conn.execute("UPDATE CONVERSATIONS SET chat_name = NULL WHERE id = ?", (scratchpad_id,))
    await runtime_assembly.update_chat_name_if_empty(scratchpad_id, "Should not overwrite")
    with sqlite3.connect(env.path) as conn:
        assert conn.execute(
            "SELECT chat_name FROM CONVERSATIONS WHERE id = ?", (scratchpad_id,)
        ).fetchone() == (None,)


# ---------------------------------------------------------------------------
# 2.1: Route, runtime, V1 mode guards & concurrent extraction race
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_route_and_runtime_guards_block_invalid_threads_and_v1_modes(env):
    scratchpad_id, _ = await scratchpad_service.ensure_scratchpad_conversation(FakeUser(1, "alice"))
    bob_scratchpad_id, _ = await scratchpad_service.ensure_scratchpad_conversation(FakeUser(2, "bob"))
    normal_id = (await env.client.post("/api/conversations/new", json={})).json()["id"]

    with sqlite3.connect(env.path) as conn:
        active_thread = _seed_thread(
            conn, scratchpad_id, 1, "2026-01-01 10:00:00", "2026-01-01 10:00:00", "Active"
        )
        extracted_thread = _seed_thread(
            conn, scratchpad_id, 1, "2026-01-02 10:00:00", "2026-01-02 10:00:00", "Extracted"
        )
        conn.execute(
            "UPDATE SCRATCHPAD_THREADS SET extracted_at = '2026-01-03 00:00:00', extracted_chat_name = 'Moved' WHERE id = ?",
            (extracted_thread,),
        )
        bob_thread = _seed_thread(
            conn, bob_scratchpad_id, 2, "2026-01-01 10:00:00", "2026-01-01 10:00:00", "Bob"
        )

    # thread_id on a normal conversation -> 400
    r_normal = await env.client.post(
        f"/api/conversations/{normal_id}/messages",
        data={"text_plain": "hi", "expected_llm_id": "8", "thread_id": str(active_thread)},
    )
    assert r_normal.status_code == 400
    assert r_normal.json()["error_code"] == scratchpad_service.SCRATCHPAD_UNAVAILABLE_CODE

    # missing thread_id -> 404
    r_missing = await env.client.post(
        f"/api/conversations/{scratchpad_id}/messages",
        data={"text_plain": "hi", "expected_llm_id": "8", "thread_id": "999999"},
    )
    assert r_missing.status_code == 404
    assert r_missing.json()["error_code"] == "scratchpad_thread_not_found"

    # foreign user's thread_id -> 404
    r_foreign = await env.client.post(
        f"/api/conversations/{scratchpad_id}/messages",
        data={"text_plain": "hi", "expected_llm_id": "8", "thread_id": str(bob_thread)},
    )
    assert r_foreign.status_code == 404
    assert r_foreign.json()["error_code"] == "scratchpad_thread_not_found"

    # extracted thread_id -> 409
    r_extracted = await env.client.post(
        f"/api/conversations/{scratchpad_id}/messages",
        data={"text_plain": "hi", "expected_llm_id": "8", "thread_id": str(extracted_thread)},
    )
    assert r_extracted.status_code == 409
    assert r_extracted.json()["error_code"] == "scratchpad_thread_extracted"

    # Multi-AI on scratchpad -> 400
    r_multi = await env.client.post(
        f"/api/conversations/{scratchpad_id}/messages",
        data={"text_plain": "hi", "multi_ai_models": "[8, 8]"},
    )
    assert r_multi.status_code == 400
    assert r_multi.json()["error_code"] == scratchpad_service.SCRATCHPAD_UNAVAILABLE_CODE

    # GranSabio-enabled prompt on scratchpad -> 400 in process_save_message
    with sqlite3.connect(env.path) as conn:
        conn.execute("UPDATE CONVERSATIONS SET role_id = 11 WHERE id = ?", (scratchpad_id,))
    r_gs = await env.client.post(
        f"/api/conversations/{scratchpad_id}/messages",
        data={"text_plain": "hi", "expected_llm_id": "8"},
    )
    assert r_gs.status_code == 400
    assert r_gs.json()["error_code"] == scratchpad_service.SCRATCHPAD_UNAVAILABLE_CODE

    # ElevenLabs & native live voice guards on scratchpad
    from integrations.elevenlabs.service import ElevenLabsService
    from integrations.embed.models import EmbedError
    from integrations.live.configuration import configuration as live_configuration

    avail = await ElevenLabsService().get_webrtc_availability(scratchpad_id, 1, False)
    assert avail is not None and avail["available"] is False
    assert avail["error_code"] == "conversation_scratchpad"

    async with env.connect(readonly=True) as conn:
        with pytest.raises(EmbedError) as live_exc:
            await live_configuration(conn, scratchpad_id, 1)
    assert live_exc.value.status_code == 403

    # Concurrent extraction race inside _save_content_to_db_immediate
    with persistence_messages.bind_scratchpad_turn(
        conversation_id=scratchpad_id, is_scratchpad=True, thread_id=active_thread
    ):
        # Thread gets extracted after route validation but before DB commit
        with sqlite3.connect(env.path) as conn:
            conn.execute(
                "UPDATE SCRATCHPAD_THREADS SET extracted_at = '2026-01-05 00:00:00' WHERE id = ?",
                (active_thread,),
            )
        user_id_saved, bot_id_saved = await persistence_messages.save_content_to_db(
            "Late reply", 10, 5, 15, scratchpad_id, 1, "gpt-4o",
            user_message="Follow-up", llm_id=8,
        )
        assert (user_id_saved, bot_id_saved) == (None, None)
        payload = persistence_messages.persistence_result_payload(user_id_saved, bot_id_saved)
        assert payload["persistence_error"] is True
        assert payload["error_code"] == "scratchpad_thread_extracted"

    with sqlite3.connect(env.path) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM MESSAGES WHERE conversation_id = ?", (scratchpad_id,)
        ).fetchone() == (0,)
        assert conn.execute(
            "SELECT last_activity FROM SCRATCHPAD_THREADS WHERE id = ?", (active_thread,)
        ).fetchone() == ("2026-01-01 10:00:00",)


# ---------------------------------------------------------------------------
# 2.2: Warmup isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_warmup_skips_history_and_memory_for_scratchpad(env, monkeypatch):
    scratchpad_id, _ = await scratchpad_service.ensure_scratchpad_conversation(FakeUser(1, "alice"))
    with sqlite3.connect(env.path) as conn:
        t1 = _seed_thread(conn, scratchpad_id, 1, "2026-01-01 10:00:00", "2026-01-01 10:00:00", "T1")
        _seed_message(conn, scratchpad_id, 1, t1, "user", "Prior message", "2026-01-01 10:00:00")
        _seed_message(conn, scratchpad_id, 1, t1, "bot", "Prior reply", "2026-01-01 10:00:05")

    load_history_mock = AsyncMock(side_effect=AssertionError("must not preload scratchpad history"))
    warmup_memory_mock = AsyncMock(side_effect=AssertionError("must not warm up memory for scratchpad"))
    monkeypatch.setattr(runtime_warmup, "_load_warmup_context_messages", load_history_mock)
    monkeypatch.setattr(runtime_warmup, "_warmup_memory_provider", warmup_memory_mock)

    state = await runtime_warmup._load_warmup_conversation_state(scratchpad_id, 1)
    assert state is not None and state["is_scratchpad"] is True

    key = runtime_warmup._build_warmup_cache_key_from_state(state, 1, scratchpad_id)
    snapshot = await runtime_warmup._build_chat_warmup_snapshot(
        scratchpad_id, FakeUser(1, "alice"), state, key
    )
    assert snapshot["context_messages"] == []
    assert snapshot["context_count"] == 0
    assert snapshot["sidecars"]["reason"] == "scratchpad_disabled"
    assert load_history_mock.await_count == 0
    assert warmup_memory_mock.await_count == 0

    # HTTP warmup route skips caching altogether for scratchpad.
    resp = await env.client.post(
        f"/api/conversations/{scratchpad_id}/warmup",
        json={"activity": "typing"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "skipped"
    assert body["reason"] == "scratchpad"
    assert body["context_count"] == 0
    assert warmup_cache.get_snapshot(key) is None


# ---------------------------------------------------------------------------
# 2.4: Total long-term memory exclusion (Atagia & Mem0 — live & background)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_memory_exclusion_live_and_background_for_atagia_and_mem0(env, monkeypatch):
    scratchpad_id, _ = await scratchpad_service.ensure_scratchpad_conversation(FakeUser(1, "alice"))
    normal_id = (await env.client.post("/api/conversations/new", json={})).json()["id"]

    with sqlite3.connect(env.path) as conn:
        t1 = _seed_thread(conn, scratchpad_id, 1, "2026-01-01 10:00:00", "2026-01-01 10:00:00", "S1")
        _seed_message(conn, scratchpad_id, 1, t1, "user", "Scratchpad note", "2026-01-01 10:00:00")
        _seed_message(conn, scratchpad_id, 1, t1, "bot", "Scratchpad reply", "2026-01-01 10:00:05")
        normal_u = _seed_message(conn, normal_id, 1, None, "user", "Normal note", "2026-01-01 11:00:00")
        normal_b = _seed_message(conn, normal_id, 1, None, "bot", "Normal reply", "2026-01-01 11:00:05")

    atagia_ctx_mock = AsyncMock(side_effect=AssertionError("Atagia context must not be called"))
    atagia_rec_mock = AsyncMock(side_effect=AssertionError("Atagia record must not be called"))
    mem0_prov_mock = AsyncMock(side_effect=AssertionError("Mem0 must not be called"))
    monkeypatch.setattr(memory_context, "_resolve_atagia_context", atagia_ctx_mock)
    monkeypatch.setattr(memory_context, "get_mem0_provider", mem0_prov_mock)
    monkeypatch.setattr(memory_recording, "_record_atagia_assistant_response", atagia_rec_mock)
    monkeypatch.setattr(memory_recording, "get_mem0_provider", mem0_prov_mock)

    for active_provider in ("atagia", "mem0"):
        monkeypatch.setattr(memory_context, "get_active_memory_provider", AsyncMock(return_value=active_provider))
        monkeypatch.setattr(memory_recording, "get_active_memory_provider", AsyncMock(return_value=active_provider))

        decision = await memory_context._resolve_memory_context(
            "System prompt",
            user_id=1,
            conversation_id=scratchpad_id,
            message="Remember this?",
            incognito=False,
            skip_memory=True,
        )
        assert decision.active is False
        assert decision.reason == "scratchpad_disabled"
        assert decision.full_prompt == "System prompt"

        warmup_res = await memory_context._warmup_memory_provider(
            1, scratchpad_id, incognito=False, skip_memory=True
        )
        assert warmup_res["ready"] is False
        assert warmup_res["reason"] == "scratchpad_disabled"

        recorded = await memory_recording._record_memory_turn_best_effort(
            user_id=1,
            conversation_id=scratchpad_id,
            user_content="Scratchpad Q",
            assistant_content="Scratchpad A",
            user_message_id=1,
            assistant_message_id=2,
            incognito=False,
            skip_memory=True,
        )
        assert recorded is False

    # Full end-to-end turn on scratchpad while Atagia is active AND marked unavailable:
    # must NOT touch Atagia, must NOT emit a false memory_health SSE warning, and must NOT write links.
    monkeypatch.setattr(memory_context, "get_active_memory_provider", AsyncMock(return_value="atagia"))
    monkeypatch.setattr(memory_recording, "get_active_memory_provider", AsyncMock(return_value="atagia"))
    memory_health.record_memory_failure("atagia", "test_connection", message="down", unavailable=True)

    captured: list[dict] = []
    _install_fake_gpt_provider(monkeypatch, captured, reply_text="No memory used")
    resp = await env.client.post(
        f"/api/conversations/{scratchpad_id}/messages",
        data={"text_plain": "Quick check", "expected_llm_id": "8"},
    )
    assert resp.status_code == 200, resp.text
    events = _parse_sse_events(resp.text)
    assert not any(e.get("type") == "memory_health" for e in events)
    assert atagia_ctx_mock.await_count == 0
    assert atagia_rec_mock.await_count == 0
    assert mem0_prov_mock.await_count == 0

    # Background sync (atagia_sync & memory/sync) must completely exclude scratchpad messages.
    await atagia_sync.ensure_atagia_sync_schema()
    await memory_sync.ensure_memory_sync_schema()

    atagia_status = await atagia_sync.get_atagia_sync_status()
    assert atagia_status["pending_messages"] == 2
    assert await atagia_sync._count_unlinked_messages() == 2
    atagia_batch = await atagia_sync._fetch_unlinked_message_batch(after_message_id=0, batch_size=50)
    assert [int(r["id"]) for r in atagia_batch] == [normal_u, normal_b]

    mem_status = await memory_sync.get_memory_sync_status("mem0")
    assert mem_status["pending_messages"] == 2
    assert await memory_sync._count_unlinked_messages("mem0") == 2
    mem_batch = await memory_sync._fetch_unlinked_message_batch(
        provider="mem0", after_message_id=0, batch_size=50
    )
    assert [int(r["id"]) for r in mem_batch] == [normal_u, normal_b]

    with sqlite3.connect(env.path) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM MEMORY_PROVIDER_CONVERSATION_LINKS WHERE conversation_id = ?",
            (scratchpad_id,),
        ).fetchone() == (0,)
        assert conn.execute(
            "SELECT COUNT(*) FROM MEMORY_PROVIDER_MESSAGE_LINKS WHERE conversation_id = ?",
            (scratchpad_id,),
        ).fetchone() == (0,)


# ---------------------------------------------------------------------------
# 2.3: Billing failure / rollback leaves zero orphan SCRATCHPAD_THREADS rows
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_billing_failure_rolls_back_new_scratchpad_thread_cleanly(env, monkeypatch):
    scratchpad_id, _ = await scratchpad_service.ensure_scratchpad_conversation(FakeUser(1, "alice"))
    monkeypatch.setattr(persistence_messages, "consume_token", AsyncMock(return_value=False))

    with persistence_messages.bind_scratchpad_turn(
        conversation_id=scratchpad_id, is_scratchpad=True, thread_id=None
    ) as turn_ctx:
        result = await persistence_messages.save_content_to_db(
            "Answer that fails billing",
            100,
            50,
            150,
            scratchpad_id,
            1,
            "gpt-4o",
            user_message="Question that fails billing",
            llm_id=8,
        )
        assert result == (None, None)
        assert turn_ctx.resolved_thread is None
        payload = persistence_messages.persistence_result_payload(*result)
        assert payload["persistence_error"] is True
        assert "thread_id" not in payload

    with sqlite3.connect(env.path) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM SCRATCHPAD_THREADS WHERE conversation_id = ?",
            (scratchpad_id,),
        ).fetchone() == (0,)
        assert conn.execute(
            "SELECT COUNT(*) FROM MESSAGES WHERE conversation_id = ?",
            (scratchpad_id,),
        ).fetchone() == (0,)


# ---------------------------------------------------------------------------
# Phase 2 review follow-ups: role_id hijack, GranSabio synthetic LLM, watchdog
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scratchpad_ignores_current_prompt_fallback_and_blocks_gransabio_creation(env, monkeypatch):
    with sqlite3.connect(env.path) as conn:
        conn.execute(
            """
            INSERT INTO LLM(
                id, machine, model, enabled, context_window_tokens,
                max_input_tokens, max_output_tokens, input_token_cost, output_token_cost
            ) VALUES (12, 'GranSabio', 'gransabio-pipeline', 1, 128000, 120000, 4096, 0, 0)
            """
        )
        # User's current_prompt_id is a GranSabio prompt at creation time.
        conn.execute("UPDATE USER_DETAILS SET current_prompt_id = 11 WHERE user_id = 1")

    # Explicit synthetic GranSabio LLM is rejected on scratchpad creation.
    rejected_gs_llm = await env.client.post("/api/scratchpad", json={"llm_id": 12})
    assert rejected_gs_llm.status_code == 409
    assert rejected_gs_llm.json()["error_code"] == "model_unavailable"

    # Creating the scratchpad drops the GranSabio default prompt instead of bricking it.
    created = await env.client.post("/api/scratchpad")
    assert created.status_code == 201
    scratchpad_id = created.json()["id"]
    with sqlite3.connect(env.path) as conn:
        assert conn.execute(
            "SELECT role_id, llm_id FROM CONVERSATIONS WHERE id = ?", (scratchpad_id,)
        ).fetchone() == (None, 8)

    # Warmup state must NOT inherit USER_DETAILS.current_prompt_id when role_id is NULL.
    warmup_state = await runtime_warmup._load_warmup_conversation_state(scratchpad_id, 1)
    assert warmup_state is not None
    assert warmup_state["effective_prompt_id"] is None
    assert warmup_state["gransabio_enabled"] == 0

    # Sending a message while USER_DETAILS.current_prompt_id is still 11 (GranSabio)
    # must succeed and must NOT write back role_id = 11 onto the scratchpad row.
    captured: list[dict] = []
    _install_fake_gpt_provider(monkeypatch, captured, reply_text="Still works")
    resp = await env.client.post(
        f"/api/conversations/{scratchpad_id}/messages",
        data={"text_plain": "Quick question", "expected_llm_id": "8"},
    )
    assert resp.status_code == 200, resp.text
    assert len(captured) == 1
    with sqlite3.connect(env.path) as conn:
        assert conn.execute(
            "SELECT role_id FROM CONVERSATIONS WHERE id = ?", (scratchpad_id,)
        ).fetchone() == (None,)

        # Synthetic machine == 'GranSabio' on an existing scratchpad is blocked at runtime.
        conn.execute("UPDATE CONVERSATIONS SET llm_id = 12 WHERE id = ?", (scratchpad_id,))
    resp_gs_machine = await env.client.post(
        f"/api/conversations/{scratchpad_id}/messages",
        data={"text_plain": "Should fail", "expected_llm_id": "12"},
    )
    assert resp_gs_machine.status_code == 400
    assert resp_gs_machine.json()["error_code"] == scratchpad_service.SCRATCHPAD_UNAVAILABLE_CODE


@pytest.mark.asyncio
async def test_watchdog_is_disabled_on_scratchpad_conversations(env, monkeypatch):
    import tools.watchdog as watchdog_module

    watchdog_cfg = orjson.dumps(
        {
            "pre": {"enabled": True, "frequency": 1},
            "post": {"enabled": True, "can_takeover": True, "can_lock": True},
        }
    ).decode()
    with sqlite3.connect(env.path) as conn:
        conn.execute(
            "UPDATE PROMPTS SET watchdog_config = ? WHERE id = 10",
            (watchdog_cfg,),
        )
        conn.execute("UPDATE USER_DETAILS SET current_prompt_id = 10 WHERE user_id = 1")

    from marketplace.services.entitlements import grant_prompt_entitlement

    async with env.connect() as conn:
        await grant_prompt_entitlement(conn, user_id=1, prompt_id=10, source="test")
        await conn.commit()

    scratchpad_id, _ = await scratchpad_service.ensure_scratchpad_conversation(FakeUser(1, "alice"))
    with sqlite3.connect(env.path) as conn:
        conn.execute(
            """
            INSERT INTO WATCHDOG_STATE
                (conversation_id, prompt_id, pending_hint, hint_severity, last_evaluated_message_id, consecutive_hint_count)
            VALUES (?, 10, 'SECRET_CROSS_THREAD_HINT', 'redirect', 1, 99)
            """,
            (scratchpad_id,),
        )

    pre_mock = AsyncMock(side_effect=AssertionError("pre-watchdog must not run on scratchpad"))
    post_send_calls: list[tuple] = []
    monkeypatch.setattr(watchdog_module, "run_pre_watchdog_evaluation", pre_mock)
    monkeypatch.setattr(
        watchdog_module.watchdog_evaluate_task,
        "send",
        lambda *args, **kwargs: post_send_calls.append((args, kwargs)),
    )

    captured: list[dict] = []
    _install_fake_gpt_provider(monkeypatch, captured, reply_text="Clean reply")
    resp = await env.client.post(
        f"/api/conversations/{scratchpad_id}/messages",
        data={"text_plain": "Independent question", "expected_llm_id": "8"},
    )
    assert resp.status_code == 200, resp.text
    assert len(captured) == 1
    assert "SECRET_CROSS_THREAD_HINT" not in (captured[0]["prompt_text"] or "")
    assert pre_mock.await_count == 0
    assert post_send_calls == []


# ---------------------------------------------------------------------------
# PDF preflight thread isolation in Scratchpad vs normal chat
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scratchpad_pdf_preflight_scopes_to_active_thread_only(env, monkeypatch):
    from types import SimpleNamespace
    from ai_runtime.attachments.pdf import _estimate_pdf_input_tokens_for_preflight
    from common import estimate_message_tokens

    with sqlite3.connect(env.path) as conn:
        conn.execute(
            """
            INSERT INTO LLM(
                id, machine, model, enabled, context_window_tokens,
                max_input_tokens, max_output_tokens, input_token_cost, output_token_cost
            ) VALUES (
                9, 'Claude', 'claude-sonnet-4-20250514', 1, 200000, 190000, 4096, 3.0, 15.0
            )
            """
        )
        conn.execute("UPDATE USER_DETAILS SET llm_id = 9 WHERE user_id = 1")

    scratchpad_id, _ = await scratchpad_service.ensure_scratchpad_conversation(FakeUser(1, "alice"))
    old_pdf_message = orjson.dumps(
        [
            {"type": "text", "text": "Older thread PDF"},
            {
                "type": "document_url",
                "document_url": {
                    "url": "/api/attachments/old-thread-pdf",
                    "filename": "old.pdf",
                    "pages": 6,
                },
            },
        ]
    ).decode()

    with sqlite3.connect(env.path) as conn:
        thread_with_pdf = _seed_thread(
            conn, scratchpad_id, 1, "2026-01-01 10:00:00", "2026-01-01 10:00:00", "PDF thread"
        )
        thread_clean = _seed_thread(
            conn, scratchpad_id, 1, "2026-01-02 10:00:00", "2026-01-02 10:00:00", "Clean thread"
        )
        _seed_message(conn, scratchpad_id, 1, thread_with_pdf, "user", old_pdf_message, "2026-01-01 10:00:00")
        _seed_message(conn, scratchpad_id, 1, thread_with_pdf, "bot", "Read old PDF", "2026-01-01 10:00:05")
        _seed_message(conn, scratchpad_id, 1, thread_clean, "user", "Plain text thread", "2026-01-02 10:00:00")
        _seed_message(conn, scratchpad_id, 1, thread_clean, "bot", "Plain reply", "2026-01-02 10:00:05")

        normal_cursor = conn.execute(
            """
            INSERT INTO CONVERSATIONS (user_id, role_id, llm_id, chat_name, is_scratchpad, start_date, last_activity)
            VALUES (1, NULL, 9, 'Normal Chat', 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            """
        )
        normal_conv_id = int(normal_cursor.lastrowid)
        _seed_message(conn, normal_conv_id, 1, None, "user", old_pdf_message, "2020-01-01 10:00:00")
        _seed_message(conn, normal_conv_id, 1, None, "bot", "Read normal PDF", "2020-01-01 10:00:05")

    monkeypatch.setattr(runtime_messages, "MAX_PDF_PAGES", 10)
    monkeypatch.setattr(runtime_messages, "_preflight_pdf_data", lambda data, retry_payload=None: (5, None))
    monkeypatch.setattr(
        runtime_messages,
        "_prepare_pdf_data_for_message",
        lambda data, **_kw: (data, "0" * 40, 5, 5),
    )
    monkeypatch.setattr(
        runtime_messages,
        "_encode_pdf_data_for_message",
        lambda data, extract_text=False: ("JVBERi0=", None),
    )
    monkeypatch.setattr(
        runtime_messages,
        "create_pending_pdf_attachment",
        AsyncMock(
            return_value=SimpleNamespace(
                public_id="att_new_pdf",
                blob_id=22,
                block={
                    "type": "document_url",
                    "document_url": {
                        "attachment_ref": "att_new_pdf",
                        "url": "/api/attachments/att_new_pdf",
                        "filename": "new.pdf",
                        "pages": 5,
                        "file_hash": "1" * 40,
                    },
                },
            )
        ),
    )

    captured_claude_calls: list[dict] = []

    async def fake_claude_api(
        messages,
        model,
        temperature,
        max_tokens,
        prompt,
        conversation_id,
        current_user,
        request,
        user_message=None,
        input_token_fallback=None,
        prompt_id=None,
        llm_id=None,
        save_to_db=True,
        billing_reservation_id=None,
        **kwargs,
    ):
        captured_claude_calls.append(
            {
                "conversation_id": conversation_id,
                "input_token_fallback": input_token_fallback,
                "api_messages": list(messages),
            }
        )
        yield f"data: {orjson.dumps({'content': 'Analyzed new PDF'}).decode()}\n\n"
        if save_to_db:
            user_msg_id, bot_msg_id = await persistence_messages.save_content_to_db(
                "Analyzed new PDF",
                12,
                8,
                20,
                conversation_id,
                current_user.id,
                model,
                user_message=user_message,
                input_token_fallback=input_token_fallback,
                prompt_id=prompt_id,
                llm_id=llm_id,
                billing_reservation_id=billing_reservation_id,
            )
            persisted = persistence_messages.persistence_result_payload(user_msg_id, bot_msg_id)
            yield f"data: {orjson.dumps(persisted).decode()}\n\n"

    monkeypatch.setattr(runtime_messages, "call_claude_api", fake_claude_api)

    pdf_upload = [("file", ("new.pdf", b"%PDF-1.4\n%%EOF\n", "application/pdf"))]
    prompt_text = "Summarize this new 5-page PDF"

    # 1. Brand-new Scratchpad thread skips older thread's 6-page PDF (5 <= 10 succeeds,
    #    and preflight input token estimate excludes the 6-page PDF from thread_with_pdf).
    new_thread_resp = await env.client.post(
        f"/api/conversations/{scratchpad_id}/messages",
        data={"text_plain": prompt_text, "expected_llm_id": "9"},
        files=pdf_upload,
    )
    assert new_thread_resp.status_code == 200, new_thread_resp.text
    assert len(captured_claude_calls) == 1
    expected_tokens_5p = (
        estimate_message_tokens(prompt_text)
        + _estimate_pdf_input_tokens_for_preflight(5, "Claude")
    )
    assert captured_claude_calls[0]["input_token_fallback"] == expected_tokens_5p

    # 2. Follow-up on the clean thread (no PDFs) also ignores thread_with_pdf's 6-page PDF.
    clean_followup_resp = await env.client.post(
        f"/api/conversations/{scratchpad_id}/messages",
        data={"text_plain": prompt_text, "expected_llm_id": "9", "thread_id": str(thread_clean)},
        files=pdf_upload,
    )
    assert clean_followup_resp.status_code == 200, clean_followup_resp.text
    assert len(captured_claude_calls) == 2
    assert captured_claude_calls[1]["input_token_fallback"] == expected_tokens_5p

    # 3. Follow-up on thread_with_pdf counts its 6-page PDF + new 5-page PDF = 11 > 10 -> pdf_too_large.
    same_thread_resp = await env.client.post(
        f"/api/conversations/{scratchpad_id}/messages",
        data={"text_plain": prompt_text, "expected_llm_id": "9", "thread_id": str(thread_with_pdf)},
        files=pdf_upload,
    )
    assert same_thread_resp.status_code == 400
    same_thread_body = same_thread_resp.json()
    assert same_thread_body["error_code"] == "pdf_too_large"
    assert same_thread_body["pages"] == 11
    assert same_thread_body["context_pdf_count"] == 1

    # 4. Normal chat validates only PDFs in the final model context, before inference.
    normal_resp = await env.client.post(
        f"/api/conversations/{normal_conv_id}/messages",
        data={"text_plain": prompt_text, "expected_llm_id": "9"},
        files=pdf_upload,
    )
    assert normal_resp.status_code == 200
    normal_body = next(event for event in _parse_sse_events(normal_resp.text) if event.get("error_code"))
    assert normal_body["error_code"] == "pdf_too_large"
    assert normal_body["pages"] == 11
    assert normal_body["context_pdf_count"] == 1
    assert normal_body["range_retry_available"] and normal_body["retry_token"]
    assert len(captured_claude_calls) == 2

    # The reply still fits. The old document does not, so only the upload counts.
    from memory.config import save_no_memory_context_config

    await save_no_memory_context_config({"max_tokens": 1_000})
    response = await env.client.post(
        f"/api/conversations/{normal_conv_id}/messages",
        data={"text_plain": prompt_text, "expected_llm_id": "9"},
        files=pdf_upload,
    )
    assert len(captured_claude_calls) == 3, response.text
    assert "Read normal PDF" in str(captured_claude_calls[-1]["api_messages"])
    assert captured_claude_calls[-1]["input_token_fallback"] == expected_tokens_5p


@pytest.mark.asyncio
async def test_new_scratchpad_threads_number_independently_per_user(env, monkeypatch):
    """A new user's first scratchpad thread starts at #1 even after other users created threads."""
    captured: list[dict] = []
    _install_fake_gpt_provider(monkeypatch, captured)
    monkeypatch.setattr(
        message_requests_service,
        "decode_jwt_cached",
        lambda *_a, **_kw: {"sub": env.users["current"].username},
    )

    # Alice creates two threads -> thread_number 1 and 2.
    alice_sp = (await env.client.post("/api/scratchpad")).json()["id"]
    a1_events = _parse_sse_events(
        (await env.client.post(
            f"/api/conversations/{alice_sp}/messages",
            data={"text_plain": "Alice first", "expected_llm_id": "8"},
        )).text
    )
    a2_events = _parse_sse_events(
        (await env.client.post(
            f"/api/conversations/{alice_sp}/messages",
            data={"text_plain": "Alice second", "expected_llm_id": "8"},
        )).text
    )
    a1 = next(e for e in a1_events if "message_ids" in e)
    a2 = next(e for e in a2_events if "message_ids" in e)
    assert a1["thread"]["thread_number"] == 1
    assert a2["thread"]["thread_number"] == 2

    # Bob opens his scratchpad for the first time -> global DB id is > 2, but thread_number MUST be 1.
    env.users["current"] = FakeUser(2, "bob")
    bob_sp = (await env.client.post("/api/scratchpad")).json()["id"]
    b1_events = _parse_sse_events(
        (await env.client.post(
            f"/api/conversations/{bob_sp}/messages",
            data={"text_plain": "Bob first", "expected_llm_id": "8"},
        )).text
    )
    b1 = next(e for e in b1_events if "message_ids" in e)
    assert b1["thread"]["id"] > 2
    assert b1["thread"]["thread_number"] == 1

    # Follow-up on Bob's thread preserves thread_number 1, and GET /api/scratchpad/threads reports 1.
    b1_followup_events = _parse_sse_events(
        (await env.client.post(
            f"/api/conversations/{bob_sp}/messages",
            data={
                "text_plain": "Bob follow-up",
                "expected_llm_id": "8",
                "thread_id": str(b1["thread_id"]),
            },
        )).text
    )
    b1_followup = next(e for e in b1_followup_events if "message_ids" in e)
    assert b1_followup["thread"]["id"] == b1["thread_id"]
    assert b1_followup["thread"]["thread_number"] == 1

    bob_feed = (await env.client.get("/api/scratchpad/threads")).json()
    assert len(bob_feed["threads"]) == 1
    assert bob_feed["threads"][0]["id"] == b1["thread_id"]
    assert bob_feed["threads"][0]["thread_number"] == 1

    # Deleting Alice's thread #1 keeps #2 intact and numbers her next thread #3.
    env.users["current"] = FakeUser(1, "alice")
    del_resp = await env.client.delete(f"/api/scratchpad/threads/{a1['thread_id']}")
    assert del_resp.status_code == 200
    a3_events = _parse_sse_events(
        (await env.client.post(
            f"/api/conversations/{alice_sp}/messages",
            data={"text_plain": "Alice third", "expected_llm_id": "8"},
        )).text
    )
    a3 = next(e for e in a3_events if "message_ids" in e)
    assert a3["thread"]["thread_number"] == 3
    alice_feed = (await env.client.get("/api/scratchpad/threads")).json()
    assert [t["thread_number"] for t in alice_feed["threads"]] == [2, 3]


@pytest.mark.asyncio
async def test_scratchpad_per_thread_prompt_selector_and_enforcement(env, monkeypatch):
    with sqlite3.connect(env.path) as conn:
        conn.executescript(
            """
            INSERT INTO LLM(id, machine, model, enabled, input_token_cost, output_token_cost)
            VALUES (9, 'GPT', 'gpt-4.1-mini', 1, 0.5, 1.5),
                   (10, 'GPT', 'gpt-retired', 0, 1.0, 2.0);
            INSERT INTO PROMPTS(id, name, prompt, created_by_user_id, gransabio_enabled, forced_llm_id, public)
            VALUES
                (21, 'Translator', 'PROMPT_TRANSLATOR_TEXT', 1, 0, NULL, 0),
                (22, 'ForcedMini', 'PROMPT_FORCED_MINI_TEXT', 1, 0, 9, 0),
                (23, 'BrokenForced', 'PROMPT_BROKEN', 1, 0, 10, 0),
                (24, 'BobSecretForced', 'SECRET_BOB_PROMPT', 2, 0, 9, 0),
                (25, 'BobSecretGS', 'SECRET_BOB_GS', 2, 1, NULL, 0);
            INSERT INTO PROMPT_PERMISSIONS(prompt_id, user_id, permission_level)
            VALUES
                (21, 1, 'owner'),
                (22, 1, 'owner'),
                (23, 1, 'owner'),
                (24, 2, 'owner'),
                (25, 2, 'owner');
            """
        )

    # POST /api/scratchpad lists accessible non-GranSabio prompts only (excludes 11 GranSabio and Bob's 24/25).
    open_resp = await env.client.post("/api/scratchpad")
    assert open_resp.status_code == 201, open_resp.text
    open_data = open_resp.json()
    scratchpad_id = open_data["id"]
    avail_ids = {p["id"] for p in open_data["available_prompts"]}
    assert {10, 21, 22, 23}.issubset(avail_ids)
    assert 11 not in avail_ids
    assert 24 not in avail_ids
    assert 25 not in avail_ids

    # PATCH /api/scratchpad/prompt validates access, GranSabio, missing, and forced LLM availability.
    assert (await env.client.patch("/api/scratchpad/prompt", json={"prompt_id": 9999})).status_code == 404
    assert (await env.client.patch("/api/scratchpad/prompt", json={"prompt_id": 24})).status_code == 403
    assert (await env.client.patch("/api/scratchpad/prompt", json={"prompt_id": 11})).status_code == 400
    assert (await env.client.patch("/api/scratchpad/prompt", json={"prompt_id": 23})).status_code == 409

    # Switching to ForcedMini (22) updates role_id AND switches conversation llm_id to 9.
    sw_forced = await env.client.patch("/api/scratchpad/prompt", json={"prompt_id": 22})
    assert sw_forced.status_code == 200, sw_forced.text
    assert sw_forced.json()["prompt_id"] == 22
    assert sw_forced.json()["llm_id"] == 9
    assert sw_forced.json()["forced_llm_id"] == 9
    assert sw_forced.json()["llm_enabled"] is True

    # Switching to None (promptless) clears role_id and restrictions.
    sw_none = await env.client.patch("/api/scratchpad/prompt", json={"prompt_id": None})
    assert sw_none.status_code == 200, sw_none.text
    assert sw_none.json()["prompt_id"] is None
    assert sw_none.json()["forced_llm_id"] is None

    # Reset conversation llm_id to 8 for turn checks.
    with sqlite3.connect(env.path) as conn:
        conn.execute("UPDATE CONVERSATIONS SET llm_id = 8 WHERE id = ?", (scratchpad_id,))
        normal_conv_id = int(
            conn.execute(
                "INSERT INTO CONVERSATIONS (user_id, role_id, llm_id, chat_name, is_scratchpad) "
                "VALUES (1, 10, 8, 'Normal', 0)"
            ).lastrowid
        )

    # Non-scratchpad conversation rejects scratchpad_prompt_id.
    bad_normal = await env.client.post(
        f"/api/conversations/{normal_conv_id}/messages",
        data={"text_plain": "hi", "expected_llm_id": "8", "scratchpad_prompt_id": "21"},
    )
    assert bad_normal.status_code == 400
    assert bad_normal.json()["error_code"] == "scratchpad_operation_unavailable"

    # Unauthorized private prompts MUST return 403 even when forced_llm_id mismatches or GranSabio is enabled.
    for private_pid in ("24", "25"):
        denied = await env.client.post(
            f"/api/conversations/{scratchpad_id}/messages",
            data={"text_plain": "probe", "expected_llm_id": "8", "scratchpad_prompt_id": private_pid},
        )
        assert denied.status_code == 403, (private_pid, denied.text)
        assert denied.json()["error_code"] == "prompt_access_denied"

    # Accessible forced prompt (22 forces LLM 9) rejects send when conversation llm_id is still 8.
    mismatch = await env.client.post(
        f"/api/conversations/{scratchpad_id}/messages",
        data={"text_plain": "wrong llm", "expected_llm_id": "8", "scratchpad_prompt_id": "22"},
    )
    assert mismatch.status_code == 409
    assert mismatch.json()["error_code"] == "conversation_model_changed"

    captured: list[dict] = []
    _install_fake_gpt_provider(monkeypatch, captured, reply_text="Prompt reply")

    # Thread #1 with Prompt 21 (Translator).
    t1_events = _parse_sse_events(
        (await env.client.post(
            f"/api/conversations/{scratchpad_id}/messages",
            data={"text_plain": "Translate hola", "expected_llm_id": "8", "scratchpad_prompt_id": "21"},
        )).text
    )
    t1 = next(e for e in t1_events if "message_ids" in e)
    assert t1["thread"]["prompt_id"] == 21
    assert t1["thread"]["prompt_name"] == "Translator"
    assert "PROMPT_TRANSLATOR_TEXT" in (captured[-1]["prompt_text"] or "")

    # Thread #2 explicitly promptless ("none").
    t2_events = _parse_sse_events(
        (await env.client.post(
            f"/api/conversations/{scratchpad_id}/messages",
            data={"text_plain": "No prompt question", "expected_llm_id": "8", "scratchpad_prompt_id": "none"},
        )).text
    )
    t2 = next(e for e in t2_events if "message_ids" in e)
    assert t2["thread"]["prompt_id"] is None
    assert t2["thread"]["prompt_name"] is None
    assert "PROMPT_TRANSLATOR_TEXT" not in (captured[-1]["prompt_text"] or "")

    # Switch scratchpad default prompt to 10 ('Default'); replying to Thread #2 without override MUST stay promptless,
    # and replying to Thread #1 without override MUST keep Prompt 21!
    assert (await env.client.patch("/api/scratchpad/prompt", json={"prompt_id": 10})).status_code == 200

    t2_reply_events = _parse_sse_events(
        (await env.client.post(
            f"/api/conversations/{scratchpad_id}/messages",
            data={
                "text_plain": "Still promptless",
                "expected_llm_id": "8",
                "thread_id": str(t2["thread_id"]),
            },
        )).text
    )
    t2_reply = next(e for e in t2_reply_events if "message_ids" in e)
    assert t2_reply["thread"]["prompt_id"] is None
    assert "You are helpful." not in (captured[-1]["prompt_text"] or "")

    t1_reply_events = _parse_sse_events(
        (await env.client.post(
            f"/api/conversations/{scratchpad_id}/messages",
            data={
                "text_plain": "Continue translating",
                "expected_llm_id": "8",
                "thread_id": str(t1["thread_id"]),
            },
        )).text
    )
    t1_reply = next(e for e in t1_reply_events if "message_ids" in e)
    assert t1_reply["thread"]["prompt_id"] == 21
    assert "PROMPT_TRANSLATOR_TEXT" in (captured[-1]["prompt_text"] or "")

    # Explicit override on follow-up updates the thread's persisted prompt_id.
    t1_override_events = _parse_sse_events(
        (await env.client.post(
            f"/api/conversations/{scratchpad_id}/messages",
            data={
                "text_plain": "Switch this thread to Default",
                "expected_llm_id": "8",
                "thread_id": str(t1["thread_id"]),
                "scratchpad_prompt_id": "10",
            },
        )).text
    )
    t1_override = next(e for e in t1_override_events if "message_ids" in e)
    assert t1_override["thread"]["prompt_id"] == 10
    assert t1_override["thread"]["prompt_name"] == "Default"
    assert "You are helpful." in (captured[-1]["prompt_text"] or "")

    feed = (await env.client.get("/api/scratchpad/threads")).json()["threads"]
    by_id = {row["id"]: row for row in feed}
    assert by_id[t1["thread_id"]]["prompt_id"] == 10
    assert by_id[t1["thread_id"]]["prompt_name"] == "Default"
    assert by_id[t2["thread_id"]]["prompt_id"] is None
    assert by_id[t2["thread_id"]]["prompt_name"] is None
