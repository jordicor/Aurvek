"""Phase 5 of the scratchpad chat: SSR/template gating, search/bookmarks metadata, CSS, and 7-locale parity."""

from __future__ import annotations

import json
import re
import sqlite3
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite
import httpx
import jinja2
import pytest
import pytest_asyncio
from fastapi import FastAPI

import database
from auth import get_current_user
from chat.registration import router as chat_router
from chat.services import privacy
from chat.services import scratchpad as scratchpad_service
from chat.services.search import build_fts_query, execute_search
from i18n import Translator


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCHEMA_SQL = (PROJECT_ROOT / "aurvek_schema.sql").read_text(encoding="utf-8")
LOCALES = ("en", "es", "de", "fr", "it", "ja", "pt")
_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z0-9_]+)\}")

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
    def __init__(self, user_id: int, username: str, *, ui_language: str = "es"):
        self.id = user_id
        self.username = username
        self.ui_language = ui_language
        self.embed_principal = None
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


def _render_chat_template(*, presentation: str = "native", admin_view: bool = False, locale: str = "es") -> str:
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(PROJECT_ROOT / "templates")),
        autoescape=True,
    )
    translator = Translator(locale)

    def _get_static_url(path: str) -> str:
        return path

    def _get_static_theme_hashes() -> dict:
        return {}

    env.globals.update(
        t=translator.t,
        get_static_url=_get_static_url,
        get_static_theme_hashes=_get_static_theme_hashes,
        i18n_payload=lambda domains: {},
    )
    template = env.get_template("chat/chat.html")
    ctx = {
        "presentation": presentation,
        "admin_view": admin_view,
        "ui_language": locale,
        "embed_theme": "default",
        "embed_theme_css_url": None,
        "embed_config": {
            "controls": {"export_pdf": False, "export_mp3": False},
            "capabilities": {"memory": False},
        },
        "telephony_csrf_token": "test-csrf",
        "readonly_mode": False,
        "marketplace": {"discovery_enabled": False},
        "is_admin": False,
        "is_user": True,
        "prompts": [],
        "current_prompt_id": None,
        "llm_models": [],
        "new_chat_model_type": None,
        "user_balance": 10.0,
        "user_profile_picture": "",
        "username": "alice",
        "can_send_messages": True,
        "can_send_files": True,
        "start_date_iso": "2026-03-01T00:00:00Z",
        "conversation_id": None,
        "have_vision": False,
        "max_api_image_size_mb": 10,
        "max_chat_image_dimension": 2048,
        "attachment_upload_chunk_size_bytes": 1048576,
        "max_text_files_per_message": 10,
        "user_id": 1,
        "bot_profile_picture": "",
        "bot_profile_picture_128": "",
        "bot_profile_picture_fullsize": "",
        "prompt_description": "",
        "api_key_mode": "system_only",
        "requires_own_keys": False,
        "has_own_keys": False,
        "chat_folders": [],
        "initial_conversations": [{"chat_name": "Embedded App"}],
        "web_search_enabled": False,
    }
    return template.render(**ctx)


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    path = tmp_path / "scratchpad_phase5.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(SCHEMA_SQL)
        conn.executescript(_FTS_SQL)
        conn.executescript(
            """
            INSERT INTO USER_ROLES(id, role_name) VALUES (1, 'admin'), (3, 'customer');
            INSERT INTO USERS(id, username, role_id, is_enabled)
                VALUES (1, 'alice', 3, 1);
            INSERT INTO LLM(id, machine, model, enabled) VALUES (8, 'GPT', 'gpt-4o', 1);
            INSERT INTO USER_DETAILS(user_id, llm_id, balance, authentication_mode)
                VALUES (1, 8, 50.0, 'password_only');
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
    from file_storage import ensure_file_storage_schema

    async with connect() as conn:
        await ensure_file_storage_schema(conn)
        await privacy.ensure_conversation_privacy_schema(conn)
        await conn.commit()

    app = FastAPI()
    app.include_router(chat_router)
    app.dependency_overrides[get_current_user] = lambda: FakeUser(1, "alice", ui_language="es")
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    try:
        yield type("Env", (), {"path": path, "connect": connect, "client": client})
    finally:
        await client.aclose()
        privacy.reset_conversation_privacy_schema_guard()


def test_chat_template_native_vs_embedded_and_admin():
    native_html = _render_chat_template(presentation="native", admin_view=False, locale="es")
    assert "/static/css/chat/scratchpad.css" in native_html
    assert "/static/js/chat/scratchpad.js" in native_html
    assert 'id="scratchpad-sidebar-btn"' in native_html
    assert 'id="scratchpad-prompt-selector"' in native_html
    assert 'id="scratchpad-sort-controls"' in native_html
    assert 'data-scratchpad-sort="recent_activity"' in native_html
    assert 'data-scratchpad-sort="chronological"' in native_html
    assert 'id="scratchpad-reply-bar"' in native_html
    assert 'id="scratchpad-reply-preview"' in native_html
    assert 'id="scratchpad-detach-hint"' in native_html
    assert 'id="scratchpad-reply-close"' in native_html
    assert 'id="scratchpad-jump-latest-btn"' in native_html
    # Spanish Spain localization check.
    assert "Cajón de sastre" in native_html
    assert "Actividad reciente" in native_html
    assert "Orden de creación" in native_html
    assert "Pulsa Borrar otra vez para iniciar pregunta nueva" in native_html

    # Embedded mode MUST omit all scratchpad UI controls and assets.
    embedded_html = _render_chat_template(presentation="embedded", admin_view=False, locale="en")
    for forbidden in (
        "scratchpad.css",
        "scratchpad.js",
        "scratchpad-sidebar-btn",
        "scratchpad-prompt-selector",
        "scratchpad-sort-controls",
        "scratchpad-reply-bar",
        "scratchpad-jump-latest-btn",
    ):
        assert forbidden not in embedded_html

    # Admin view MUST omit the sidebar scratchpad entry.
    admin_html = _render_chat_template(presentation="native", admin_view=True, locale="en")
    assert 'id="scratchpad-sidebar-btn"' not in admin_html


@pytest.mark.asyncio
async def test_search_and_bookmarks_expose_is_scratchpad(env):
    scratchpad_id, _ = await scratchpad_service.ensure_scratchpad_conversation(FakeUser(1, "alice", ui_language="es"))

    with sqlite3.connect(env.path) as conn:
        normal_id = int(
            conn.execute(
                "INSERT INTO CONVERSATIONS (user_id, llm_id, chat_name, is_scratchpad) VALUES (1, 8, 'Project Alpha', 0)"
            ).lastrowid
        )
        t1 = int(
            conn.execute(
                "INSERT INTO SCRATCHPAD_THREADS (conversation_id, user_id, title_preview) VALUES (?, 1, 'Quick note')",
                (scratchpad_id,),
            ).lastrowid
        )
        conn.execute(
            """
            INSERT INTO MESSAGES (conversation_id, user_id, message, type, date, is_bookmarked, thread_id)
            VALUES (?, 1, 'phase5_lookup_token inside scratchpad', 'user', '2026-03-01 10:00:00', 1, ?),
                   (?, 1, 'phase5_lookup_token inside normal chat', 'user', '2026-03-01 10:05:00', 1, NULL)
            """,
            (scratchpad_id, t1, normal_id),
        )

    # Search endpoint exposes is_scratchpad boolean + localized scratchpad title.
    search_resp = await env.client.get("/api/messages/search", params={"q": "phase5_lookup_token"})
    assert search_resp.status_code == 200, search_resp.text
    search_items = search_resp.json()["items"]
    assert len(search_items) == 2
    by_conv = {item["conversation_id"]: item for item in search_items}
    assert by_conv[scratchpad_id]["is_scratchpad"] is True
    assert by_conv[scratchpad_id]["chat_name"] == "Cajón de sastre"
    assert by_conv[normal_id]["is_scratchpad"] is False
    assert by_conv[normal_id]["chat_name"] == "Project Alpha"

    # Bookmarks endpoint exposes is_scratchpad boolean + localized scratchpad title.
    bm_resp = await env.client.get("/api/bookmarks")
    assert bm_resp.status_code == 200, bm_resp.text
    bm_items = bm_resp.json()
    assert len(bm_items) == 2
    bm_by_conv = {item["conversation_id"]: item for item in bm_items}
    assert bm_by_conv[scratchpad_id]["is_scratchpad"] is True
    assert bm_by_conv[scratchpad_id]["chat_name"] == "Cajón de sastre"
    assert bm_by_conv[normal_id]["is_scratchpad"] is False
    assert bm_by_conv[normal_id]["chat_name"] == "Project Alpha"

    # Service-level execute_search also works on minimal schema without is_scratchpad column.
    async with aiosqlite.connect(":memory:") as legacy_conn:
        await legacy_conn.executescript(
            """
            CREATE TABLE CONVERSATIONS (id INTEGER PRIMARY KEY, user_id INTEGER, chat_name TEXT, hidden_from_history INTEGER DEFAULT 0);
            CREATE TABLE MESSAGES (id INTEGER PRIMARY KEY, conversation_id INTEGER, message TEXT, type TEXT, date TIMESTAMP);
            CREATE VIRTUAL TABLE MESSAGES_FTS USING fts5(search_text);
            INSERT INTO CONVERSATIONS (id, user_id, chat_name) VALUES (1, 1, 'Legacy');
            INSERT INTO MESSAGES (id, conversation_id, message, type, date) VALUES (1, 1, 'legacy_hit', 'user', '2026-03-01 00:00:00');
            INSERT INTO MESSAGES_FTS (rowid, search_text) VALUES (1, 'legacy_hit');
            """
        )
        legacy_hits = await execute_search(
            legacy_conn, user_id=1, fts_query=build_fts_query("legacy_hit"), limit=10, offset=0
        )
        assert len(legacy_hits) == 1
        assert legacy_hits[0]["is_scratchpad"] is False


def test_scratchpad_locale_parity_across_all_seven_languages():
    en_ui = json.loads((PROJECT_ROOT / "locales" / "en" / "chat_ui.json").read_text(encoding="utf-8"))
    en_sp_keys = {k: v for k, v in en_ui.items() if k.startswith("scratchpad.")}
    assert len(en_sp_keys) == 34

    en_err = json.loads((PROJECT_ROOT / "locales" / "en" / "chat_errors.json").read_text(encoding="utf-8"))
    en_sp_err_keys = {k: v for k, v in en_err.items() if "scratchpad" in k}
    assert len(en_sp_err_keys) >= 3

    for lang in LOCALES:
        ui_data = json.loads((PROJECT_ROOT / "locales" / lang / "chat_ui.json").read_text(encoding="utf-8"))
        lang_sp_keys = {k: v for k, v in ui_data.items() if k.startswith("scratchpad.")}
        assert set(lang_sp_keys.keys()) == set(en_sp_keys.keys()), f"chat_ui.json mismatch for {lang}"
        for key, en_val in en_sp_keys.items():
            val = lang_sp_keys[key]
            assert isinstance(val, str) and val.strip(), f"Empty {lang} key: {key}"
            assert set(_PLACEHOLDER_RE.findall(val)) == set(_PLACEHOLDER_RE.findall(en_val)), (
                f"Placeholder mismatch for {lang}:{key}"
            )

        err_data = json.loads((PROJECT_ROOT / "locales" / lang / "chat_errors.json").read_text(encoding="utf-8"))
        for key in en_sp_err_keys:
            assert key in err_data and str(err_data[key]).strip(), f"Missing {lang} error key: {key}"


def test_scratchpad_css_uses_theme_variables_and_fade_mask():
    css = (PROJECT_ROOT / "data" / "static" / "css" / "chat" / "scratchpad.css").read_text(encoding="utf-8")
    assert "var(--accent-rgb" in css
    assert "var(--border-color" in css
    assert "var(--text-primary" in css
    assert "mask-image: linear-gradient(" in css
    assert "-webkit-mask-image: linear-gradient(" in css
    assert ".scratchpad-reply-bar.confirm-detach" in css
    assert ".scratchpad-thread-replies" in css
    assert "@media (max-width: 768px)" in css
    assert 'html[data-theme="nekoglass"] .scratchpad-reply-bar' in css
    assert "max-width: var(--column-width);" in css
    assert "background: var(--message-input-bg-color" not in css
