"""Transport receipts; money and conversation content remain native Aurvek data."""

STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS WHATSAPP_RECEIPTS (
        receipt_id TEXT PRIMARY KEY, receiver_id TEXT NOT NULL,
        receiver_version INTEGER NOT NULL, account_sid TEXT NOT NULL,
        receiver_key TEXT NOT NULL, sender TEXT NOT NULL, message_sid TEXT NOT NULL,
        payload_json TEXT, payload_hash TEXT NOT NULL, admission_json TEXT,
        operation_id TEXT, conversation_id INTEGER, user_id INTEGER,
        user_message_id INTEGER, assistant_message_id INTEGER,
        control_reply TEXT, state TEXT NOT NULL DEFAULT 'queued', reason TEXT,
        runtime_started INTEGER NOT NULL DEFAULT 0,
        owner TEXT, lease_until REAL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
        UNIQUE(receiver_id,message_sid)
    )""",
    """CREATE INDEX IF NOT EXISTS idx_whatsapp_receipts_pending
        ON WHATSAPP_RECEIPTS(state,lease_until,created_at)""",
    """CREATE INDEX IF NOT EXISTS idx_whatsapp_receipts_sender
        ON WHATSAPP_RECEIPTS(receiver_id,sender,state,created_at)""",
    """CREATE INDEX IF NOT EXISTS idx_whatsapp_receipts_conversation
        ON WHATSAPP_RECEIPTS(conversation_id)""",
    """CREATE TABLE IF NOT EXISTS WHATSAPP_DELIVERIES (
        delivery_id TEXT PRIMARY KEY, receipt_id TEXT NOT NULL,
        ordinal INTEGER NOT NULL, payload_json TEXT,
        state TEXT NOT NULL DEFAULT 'prepared', provider_sid TEXT UNIQUE,
        provider_status TEXT, provider_result_json TEXT, callback_json TEXT,
        request_started_at REAL, updated_at REAL NOT NULL, error TEXT,
        UNIQUE(receipt_id,ordinal),
        FOREIGN KEY(receipt_id) REFERENCES WHATSAPP_RECEIPTS(receipt_id)
    )""",
    # Keep only an anti-replay tombstone after native source deletion. In-flight
    # guards and callbacks observe it in the same SQLite write transaction.
    """CREATE TRIGGER IF NOT EXISTS whatsapp_receipt_message_deleted
        BEFORE DELETE ON MESSAGES BEGIN
        UPDATE WHATSAPP_DELIVERIES SET payload_json=NULL,provider_result_json=NULL,
            callback_json=NULL,state='deleted' WHERE receipt_id IN (
            SELECT receipt_id FROM WHATSAPP_RECEIPTS
            WHERE user_message_id=OLD.id OR assistant_message_id=OLD.id);
        UPDATE WHATSAPP_RECEIPTS SET payload_json=NULL,admission_json=NULL,
            control_reply=NULL,state='deleted',reason='source_deleted',
            sender='',user_id=NULL,conversation_id=NULL,owner=NULL,lease_until=NULL
            WHERE user_message_id=OLD.id OR assistant_message_id=OLD.id;
        END""",
    """CREATE TRIGGER IF NOT EXISTS whatsapp_receipt_conversation_deleted
        BEFORE DELETE ON CONVERSATIONS BEGIN
        UPDATE WHATSAPP_DELIVERIES SET payload_json=NULL,provider_result_json=NULL,
            callback_json=NULL,state='deleted' WHERE receipt_id IN (
            SELECT receipt_id FROM WHATSAPP_RECEIPTS WHERE conversation_id=OLD.id);
        UPDATE WHATSAPP_RECEIPTS SET payload_json=NULL,admission_json=NULL,
            control_reply=NULL,state='deleted',reason='source_deleted',
            sender='',user_id=NULL,conversation_id=NULL,owner=NULL,lease_until=NULL WHERE conversation_id=OLD.id;
        END""",
)


async def ensure_schema(connection):
    for statement in STATEMENTS:
        await connection.execute(statement)
