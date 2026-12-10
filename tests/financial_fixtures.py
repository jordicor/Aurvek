"""Provision source-attributed balances for tests unrelated to wallet funding."""

from billing.earnings_ledger import SCHEMA, units


def fund_existing_wallets(conn):
    conn.executescript(SCHEMA)
    for user_id, balance in conn.execute("SELECT user_id,balance FROM USER_DETAILS").fetchall():
        if units(balance or 0) > 0:
            conn.execute("""INSERT INTO WALLET_FUNDS
                (user_id,source_ref,amount_units,remaining_units) VALUES (?,?,?,?)""",
                (user_id, f"fixture-funding:{user_id}", units(balance), units(balance)))
