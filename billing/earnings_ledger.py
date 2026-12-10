"""Creator earnings, funding provenance, and payout debt in integer nano-dollars.

Wallet reservations only move available balance into a hold. Funding is consumed
at final settlement, in FIFO order, inside the same transaction as the charge.
All functions require the caller's write transaction and never commit it.
"""

from decimal import Decimal, ROUND_HALF_UP

UNITS_PER_USD = 1_000_000_000
UNITS_PER_CENT = UNITS_PER_USD // 100
HOLD_DAYS = 30

SCHEMA = """
CREATE TABLE IF NOT EXISTS REVERSED_FUNDING_SOURCES (
    source_ref TEXT PRIMARY KEY,
    disputed_units INTEGER NOT NULL DEFAULT 1 CHECK(disputed_units>0),
    paid_units INTEGER NOT NULL DEFAULT 1 CHECK(paid_units>=disputed_units),
    resolution TEXT NOT NULL DEFAULT 'open' CHECK(resolution IN ('open','lost','won')),
    disabled_user_id INTEGER REFERENCES USERS(id),
    disabled_session_version INTEGER,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS WALLET_FUNDS (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES USERS(id),
    source_ref TEXT NOT NULL,
    amount_units INTEGER NOT NULL CHECK(amount_units > 0),
    remaining_units INTEGER NOT NULL CHECK(remaining_units >= 0 AND remaining_units <= amount_units),
    review_required INTEGER NOT NULL DEFAULT 0 CHECK(review_required IN (0,1)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_wallet_funds_user ON WALLET_FUNDS(user_id,id);
CREATE INDEX IF NOT EXISTS idx_wallet_funds_source ON WALLET_FUNDS(source_ref);
CREATE TABLE IF NOT EXISTS WALLET_FUNDING_SPENDS (
    id INTEGER PRIMARY KEY,
    operation_ref TEXT NOT NULL,
    user_id INTEGER NOT NULL REFERENCES USERS(id),
    source_ref TEXT NOT NULL,
    amount_units INTEGER NOT NULL CHECK(amount_units>0),
    review_required INTEGER NOT NULL,
    refunded_at TEXT
);
CREATE TABLE IF NOT EXISTS CREATOR_LEDGER (
    id INTEGER PRIMARY KEY,
    creator_id INTEGER NOT NULL REFERENCES USERS(id),
    earning_id INTEGER REFERENCES CREATOR_EARNINGS(id),
    source_ref TEXT NOT NULL,
    amount_units INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('earning','opening','reversal','reinstatement','payout','release')),
    available_at TEXT NOT NULL,
    review_required INTEGER NOT NULL DEFAULT 0 CHECK(review_required IN (0,1)),
    reverses_id INTEGER UNIQUE REFERENCES CREATOR_LEDGER(id),
    payout_tx_id INTEGER REFERENCES TRANSACTIONS(id),
    attempted_at TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_creator_ledger_user ON CREATOR_LEDGER(creator_id,available_at);
CREATE INDEX IF NOT EXISTS idx_creator_ledger_source ON CREATOR_LEDGER(source_ref);
CREATE UNIQUE INDEX IF NOT EXISTS idx_creator_ledger_payout
    ON CREATOR_LEDGER(payout_tx_id,kind) WHERE payout_tx_id IS NOT NULL;
CREATE TRIGGER IF NOT EXISTS creator_ledger_balance AFTER INSERT ON CREATOR_LEDGER
BEGIN
    UPDATE USER_DETAILS SET pending_earnings=(
        SELECT COALESCE(SUM(amount_units),0)/1000000000.0 FROM CREATOR_LEDGER
        WHERE creator_id=NEW.creator_id) WHERE user_id=NEW.creator_id;
END;
"""


def units(amount):
    value = Decimal(str(amount))
    if not value.is_finite():
        raise ValueError("Amount must be finite")
    return int((value * UNITS_PER_USD).to_integral_value(rounding=ROUND_HALF_UP))


async def credit_funding(conn, user_id, amount, source_ref, *, review_required=False):
    amount_units = units(amount)
    if amount_units < 0 or not source_ref:
        raise ValueError("Invalid wallet funding")
    if amount_units:
        await conn.execute("""INSERT INTO WALLET_FUNDS
            (user_id,source_ref,amount_units,remaining_units,review_required) VALUES (?,?,?,?,?)""",
            (user_id, source_ref, amount_units, amount_units, int(review_required)))


async def spend_funding(conn, user_id, amount, *, operation_ref=None, source_ref=None):
    """Return exact funding slices; an unbalanced wallet fails closed."""
    remaining = units(amount)
    if remaining == 0:
        return []
    if remaining < 0:
        raise ValueError("A wallet charge cannot be negative")
    source_filter = " AND source_ref=?" if source_ref is not None else ""
    params = (user_id, source_ref) if source_ref is not None else (user_id,)
    rows = await (await conn.execute(f"""SELECT id,source_ref,remaining_units,review_required
        FROM WALLET_FUNDS WHERE user_id=? AND remaining_units>0{source_filter} ORDER BY id""", params)).fetchall()
    if sum(row[2] for row in rows) < remaining:
        raise ValueError("Wallet funding ledger does not cover the charge")
    allocations = []
    for row_id, source_ref, available, review in rows:
        if not remaining:
            break
        used = min(remaining, available)
        await conn.execute("UPDATE WALLET_FUNDS SET remaining_units=remaining_units-? WHERE id=?", (used, row_id))
        allocations.append((source_ref, used, review))
        if operation_ref:
            await conn.execute("""INSERT INTO WALLET_FUNDING_SPENDS
                (operation_ref,user_id,source_ref,amount_units,review_required) VALUES (?,?,?,?,?)""",
                (operation_ref, user_id, source_ref, used, review))
        remaining -= used
    return allocations


async def refund_funding(conn, user_id, operation_ref, amount):
    rows = await (await conn.execute("""SELECT id,source_ref,amount_units,review_required
        FROM WALLET_FUNDING_SPENDS WHERE user_id=? AND operation_ref=? AND refunded_at IS NULL""",
        (user_id, operation_ref))).fetchall()
    if sum(row[2] for row in rows) != units(amount):
        raise ValueError("Refund does not match an unrefunded wallet charge")
    for row_id, source, amount_units, review in rows:
        await credit_funding(conn, user_id, Decimal(amount_units)/UNITS_PER_USD, source, review_required=review)
        await conn.execute("UPDATE WALLET_FUNDING_SPENDS SET refunded_at=CURRENT_TIMESTAMP WHERE id=?", (row_id,))


async def transfer_funding(conn, sender_id, recipient_id, amount):
    for source, amount_units, review in await spend_funding(conn, sender_id, amount):
        await credit_funding(conn, recipient_id, Decimal(amount_units) / UNITS_PER_USD,
                             source, review_required=review)


async def record_earning(conn, *, creator_id, earning_id, amount, funding):
    """Split one earning over the funding consumed by its charge, without drift."""
    amount_units = units(amount)
    total_funding = sum(item[1] for item in funding)
    if amount_units < 0 or (amount_units and total_funding <= 0):
        raise ValueError("Earnings require positive attributed funding")
    remainder = amount_units
    for index, (source_ref, funded_units, review) in enumerate(funding):
        share = remainder if index == len(funding) - 1 else amount_units * funded_units // total_funding
        remainder -= share
        if share:
            await conn.execute("""INSERT INTO CREATOR_LEDGER
                (creator_id,earning_id,source_ref,amount_units,kind,available_at,review_required)
                VALUES (?,?,?,?,'earning',datetime('now','+30 days'),?)""",
                (creator_id, earning_id, source_ref, share, review))
            if await (await conn.execute("SELECT 1 FROM REVERSED_FUNDING_SOURCES WHERE source_ref=?", (source_ref,))).fetchone():
                await reverse_source(conn, source_ref)


async def balances(conn, user_id):
    row = await (await conn.execute("""SELECT
        COALESCE(SUM(amount_units),0),
        COALESCE(SUM(CASE WHEN review_required=0 AND available_at<=datetime('now')
                         THEN amount_units ELSE 0 END),0),
        COALESCE(SUM(CASE WHEN review_required=1 THEN amount_units ELSE 0 END),0)
        FROM CREATOR_LEDGER WHERE creator_id=?""", (user_id,))).fetchone()
    return {"pending_earnings": row[0] / UNITS_PER_USD,
            "available_earnings": max(0, row[1] // UNITS_PER_CENT) / 100,
            "debt": max(0, -row[1]) / UNITS_PER_USD,
            "review_earnings": row[2] / UNITS_PER_USD}


async def reserve_payout(conn, user_id, transaction_id, amount):
    await conn.execute("""INSERT INTO CREATOR_LEDGER
        (creator_id,source_ref,amount_units,kind,available_at,payout_tx_id)
        VALUES (?,? ,?,'payout',datetime('now'),?)""",
        (user_id, f"payout:{transaction_id}", -units(amount), transaction_id))


async def release_payout(conn, transaction_id):
    await conn.execute("""INSERT INTO CREATOR_LEDGER
        (creator_id,source_ref,amount_units,kind,available_at,payout_tx_id)
        SELECT creator_id,source_ref,-amount_units,'release',datetime('now'),payout_tx_id
        FROM CREATOR_LEDGER WHERE payout_tx_id=? AND kind='payout'
        ON CONFLICT(payout_tx_id,kind) WHERE payout_tx_id IS NOT NULL DO NOTHING""", (transaction_id,))


async def reverse_source(conn, source_ref, *, disputed_units=1, paid_units=1):
    """Cancel attributed earnings once, including paid earnings as future debt.

    A held earning and its reversal mature together. Already mature earnings
    create immediate debt; future positive earnings offset it before withdrawal.
    """
    if not 0 < disputed_units <= paid_units:
        raise ValueError("Invalid disputed payment amount")
    await conn.execute("""INSERT OR IGNORE INTO REVERSED_FUNDING_SOURCES
        (source_ref,disputed_units,paid_units) VALUES (?,?,?)""", (source_ref, disputed_units, paid_units))
    source = await (await conn.execute("""SELECT disputed_units,paid_units,resolution
        FROM REVERSED_FUNDING_SOURCES WHERE source_ref=?""", (source_ref,))).fetchone()
    if source[2] == "won":
        return
    # Integer division is deliberate: never reverse more than the earned amount.
    # Compute in Python to avoid overflowing SQLite's signed 64-bit product.
    rows = await (await conn.execute("""SELECT id,creator_id,earning_id,amount_units,available_at,review_required
        FROM CREATOR_LEDGER WHERE source_ref=? AND kind='earning'
        AND NOT EXISTS (SELECT 1 FROM CREATOR_LEDGER r WHERE r.reverses_id=CREATOR_LEDGER.id)""", (source_ref,))).fetchall()
    for row_id, creator, earning, amount, available, review in rows:
        reversed_amount = -(amount * source[0] // source[1])
        cursor = await conn.execute("""INSERT INTO CREATOR_LEDGER
            (creator_id,earning_id,source_ref,amount_units,kind,available_at,review_required,reverses_id)
            VALUES (?,?,?,?,'reversal',?,?,?)""",
            (creator, earning, source_ref, reversed_amount, available, review, row_id))
        await _report_usage_adjustment(conn, earning, cursor.lastrowid, reversed_amount, "funding_reversal")


async def _report_usage_adjustment(conn, earning_id, ledger_id, amount_units, kind):
    """Keep usage reports consistent; purchase refunds own their sale records."""
    amount = amount_units / UNITS_PER_USD
    await conn.execute("""INSERT INTO CREATOR_EARNINGS
        (creator_id,prompt_id,consumer_id,referral_id,tokens_consumed,gross_amount,
         platform_commission,net_earnings,earning_type,source_ref,pack_id)
        SELECT creator_id,prompt_id,consumer_id,referral_id,0,gross_amount*?/net_earnings,
               platform_commission*?/net_earnings,?,?,?,pack_id
        FROM CREATOR_EARNINGS WHERE id=? AND earning_type IN ('markup','referral') AND net_earnings>0""",
        (amount, amount, amount, kind, f"{kind}:{ledger_id}", earning_id))


async def source_was_reinstated(conn, source_ref):
    return bool(await (await conn.execute("""SELECT 1 FROM REVERSED_FUNDING_SOURCES
        WHERE source_ref=? AND resolution='won'""", (source_ref,))).fetchone())


async def reinstate_source(conn, source_ref):
    """Undo actual dispute debits once, preserving the original earnings hold."""
    if await source_was_reinstated(conn, source_ref):
        return False
    await conn.execute("""INSERT INTO REVERSED_FUNDING_SOURCES(source_ref,resolution) VALUES (?,'won')
        ON CONFLICT(source_ref) DO UPDATE SET resolution='won'""", (source_ref,))
    cursor = await conn.execute("""INSERT INTO CREATOR_LEDGER
        (creator_id,earning_id,source_ref,amount_units,kind,available_at,review_required,reverses_id)
        SELECT creator_id,earning_id,source_ref,-amount_units,'reinstatement',available_at,review_required,id
        FROM CREATOR_LEDGER WHERE source_ref=? AND kind='reversal'
        ON CONFLICT(reverses_id) DO NOTHING RETURNING id,earning_id,amount_units""", (source_ref,))
    for ledger_id, earning_id, amount in await cursor.fetchall():
        await _report_usage_adjustment(conn, earning_id, ledger_id, amount, "funding_reinstatement")
    debits = await (await conn.execute("""SELECT id,user_id,balance_before-balance_after
        FROM TRANSACTIONS WHERE reference_id=?
        AND type IN ('chargeback_reversal','funding_source_reversal')""", (source_ref,))).fetchall()
    for transaction, user, amount in debits:
        if amount <= 0:
            continue
        cursor = await conn.execute("UPDATE USER_DETAILS SET balance=balance+? WHERE user_id=? RETURNING balance", (amount, user))
        after = (await cursor.fetchone())[0]
        await refund_funding(conn, user, f"dispute:{source_ref}:{user}", amount)
        await conn.execute("""INSERT INTO TRANSACTIONS
            (user_id,type,amount,balance_before,balance_after,description,reference_id)
            VALUES (?,'chargeback_reinstatement',?,?,?,'Dispute won; wallet debit restored',?)""",
            (user, amount, after-amount, after, f"reinstatement:{transaction}"))
    disabled = await (await conn.execute("""SELECT disabled_user_id,disabled_session_version
        FROM REVERSED_FUNDING_SOURCES WHERE source_ref=?""", (source_ref,))).fetchone()
    if disabled[0] is not None:
        await conn.execute("""UPDATE USERS SET is_enabled=1
            WHERE id=? AND is_enabled=0 AND session_version=?
            AND NOT EXISTS (SELECT 1 FROM REVERSED_FUNDING_SOURCES
                            WHERE disabled_user_id=? AND resolution!='won')""",
            (disabled[0], disabled[1], disabled[0]))
    return True


async def reverse_wallet_funding(
    conn, user_id, source_ref, target_amount, *, balance_before, disputed_units, paid_units
):
    """Recover from transferred source funds and the payer under one dispute cap."""
    remaining_units = units(target_amount)
    if remaining_units < 0 or not 0 < disputed_units <= paid_units:
        raise ValueError("Invalid dispute recovery amount")

    if remaining_units:
        rows = await (await conn.execute("""SELECT f.user_id,SUM(f.remaining_units),ud.balance
            FROM WALLET_FUNDS f JOIN USER_DETAILS ud ON ud.user_id=f.user_id
            WHERE f.source_ref=? AND f.user_id!=? AND f.remaining_units>0
            GROUP BY f.user_id ORDER BY f.user_id""", (source_ref, user_id))).fetchall()
        for recipient_id, funded_units, balance in rows:
            if not remaining_units:
                break
            balance_units = units(balance or 0)
            recovered_units = min(remaining_units, funded_units * disputed_units // paid_units, balance_units)
            if recovered_units <= 0:
                continue
            recovered = Decimal(recovered_units) / UNITS_PER_USD
            await spend_funding(
                conn, recipient_id, recovered, source_ref=source_ref,
                operation_ref=f"dispute:{source_ref}:{recipient_id}",
            )
            after = (balance_units - recovered_units) / UNITS_PER_USD
            await conn.execute("UPDATE USER_DETAILS SET balance=? WHERE user_id=?", (after, recipient_id))
            await conn.execute("""INSERT INTO TRANSACTIONS
                (user_id,type,amount,balance_before,balance_after,description,reference_id)
                VALUES (?,'funding_source_reversal',?,?,?,'Transferred funding was disputed',?)""",
                (recipient_id, float(recovered), balance, after, source_ref))
            remaining_units -= recovered_units

    payer_balance_units = units(balance_before)
    payer_debit_units = min(remaining_units, max(0, payer_balance_units))
    balance_after = balance_before
    if payer_debit_units:
        row = await (await conn.execute("""SELECT COALESCE(SUM(remaining_units),0)
            FROM WALLET_FUNDS WHERE user_id=? AND source_ref=?""", (user_id, source_ref))).fetchone()
        source_units = min(row[0], payer_debit_units)
        operation_ref = f"dispute:{source_ref}:{user_id}"
        await spend_funding(
            conn, user_id, Decimal(source_units) / UNITS_PER_USD,
            source_ref=source_ref, operation_ref=operation_ref,
        )
        await spend_funding(
            conn, user_id, Decimal(payer_debit_units - source_units) / UNITS_PER_USD,
            operation_ref=operation_ref,
        )
        balance_after = (payer_balance_units - payer_debit_units) / UNITS_PER_USD
        await conn.execute("UPDATE USER_DETAILS SET balance=? WHERE user_id=?", (balance_after, user_id))

    await reverse_source(conn, source_ref, disputed_units=disputed_units, paid_units=paid_units)
    return balance_after
