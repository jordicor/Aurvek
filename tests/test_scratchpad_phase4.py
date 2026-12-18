"""Phase 4 of the scratchpad chat: scoped history search tool, gating, formatters, and ToolLoop."""

from __future__ import annotations

import sqlite3
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite
import httpx
import orjson
import pytest
import pytest_asyncio
from fastapi import FastAPI

import database
from ai_runtime import messages as runtime_messages
from ai_runtime.context import assembly as runtime_assembly
from memory import config as memory_config
from memory import health as memory_health
from ai_runtime.persistence import messages as persistence_messages
from ai_runtime.tooling import execution as runtime_execution
from ai_runtime.tooling.formatters import (
    tools_for_claude,
    tools_for_gemini,
    tools_for_openai,
    tools_for_openai_responses,
    tools_for_xai_responses,
)
from auth import get_current_user
from auth_constants import SESSION_COOKIE_NAME
from chat.registration import router as chat_router
from chat.services import message_requests as message_requests_service
from chat.services import privacy
from chat.services import scratchpad as scratchpad_service
from chat.services import warmup as warmup_cache
from chat.services.scratchpad_search import (
    MAX_QUERY_CHARS,
    MAX_RESULT_BYTES,
    _build_recent_replies_sql,
    extract_plain_text,
    lookup_scratchpad_history,
)
from tools import tools as registered_tools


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
    def __init__(self, user_id: int, username: str, *, can_generate_images: bool = True):
        self.id = user_id
        self.username = username
        self.ui_language = "en"
        self.embed_principal = None
        self.can_send_files = True
        self.can_generate_images = can_generate_images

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
    path = tmp_path / "scratchpad_phase4.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(SCHEMA_SQL)
        conn.executescript(_FTS_SQL)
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
            ), (
                9, 'O1', 'o1-preview', 1, 128000, 120000, 4096, 15.0, 60.0
            );
            INSERT INTO PROMPTS(id, name, prompt, created_by_user_id, gransabio_enabled)
                VALUES (10, 'Default', 'You are helpful.', 1, 0);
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


# ---------------------------------------------------------------------------
# 4.1: Security isolation, all 3 lookup modes, extracted boundary, byte caps
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_service_isolation_and_security(env):
    alice_sp, _ = await scratchpad_service.ensure_scratchpad_conversation(FakeUser(1, "alice"))
    bob_sp, _ = await scratchpad_service.ensure_scratchpad_conversation(FakeUser(2, "bob"))

    with sqlite3.connect(env.path) as conn:
        normal_conv = int(
            conn.execute(
                "INSERT INTO CONVERSATIONS (user_id, llm_id, chat_name, is_scratchpad, is_incognito) VALUES (1, 8, 'Normal', 0, 0)"
            ).lastrowid
        )
        incognito_conv = int(
            conn.execute(
                "INSERT INTO CONVERSATIONS (user_id, llm_id, chat_name, is_scratchpad, is_incognito, hidden_from_history) VALUES (1, 8, 'Incog', 0, 1, 1)"
            ).lastrowid
        )
        _seed_message(conn, normal_conv, 1, None, "user", "zebra_secret in normal chat", "2026-03-01 09:00:00")
        _seed_message(conn, incognito_conv, 1, None, "user", "zebra_secret in incognito chat", "2026-03-01 09:05:00")
        t_bob = _seed_thread(conn, bob_sp, 2, "2026-03-01 09:10:00", "2026-03-01 09:10:00", "Bob secret")
        _seed_message(conn, bob_sp, 2, t_bob, "user", "zebra_secret in bob scratchpad", "2026-03-01 09:10:00")

    async with env.connect(readonly=True) as conn:
        # Cannot query normal chat, incognito chat, or another user's scratchpad.
        assert (await lookup_scratchpad_history(conn, user_id=1, conversation_id=normal_conv, query="zebra_secret")) == {
            "ok": False,
            "error": "scratchpad_unavailable",
        }
        assert (await lookup_scratchpad_history(conn, user_id=1, conversation_id=incognito_conv, query="zebra_secret")) == {
            "ok": False,
            "error": "scratchpad_unavailable",
        }
        assert (await lookup_scratchpad_history(conn, user_id=1, conversation_id=bob_sp, query="zebra_secret")) == {
            "ok": False,
            "error": "scratchpad_unavailable",
        }

        # Alice's own scratchpad search must NEVER see normal/incognito/Bob messages.
        res = await lookup_scratchpad_history(conn, user_id=1, conversation_id=alice_sp, query="zebra_secret")
        assert res["ok"] is True
        assert res["mode"] == "search"
        assert res["threads"] == []
        assert res["extracted_matches"] == []

        # Foreign thread_id fails closed.
        foreign = await lookup_scratchpad_history(conn, user_id=1, conversation_id=alice_sp, thread_id=t_bob)
        assert foreign == {"ok": False, "mode": "thread", "error": "thread_not_found"}

        # Invalid thread_id values fail closed cleanly.
        for bad_tid in (0, -3, "not-an-int", True):
            bad = await lookup_scratchpad_history(conn, user_id=1, conversation_id=alice_sp, thread_id=bad_tid)
            assert bad == {"ok": False, "mode": "thread", "error": "invalid_thread_id"}

        # FTS5 special operators & punctuation never raise OperationalError.
        special = await lookup_scratchpad_history(
            conn,
            user_id=1,
            conversation_id=alice_sp,
            query='OR NOT NEAR/3 (foo:bar) * ^ "unclosed',
        )
        assert special["ok"] is True
        assert special["mode"] == "search"


@pytest.mark.asyncio
async def test_search_recent_and_thread_modes_with_truncation_and_extracted_boundary(env):
    alice_sp, _ = await scratchpad_service.ensure_scratchpad_conversation(FakeUser(1, "alice"))

    multimodal_msg = orjson.dumps(
        [
            {"type": "text", "text": "Deploying caffeine_daemon on port 6388"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUFBQUFBQUFBQUFB"}},
        ]
    ).decode()

    with sqlite3.connect(env.path) as conn:
        t_current = _seed_thread(conn, alice_sp, 1, "2026-03-03 10:00:00", "2026-03-03 10:05:00", "Current thread")
        _seed_message(conn, alice_sp, 1, t_current, "user", "caffeine_daemon current active thread", "2026-03-03 10:00:00")

        t_old = _seed_thread(conn, alice_sp, 1, "2026-03-01 08:00:00", "2026-03-01 08:05:00", "Caffeine daemon setup")
        _seed_message(conn, alice_sp, 1, t_old, "user", multimodal_msg, "2026-03-01 08:00:00")
        _seed_message(conn, alice_sp, 1, t_old, "bot", "Use port 6388 with TLS enabled.", "2026-03-01 08:05:00")

        # Oversized thread to verify message & total-byte truncation.
        t_huge = _seed_thread(conn, alice_sp, 1, "2026-03-02 09:00:00", "2026-03-02 09:30:00", "Huge thread")
        for idx in range(28):
            _seed_message(
                conn,
                alice_sp,
                1,
                t_huge,
                "user" if idx % 2 == 0 else "bot",
                f"Turn {idx} " + ("longword " * 220),
                f"2026-03-02 09:{idx:02d}:00",
            )

        # Extracted thread pointing to a normal chat with secret destination content.
        dest_conv = int(
            conn.execute(
                "INSERT INTO CONVERSATIONS (user_id, llm_id, chat_name, is_scratchpad) VALUES (1, 8, 'Renamed Caffeine Chat', 0)"
            ).lastrowid
        )
        _seed_message(conn, dest_conv, 1, None, "user", "TOP_SECRET_DESTINATION_BODY", "2026-03-02 12:00:00")
        t_extracted = int(
            conn.execute(
                """
                INSERT INTO SCRATCHPAD_THREADS (
                    conversation_id, user_id, title_preview, created_at, last_activity,
                    extracted_to_conversation_id, extracted_at, extracted_chat_name
                )
                VALUES (?, 1, 'Caffeine migration notes', '2026-03-02 11:00:00', '2026-03-02 11:05:00',
                        ?, '2026-03-02 11:10:00', 'Original Snapshot')
                """,
                (alice_sp, dest_conv),
            ).lastrowid
        )

    async with env.connect(readonly=True) as conn:
        # 1) Search mode: excludes current_thread_id, strips base64 & <mark>, returns extracted title notice ONLY.
        s = await lookup_scratchpad_history(
            conn,
            user_id=1,
            conversation_id=alice_sp,
            current_thread_id=t_current,
            query="caffeine_daemon",
            limit=5,
        )
        assert s["ok"] is True
        assert s["mode"] == "search"
        assert [t["thread_id"] for t in s["threads"]] == [t_old]
        excerpt = s["threads"][0]["matches"][0]["excerpt"]
        assert "6388" in excerpt
        assert "<mark>" not in excerpt
        assert "QUFBQUFB" not in excerpt

        # Search matching extracted thread title (even with natural punctuation) returns live name, never destination messages.
        s_ext = await lookup_scratchpad_history(
            conn,
            user_id=1,
            conversation_id=alice_sp,
            current_thread_id=t_current,
            query="caffeine, migration?",
            limit=5,
        )
        assert s_ext["extracted_matches"] == [
            {
                "thread_id": t_extracted,
                "title_preview": "Caffeine migration notes",
                "extracted_chat_name": "Renamed Caffeine Chat",
                "extracted_target_deleted": False,
            }
        ]
        assert "TOP_SECRET_DESTINATION_BODY" not in orjson.dumps(s_ext).decode()

        # Punctuated query on >320-char message still anchors centered excerpt around matched term.
        with sqlite3.connect(env.path) as sync_conn:
            t_tail = _seed_thread(sync_conn, alice_sp, 1, "2026-03-01 07:00:00", "2026-03-01 07:01:00", "Tail anchor")
            _seed_message(
                sync_conn,
                alice_sp,
                1,
                t_tail,
                "bot",
                ("fillerword " * 80) + "needle_at_tail is here",
                "2026-03-01 07:01:00",
            )
        s_tail = await lookup_scratchpad_history(
            conn,
            user_id=1,
            conversation_id=alice_sp,
            current_thread_id=t_current,
            query="needle_at_tail?",
            limit=5,
        )
        assert "needle_at_tail" in s_tail["threads"][0]["matches"][0]["excerpt"]

        # Video-only multimodal placeholder + giant punctuation-only query clamping.
        assert extract_plain_text(orjson.dumps([{"type": "video_url", "video_url": {"url": "/v.mp4"}}]).decode()) == "[video]"
        giant_punct = await lookup_scratchpad_history(
            conn,
            user_id=1,
            conversation_id=alice_sp,
            current_thread_id=t_current,
            query='"' * 20_000,
        )
        assert giant_punct["ok"] is True
        assert len(giant_punct["query"]) <= MAX_QUERY_CHARS
        assert len(orjson.dumps(giant_punct)) <= MAX_RESULT_BYTES

        # Verify _lookup_recent_threads reply batch uses idx_messages_thread (zero full-conversation scan).
        plan_cursor = await conn.execute(
            "EXPLAIN QUERY PLAN " + _build_recent_replies_sql(2),
            (t_old, t_huge, alice_sp, alice_sp),
        )
        plan_text = "\n".join(str(row[3]) for row in await plan_cursor.fetchall())
        assert "idx_messages_thread" in plan_text
        assert "idx_messages_conv_type_id" not in plan_text
        assert "SCAN MESSAGES" not in plan_text

        # 2) Recent mode: excludes current_thread_id, ordered by last_activity DESC, includes reply preview.
        rec = await lookup_scratchpad_history(
            conn,
            user_id=1,
            conversation_id=alice_sp,
            current_thread_id=t_current,
            limit=50,  # clamped to MAX_LIMIT (8)
        )
        assert rec["ok"] is True
        assert rec["mode"] == "recent"
        assert [t["thread_id"] for t in rec["threads"]] == [t_extracted, t_huge, t_old, t_tail]
        by_id = {t["thread_id"]: t for t in rec["threads"]}
        assert by_id[t_old]["latest_reply_preview"] == "Use port 6388 with TLS enabled."
        assert by_id[t_extracted]["extracted"] is True
        assert by_id[t_extracted]["extracted_chat_name"] == "Renamed Caffeine Chat"
        assert by_id[t_extracted]["latest_reply_preview"] is None

        # 3) Thread detail mode: active thread, current thread, extracted thread, and byte cap.
        detail_cur = await lookup_scratchpad_history(
            conn, user_id=1, conversation_id=alice_sp, current_thread_id=t_current, thread_id=t_current
        )
        assert detail_cur["ok"] is True
        assert detail_cur["already_in_context"] is True
        assert detail_cur["messages"] == []

        detail_ext = await lookup_scratchpad_history(
            conn, user_id=1, conversation_id=alice_sp, current_thread_id=t_current, thread_id=t_extracted
        )
        assert detail_ext["ok"] is False
        assert detail_ext["error"] == "thread_extracted"
        assert detail_ext["extracted_chat_name"] == "Renamed Caffeine Chat"
        assert "TOP_SECRET_DESTINATION_BODY" not in orjson.dumps(detail_ext).decode()

        detail_huge = await lookup_scratchpad_history(
            conn, user_id=1, conversation_id=alice_sp, current_thread_id=t_current, thread_id=t_huge
        )
        assert detail_huge["ok"] is True
        assert detail_huge["truncated"] is True
        assert len(orjson.dumps(detail_huge)) <= MAX_RESULT_BYTES


# ---------------------------------------------------------------------------
# 4.2: Provider formatter compatibility across all 5 formatters
# ---------------------------------------------------------------------------


def test_provider_formatters_for_search_scratchpad_history():
    matches = [t for t in registered_tools if t.get("function", {}).get("name") == "search_scratchpad_history"]
    assert len(matches) == 1
    tool_list = matches

    oai = tools_for_openai(tool_list)
    assert len(oai) == 1 and oai[0]["function"]["name"] == "search_scratchpad_history"

    resp = tools_for_openai_responses(tool_list, web_search_mode="native")
    assert any(item.get("type") == "web_search" for item in resp)
    resp_fn = next(item for item in resp if item.get("name") == "search_scratchpad_history")
    assert resp_fn["type"] == "function"
    assert set(resp_fn["parameters"]["properties"].keys()) == {"query", "thread_id", "limit"}

    xai = tools_for_xai_responses(tool_list, web_search_mode="native")
    assert any(item.get("name") == "search_scratchpad_history" for item in xai)

    claude = tools_for_claude(tool_list)
    assert len(claude) == 1 and claude[0]["name"] == "search_scratchpad_history"
    assert "input_schema" in claude[0]

    gemini = tools_for_gemini(tool_list)
    assert len(gemini) == 1 and gemini[0]["name"] == "search_scratchpad_history"
    assert "additionalProperties" not in gemini[0]["parameters"]
    for prop in gemini[0]["parameters"]["properties"].values():
        assert isinstance(prop["type"], str)


# ---------------------------------------------------------------------------
# 4.2 & 4.3: Tool gating, system guidance, and O1 degradation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tool_gating_and_guidance_across_conversation_modes(env, monkeypatch):
    scratchpad_id, _ = await scratchpad_service.ensure_scratchpad_conversation(FakeUser(1, "alice"))
    with sqlite3.connect(env.path) as conn:
        normal_id = int(
            conn.execute(
                "INSERT INTO CONVERSATIONS (user_id, llm_id, chat_name, is_scratchpad, is_incognito) VALUES (1, 8, 'Normal', 0, 0)"
            ).lastrowid
        )
        incognito_id = int(
            conn.execute(
                "INSERT INTO CONVERSATIONS (user_id, llm_id, chat_name, is_scratchpad, is_incognito, hidden_from_history) VALUES (1, 8, 'Incog', 0, 1, 1)"
            ).lastrowid
        )

    captured: list[dict] = []

    async def fake_gpt_api(
        messages, model, temperature, max_tokens, prompt, conversation_id, current_user, request,
        user_message=None, input_token_fallback=None, prompt_id=None, llm_id=None,
        save_to_db=True, billing_reservation_id=None, **kwargs,
    ):
        tool_names = [
            t.get("name") or t.get("function", {}).get("name")
            for t in (kwargs.get("tools") or [])
            if t.get("name") or t.get("function", {}).get("name")
        ]
        captured.append({"conv_id": conversation_id, "machine": "GPT", "tool_names": tool_names, "prompt": prompt})
        yield f"data: {orjson.dumps({'content': 'ok'}).decode()}\n\n"
        if save_to_db:
            uid, bid = await persistence_messages.save_content_to_db(
                "ok", 5, 5, 10, conversation_id, current_user.id, model,
                user_message=user_message, prompt_id=prompt_id, llm_id=llm_id,
                billing_reservation_id=billing_reservation_id,
            )
            yield f"data: {orjson.dumps(persistence_messages.persistence_result_payload(uid, bid)).decode()}\n\n"

    async def fake_o1_api(
        messages, model, temperature, max_tokens, prompt, conversation_id, current_user, request,
        user_message=None, input_token_fallback=None, prompt_id=None, llm_id=None,
        save_to_db=True, billing_reservation_id=None, **kwargs,
    ):
        captured.append({"conv_id": conversation_id, "machine": "O1", "tool_names": kwargs.get("tools"), "prompt": prompt})
        yield f"data: {orjson.dumps({'content': 'ok-o1'}).decode()}\n\n"
        if save_to_db:
            uid, bid = await persistence_messages.save_content_to_db(
                "ok-o1", 5, 5, 10, conversation_id, current_user.id, model,
                user_message=user_message, prompt_id=prompt_id, llm_id=llm_id,
                billing_reservation_id=billing_reservation_id,
            )
            yield f"data: {orjson.dumps(persistence_messages.persistence_result_payload(uid, bid)).decode()}\n\n"

    monkeypatch.setattr(runtime_messages, "call_gpt_responses_api", fake_gpt_api)
    monkeypatch.setattr(runtime_messages, "call_o1_api", fake_o1_api)

    # 1) Normal chat: no search_scratchpad_history, no scratchpad guidance.
    r1 = await env.client.post(
        f"/api/conversations/{normal_id}/messages",
        data={"text_plain": "Hello", "expected_llm_id": "8"},
    )
    assert r1.status_code == 200, r1.text
    assert "search_scratchpad_history" not in captured[-1]["tool_names"]
    assert "SCRATCHPAD MODE:" not in (captured[-1]["prompt"] or "")

    # 2) Incognito chat: no search_scratchpad_history, no scratchpad guidance.
    r2 = await env.client.post(
        f"/api/conversations/{incognito_id}/messages",
        data={"text_plain": "Hello", "expected_llm_id": "8"},
    )
    assert r2.status_code == 200, r2.text
    assert "search_scratchpad_history" not in captured[-1]["tool_names"]
    assert "SCRATCHPAD MODE:" not in (captured[-1]["prompt"] or "")

    # 3) Scratchpad chat (GPT): search_scratchpad_history present; zipItDrEvil & dream_of_consciousness absent; guidance present.
    r3 = await env.client.post(
        f"/api/conversations/{scratchpad_id}/messages",
        data={"text_plain": "Quick q", "expected_llm_id": "8"},
    )
    assert r3.status_code == 200, r3.text
    sp_tools = set(captured[-1]["tool_names"])
    assert "search_scratchpad_history" in sp_tools
    assert "zipItDrEvil" not in sp_tools
    assert "dream_of_consciousness" not in sp_tools
    assert "SCRATCHPAD MODE:" in (captured[-1]["prompt"] or "")

    # 4) Scratchpad chat on O1 (provider_tools=None): clean degradation, no guidance telling O1 to call a missing tool.
    with sqlite3.connect(env.path) as conn:
        conn.execute("UPDATE CONVERSATIONS SET llm_id = 9 WHERE id = ?", (scratchpad_id,))
    r4 = await env.client.post(
        f"/api/conversations/{scratchpad_id}/messages",
        data={"text_plain": "O1 q", "expected_llm_id": "9"},
    )
    assert r4.status_code == 200, r4.text
    assert captured[-1]["machine"] == "O1"
    assert captured[-1]["tool_names"] is None
    assert "SCRATCHPAD MODE:" not in (captured[-1]["prompt"] or "")


# ---------------------------------------------------------------------------
# 4.2: End-to-end ToolLoop (multi-round search -> thread detail -> final reply + cap)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_end_to_end_tool_loop_multi_round_and_round_cap(env, monkeypatch):
    scratchpad_id, _ = await scratchpad_service.ensure_scratchpad_conversation(FakeUser(1, "alice"))
    with sqlite3.connect(env.path) as conn:
        # Enable Perplexity web search to verify continuation tool coexistence.
        conn.execute(
            "UPDATE USER_DETAILS SET web_search_enabled = 1, web_search_mode = 'perplexity' WHERE user_id = 1"
        )
        t_redis = _seed_thread(conn, scratchpad_id, 1, "2026-03-01 09:00:00", "2026-03-01 09:05:00", "Redis notes")
        _seed_message(conn, scratchpad_id, 1, t_redis, "user", "What Redis port should I use?", "2026-03-01 09:00:00")
        _seed_message(conn, scratchpad_id, 1, t_redis, "bot", "Configure Redis on port 6388.", "2026-03-01 09:05:00")

    round_log: list[dict] = []

    async def scripted_gpt_api(
        messages, model, temperature, max_tokens, prompt, conversation_id, current_user, request,
        user_message=None, input_token_fallback=None, prompt_id=None, llm_id=None,
        save_to_db=True, billing_reservation_id=None, **kwargs,
    ):
        call_idx = len(round_log)
        offered_names = [
            t.get("name") or t.get("function", {}).get("name")
            for t in (kwargs.get("tools") or [])
            if t.get("name") or t.get("function", {}).get("name")
        ]
        # Extract any tool output injected into api_messages on continuation rounds.
        tool_outputs = [
            m.get("output")
            for m in messages
            if isinstance(m, dict) and m.get("type") == "function_call_output"
        ]
        round_log.append({"call_idx": call_idx, "offered": offered_names, "tool_outputs": tool_outputs})

        if call_idx == 0:
            # Round 1: search by keyword.
            yield f"data: {orjson.dumps({'tool_call': {'id': 'call_sp_1', 'name': 'search_scratchpad_history', 'arguments': {'query': 'Redis'}, 'input_tokens': 20, 'output_tokens': 10}, 'pre_tool_content': ''}).decode()}\n\n"
            return
        if call_idx == 1:
            # Round 2: inspect returned thread_id in full.
            parsed_out = orjson.loads(tool_outputs[-1])
            found_tid = parsed_out["threads"][0]["thread_id"]
            yield f"data: {orjson.dumps({'tool_call': {'id': 'call_sp_2', 'name': 'search_scratchpad_history', 'arguments': {'thread_id': found_tid}, 'input_tokens': 30, 'output_tokens': 10}, 'pre_tool_content': ''}).decode()}\n\n"
            return
        # Round 3: produce final answer grounded in full thread messages.
        parsed_detail = orjson.loads(tool_outputs[-1])
        assert any("6388" in m["text"] for m in parsed_detail["messages"])
        final_text = "You previously configured Redis on port 6388."
        yield f"data: {orjson.dumps({'content': final_text}).decode()}\n\n"
        if save_to_db:
            uid, bid = await persistence_messages.save_content_to_db(
                final_text, 40, 15, 55, conversation_id, current_user.id, model,
                user_message=user_message, prompt_id=prompt_id, llm_id=llm_id,
                billing_reservation_id=billing_reservation_id,
            )
            yield f"data: {orjson.dumps(persistence_messages.persistence_result_payload(uid, bid)).decode()}\n\n"

    monkeypatch.setattr(runtime_messages, "call_gpt_responses_api", scripted_gpt_api)
    monkeypatch.setattr(runtime_execution, "call_gpt_responses_api", scripted_gpt_api)

    resp = await env.client.post(
        f"/api/conversations/{scratchpad_id}/messages",
        data={"text_plain": "What Redis port did you suggest earlier?", "expected_llm_id": "8"},
    )
    assert resp.status_code == 200, resp.text
    events = _parse_sse_events(resp.text)
    assert len(round_log) == 3

    # Round 1 had full scratchpad catalog; continuation rounds kept ONLY search_scratchpad_history + query_perplexity.
    assert "generateImage" in round_log[0]["offered"]
    assert set(round_log[1]["offered"]) == {"search_scratchpad_history", "query_perplexity"}
    assert set(round_log[2]["offered"]) == {"search_scratchpad_history", "query_perplexity"}

    # Final SSE carries thread_id + thread metadata for the NEW thread (leaving t_redis untouched).
    persisted_evt = next(e for e in events if "message_ids" in e)
    new_tid = persisted_evt["thread_id"]
    assert new_tid != t_redis
    assert persisted_evt["thread"]["id"] == new_tid
    with sqlite3.connect(env.path) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM MESSAGES WHERE conversation_id = ? AND thread_id = ?",
            (scratchpad_id, new_tid),
        ).fetchone() == (2,)
        assert conn.execute(
            "SELECT COUNT(*) FROM MESSAGES WHERE conversation_id = ? AND thread_id = ?",
            (scratchpad_id, t_redis),
        ).fetchone() == (2,)

    # Verify MAX_SCRATCHPAD_SEARCH_ROUNDS (3) cap strips tools after 3 tool calls.
    cap_log: list[dict] = []

    async def cap_gpt_api(
        messages, model, temperature, max_tokens, prompt, conversation_id, current_user, request,
        user_message=None, input_token_fallback=None, prompt_id=None, llm_id=None,
        save_to_db=True, billing_reservation_id=None, **kwargs,
    ):
        idx = len(cap_log)
        cap_log.append({"idx": idx, "tools": kwargs.get("tools")})
        if idx < 3:
            # 3 distinct calls hit MAX_SCRATCHPAD_SEARCH_ROUNDS == 3.
            yield f"data: {orjson.dumps({'tool_call': {'id': f'call_cap_{idx}', 'name': 'search_scratchpad_history', 'arguments': {'query': f'Redis_{idx}'}, 'input_tokens': 15, 'output_tokens': 8}, 'pre_tool_content': ''}).decode()}\n\n"
            return
        # 4th call (after 3 tool rounds) MUST have no tools offered.
        assert kwargs.get("tools") is None
        yield f"data: {orjson.dumps({'content': 'Done after cap'}).decode()}\n\n"
        if save_to_db:
            uid, bid = await persistence_messages.save_content_to_db(
                "Done after cap", 20, 10, 30, conversation_id, current_user.id, model,
                user_message=user_message, prompt_id=prompt_id, llm_id=llm_id,
                billing_reservation_id=billing_reservation_id,
            )
            yield f"data: {orjson.dumps(persistence_messages.persistence_result_payload(uid, bid)).decode()}\n\n"

    monkeypatch.setattr(runtime_messages, "call_gpt_responses_api", cap_gpt_api)
    monkeypatch.setattr(runtime_execution, "call_gpt_responses_api", cap_gpt_api)

    resp_cap = await env.client.post(
        f"/api/conversations/{scratchpad_id}/messages",
        data={"text_plain": "Keep searching", "expected_llm_id": "8"},
    )
    assert resp_cap.status_code == 200, resp_cap.text
    assert len(cap_log) == 4
    assert cap_log[3]["tools"] is None


@pytest.mark.asyncio
async def test_search_uses_per_user_thread_number_not_global_id(env):
    """search_scratchpad_history exposes and resolves per-user thread_number without global ID collisions."""
    alice_sp, _ = await scratchpad_service.ensure_scratchpad_conversation(FakeUser(1, "alice"))
    bob_sp, _ = await scratchpad_service.ensure_scratchpad_conversation(FakeUser(2, "bob"))

    with sqlite3.connect(env.path) as conn:
        # Alice creates threads with global ids 1 and 2 (thread_number 1 and 2).
        conn.execute(
            "INSERT INTO SCRATCHPAD_THREADS (id, conversation_id, user_id, title_preview, thread_number) "
            "VALUES (1, ?, 1, 'Alice 1', 1), (2, ?, 1, 'Alice 2', 2)",
            (alice_sp, alice_sp),
        )
        # Bob's #1 has global id 3 and Bob's #2 has global id 4; Bob's #3 has global id 5.
        # Notice Bob's #1 global id (3) collides with Bob's #3 thread_number (3)!
        conn.execute(
            "INSERT INTO SCRATCHPAD_THREADS (id, conversation_id, user_id, title_preview, created_at, last_activity, thread_number) "
            "VALUES "
            "(3, ?, 2, 'Bob alpha', '2026-03-01 08:00:00', '2026-03-01 08:05:00', 1), "
            "(4, ?, 2, 'Bob beta',  '2026-03-01 09:00:00', '2026-03-01 09:05:00', 2), "
            "(5, ?, 2, 'Bob gamma', '2026-03-01 10:00:00', '2026-03-01 10:05:00', 3)",
            (bob_sp, bob_sp, bob_sp),
        )
        _seed_message(conn, bob_sp, 2, 3, "user", "Bob thread one phoenix_token", "2026-03-01 08:00:00")
        _seed_message(conn, bob_sp, 2, 4, "user", "Bob thread two details", "2026-03-01 09:00:00")
        _seed_message(conn, bob_sp, 2, 5, "user", "Bob thread three details", "2026-03-01 10:00:00")

    async with env.connect(readonly=True) as conn:
        # Recent & search expose per-user thread_number (1, 2, 3), never global ids (3, 4, 5).
        recent = await lookup_scratchpad_history(conn, user_id=2, conversation_id=bob_sp, current_thread_id=4, limit=5)
        assert [t["thread_id"] for t in recent["threads"]] == [3, 1]

        found = await lookup_scratchpad_history(
            conn, user_id=2, conversation_id=bob_sp, current_thread_id=4, query="phoenix_token"
        )
        assert [t["thread_id"] for t in found["threads"]] == [1]

        # Passing thread_id=1 resolves Bob's #1 (global id 3) and loads its MESSAGES.
        t1 = await lookup_scratchpad_history(conn, user_id=2, conversation_id=bob_sp, current_thread_id=4, thread_id=1)
        assert t1["ok"] is True
        assert t1["thread_id"] == 1
        assert any("phoenix_token" in m["text"] for m in t1["messages"])

        # Passing thread_id=3 resolves Bob's #3 (global id 5), NOT Bob's #1 (whose global id is 3)!
        t3 = await lookup_scratchpad_history(conn, user_id=2, conversation_id=bob_sp, current_thread_id=4, thread_id=3)
        assert t3["ok"] is True
        assert t3["thread_id"] == 3
        assert any("thread three" in m["text"] for m in t3["messages"])
        assert not any("phoenix_token" in m["text"] for m in t3["messages"])

        # Passing current thread's user-visible number (2 -> global id 4) detects already_in_context.
        t2 = await lookup_scratchpad_history(conn, user_id=2, conversation_id=bob_sp, current_thread_id=4, thread_id=2)
        assert t2["ok"] is True
        assert t2["already_in_context"] is True
        assert t2["thread_id"] == 2

        # Global id 5 does not match when thread_number is 1..3.
        t5 = await lookup_scratchpad_history(conn, user_id=2, conversation_id=bob_sp, current_thread_id=4, thread_id=5)
        assert t5 == {"ok": False, "mode": "thread", "error": "thread_not_found"}
