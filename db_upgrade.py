"""Upgrade an existing Aurvek SQLite database without reinitializing it."""

import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path


@contextmanager
def migration_connection(db_path: str | Path | None = None, *, backup: bool = False):
    path = Path(db_path) if db_path is not None else Path("db") / os.getenv("DATABASE", "Aurvek.db")
    if not path.is_file():
        raise FileNotFoundError(path)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True)) as conn, conn:
        if backup:
            directory = path.parent / "backups"
            directory.mkdir(exist_ok=True)
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
            destination = directory / f"{path.stem}_before_upgrade_{stamp}.db"
            with closing(sqlite3.connect(destination)) as copy:
                conn.backup(copy)
            print(f"Database backup: {destination}")
        conn.execute("BEGIN IMMEDIATE")
        yield conn


def add_folder_order(conn: sqlite3.Connection) -> None:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(CHAT_FOLDERS)")}
    if "sort_order" not in columns:
        conn.execute("ALTER TABLE CHAT_FOLDERS ADD COLUMN sort_order INTEGER")


def add_chat_time_context(conn: sqlite3.Connection) -> None:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(USERS)")}
    if "chat_time_context_enabled" not in columns:
        conn.execute(
            "ALTER TABLE USERS ADD COLUMN chat_time_context_enabled INTEGER "
            "NOT NULL DEFAULT 1 CHECK (chat_time_context_enabled IN (0, 1))"
        )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_messages_conv_id_id ON MESSAGES(conversation_id, id DESC)"
    )


def add_speech_eagerness(conn: sqlite3.Connection) -> int:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(PROMPTS)")}
    if "realtime_speech_eagerness" in columns:
        return 0
    conn.execute("ALTER TABLE PROMPTS ADD COLUMN realtime_speech_eagerness TEXT DEFAULT NULL")
    return 1


def upgrade(conn: sqlite3.Connection) -> None:
    """Keep the ordered upgrade steps usable across successive releases."""
    add_folder_order(conn)
    add_chat_time_context(conn)
    add_speech_eagerness(conn)


if __name__ == "__main__":
    from dotenv import load_dotenv

    load_dotenv()
    with migration_connection(backup=True) as connection:
        upgrade(connection)
    print("Database upgrade complete.")
