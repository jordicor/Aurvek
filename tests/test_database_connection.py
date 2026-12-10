"""Connection setup contracts, using only an isolated temporary WAL database."""

import sqlite3
from contextlib import closing

import aiosqlite
import pytest

import database


@pytest.fixture
def connection_db(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(database, "dbname", "connections.db")
    db_dir = tmp_path / "db"
    db_dir.mkdir()
    db_path = db_dir / database.dbname
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(
            "CREATE TABLE parent (id INTEGER PRIMARY KEY);"
            "CREATE TABLE child (parent_id INTEGER REFERENCES parent(id));"
            "INSERT INTO parent VALUES (1);"
        )
    return db_path


@pytest.mark.asyncio
@pytest.mark.parametrize("readonly", [False, True])
async def test_connection_settings_and_readonly(connection_db, readonly):
    pragmas = (
        "foreign_keys", "cache_size", "synchronous", "temp_store",
        "mmap_size", "busy_timeout", "journal_mode",
    )
    statements = (
        database.PRAGMA_STATEMENTS_RO if readonly else database.PRAGMA_STATEMENTS_RW
    )
    mode = "ro" if readonly else "rw"
    async with aiosqlite.connect(
        f"file:{connection_db.as_posix()}?mode={mode}",
        uri=True,
        timeout=database.DEFAULT_DB_TIMEOUT,
    ) as baseline:
        for statement in statements:
            await baseline.execute(statement)
        expected = {}
        for pragma in pragmas:
            async with baseline.execute(f"PRAGMA {pragma}") as cursor:
                expected[pragma] = (await cursor.fetchone())[0]

    async with database.get_db_connection(readonly=readonly) as conn:
        assert conn.row_factory is aiosqlite.Row
        assert conn._aurvek_database_identity == str(connection_db.resolve())
        assert not conn.in_transaction
        for pragma in pragmas:
            async with conn.execute(f"PRAGMA {pragma}") as cursor:
                assert (await cursor.fetchone())[0] == expected[pragma]
        async with conn.execute("SELECT id FROM parent") as cursor:
            row = await cursor.fetchone()
            assert row["id"] == 1
        if readonly:
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                await conn.execute("INSERT INTO parent VALUES (2)")

    with pytest.raises(ValueError, match="no active connection"):
        await conn.execute("SELECT 1")


@pytest.mark.asyncio
async def test_caller_transaction_and_foreign_keys(connection_db):
    async with database.get_db_connection() as conn:
        await conn.execute("BEGIN")
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            await conn.execute("INSERT INTO child VALUES (999)")
        await conn.execute("INSERT INTO child VALUES (1)")
        await conn.rollback()
        async with conn.execute("SELECT COUNT(*) FROM child") as cursor:
            assert (await cursor.fetchone())[0] == 0
        await conn.execute("INSERT INTO child VALUES (1)")
        await conn.commit()

    with pytest.raises(RuntimeError, match="caller failure"):
        async with database.get_db_connection() as conn:
            await conn.execute("INSERT INTO parent VALUES (2)")
            raise RuntimeError("caller failure")

    async with database.get_db_connection(readonly=True) as conn:
        async with conn.execute("SELECT COUNT(*) FROM child") as cursor:
            assert (await cursor.fetchone())[0] == 1
        async with conn.execute("SELECT id FROM parent ORDER BY id") as cursor:
            assert [row[0] for row in await cursor.fetchall()] == [1]


@pytest.mark.asyncio
async def test_setup_failure_closes_connection(connection_db, monkeypatch):
    opened = []
    real_connect = aiosqlite.connect

    def capture_connection(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        opened.append(conn)
        return conn

    monkeypatch.setattr(aiosqlite, "connect", capture_connection)
    monkeypatch.setattr(
        database, "PRAGMA_STATEMENTS_RW",
        [*database.PRAGMA_STATEMENTS_RW, "PRAGMA synchronous ="],
    )
    with pytest.raises(sqlite3.OperationalError):
        async with database.get_db_connection():
            pytest.fail("An invalid setup statement must not yield the connection")

    assert len(opened) == 1
    with pytest.raises(ValueError, match="no active connection"):
        await opened[0].execute("SELECT 1")
