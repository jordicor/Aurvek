"""Phase 3 of the scratchpad chat: atomic thread extraction, scoped media, FTS5, and thread deletion."""

from __future__ import annotations

import hashlib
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

import atagia_sync
import common
import database
import file_storage
from auth import get_current_user
from chat.registration import router as chat_router
from chat.services import privacy
from chat.services import scratchpad as scratchpad_service
from chat.services.search import build_fts_query, execute_search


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


def _seed_thread(conn, conversation_id, user_id, created, last_activity, title):
    cursor = conn.execute(
        """
        INSERT INTO SCRATCHPAD_THREADS (conversation_id, user_id, title_preview, created_at, last_activity)
        VALUES (?, ?, ?, ?, ?)
        """,
        (conversation_id, user_id, title, created, last_activity),
    )
    return int(cursor.lastrowid)


def _seed_message(
    conn,
    conversation_id,
    user_id,
    thread_id,
    kind,
    text,
    date,
    *,
    is_bookmarked=0,
    input_tokens=0,
    output_tokens=0,
    llm_id=None,
    citations_json=None,
):
    cursor = conn.execute(
        """
        INSERT INTO MESSAGES (
            conversation_id, user_id, message, type, date,
            input_tokens_used, output_tokens_used, is_bookmarked,
            llm_id, citations_json, thread_id
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            conversation_id,
            user_id,
            text,
            kind,
            date,
            input_tokens,
            output_tokens,
            is_bookmarked,
            llm_id,
            citations_json,
            thread_id,
        ),
    )
    return int(cursor.lastrowid)


def _seed_blob_attachment(
    conn,
    *,
    blobs_dir: Path,
    user_id: int,
    conversation_id: int,
    message_id: int,
    public_id: str,
    payload: bytes,
    filename: str = "note.txt",
) -> Path:
    sha = hashlib.sha256(payload).hexdigest()
    storage_key = f"blobs/{sha[:2]}/{sha[2:4]}/{sha}.txt"
    blob_path = blobs_dir / storage_key
    blob_path.parent.mkdir(parents=True, exist_ok=True)
    blob_path.write_bytes(payload)
    cursor = conn.execute(
        """
        INSERT INTO FILE_BLOBS (
            sha256, size_bytes, kind, mime_detected, storage_key, status
        )
        VALUES (?, ?, 'text', 'text/plain', ?, 'ready')
        ON CONFLICT(storage_key) DO UPDATE SET status = 'ready'
        RETURNING id
        """,
        (sha, len(payload), storage_key),
    )
    blob_id = int(cursor.fetchone()[0])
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
async def env(tmp_path, monkeypatch):
    path = tmp_path / "scratchpad_phase3.db"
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
            INSERT INTO USERS(id, username, role_id, is_enabled)
                VALUES (1, 'alice', 3, 1), (2, 'bob', 3, 1);
            INSERT INTO LLM(id, machine, model, enabled) VALUES (8, 'GPT', 'gpt-4o', 1);
            INSERT INTO USER_DETAILS(user_id, llm_id, balance, authentication_mode)
                VALUES (1, 8, 50.0, 'password_only'), (2, 8, 50.0, 'password_only');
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

    async with connect() as conn:
        await file_storage.ensure_file_storage_schema(conn)
        await privacy.ensure_conversation_privacy_schema(conn)
        await conn.commit()

    users = {"current": FakeUser(1, "alice")}

    async def current_user():
        return users["current"]

    app = FastAPI()
    app.include_router(chat_router)
    app.dependency_overrides[get_current_user] = current_user
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    try:
        yield type(
            "Env",
            (),
            {
                "path": path,
                "connect": connect,
                "client": client,
                "users": users,
                "users_root": users_root,
                "blobs_root": blobs_root,
            },
        )
    finally:
        await client.aclose()
        privacy.reset_conversation_privacy_schema_guard()
        file_storage.reset_file_storage_schema_guard()


# ---------------------------------------------------------------------------
# 3.1 & 3.2: Basic extraction, FTS5 non-duplication, sidebar/memory eligibility,
#            duplicate extraction 409, rename/delete target lifecycle
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_extract_thread_moves_messages_fts5_and_lifecycle(env):
    scratchpad_id, _ = await scratchpad_service.ensure_scratchpad_conversation(FakeUser(1, "alice"))
    citations = orjson.dumps([{"url": "https://example.com", "title": "Example"}]).decode()

    with sqlite3.connect(env.path) as conn:
        folder_id = int(
            conn.execute("INSERT INTO CHAT_FOLDERS (name, user_id) VALUES ('Ideas', 1)").lastrowid
        )
        thread_id = _seed_thread(
            conn,
            scratchpad_id,
            1,
            "2026-03-01 09:00:00",
            "2026-03-01 09:05:00",
            "Xylophone inquiry",
        )
        m1 = _seed_message(
            conn,
            scratchpad_id,
            1,
            thread_id,
            "user",
            "Tell me about xylophone_unique_token",
            "2026-03-01 09:00:00",
            is_bookmarked=1,
        )
        m2 = _seed_message(
            conn,
            scratchpad_id,
            1,
            thread_id,
            "bot",
            "Answer about xylophone_unique_token",
            "2026-03-01 09:05:00",
            input_tokens=15,
            output_tokens=25,
            llm_id=8,
            citations_json=citations,
        )
        conn.execute(
            "INSERT INTO MESSAGE_INPUT_PROVENANCE (message_id, origin, perception) VALUES (?, 'web.message', 'text')",
            (m1,),
        )

    # Invalid folder is rejected cleanly before any writes.
    bad_folder = await env.client.post(
        f"/api/scratchpad/threads/{thread_id}/extract",
        json={"folder_id": 999999},
    )
    assert bad_folder.status_code == 400
    assert bad_folder.json()["error_code"] == "folder_invalid"

    # Extract with custom name (containing control/newline chars) and folder.
    resp = await env.client.post(
        f"/api/scratchpad/threads/{thread_id}/extract",
        json={"chat_name": "  Xylophone\r\n\u200b\x00  Research  ", "folder_id": folder_id},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    new_conv_id = body["conversation"]["id"]
    assert new_conv_id != scratchpad_id
    assert body["conversation"]["name"] == "Xylophone Research"
    assert body["conversation"]["is_scratchpad"] is False
    assert body["conversation"]["is_incognito"] is False
    assert body["conversation"]["hidden_from_history"] is False
    assert body["messages_moved"] == 2
    assert body["thread"]["extracted"] is True
    assert body["thread"]["extracted_to_conversation_id"] == new_conv_id
    assert body["thread"]["extracted_chat_name"] == "Xylophone Research"
    assert body["thread"]["extracted_target_deleted"] is False
    assert body["thread"]["created_at"] == "2026-03-01 09:00:00"
    assert body["thread"]["last_activity"] == "2026-03-01 09:05:00"

    # Verify new conversation messages, timestamps, bookmarks, citations, provenance, and empty scratchpad messages.
    with sqlite3.connect(env.path) as conn:
        conn.row_factory = sqlite3.Row
        conv_row = conn.execute("SELECT * FROM CONVERSATIONS WHERE id = ?", (new_conv_id,)).fetchone()
        assert conv_row["is_scratchpad"] == 0
        assert conv_row["folder_id"] == folder_id
        assert conv_row["branched_from_id"] == scratchpad_id
        assert conv_row["branched_at_message_id"] == m2
        assert conv_row["last_activity"] == "2026-03-01 09:05:00"

        moved_msgs = conn.execute(
            "SELECT * FROM MESSAGES WHERE conversation_id = ? ORDER BY id ASC", (new_conv_id,)
        ).fetchall()
        assert len(moved_msgs) == 2
        assert [m["type"] for m in moved_msgs] == ["user", "bot"]
        assert [m["date"] for m in moved_msgs] == ["2026-03-01 09:00:00", "2026-03-01 09:05:00"]
        assert [m["thread_id"] for m in moved_msgs] == [None, None]
        assert moved_msgs[0]["is_bookmarked"] == 1
        assert moved_msgs[1]["input_tokens_used"] == 15
        assert moved_msgs[1]["output_tokens_used"] == 25
        assert moved_msgs[1]["llm_id"] == 8
        assert moved_msgs[1]["citations_json"] == citations
        prov = conn.execute(
            "SELECT origin, perception FROM MESSAGE_INPUT_PROVENANCE WHERE message_id = ?",
            (moved_msgs[0]["id"],),
        ).fetchone()
        assert tuple(prov) == ("web.message", "text")

        # Original messages deleted from scratchpad.
        assert conn.execute(
            "SELECT COUNT(*) FROM MESSAGES WHERE conversation_id = ?", (scratchpad_id,)
        ).fetchone()[0] == 0

    # FTS5 search finds moved content ONLY under new_conv_id (zero duplicates).
    async with env.connect(readonly=True) as conn:
        fts_hits = await execute_search(
            conn,
            user_id=1,
            fts_query=build_fts_query("xylophone_unique_token"),
            limit=10,
            offset=0,
        )
    assert len(fts_hits) == 2
    assert {r["conversation_id"] for r in fts_hits} == {new_conv_id}

    # New conversation appears in normal sidebar (folder listing) and is eligible for long-term memory sync.
    sidebar = await env.client.get("/api/conversations", params={"user_id": 1, "folder_id": folder_id})
    assert [c["id"] for c in sidebar.json()] == [new_conv_id]
    await atagia_sync.ensure_atagia_sync_schema()
    assert await atagia_sync._count_unlinked_messages() == 2

    # Repeat extraction -> 409 with live extracted_to_conversation_id, no duplicate chat.
    duplicate = await env.client.post(f"/api/scratchpad/threads/{thread_id}/extract")
    assert duplicate.status_code == 409
    assert duplicate.json()["error_code"] == "scratchpad_thread_extracted"
    assert duplicate.json()["extracted_to_conversation_id"] == new_conv_id
    with sqlite3.connect(env.path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM CONVERSATIONS WHERE user_id = 1").fetchone() == (2,)

    # Renaming the destination chat updates the live name in GET /api/scratchpad/threads.
    renamed = await env.client.post(
        f"/api/conversations/{new_conv_id}/rename", json={"new_name": "Live Renamed Chat"}
    )
    assert renamed.status_code == 200
    feed_after_rename = await env.client.get("/api/scratchpad/threads", params={"thread_id": thread_id})
    marker = feed_after_rename.json()["threads"][0]
    assert marker["extracted_chat_name"] == "Live Renamed Chat"
    assert marker["extracted_target_deleted"] is False

    # Deleting the destination chat degrades the marker cleanly to snapshot + deleted flag.
    deleted_dest = await env.client.delete(f"/api/conversations/{new_conv_id}")
    assert deleted_dest.status_code == 200
    feed_after_delete = await env.client.get("/api/scratchpad/threads", params={"thread_id": thread_id})
    marker_deleted = feed_after_delete.json()["threads"][0]
    assert marker_deleted["extracted_to_conversation_id"] is None
    assert marker_deleted["extracted_chat_name"] == "Xylophone Research"
    assert marker_deleted["extracted_target_deleted"] is True

    # Repeat extraction after target deletion still returns 409 with extracted_to_conversation_id=None.
    dup_after_del = await env.client.post(f"/api/scratchpad/threads/{thread_id}/extract")
    assert dup_after_del.status_code == 409
    assert dup_after_del.json()["extracted_to_conversation_id"] is None


# ---------------------------------------------------------------------------
# 3.1: Scoped media & attachments isolation + storage quota + rollback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_extract_moves_only_thread_scoped_media_and_attachments(env):
    scratchpad_id, _ = await scratchpad_service.ensure_scratchpad_conversation(FakeUser(1, "alice"))
    user_prefix, old_seg, src_dir = scratchpad_service._conversation_files_location("alice", scratchpad_id)
    src_dir.mkdir(parents=True, exist_ok=True)
    file_a = src_dir / "gen_a.png"
    file_b = src_dir / "gen_b.png"
    file_a.write_bytes(b"A" * 2048)
    file_b.write_bytes(b"B" * 8192)

    msg_a_json = orjson.dumps(
        [
            {"type": "text", "text": "Here is my file"},
            {"type": "text_file", "text_file": {"attachment_ref": "att_thread_a", "filename": "a.txt"}},
        ]
    ).decode()
    bot_a_md = f"Generated image: ![a](users/{user_prefix}/{old_seg}/gen_a.png)"
    msg_b_json = orjson.dumps(
        [
            {"type": "text", "text": "Sibling file"},
            {"type": "text_file", "text_file": {"attachment_ref": "att_thread_b", "filename": "b.txt"}},
        ]
    ).decode()
    bot_b_md = f"Sibling image: ![b](users/{user_prefix}/{old_seg}/gen_b.png)"

    with sqlite3.connect(env.path) as conn:
        thread_a = _seed_thread(conn, scratchpad_id, 1, "2026-03-01 10:00:00", "2026-03-01 10:01:00", "Thread A")
        thread_b = _seed_thread(conn, scratchpad_id, 1, "2026-03-01 11:00:00", "2026-03-01 11:01:00", "Thread B")
        ma_user = _seed_message(conn, scratchpad_id, 1, thread_a, "user", msg_a_json, "2026-03-01 10:00:00")
        _seed_message(conn, scratchpad_id, 1, thread_a, "bot", bot_a_md, "2026-03-01 10:01:00")
        mb_user = _seed_message(conn, scratchpad_id, 1, thread_b, "user", msg_b_json, "2026-03-01 11:00:00")
        _seed_message(conn, scratchpad_id, 1, thread_b, "bot", bot_b_md, "2026-03-01 11:01:00")

        blob_a = _seed_blob_attachment(
            conn,
            blobs_dir=env.blobs_root,
            user_id=1,
            conversation_id=scratchpad_id,
            message_id=ma_user,
            public_id="att_thread_a",
            payload=b"attachment-a-bytes",
            filename="a.txt",
        )
        blob_b = _seed_blob_attachment(
            conn,
            blobs_dir=env.blobs_root,
            user_id=1,
            conversation_id=scratchpad_id,
            message_id=mb_user,
            public_id="att_thread_b",
            payload=b"attachment-b-bytes",
            filename="b.txt",
        )
        conn.execute(
            """
            INSERT INTO GENERATED_MEDIA_FILES (user_id, conversation_id, kind, rel_path, size_bytes)
            VALUES (1, ?, 'image', ?, 2048), (1, ?, 'image', ?, 8192)
            """,
            (
                scratchpad_id,
                f"{user_prefix}/{old_seg}/gen_a.png",
                scratchpad_id,
                f"{user_prefix}/{old_seg}/gen_b.png",
            ),
        )
        # Set quota tight enough that copying ALL of src_dir (10240 bytes) would fail,
        # while Thread A's incremental media size (2048 bytes) fits cleanly!
        # Current total usage = 2048 + 8192 + 18 + 18 = 10276 bytes; quota = 12500 -> fits 2048, rejects 8192.
        conn.execute("UPDATE USER_DETAILS SET storage_quota_bytes = 12500 WHERE user_id = 1")

    # Extracting Thread B (8192 bytes) exceeds quota -> 413, nothing created.
    over_quota = await env.client.post(f"/api/scratchpad/threads/{thread_b}/extract")
    assert over_quota.status_code == 413
    assert over_quota.json()["error_code"] == "storage_quota_exceeded"

    # Extracting Thread A (2048 bytes) succeeds!
    resp = await env.client.post(f"/api/scratchpad/threads/{thread_a}/extract")
    assert resp.status_code == 201, resp.text
    new_conv_id = resp.json()["conversation"]["id"]
    _, new_seg, dst_dir = scratchpad_service._conversation_files_location("alice", new_conv_id)

    # Disk isolation: ONLY gen_a.png moved to dst_dir; gen_b.png stays in src_dir untouched.
    assert (dst_dir / "gen_a.png").is_file()
    assert (dst_dir / "gen_a.png").read_bytes() == b"A" * 2048
    assert not (dst_dir / "gen_b.png").exists()
    assert not file_a.exists()
    assert file_b.is_file() and file_b.read_bytes() == b"B" * 8192
    assert blob_a.is_file() and blob_b.is_file()

    with sqlite3.connect(env.path) as conn:
        new_msgs = conn.execute(
            "SELECT id, type, message FROM MESSAGES WHERE conversation_id = ? ORDER BY id ASC",
            (new_conv_id,),
        ).fetchall()
        # User message has cloned attachment_ref; bot message has rewritten path segment.
        parsed_user = orjson.loads(new_msgs[0][2])
        cloned_ref = parsed_user[1]["text_file"]["attachment_ref"]
        assert cloned_ref != "att_thread_a"
        assert f"{new_seg}/gen_a.png" in new_msgs[1][2]
        assert old_seg not in new_msgs[1][2]

        # Cloned attachment row exists for new_conv_id; old att_thread_a removed; att_thread_b untouched.
        assert conn.execute(
            "SELECT conversation_id, status FROM FILE_ATTACHMENTS WHERE public_id = ?", (cloned_ref,)
        ).fetchone() == (new_conv_id, "active")
        assert conn.execute(
            "SELECT 1 FROM FILE_ATTACHMENTS WHERE public_id = 'att_thread_a'"
        ).fetchone() is None
        assert conn.execute(
            "SELECT conversation_id, status FROM FILE_ATTACHMENTS WHERE public_id = 'att_thread_b'"
        ).fetchone() == (scratchpad_id, "active")

        # GENERATED_MEDIA_FILES moved cleanly for Thread A only.
        new_media = conn.execute(
            "SELECT rel_path, size_bytes FROM GENERATED_MEDIA_FILES WHERE conversation_id = ?",
            (new_conv_id,),
        ).fetchall()
        assert new_media == [(f"{user_prefix}/{new_seg}/gen_a.png", 2048)]
        remaining_media = conn.execute(
            "SELECT rel_path, size_bytes FROM GENERATED_MEDIA_FILES WHERE conversation_id = ?",
            (scratchpad_id,),
        ).fetchall()
        assert remaining_media == [(f"{user_prefix}/{old_seg}/gen_b.png", 8192)]


@pytest.mark.asyncio
async def test_extract_failure_rolls_back_db_and_cleans_destination_dir(env, monkeypatch):
    scratchpad_id, _ = await scratchpad_service.ensure_scratchpad_conversation(FakeUser(1, "alice"))
    user_prefix, old_seg, src_dir = scratchpad_service._conversation_files_location("alice", scratchpad_id)
    src_dir.mkdir(parents=True, exist_ok=True)
    file_a = src_dir / "rollback.png"
    file_a.write_bytes(b"R" * 512)

    with sqlite3.connect(env.path) as conn:
        thread_id = _seed_thread(conn, scratchpad_id, 1, "2026-03-01 10:00:00", "2026-03-01 10:01:00", "Rollback")
        _seed_message(
            conn,
            scratchpad_id,
            1,
            thread_id,
            "bot",
            f"![r](users/{user_prefix}/{old_seg}/rollback.png)",
            "2026-03-01 10:00:00",
        )
        conn.execute(
            "INSERT INTO GENERATED_MEDIA_FILES (user_id, conversation_id, kind, rel_path, size_bytes) VALUES (1, ?, 'image', ?, 512)",
            (scratchpad_id, f"{user_prefix}/{old_seg}/rollback.png"),
        )

    async def fail_delete(*_args, **_kwargs):
        raise RuntimeError("synthetic mid-transaction failure")

    monkeypatch.setattr(scratchpad_service, "delete_message_rows", fail_delete)
    with pytest.raises(RuntimeError, match="synthetic mid-transaction failure"):
        await scratchpad_service.extract_scratchpad_thread(FakeUser(1, "alice"), thread_id=thread_id)

    # Scratchpad thread, message, media row, and disk file remain intact; no destination conversation or dir left.
    assert file_a.is_file()
    files_parent = src_dir.parent
    assert [p.name for p in files_parent.iterdir()] == [src_dir.name]
    with sqlite3.connect(env.path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM CONVERSATIONS").fetchone() == (1,)
        assert conn.execute(
            "SELECT extracted_at FROM SCRATCHPAD_THREADS WHERE id = ?", (thread_id,)
        ).fetchone() == (None,)
        assert conn.execute(
            "SELECT COUNT(*) FROM MESSAGES WHERE conversation_id = ? AND thread_id = ?",
            (scratchpad_id, thread_id),
        ).fetchone() == (1,)
        assert conn.execute("SELECT COUNT(*) FROM GENERATED_MEDIA_FILES").fetchone() == (1,)


# ---------------------------------------------------------------------------
# 3.3: Single-thread deletion (active thread + extracted marker + auth guards)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_active_thread_and_extracted_marker_plus_guards(env):
    scratchpad_id, _ = await scratchpad_service.ensure_scratchpad_conversation(FakeUser(1, "alice"))
    bob_sp_id, _ = await scratchpad_service.ensure_scratchpad_conversation(FakeUser(2, "bob"))
    user_prefix, seg, src_dir = scratchpad_service._conversation_files_location("alice", scratchpad_id)
    src_dir.mkdir(parents=True, exist_ok=True)
    file_del = src_dir / "del_me.png"
    file_keep = src_dir / "keep_me.png"
    file_del.write_bytes(b"D" * 256)
    file_keep.write_bytes(b"K" * 256)

    with sqlite3.connect(env.path) as conn:
        t_active = _seed_thread(conn, scratchpad_id, 1, "2026-03-01 10:00:00", "2026-03-01 10:00:00", "Active Del")
        t_keep = _seed_thread(conn, scratchpad_id, 1, "2026-03-01 11:00:00", "2026-03-01 11:00:00", "Active Keep")
        t_extract = _seed_thread(conn, scratchpad_id, 1, "2026-03-01 12:00:00", "2026-03-01 12:00:00", "To Extract")
        t_bob = _seed_thread(conn, bob_sp_id, 2, "2026-03-01 10:00:00", "2026-03-01 10:00:00", "Bob Thread")

        m_active = _seed_message(
            conn, scratchpad_id, 1, t_active, "user",
            f"delete_token ![d](users/{user_prefix}/{seg}/del_me.png)", "2026-03-01 10:00:00",
        )
        m_keep = _seed_message(
            conn, scratchpad_id, 1, t_keep, "user",
            f"keep_token ![k](users/{user_prefix}/{seg}/keep_me.png)", "2026-03-01 11:00:00",
        )
        _seed_message(conn, scratchpad_id, 1, t_extract, "user", "survives extraction", "2026-03-01 12:00:00")
        blob_del = _seed_blob_attachment(
            conn,
            blobs_dir=env.blobs_root,
            user_id=1,
            conversation_id=scratchpad_id,
            message_id=m_active,
            public_id="att_del_only",
            payload=b"orphan-after-delete",
            filename="del.txt",
        )
        blob_keep = _seed_blob_attachment(
            conn,
            blobs_dir=env.blobs_root,
            user_id=1,
            conversation_id=scratchpad_id,
            message_id=m_keep,
            public_id="att_keep_alive",
            payload=b"stays-alive",
            filename="keep.txt",
        )
        conn.execute(
            "INSERT INTO GENERATED_MEDIA_FILES (user_id, conversation_id, kind, rel_path, size_bytes) VALUES (1, ?, 'image', ?, 256), (1, ?, 'image', ?, 256)",
            (scratchpad_id, f"{user_prefix}/{seg}/del_me.png", scratchpad_id, f"{user_prefix}/{seg}/keep_me.png"),
        )

    # 1) Delete active thread -> messages, FTS5, exclusive media, orphan blob & thread row removed; sibling untouched.
    del_active = await env.client.delete(f"/api/scratchpad/threads/{t_active}")
    assert del_active.status_code == 200
    assert del_active.json() == {
        "success": True,
        "deleted_thread_id": t_active,
        "was_extracted_marker": False,
    }
    assert not file_del.exists()
    assert file_keep.is_file()
    assert not blob_del.exists()
    assert blob_keep.is_file()
    with sqlite3.connect(env.path) as conn:
        assert conn.execute("SELECT 1 FROM SCRATCHPAD_THREADS WHERE id = ?", (t_active,)).fetchone() is None
        assert conn.execute("SELECT COUNT(*) FROM MESSAGES WHERE thread_id = ?", (t_active,)).fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM MESSAGES WHERE thread_id = ?", (t_keep,)).fetchone() == (1,)
        assert conn.execute(
            "SELECT rel_path FROM GENERATED_MEDIA_FILES WHERE conversation_id = ?", (scratchpad_id,)
        ).fetchall() == [(f"{user_prefix}/{seg}/keep_me.png",)]
    async with env.connect(readonly=True) as conn:
        assert await execute_search(conn, user_id=1, fts_query=build_fts_query("delete_token"), limit=10, offset=0) == []
        assert len(await execute_search(conn, user_id=1, fts_query=build_fts_query("keep_token"), limit=10, offset=0)) == 1

    # 2) Extract t_extract, then delete ONLY its marker -> destination chat & messages survive intact!
    extracted = await env.client.post(f"/api/scratchpad/threads/{t_extract}/extract")
    assert extracted.status_code == 201
    dest_conv_id = extracted.json()["conversation"]["id"]

    del_marker = await env.client.delete(f"/api/scratchpad/threads/{t_extract}")
    assert del_marker.status_code == 200
    assert del_marker.json() == {
        "success": True,
        "deleted_thread_id": t_extract,
        "was_extracted_marker": True,
    }
    with sqlite3.connect(env.path) as conn:
        assert conn.execute("SELECT 1 FROM SCRATCHPAD_THREADS WHERE id = ?", (t_extract,)).fetchone() is None
        assert conn.execute("SELECT 1 FROM CONVERSATIONS WHERE id = ?", (dest_conv_id,)).fetchone() is not None
        assert conn.execute(
            "SELECT COUNT(*) FROM MESSAGES WHERE conversation_id = ?", (dest_conv_id,)
        ).fetchone() == (1,)

    # 3) Foreign thread -> 404; embedded caller -> 403.
    assert (await env.client.delete(f"/api/scratchpad/threads/{t_bob}")).status_code == 404
    assert (await env.client.post(f"/api/scratchpad/threads/{t_bob}/extract")).status_code == 404

    env.users["current"] = FakeUser(1, "alice", embed_principal=object())
    assert (await env.client.post(f"/api/scratchpad/threads/{t_keep}/extract")).status_code == 403
    assert (await env.client.delete(f"/api/scratchpad/threads/{t_keep}")).status_code == 403


@pytest.mark.asyncio
async def test_companion_media(env, monkeypatch):
    scratchpad_id, _ = await scratchpad_service.ensure_scratchpad_conversation(FakeUser(1, "alice"))
    user_prefix, old_seg, src_dir = scratchpad_service._conversation_files_location("alice", scratchpad_id)
    qr_dir = src_dir / "img" / "qr"
    qr_dir.mkdir(parents=True, exist_ok=True)

    sha_excl_extract = "a" * 40
    sha_shared = "b" * 40
    sha_excl_del = "c" * 40
    subpaths = {
        "excl_ext_full": f"img/qr/{sha_excl_extract}_fullsize.webp",
        "excl_ext_256": f"img/qr/{sha_excl_extract}_256.webp",
        "shared_full": f"img/qr/{sha_shared}_fullsize.webp",
        "shared_256": f"img/qr/{sha_shared}_256.webp",
        "excl_del_full": f"img/qr/{sha_excl_del}_fullsize.webp",
        "excl_del_256": f"img/qr/{sha_excl_del}_256.webp",
    }
    for sp in subpaths.values():
        (src_dir / sp).write_bytes(b"W" * 512)

    with sqlite3.connect(env.path) as conn:
        t_extract = _seed_thread(conn, scratchpad_id, 1, "2026-03-01 10:00:00", "2026-03-01 10:01:00", "QR Extract")
        t_sibling = _seed_thread(conn, scratchpad_id, 1, "2026-03-01 11:00:00", "2026-03-01 11:01:00", "QR Sibling")
        t_del = _seed_thread(conn, scratchpad_id, 1, "2026-03-01 12:00:00", "2026-03-01 12:01:00", "QR Delete")
        # Each message embeds ONLY _fullsize.webp (matching generateQRCode / getDirections).
        _seed_message(
            conn,
            scratchpad_id,
            1,
            t_extract,
            "bot",
            (
                f"![qr1](users/{user_prefix}/{old_seg}/{subpaths['excl_ext_full']}) "
                f"![qr2](users/{user_prefix}/{old_seg}/{subpaths['shared_full']})"
            ),
            "2026-03-01 10:01:00",
        )
        _seed_message(
            conn,
            scratchpad_id,
            1,
            t_sibling,
            "bot",
            f"![shared](users/{user_prefix}/{old_seg}/{subpaths['shared_full']})",
            "2026-03-01 11:01:00",
        )
        _seed_message(
            conn,
            scratchpad_id,
            1,
            t_del,
            "bot",
            f"![del](users/{user_prefix}/{old_seg}/{subpaths['excl_del_full']})",
            "2026-03-01 12:01:00",
        )
        for sp in subpaths.values():
            conn.execute(
                "INSERT INTO GENERATED_MEDIA_FILES (user_id, conversation_id, kind, rel_path, size_bytes) VALUES (1, ?, 'image', ?, 512)",
                (scratchpad_id, f"{user_prefix}/{old_seg}/{sp}"),
            )

        # Switch scratchpad to a GPTSub LLM to also prove gptsub_allowed runs outside BEGIN IMMEDIATE.
        conn.execute("INSERT INTO LLM(id, machine, model, enabled) VALUES (99, 'GPTSub', 'gpt-5-sub', 1)")
        conn.execute("UPDATE CONVERSATIONS SET llm_id = 99 WHERE id = ?", (scratchpad_id,))

    gptsub_write_completed = False

    async def fake_gptsub_allowed(user, *, model=None):
        nonlocal gptsub_write_completed
        # A write on a separate connection would fail with SQLITE_BUSY if called inside BEGIN IMMEDIATE.
        async with env.connect() as second_conn:
            await second_conn.execute("BEGIN IMMEDIATE")
            await second_conn.execute("UPDATE USERS SET is_enabled = is_enabled WHERE id = ?", (user.id,))
            await second_conn.commit()
        gptsub_write_completed = True
        return True

    import subscription_auth

    monkeypatch.setattr(subscription_auth, "gptsub_allowed", fake_gptsub_allowed)

    # Extract t_extract: exclusive pair moves completely; shared pair is copied to dst and preserved in src.
    ext_resp = await env.client.post(f"/api/scratchpad/threads/{t_extract}/extract")
    assert ext_resp.status_code == 201, ext_resp.text
    assert gptsub_write_completed is True
    new_conv_id = ext_resp.json()["conversation"]["id"]
    _, new_seg, dst_dir = scratchpad_service._conversation_files_location("alice", new_conv_id)

    for key in ("excl_ext_full", "excl_ext_256", "shared_full", "shared_256"):
        assert (dst_dir / subpaths[key]).is_file(), f"missing {key} in dst_dir"
    assert not (src_dir / subpaths["excl_ext_full"]).exists()
    assert not (src_dir / subpaths["excl_ext_256"]).exists()
    assert (src_dir / subpaths["shared_full"]).is_file()
    assert (src_dir / subpaths["shared_256"]).is_file()

    # Delete active thread t_del: BOTH _fullsize and companion _256 are removed from disk and quota ledger.
    del_resp = await env.client.delete(f"/api/scratchpad/threads/{t_del}")
    assert del_resp.status_code == 200, del_resp.text
    assert not (src_dir / subpaths["excl_del_full"]).exists()
    assert not (src_dir / subpaths["excl_del_256"]).exists()

    with sqlite3.connect(env.path) as conn:
        dst_media = {
            r[0]
            for r in conn.execute(
                "SELECT rel_path FROM GENERATED_MEDIA_FILES WHERE conversation_id = ?", (new_conv_id,)
            ).fetchall()
        }
        assert dst_media == {
            f"{user_prefix}/{new_seg}/{subpaths['excl_ext_full']}",
            f"{user_prefix}/{new_seg}/{subpaths['excl_ext_256']}",
            f"{user_prefix}/{new_seg}/{subpaths['shared_full']}",
            f"{user_prefix}/{new_seg}/{subpaths['shared_256']}",
        }
        sp_media = {
            r[0]
            for r in conn.execute(
                "SELECT rel_path FROM GENERATED_MEDIA_FILES WHERE conversation_id = ?", (scratchpad_id,)
            ).fetchall()
        }
        assert sp_media == {
            f"{user_prefix}/{old_seg}/{subpaths['shared_full']}",
            f"{user_prefix}/{old_seg}/{subpaths['shared_256']}",
        }


@pytest.mark.asyncio
async def test_extract_thread_inherits_thread_prompt_and_forced_llm(env):
    scratchpad_id, _ = await scratchpad_service.ensure_scratchpad_conversation(FakeUser(1, "alice"))
    with sqlite3.connect(env.path) as conn:
        conn.executescript(
            """
            INSERT INTO LLM(id, machine, model, enabled) VALUES (9, 'GPT', 'gpt-4.1-mini', 1);
            INSERT INTO PROMPTS(id, name, prompt, created_by_user_id, forced_llm_id)
            VALUES (31, 'ForcedPrompt', 'Use mini', 1, 9),
                   (32, 'OtherPrompt', 'Other', 1, NULL);
            INSERT INTO PROMPT_PERMISSIONS(prompt_id, user_id, permission_level)
            VALUES (31, 1, 'owner'), (32, 1, 'owner');
            """
        )
        # Scratchpad active header prompt is currently 32, using LLM 8.
        conn.execute(
            "UPDATE CONVERSATIONS SET role_id = 32, llm_id = 8 WHERE id = ?",
            (scratchpad_id,),
        )
        t_forced = _seed_thread(conn, scratchpad_id, 1, "2026-03-02 10:00:00", "2026-03-02 10:00:00", "Forced thread")
        t_plain = _seed_thread(conn, scratchpad_id, 1, "2026-03-02 11:00:00", "2026-03-02 11:00:00", "Plain thread")
        conn.execute("UPDATE SCRATCHPAD_THREADS SET prompt_id = 31 WHERE id = ?", (t_forced,))
        conn.execute("UPDATE SCRATCHPAD_THREADS SET prompt_id = NULL WHERE id = ?", (t_plain,))
        _seed_message(conn, scratchpad_id, 1, t_forced, "user", "hi forced", "2026-03-02 10:00:00")
        _seed_message(conn, scratchpad_id, 1, t_forced, "bot", "hello forced", "2026-03-02 10:00:05")
        _seed_message(conn, scratchpad_id, 1, t_plain, "user", "hi plain", "2026-03-02 11:00:00")
        _seed_message(conn, scratchpad_id, 1, t_plain, "bot", "hello plain", "2026-03-02 11:00:05")

    ext_forced = await env.client.post(f"/api/scratchpad/threads/{t_forced}/extract")
    assert ext_forced.status_code == 201, ext_forced.text
    forced_conv = ext_forced.json()["conversation"]
    assert forced_conv["prompt_id"] == 31
    assert forced_conv["llm_id"] == 9

    ext_plain = await env.client.post(f"/api/scratchpad/threads/{t_plain}/extract")
    assert ext_plain.status_code == 201, ext_plain.text
    plain_conv = ext_plain.json()["conversation"]
    assert plain_conv["prompt_id"] is None
    assert plain_conv["llm_id"] == 8
