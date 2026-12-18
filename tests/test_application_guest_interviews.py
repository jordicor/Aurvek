"""Guest voice sync over the private backend transport and a disposable native database."""
import asyncio
from functools import partial
import json
import secrets
import sqlite3
from types import SimpleNamespace

from fastapi import FastAPI
import httpx
import pytest

from integrations.applications.accounts import AccountPolicy, ApplicationAccountService
from integrations.embed.store import _one
from tests.test_application_accounts import accounts, linked
from tests.test_embed_identity import pilot


SYNC = "/api/applications/v1/guest-interviews/sync"
AUTH = ("katari", "client-secret-" + "a" * 40)
PROJECT = "guest-" + "1" * 64


@pytest.fixture(autouse=True)
def isolated_keys(monkeypatch):
    monkeypatch.setenv("PEPPER", secrets.token_hex(32))
    monkeypatch.setenv("APP_SECRET_KEY", secrets.token_hex(32))


async def guest_app(accounts, monkeypatch) -> FastAPI:
    """Use both real routers with the native account service bound to the fixture's SQLite store."""
    from integrations.applications import api
    from integrations.embed import api as embed_api, identity

    with sqlite3.connect(accounts.path) as db:
        db.executescript("""
            ALTER TABLE CONVERSATIONS ADD COLUMN locked INTEGER DEFAULT 0;
            ALTER TABLE CONVERSATIONS ADD COLUMN last_activity TEXT;
            ALTER TABLE CONVERSATIONS ADD COLUMN is_incognito INTEGER DEFAULT 0;
            CREATE TABLE MESSAGES(id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL, message TEXT NOT NULL, type TEXT CHECK(type IN ('user','bot')),
                date TIMESTAMP DEFAULT CURRENT_TIMESTAMP, input_tokens_used INTEGER DEFAULT 0,
                output_tokens_used INTEGER DEFAULT 0);
            CREATE TABLE MESSAGE_INPUT_PROVENANCE(message_id INTEGER PRIMARY KEY REFERENCES MESSAGES(id)
                ON DELETE CASCADE, origin TEXT NOT NULL, perception TEXT NOT NULL);
        """)

    # The base fixture's in-memory user list predates the freshly provisioned guest.
    async def load_user(user_id):
        async with accounts.connect(readonly=True) as db:
            row = await _one(db, "SELECT id,session_version,is_enabled FROM USERS WHERE id=?", (user_id,))
            return SimpleNamespace(**row) if row else None

    monkeypatch.setattr(accounts.store, "_user_loader", load_user)
    monkeypatch.setattr(identity, "_store", accounts.store)
    monkeypatch.setattr(api, "account_service", partial(ApplicationAccountService, accounts.store))
    caps = {"text": True, "guest_interviews": True}
    await accounts.store.register_app(accounts.configs["katari"].model_copy(update={"capabilities": caps}))
    await accounts.accounts.configure_policy("katari", AccountPolicy(
        allow_provision=True, allow_link=True, admit_new_accounts=True, assistant_ids=["default"], capabilities=caps))
    app = FastAPI()
    app.include_router(embed_api.router)
    app.include_router(api.router)
    return app


async def open_guest(client, project=PROJECT, *, provision=True):
    account = {"external_user_id": project}
    if provision:
        (await client.post("/api/applications/v1/accounts/provision",
                           json={**account, "operation_id": "create-" + project})).raise_for_status()
    session = (await client.post("/api/applications/v1/accounts/session", json=account)).raise_for_status().json()
    scope = {"delegated_credential": session["delegated_credential"], "external_project_id": project}
    interview = await client.post("/api/embed/v1/ensure-interview", json={
        **scope, "brief": {"revision": 1, "language": "es"}, "idempotency_key": "open-" + project})
    return {**scope, "conversation_id": int(interview.raise_for_status().json()["conversation_id"]),
            "session_ref": "a" * 64, "turns": []}


@pytest.mark.asyncio
async def test_guest_sessions_resume_from_native_messages_without_rewriting_or_rebilling(accounts, monkeypatch):
    app = await guest_app(accounts, monkeypatch)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://aurvek.example",
                                auth=AUTH) as client:
        body = await open_guest(client)

        async def sync(**changes):
            return (await client.post(SYNC, json={**body, **changes})).raise_for_status().json()

        assert await sync() == {"contract_version": "aurvek_applications.v1",
            "conversation_id": body["conversation_id"], "saved": 0, "history": [], "session_turns": []}
        turns = [{"role": "agent", "content": "Opening"}, {"role": "user", "content": "Long answer. " * 12000}]
        first, retry = await asyncio.gather(sync(turns=turns), sync(turns=turns))
        assert first == retry and first["saved"] == 2 and "history" not in first
        assert (await sync(turns=turns[:1]))["saved"] == 2
        conflict = await client.post(SYNC, json={**body, "turns": [turns[1]]})
        assert conflict.status_code == 409
        other = "b" * 64
        assert (await sync(session_ref=other, turns=turns[:1]))["saved"] == 1
        assert (await sync(turns=turns + turns[:1]))["saved"] == 3
        (await client.post("/api/embed/v1/end-app-session",
                           json={"delegated_credential": body["delegated_credential"]})).raise_for_status()
        assert (await client.post(SYNC, json=body)).status_code == 401
        body = await open_guest(client)
        restored = await sync()
        assert restored["history"] == turns + turns[:1] * 2
        assert restored["session_turns"] == turns + turns[:1]
        assert (await sync(session_ref=other))["session_turns"] == turns[:1]
        with sqlite3.connect(accounts.path) as db:
            assert db.execute("SELECT type FROM MESSAGES ORDER BY id").fetchall() == [
                ("bot",), ("user",), ("bot",), ("bot",)]
            assert db.execute("SELECT origin,perception FROM MESSAGE_INPUT_PROVENANCE").fetchone() == (
                "web.live_voice", "transcript_only")
            assert db.execute("SELECT balance FROM USER_DETAILS").fetchall() == [(0.0,)]
            assert [json.loads(row[0]) for row in db.execute(
                "SELECT result_json FROM APPLICATION_OPERATIONS ORDER BY operation_id")] == [[1, 2, 4], [3]]
            db.execute("DELETE FROM MESSAGES WHERE id=2")
        assert (await client.post(SYNC, json={**body, "turns": turns})).status_code == 409


@pytest.mark.asyncio
async def test_guest_sync_rejects_foreign_or_linked_chats_and_requires_operator_grant(accounts, monkeypatch):
    app = await guest_app(accounts, monkeypatch)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://aurvek.example",
                                auth=AUTH) as client:
        body = await open_guest(client)
        assert (await client.post(SYNC, json=body, auth=None)).status_code == 401
        foreign = await open_guest(client, "guest-" + "2" * 64)
        for key in ("conversation_id", "external_project_id", "delegated_credential"):
            assert (await client.post(SYNC, json={**body, key: foreign[key]})).status_code == 404
        with sqlite3.connect(accounts.path) as db:
            db.execute("UPDATE CONVERSATIONS SET is_incognito=1 WHERE id=?", (foreign["conversation_id"],))
        assert (await client.post(SYNC, json=foreign)).status_code == 404
        project = "guest-" + "3" * 64
        await linked(accounts, external=project)
        owner = await open_guest(client, project, provision=False)
        assert (await client.post(SYNC, json=owner)).status_code == 404
        assert (await client.post("/api/applications/v1/accounts/session",
                                  json={"external_user_id": "x" * 32769})).status_code == 413
        await accounts.accounts.configure_policy("katari", AccountPolicy(
            allow_provision=True, admit_new_accounts=True, assistant_ids=["default"], capabilities={"text": True}))
        body = await open_guest(client, provision=False)
        assert (await client.post(SYNC, json=body)).status_code == 403
