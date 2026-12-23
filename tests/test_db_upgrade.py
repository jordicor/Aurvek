"""Exercise the public upgrade against existing user data."""

import sqlite3
from contextlib import closing

import pytest

from db_upgrade import migration_connection, upgrade


def test_upgrade_backs_up_existing_data_and_preserves_saved_choices(tmp_path):
    path = tmp_path / "existing.db"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE CHAT_FOLDERS(id INTEGER PRIMARY KEY, name TEXT);
            INSERT INTO CHAT_FOLDERS VALUES (21, 'Ideas');
            CREATE TABLE USERS(id INTEGER PRIMARY KEY);
            INSERT INTO USERS VALUES(1);
            CREATE TABLE MESSAGES(id INTEGER PRIMARY KEY, conversation_id INTEGER);
            INSERT INTO MESSAGES VALUES(4, 1);
            CREATE TABLE PROMPTS(id INTEGER PRIMARY KEY);
            INSERT INTO PROMPTS VALUES(9);
        """)
    with migration_connection(path, backup=True) as db:
        upgrade(db)
        assert db.execute("SELECT id, name, sort_order FROM CHAT_FOLDERS").fetchall() == [(21, "Ideas", None)]
        assert db.execute("SELECT chat_time_context_enabled FROM USERS").fetchone() == (1,)
        assert db.execute("SELECT realtime_speech_eagerness FROM PROMPTS").fetchone() == (None,)
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE USERS SET chat_time_context_enabled = 2")
        db.execute("UPDATE USERS SET chat_time_context_enabled = 0")
        db.execute("UPDATE PROMPTS SET realtime_speech_eagerness = 'low'")
        db.execute("UPDATE CHAT_FOLDERS SET sort_order = 3")

    backup, = (tmp_path / "backups").glob("*.db")
    with closing(sqlite3.connect(backup)) as db:
        assert db.execute("SELECT * FROM CHAT_FOLDERS").fetchall() == [(21, "Ideas")]
    with migration_connection(path) as db:
        upgrade(db)
        assert db.execute("SELECT chat_time_context_enabled FROM USERS").fetchone() == (0,)
        assert db.execute("SELECT realtime_speech_eagerness FROM PROMPTS").fetchone() == ("low",)
        assert db.execute("SELECT sort_order FROM CHAT_FOLDERS").fetchone() == (3,)
        assert db.execute("SELECT * FROM MESSAGES").fetchall() == [(4, 1)]
        plan = db.execute("EXPLAIN QUERY PLAN SELECT id FROM MESSAGES WHERE conversation_id=1 ORDER BY id DESC")
        assert "idx_messages_conv_id_id" in str(plan.fetchall())


def test_upgrade_rejects_missing_files_and_rolls_back_incomplete_schemas(tmp_path):
    path = tmp_path / "missing.db"
    with pytest.raises(FileNotFoundError), migration_connection(path):
        pass
    assert not path.exists()

    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE CHAT_FOLDERS(id INTEGER PRIMARY KEY)")
    with pytest.raises(sqlite3.OperationalError, match="USERS"), migration_connection(path) as db:
        upgrade(db)
    with closing(sqlite3.connect(path)) as db:
        assert [row[1] for row in db.execute("PRAGMA table_info(CHAT_FOLDERS)")] == ["id"]
