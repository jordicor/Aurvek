"""Provision source-attributed balances for tests unrelated to wallet funding."""

import sqlite3
from contextlib import asynccontextmanager, closing
from pathlib import Path

import aiosqlite
import pytest

from billing.earnings_ledger import SCHEMA, units


def fund_existing_wallets(conn):
    conn.executescript(SCHEMA)
    for user_id, balance in conn.execute("SELECT user_id,balance FROM USER_DETAILS").fetchall():
        if units(balance or 0) > 0:
            conn.execute("""INSERT INTO WALLET_FUNDS
                (user_id,source_ref,amount_units,remaining_units) VALUES (?,?,?,?)""",
                (user_id, f"fixture-funding:{user_id}", units(balance), units(balance)))


def bind_usage_reservations(monkeypatch, db_path):
    from billing import usage_reservations

    @asynccontextmanager
    async def get_connection(readonly=False):
        mode = "ro" if readonly else "rwc"
        async with aiosqlite.connect(f"{db_path.as_uri()}?mode={mode}", uri=True, timeout=5) as conn:
            conn.row_factory = aiosqlite.Row
            yield conn

    monkeypatch.setattr(usage_reservations, "_stale_reservation_cursor", None)
    monkeypatch.setattr(usage_reservations, "get_db_connection", get_connection)


@pytest.fixture
def billing_db(monkeypatch, tmp_path):
    """Use the current schema and a funded account for live usage tests."""
    db_path = tmp_path / "billing.db"
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.executescript((Path(__file__).parents[1] / "aurvek_schema.sql").read_text(encoding="utf-8"))
        conn.execute("INSERT INTO USERS (id, username) VALUES (1, 'alice')")
        conn.execute("INSERT INTO USER_DETAILS (user_id, balance) VALUES (1, 1.0)")
        fund_existing_wallets(conn)
    bind_usage_reservations(monkeypatch, db_path)
    return db_path
