"""Local history selection, time privacy, and final provider payloads."""

import json
import sqlite3
from datetime import datetime, timezone
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import aiosqlite
import httpx
import pytest
from fastapi import FastAPI

import file_storage
from ai_runtime import messages
from ai_runtime.context import history
from ai_runtime.multi_ai import service as multi
from auth import get_current_user
from memory import config, routes
from tests.test_annotations_backend import FakeUser, _create_conversation, env
from tests.test_scratchpad_phase2 import _install_fake_gpt_provider


@pytest.mark.asyncio
async def test_history_reads_one_bounded_suffix_from_old_chat(tmp_path):
    async with aiosqlite.connect(tmp_path / "history.db") as db:
        await db.executescript("""
            CREATE TABLE MESSAGES(id INTEGER PRIMARY KEY, conversation_id, type, message, date);
            CREATE INDEX idx_messages_conv_id_id ON MESSAGES(conversation_id, id DESC);
        """)
        await db.executemany(
            "INSERT INTO MESSAGES VALUES (?, 1, 'user', 'hi', '2020-01-01')",
            [(i,) for i in range(1, 2001)],
        )
        await db.execute("INSERT INTO MESSAGES VALUES (2001, 1, 'bot', '   ', '2020-01-01')")
        await db.execute("INSERT INTO MESSAGES VALUES (2002, 2, 'user', 'other', '2020-01-01')")
        queries = []
        await db.set_trace_callback(queries.append)
        assert await history.read_chat_history(db, 1, max_tokens=0, annotations_available=False) == []
        assert not queries
        result = await history.read_chat_history(db, 1, max_tokens=330, annotations_available=False)
        assert [item["id"] for item in result] == list(range(1935, 2001))
        assert len(queries) == 1
        assert await history.read_chat_history(db, 1, max_tokens=None, annotations_available=False) == []


def test_day_and_two_hour_boundaries_keep_middle_times_private():
    times = ["08:00", "08:07", "08:15", "10:14", "12:14", "12:16"]
    rows = [{"type": "user", "message": str(i), "date": f"2025-12-31 {t}"} for i, t in enumerate(times)]
    now = datetime(2026, 1, 1, 0, 16, tzinfo=timezone.utc)
    kwargs = {"now": now, "time_zone": ZoneInfo("UTC")}
    result = history.trim_context_messages_by_token_budget(rows, max_context_tokens=500, **kwargs)
    assert [item["message"] for item in result] == [
        "[2025-12-31 08:00]\n0", "1", "2", "[10:14]\n3", "[12:14]\n4",
        "[12:16 | 12h 0m before current turn]\n5",
    ]
    trimmed = history.trim_context_messages_by_token_budget(rows, max_context_tokens=32, **kwargs)
    assert trimmed and trimmed[0]["message"].startswith("[2025-12-31 ")
    assert sum(map(history.estimate_context_message_tokens, trimmed)) <= 32
    assert rows[0]["message"] == "0"
    disabled = history.trim_context_messages_by_token_budget(rows, max_context_tokens=500)
    assert all(item == {"message": str(i), "type": "user"} for i, item in enumerate(disabled))


@pytest.mark.parametrize("before,after,expected", [
    ("2026-03-08 06:55", "2026-03-08 08:55", "2026-03-08 01:55 | 2h 0m"),
    ("2026-11-01 05:30", "2026-11-01 07:30", "2026-11-01 01:30 | 2h 0m"),
    ("2026-01-01 04:55", "2026-01-01 05:05", "2025-12-31 23:55 | 0h 10m"),
])
def test_elapsed_time_uses_utc_and_calendar_uses_profile_zone(before, after, expected):
    rows = [{"type": "user", "message": [{"type": "text", "text": "hi"}], "date": before}]
    result = history.trim_context_messages_by_token_budget(
        rows, max_context_tokens=200, time_zone=ZoneInfo("America/New_York"),
        now=datetime.fromisoformat(after).replace(tzinfo=timezone.utc),
    )
    assert result[0]["message"][0]["text"] == f"[{expected} before current turn]"
    assert result[0]["message"][1:] == rows[0]["message"]


def test_late_reply_does_not_hide_the_users_midnight_boundary():
    rows = [
        {"type": "user", "message": "Published", "date": "2025-12-31 23:59"},
        {"type": "bot", "message": "OK", "date": "2026-01-01 00:01"},
    ]
    result = history.trim_context_messages_by_token_budget(
        rows, max_context_tokens=100, time_zone=ZoneInfo("UTC"),
        now=datetime(2026, 1, 1, 0, 5, tzinfo=timezone.utc),
    )
    assert result[0]["message"] == "[2025-12-31 23:59 | 0h 6m before current turn]\nPublished"
    rows[0]["date"] = "2026-01-01 10:00"
    rows[1]["date"] = "2026-01-01 10:15"
    result = history.trim_context_messages_by_token_budget(
        rows, max_context_tokens=100, time_zone=ZoneInfo("UTC"),
        now=datetime(2026, 1, 1, 12, 5, tzinfo=timezone.utc),
    )
    assert "before current turn" not in result[0]["message"]


@pytest.mark.asyncio
async def test_user_limit_and_toggle_are_enforced_on_warm_and_cold_turns(env, monkeypatch):
    cid = _create_conversation(env.path, chat_name="History")
    with sqlite3.connect(env.path) as db:
        db.execute("UPDATE USERS SET timezone_name='America/New_York' WHERE id=1")
        db.execute("INSERT INTO USERS(id,username,role_id) VALUES(2,'other',3)")
        db.execute("""INSERT INTO MESSAGES(conversation_id,user_id,type,message,date)
                    VALUES(?,1,'user','Earlier question','2021-01-02 03:00:00')""", (cid,))
    captured = []
    _install_fake_gpt_provider(monkeypatch, captured)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_current_user] = lambda: env.users["current"]
    settings = "/api/user/chat-time-context"
    admin = "/admin/memory/no-memory-context"
    path = f"/api/conversations/{cid}"

    async def send():
        n = len(captured)
        response = await env.client.post(path + "/messages", data={"text_plain": "New question", "expected_llm_id": "8"})
        assert len(captured) == n + 1, response.text
        return captured[-1]

    class Admin(FakeUser):
        @property
        def is_admin(self):
            return AsyncMock(return_value=True)()

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post(admin, json={"max_tokens": 0})).status_code == 403
        assert (await client.put(settings, json={"enabled": "false"})).status_code == 422
        first = await send()
        assert "[2021-01-01 22:00" in str(first["api_messages"])
        assert "Chat time labels" in first["prompt_text"]
        warm = await env.client.post(path + "/warmup", json={"activity": "typing"})
        assert warm.json()["context_count"] == 3
        assert (await client.put(settings, json={"enabled": False, "user_id": 2})).status_code == 200
        with monkeypatch.context() as scoped:
            scoped.setattr(messages, "read_chat_history", AsyncMock(side_effect=AssertionError("cache miss")))
            second = await send()
        assert "Earlier question" in str(second["api_messages"]) and "2021-" not in str(second)
        assert "Chat time labels" not in second["prompt_text"]
        with sqlite3.connect(env.path) as db:
            assert db.execute("SELECT chat_time_context_enabled FROM USERS WHERE id=2").fetchone() == (1,)
            assert db.execute("SELECT COUNT(*) FROM MESSAGES WHERE message LIKE '%2021-%'").fetchone() == (0,)

        await env.client.post(path + "/warmup", json={"activity": "typing"})
        app.dependency_overrides[get_current_user] = lambda: Admin(2, "admin")
        rules = [{"type": "user", "id": 1, "max_tokens": 0}, {"type": "prompt", "id": 10, "max_tokens": 900}]
        saved = await client.post(admin, json={"max_tokens": 500, "exceptions": rules})
        assert saved.status_code == 200, saved.text
        third = await send()
        assert len(third["api_messages"]) == 1 and "New question" in str(third["api_messages"])
        assert await config.resolve_no_memory_context_max_tokens(user_id=2, prompt_id=10) == (900, "prompt")


@pytest.mark.asyncio
async def test_multi_ai_reads_once_and_splits_before_pricing(env, monkeypatch):
    cid = _create_conversation(env.path, chat_name="Compare")
    with sqlite3.connect(env.path) as db:
        db.execute("""INSERT INTO MESSAGES(conversation_id,user_id,type,message,date)
                    VALUES(?,1,'user','Older question','2020-03-01 08:00:00')""", (cid,))
    await config.save_no_memory_context_config({"max_tokens": 200, "exceptions": [
        {"type": "llm", "id": 8, "max_tokens": 0}, {"type": "user", "id": 1, "max_tokens": 150},
    ]})
    reader = AsyncMock(wraps=history.read_chat_history)
    monkeypatch.setattr(multi, "read_chat_history", reader)
    captured = {}

    async def run(queue, llm_id, llm_info, **kwargs):
        captured[llm_id] = kwargs
        await queue.put({"type": "done", "llm_id": llm_id, "model": llm_info["model"],
                         "content": "ok", "input_tokens": 5, "output_tokens": 1, "billable_usage": False})

    monkeypatch.setattr(multi, "_run_single_ai", run)
    monkeypatch.setattr(multi, "openai_key", "test-key", raising=False)
    response = await env.client.post(f"/api/conversations/{cid}/messages", data={
        "text_plain": "Continue", "multi_ai_models": json.dumps([8, 9]),
    })
    assert set(captured) == {8, 9}, response.text
    assert reader.await_count == 1
    assert captured[8]["context_messages"] == []
    assert "Chat time labels" not in captured[8]["system_prompt"]
    assert "Chat time labels" in captured[9]["system_prompt"]
    assert "Older question" in str(captured[9]["context_messages"])
    assert captured[8]["input_token_fallback"] < captured[9]["input_token_fallback"]


@pytest.mark.asyncio
async def test_text_file_limit_counts_distinct_contents_before_calling_model(env, monkeypatch):
    monkeypatch.setattr(file_storage, "FILE_BLOB_ROOT", env.tmp_path / "blobs")
    cid = _create_conversation(env.path, chat_name="Text file limit")
    captured = []
    _install_fake_gpt_provider(monkeypatch, captured)
    env.users["current"].ui_language = "es"

    async def send(letters):
        return await env.client.post(
            f"/api/conversations/{cid}/messages",
            data={"text_plain": "Compare these texts", "expected_llm_id": "8"},
            files=[("file", (f"part-{i}.txt", f"CHAPTER_{letter}".encode(), "text/plain"))
                   for i, letter in enumerate(letters)],
        )

    rejected = await send("ABCDEFGHIJK")
    assert rejected.status_code == 400
    assert rejected.json()["error_code"] == "text_file_limit"
    assert "10" in rejected.json()["message"]
    assert not captured

    accepted = await send("ABCDEFGHIJA")
    assert accepted.status_code == 200, accepted.text
    assert len(captured) == 1
    payload = str(captured[0]["api_messages"])
    assert all(payload.count(f"CHAPTER_{letter}") == 1 for letter in "ABCDEFGHIJ")


@pytest.mark.asyncio
async def test_repeated_uploads_keep_distinct_messages_and_one_copy_in_context(env, monkeypatch):
    monkeypatch.setattr(file_storage, "FILE_BLOB_ROOT", env.tmp_path / "blobs")
    cid = _create_conversation(env.path, chat_name="Repeated attachments")
    path = f"/api/conversations/{cid}"
    captured = []
    _install_fake_gpt_provider(monkeypatch, captured)
    text = "UNIQUE_CHAPTER\n" + "x" * 5_000
    name = "pasted-text.txt"

    async def send(question, refs=(), files=None):
        before = len(captured)
        response = await env.client.post(path + "/messages", data={
            "text_plain": question, "expected_llm_id": "8", "attachment_refs": json.dumps(refs),
        }, files=files)
        assert len(captured) == before + 1, response.text
        payload = str(captured[-1]["api_messages"])
        assert payload.count("UNIQUE_CHAPTER") == 1
        return payload

    async def upload(filename, content=text):
        pending = await file_storage.create_pending_text_attachment(
            user_id=1, conversation_id=cid, text_content=content, filename=filename,
        )
        return pending.public_id

    first = await upload(name)
    await send("First question", [first])
    await env.client.post(path + "/warmup", json={"activity": "typing"})
    second = await upload("renamed.txt")
    assert second != first
    repeated = await send("Second question", [second])
    assert "First question" in repeated and "Second question" in repeated
    assert "renamed.txt" in repeated
    with sqlite3.connect(env.path) as db:
        assert db.execute("SELECT count(*) FROM FILE_BLOBS").fetchone() == (1,)
        active = db.execute("""SELECT a.public_id, m.message FROM FILE_ATTACHMENTS a
                               JOIN MESSAGES m ON m.id=a.message_id
                               WHERE a.status='active' ORDER BY m.id""").fetchall()
        assert [r[0] for r in active] == [first, second]
        assert all(ref in saved and "UNIQUE_CHAPTER" not in saved for ref, saved in active)
    followup = await send("Follow-up")
    assert "First question" in followup and "Second question" in followup
    updated = text.replace("UNIQUE_CHAPTER", "EDITED_CHAPTER")
    another = await send("Compare", [await upload(name, updated), await upload(name, updated)])
    assert another.count("EDITED_CHAPTER") == 1
    await send("Direct upload", files={"file": (name, text.encode(), "text/plain")})


@pytest.mark.asyncio
async def test_attachments_consume_history_space_before_older_files_are_read(monkeypatch):
    def row(kind):
        return {"type": "user", "message": [{"type": kind}]}

    read = AsyncMock(return_value="x" * 4_000)
    monkeypatch.setattr(history, "text_file_block_to_text_for_context", read)
    rows = [row("text_file"), row("text_file"), {"type": "bot", "message": "Recent"}]
    assert await history.expand_history_text_files(rows, None, 1, 500) == rows[-1:]
    assert read.await_count == 1
    assert not history.trim_context_messages_by_token_budget([row("image_url")], max_context_tokens=500)
    assert not await history.apply_no_memory_context_budget(
        rows[-1:], llm_id=1, prompt_id=1, full_prompt="", current_message=row("image_url")["message"],
        current_tokens=0, machine="GPT", model_info={"max_input_tokens": 500}, history_limit=500,
    )


@pytest.mark.asyncio
async def test_deferred_pdf_route_still_checks_paid_prompt_minimum(env, monkeypatch):
    cid = _create_conversation(env.path, chat_name="Creator minimum")
    pdf = [{"type": "document_url", "document_url": {"url": "/file.pdf", "pages": 1}}]
    with sqlite3.connect(env.path) as db:
        db.execute("UPDATE PROMPTS SET is_paid=1 WHERE id=10")
        db.execute("""INSERT INTO MESSAGES(conversation_id,user_id,type,message,date)
                    VALUES(?,1,'user',?,'2020-03-01 08:00:00')""", (cid, json.dumps(pdf)))
    monkeypatch.setattr(messages, "get_user_billing_availability", AsyncMock(return_value={"available": 0.05}))
    monkeypatch.setattr("common.resolve_api_key_for_provider", lambda *args: ("test-key", False))
    monkeypatch.setattr(messages, "hydrate_pdf_for_context", AsyncMock(return_value={"type": "text", "text": "PDF"}))
    captured = []
    _install_fake_gpt_provider(monkeypatch, captured)
    monkeypatch.setattr(messages, "call_openrouter_api", messages.call_gpt_responses_api)
    response = await env.client.post(f"/api/conversations/{cid}/messages", data={
        "text_plain": "Continue", "expected_llm_id": "8",
    })
    assert not captured and "Insufficient balance for creator markup" in response.text, response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("disabled,retained", [(False, True), (True, True), (False, False)])
async def test_pdf_redirect_honors_search_policy(env, monkeypatch, disabled, retained):
    cid = _create_conversation(env.path, chat_name="PDF search")
    pdf = [{"type": "document_url", "document_url": {"url": "/file.pdf", "pages": 1}}]
    with sqlite3.connect(env.path) as db:
        db.execute("UPDATE USER_DETAILS SET web_search_mode='native', web_search_enabled=?", (disabled,))
        db.execute("UPDATE PROMPTS SET disable_web_search=?, force_web_search=? WHERE id=10", (disabled, not disabled))
        db.execute("""INSERT INTO MESSAGES(conversation_id,user_id,type,message,date)
                    VALUES(?,1,'user',?,'2020-03-01 08:00:00')""", (cid, json.dumps(pdf)))
    seen = []
    if not retained:
        await config.save_no_memory_context_config({"max_tokens": 500})
    _install_fake_gpt_provider(monkeypatch, [])
    provider = messages.call_gpt_responses_api

    async def capture(**kwargs):
        seen.extend(tool.get("function", {}).get("name", tool["type"]) for tool in kwargs.get("tools", []))
        async for event in provider(**kwargs):
            yield event

    monkeypatch.setattr(messages, "openrouter_key", "test-key")
    monkeypatch.setattr(messages, "hydrate_pdf_for_context", AsyncMock(return_value={"type": "text", "text": "PDF"}))
    monkeypatch.setattr(messages, "call_openrouter_api" if retained else "call_gpt_responses_api", capture)
    response = await env.client.post(f"/api/conversations/{cid}/messages", data={
        "text_plain": "Compare with recent news", "expected_llm_id": "8",
    })
    assert seen, response.text
    assert ("query_perplexity" in seen) == (retained and not disabled)
    assert ("web_search" in seen) == (not retained and not disabled)
