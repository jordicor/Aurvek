"""Setup failures must close the real connection before propagating."""

import asyncio
import sqlite3

import aiosqlite
import pytest

from middleware import security_database


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [sqlite3.OperationalError, asyncio.CancelledError])
async def test_failed_or_cancelled_setup_closes_connection(tmp_path, monkeypatch, error_type):
    monkeypatch.setattr(security_database, "SECURITY_DB_PATH", str(tmp_path / "security.db"))
    connect = aiosqlite.connect
    opened = []

    async def open_with_failed_setup(*args, **kwargs):
        connection = await connect(*args, **kwargs)
        original_execute = connection.execute
        opened.append(original_execute)

        async def fail_setup(*args, **kwargs):
            raise error_type("synthetic setup failure")

        monkeypatch.setattr(connection, "execute", fail_setup)
        return connection

    monkeypatch.setattr(aiosqlite, "connect", open_with_failed_setup)
    with pytest.raises(error_type):
        async with security_database.get_security_db():
            pytest.fail("A failed setup must never yield a connection")
    with pytest.raises(ValueError):
        await opened[0]("SELECT 1")
