"""Durable WhatsApp transport, using native chat commits and billing operations.

No provider result is inferred from a queue acknowledgement. A crashed runtime
without a native commit and a POST without a known result both stop for review.
"""
from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import secrets
import time

from database import get_db_connection
from integrations.embed.models import EmbedError

WORKER_TIMEOUT = 28_800  # Matches the existing long-running Dramatiq actors.
LEASE_SECONDS = WORKER_TIMEOUT + 60
SERVICE_WINDOW = 86_400
TERMINAL = {"submitted", "held", "media_pending", "identity_pending", "deleted"}


class ReceiptHeld(RuntimeError):
    """The receipt is retained; no implicit regeneration or resend is allowed."""


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def has_media(data):
    return str(data.get("NumMedia", "0")) != "0" or any(key.startswith("MediaUrl") for key in data)


async def check_receiver(db, receipt):
    receiver = await one(db, "SELECT enabled,version,config_json FROM APPLICATION_CHANNEL_RECEIVERS WHERE receiver_id=?",
                         (receipt["receiver_id"],))
    if not receiver or not receiver["enabled"] or receiver["version"] != receipt["receiver_version"]:
        raise EmbedError("channel_receiver_changed", 403)
    if not json.loads(receiver["config_json"]).get("whatsapp_durable", False):
        raise EmbedError("whatsapp_durable_disabled", 403)


async def one(connection, sql, args=()):
    cursor = await connection.execute(sql, args)
    row = await cursor.fetchone()
    return dict(zip((item[0] for item in cursor.description), row)) if row else None


async def existing(receiver_id, message_sid, data):
    async with get_db_connection(readonly=True) as db:
        row = await one(db, "SELECT * FROM WHATSAPP_RECEIPTS WHERE receiver_id=? AND message_sid=?",
                        (receiver_id, message_sid))
    if row and row["payload_hash"] != hashlib.sha256(encoded(dict(data)).encode()).hexdigest():
        raise EmbedError("whatsapp_event_conflict", 409)
    return row


async def accept(receiver, envelope, data):
    """Commit routing/control effects and their complete receipt before ACK."""
    from integrations.applications.channels import get_application_channel_service
    from integrations.applications.messaging import ApplicationMessagingState, normalize_application_command, resolve_messaging
    from integrations.whatsapp.ingress import allow_control_reply
    service = get_application_channel_service()
    payload = encoded(dict(data))
    digest = hashlib.sha256(payload.encode()).hexdigest()
    now = time.time()
    async with service.store.transaction() as db:
        prior = await one(db, "SELECT * FROM WHATSAPP_RECEIPTS WHERE receiver_id=? AND message_sid=?",
                          (receiver.receiver_id, envelope.event_id))
        if prior:
            if prior["payload_hash"] != digest:
                raise EmbedError("whatsapp_event_conflict", 409)
            return prior
        await check_receiver(db, {"receiver_id": receiver.receiver_id, "receiver_version": receiver.version})
        legacy = await one(db, "SELECT 1 FROM WHATSAPP_PROCESSED_MESSAGES WHERE message_sid=?",
                           (envelope.event_id,))
        if legacy:
            # The historical adapter already claimed this event. Do not copy
            # its source or run it again after opt-in (or marker expiry).
            receipt_id = secrets.token_urlsafe(24)
            await db.execute("""INSERT INTO WHATSAPP_RECEIPTS
                (receipt_id,receiver_id,receiver_version,account_sid,receiver_key,sender,message_sid,
                 payload_hash,state,reason,created_at,updated_at) VALUES (?,?,?,?,?,'',?,?,'held',?,?,?)""",
                (receipt_id, receiver.receiver_id, receiver.version, envelope.provider_account_id,
                 envelope.receiver_key, envelope.event_id, digest, "legacy_event_claimed", now, now))
            return await one(db, "SELECT * FROM WHATSAPP_RECEIPTS WHERE receipt_id=?", (receipt_id,))
        state, reply = None, None
        if has_media(data):
            resolution = await service.resolve_inbound(envelope, connection=db, existing_only=True)
            if resolution.admission:
                state = ApplicationMessagingState(service, resolution.admission)
        elif envelope.provider_identity.startswith("+"):
            # Native consumed_event_id and route changes share the receipt's
            # transaction. A crash cannot leave a consumed link without its ACK.
            state, reply = await resolve_messaging(envelope, str(data.get("Body") or ""),
                connection=db, private_context_labels=False)
        admission = state.admission if state is not None else None
        if admission is not None:
            await state.service.revalidate(db, admission)
        status, reason = "queued", None
        # Provider URLs are evidence, not retained media bytes. Attach existing
        # authority so native deletion reaches the complete pending envelope.
        if has_media(data):
            status, reason = "media_pending", "media_ingestion_pending"
        elif not envelope.provider_identity.startswith("+"):
            status, reason = "identity_pending", "opaque_identity_binding_pending"
        elif (admission is not None and admission.response_mode != "text"
              and normalize_application_command(str(data.get("Body") or "")).lower() != "!text"):
            status, reason = "held", "voice_delivery_pending"
        elif admission is None and reply is None:
            raise EmbedError("application_channel_unavailable", 403)
        if reply is not None and not await allow_control_reply(data, connected=state is not None):
            reply, status, reason = "", "held", "control_reply_suppressed"
        receipt_id = secrets.token_urlsafe(24)
        await db.execute("""INSERT INTO WHATSAPP_RECEIPTS
            (receipt_id,receiver_id,receiver_version,account_sid,receiver_key,sender,message_sid,
             payload_json,payload_hash,admission_json,conversation_id,user_id,control_reply,
             state,reason,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (receipt_id, receiver.receiver_id, receiver.version, envelope.provider_account_id,
             envelope.receiver_key, envelope.provider_identity, envelope.event_id, payload, digest,
             encoded(admission.as_dict()) if admission else None,
             admission.scope.conversation_id if admission else None,
             admission.scope.user_id if admission else None, reply, status, reason, now, now))
        return await one(db, "SELECT * FROM WHATSAPP_RECEIPTS WHERE receipt_id=?", (receipt_id,))


async def enqueue(receipt_id):
    from tasks import whatsapp_receipt_task
    # Broker errors propagate to the webhook (503); the receipt is not removed.
    whatsapp_receipt_task.send(receipt_id)


async def enqueue_pending(*, limit=100, after=None):
    """Bounded recovery for the existing startup/operations path, with a cursor."""
    limit = max(1, min(int(limit), 500))
    async with get_db_connection(readonly=True) as db:
        cursor = await db.execute("""SELECT receipt_id FROM WHATSAPP_RECEIPTS
            WHERE state IN ('queued','working','committed','ready','delivery_uncertain')
              AND (lease_until IS NULL OR lease_until<?) AND receipt_id>?
            ORDER BY receipt_id LIMIT ?""", (time.time(), after or "", limit))
        ids = [row[0] for row in await cursor.fetchall()]
    for receipt_id in ids:
        await enqueue(receipt_id)
    return {"enqueued": len(ids), "next_cursor": ids[-1] if len(ids) == limit else None}


async def claim(receipt_id):
    now, owner = time.time(), secrets.token_urlsafe(24)
    async with get_db_connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        row = await one(db, "SELECT * FROM WHATSAPP_RECEIPTS WHERE receipt_id=?", (receipt_id,))
        if not row or row["state"] in TERMINAL:
            return None
        if (row["lease_until"] or 0) > now:
            # A broker redelivery can precede a dead worker's lease expiry.
            # Keep it queued rather than ACKing the only remaining recovery job.
            raise ReceiptHeld("receipt_busy")
        if row["state"] == "working" and row["runtime_started"]:
            await db.execute("""UPDATE WHATSAPP_RECEIPTS SET state='held',reason='runtime_result_uncertain',
                owner=NULL,lease_until=NULL,updated_at=? WHERE receipt_id=?""", (now, receipt_id))
            await db.commit()
            return None
        # Serialize input for a sender and for its frozen conversation across
        # processes. A duplicate broker message cannot steal a live owner.
        busy = await one(db, """SELECT 1 FROM WHATSAPP_RECEIPTS WHERE receipt_id!=?
            AND (lease_until>? OR state IN ('queued','working','committed','ready')
                 AND (created_at<? OR created_at=? AND receipt_id<?))
            AND (receiver_id=? AND sender=? OR conversation_id=?) LIMIT 1""",
            (receipt_id, now, row["created_at"], row["created_at"], receipt_id,
             row["receiver_id"], row["sender"], row["conversation_id"]))
        if busy:
            raise ReceiptHeld("sender_busy")
        await db.execute("""UPDATE WHATSAPP_RECEIPTS SET owner=?,lease_until=?,updated_at=?,
            state=CASE WHEN state='queued' THEN 'working' ELSE state END WHERE receipt_id=?""",
            (owner, now + LEASE_SECONDS, now, receipt_id))
        await db.commit()
        return await one(db, "SELECT * FROM WHATSAPP_RECEIPTS WHERE receipt_id=?", (receipt_id,))


async def owned(db, receipt_id, owner):
    row = await one(db, "SELECT * FROM WHATSAPP_RECEIPTS WHERE receipt_id=?", (receipt_id,))
    if (not row or row["owner"] != owner or row["state"] == "deleted"
            or (row["lease_until"] or 0) <= time.time()):
        raise ReceiptHeld("receipt_owner_changed")
    return row


async def finish(receipt_id, owner, *, state=None, reason=None):
    async with get_db_connection() as db:
        await db.execute("""UPDATE WHATSAPP_RECEIPTS SET state=COALESCE(?,state),reason=?,
            owner=NULL,lease_until=NULL,updated_at=? WHERE receipt_id=? AND owner=? AND state!='deleted'""",
            (state, reason, time.time(), receipt_id, owner))
        await db.commit()


async def append_delivery(db, receipt, ordinal, payload):
    serialized = encoded(payload)
    old = await one(db, "SELECT * FROM WHATSAPP_DELIVERIES WHERE receipt_id=? AND ordinal=?",
                    (receipt["receipt_id"], ordinal))
    if old:
        if old["payload_json"] != serialized:
            raise ReceiptHeld("delivery_plan_changed")
        return old
    delivery_id = secrets.token_urlsafe(24)
    await db.execute("""INSERT INTO WHATSAPP_DELIVERIES
        (delivery_id,receipt_id,ordinal,payload_json,updated_at) VALUES (?,?,?,?,?)""",
        (delivery_id, receipt["receipt_id"], ordinal, serialized, time.time()))
    return await one(db, "SELECT * FROM WHATSAPP_DELIVERIES WHERE delivery_id=?", (delivery_id,))


async def prepare_command(receipt, state):
    """Store a native command's result and new route together, without billing AI."""
    from integrations.applications.messaging import application_command, normalize_application_command
    if receipt["state"] != "working" or receipt["control_reply"] is not None:
        return receipt
    text = json.loads(receipt["payload_json"]).get("Body") or ""
    if not normalize_application_command(text).startswith("!"):
        return receipt
    user = await state.service.store._load_user(state.admission.scope.user_id)
    async with state.service.store.transaction() as db:
        row = await owned(db, receipt["receipt_id"], receipt["owner"])
        await check_receiver(db, row)
        reply = await application_command(state, text, row["message_sid"],
            translator=user, allow_voice=False, connection=db)
        await db.execute("""UPDATE WHATSAPP_RECEIPTS SET admission_json=?,conversation_id=?,
            user_id=?,control_reply=?,updated_at=? WHERE receipt_id=?""",
            (encoded(state.admission.as_dict()), state.admission.scope.conversation_id,
             state.admission.scope.user_id, reply, time.time(), row["receipt_id"]))
        return await one(db, "SELECT * FROM WHATSAPP_RECEIPTS WHERE receipt_id=?", (row["receipt_id"],))


async def forget_unbound_receipt(receiver_id, receipt_id):
    """Erase one unbound envelope, keeping only the anti-replay tombstone.

    Bound sources use native conversation/message deletion and its triggers.
    This local operator action cannot select an entire sender or receiver.
    """
    async with get_db_connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        row = await one(db, "SELECT * FROM WHATSAPP_RECEIPTS WHERE receiver_id=? AND receipt_id=?",
                        (receiver_id, receipt_id))
        if not row:
            raise ValueError("Receipt not found for this receiver")
        if row["admission_json"] or row["conversation_id"] is not None or row["user_id"] is not None:
            raise ValueError("Delete the bound source through its native conversation")
        await db.execute("""UPDATE WHATSAPP_DELIVERIES SET payload_json=NULL,provider_result_json=NULL,
            callback_json=NULL,state='deleted' WHERE receipt_id=?""", (receipt_id,))
        await db.execute("""UPDATE WHATSAPP_RECEIPTS SET payload_json=NULL,admission_json=NULL,
            control_reply=NULL,state='deleted',reason='source_deleted',sender='',user_id=NULL,
            conversation_id=NULL,owner=NULL,lease_until=NULL,updated_at=? WHERE receipt_id=?""",
            (time.time(), receipt_id))
        await db.commit()
    return {"receipt_id": receipt_id, "state": "deleted"}


class Turn:
    """Narrow runtime hook; a canonical commit is the only generation receipt."""
    def __init__(self, receipt, state):
        self.receipt_id = receipt["receipt_id"]
        self.event_key = receipt["receiver_id"] + ":" + receipt["message_sid"]
        self.owner = receipt["owner"]
        self.state = state
        self.ordinal = 0

    async def before_runtime(self):
        async with get_db_connection() as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await owned(db, self.receipt_id, self.owner)
            if row["runtime_started"]:
                raise ReceiptHeld("runtime_already_started")
            await db.execute("UPDATE WHATSAPP_RECEIPTS SET runtime_started=1 WHERE receipt_id=?", (self.receipt_id,))
            await db.commit()

    def attach(self, context):
        original_guard, original_commit = context.commit_guard, context.on_commit_in_transaction
        original_recovery = context.recover_stale_context

        async def guard(current, db):
            from integrations.applications.billing import revalidate_application_operation
            await owned(db, self.receipt_id, self.owner)
            await revalidate_application_operation(self.state.operation, connection=db)
            return await original_guard(current, db) if original_guard else True

        async def committed(commit, db):
            await owned(db, self.receipt_id, self.owner)
            if original_commit:
                await original_commit(commit, db)
            if commit.user_message_id is None or commit.assistant_message_id is None:
                raise ReceiptHeld("complete_native_commit_required")
            await db.execute("""UPDATE WHATSAPP_RECEIPTS SET state='committed',
                user_message_id=?,assistant_message_id=?,updated_at=? WHERE receipt_id=? AND owner=?""",
                (commit.user_message_id, commit.assistant_message_id, time.time(), self.receipt_id, self.owner))

        async def recover(current):
            recovered = await original_recovery(current)
            return self.attach(recovered) if recovered is not None else None

        return replace(context, commit_guard=guard, on_commit_in_transaction=committed,
                       recover_stale_context=recover if original_recovery else None)

    async def send_message(self, *, body=None, from_, to, media_url=None):
        """Stage a native control reply; this is not a Twilio API result."""
        if media_url:
            raise ReceiptHeld("media_delivery_pending")
        async with get_db_connection() as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await owned(db, self.receipt_id, self.owner)
            if (from_, to) != ("whatsapp:" + row["receiver_key"], "whatsapp:" + row["sender"]):
                raise ReceiptHeld("delivery_address_changed")
            await append_delivery(db, row, self.ordinal, {"body": body, "from_": from_, "to": to})
            await db.commit()
        self.ordinal += 1


async def prepare_response(receipt_id, owner):
    """Use stored native output on initial delivery and recovery alike."""
    from integrations.delivery import chunk_whatsapp_response, parse_structured_whatsapp_content
    async with get_db_connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        row = await owned(db, receipt_id, owner)
        if row["state"] == "committed":
            output = await one(db, """SELECT message FROM MESSAGES WHERE id=? AND user_id=?
                AND conversation_id=? AND type='bot'""",
                (row["assistant_message_id"], row["user_id"], row["conversation_id"]))
            source = await one(db, "SELECT id FROM MESSAGES WHERE id=?", (row["user_message_id"],))
            if not output or not source:
                raise ReceiptHeld("native_source_missing")
            text = output["message"]
            # Native structured/media output stays pending in this text-only
            # increment. Never drop blocks or turn a URL into an attachment.
            try:
                parsed = json.loads(text)
            except (ValueError, TypeError):
                parsed = None
            structured = parse_structured_whatsapp_content(parsed)
            if structured is not None:
                blocks = structured if isinstance(structured, list) else [structured]
                if not all(isinstance(item, dict) and item.get("type") == "text"
                           and isinstance(item.get("text"), str) for item in blocks):
                    raise ReceiptHeld("structured_delivery_pending")
                text = "\n".join(item["text"] for item in blocks)
            chunks = await chunk_whatsapp_response(text)
            for index, chunk in enumerate(chunks):
                await append_delivery(db, row, index, {"body": chunk,
                    "from_": "whatsapp:" + row["receiver_key"], "to": "whatsapp:" + row["sender"]})
        count = await one(db, "SELECT COUNT(*) AS n FROM WHATSAPP_DELIVERIES WHERE receipt_id=?", (receipt_id,))
        if not count["n"]:
            raise ReceiptHeld("runtime_without_deliverable_result")
        await db.execute("UPDATE WHATSAPP_RECEIPTS SET state='ready',updated_at=? WHERE receipt_id=?",
                         (time.time(), receipt_id))
        await db.commit()


STATUS_ORDER = {"accepted": 0, "queued": 0, "sending": 1, "sent": 2, "delivered": 3, "read": 4}


async def record_status(db, delivery, sid, status, *, result=None, callback=None):
    if not sid or status not in {*STATUS_ORDER, "failed", "undelivered", "canceled"}:
        raise ReceiptHeld("invalid_provider_receipt")
    if delivery["provider_sid"] not in (None, sid):
        raise ReceiptHeld("provider_message_changed")
    old_status = delivery["provider_status"]
    if old_status in {"failed", "undelivered", "canceled"} and STATUS_ORDER.get(status, -1) < 3:
        status = old_status
    elif (old_status in {"delivered", "read"} or status in STATUS_ORDER) and STATUS_ORDER.get(old_status, -1) > STATUS_ORDER.get(status, -1):
        status = old_status
    state = "failed" if status in {"failed", "undelivered", "canceled"} else status
    if state in {"accepted", "queued", "sending"}:
        state = "submitted"
    await db.execute("""UPDATE WHATSAPP_DELIVERIES SET provider_sid=?,provider_status=?,state=?,
        provider_result_json=COALESCE(?,provider_result_json),callback_json=COALESCE(?,callback_json),
        updated_at=?,error=NULL WHERE delivery_id=? AND state!='deleted'""",
        (sid, status, state, encoded(result) if result is not None else None,
         encoded(callback) if callback is not None else None, time.time(), delivery["delivery_id"]))
    await sync_native_delivery(db, delivery["receipt_id"])


async def sync_native_delivery(db, receipt_id):
    await db.execute("""UPDATE MESSAGE_CHANNEL_PROVENANCE SET delivery_state=(
        CASE WHEN EXISTS(SELECT 1 FROM WHATSAPP_DELIVERIES WHERE receipt_id=? AND state='failed') THEN 'failed'
             WHEN NOT EXISTS(SELECT 1 FROM WHATSAPP_DELIVERIES WHERE receipt_id=? AND state NOT IN ('sent','delivered','read')) THEN 'sent'
             ELSE 'pending' END),updated_at=CURRENT_TIMESTAMP
        WHERE message_id=(SELECT assistant_message_id FROM WHATSAPP_RECEIPTS WHERE receipt_id=?)""",
        (receipt_id, receipt_id, receipt_id))


async def apply_callback(receiver, delivery_id, data):
    """Call only after SDK signature validation with this receiver's credential."""
    async with get_db_connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        delivery = await one(db, "SELECT * FROM WHATSAPP_DELIVERIES WHERE delivery_id=?", (delivery_id,))
        receipt = await one(db, "SELECT * FROM WHATSAPP_RECEIPTS WHERE receipt_id=?",
                            (delivery["receipt_id"],)) if delivery else None
        if (not receipt or receipt["receiver_id"] != receiver.receiver_id
                or data.get("AccountSid") != receipt["account_sid"]
                or data.get("From") != "whatsapp:" + receipt["receiver_key"]):
            raise EmbedError("whatsapp_callback_mismatch", 403)
        if receipt["state"] == "deleted":
            return receipt["receipt_id"]
        if data.get("To") != "whatsapp:" + receipt["sender"]:
            raise EmbedError("whatsapp_callback_mismatch", 403)
        if delivery["request_started_at"] is None:
            raise EmbedError("whatsapp_callback_unrequested", 409)
        await record_status(db, delivery, data.get("MessageSid"), data.get("MessageStatus"), callback=dict(data))
        if receipt["state"] == "delivery_uncertain":
            await db.execute("UPDATE WHATSAPP_RECEIPTS SET state='ready' WHERE receipt_id=?", (receipt["receipt_id"],))
        await db.commit()
        return receipt["receipt_id"]


async def deliver(receipt_id, owner, state, client, callback_base):
    """Each POST is preceded by a durable marker; ambiguous POSTs never replay."""
    from twilio_async import TwilioAPIError
    while True:
        if state is not None:
            await state.check(delivery=True)
        async with get_db_connection() as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await owned(db, receipt_id, owner)
            await check_receiver(db, row)
            if time.time() >= row["created_at"] + SERVICE_WINDOW:
                raise ReceiptHeld("service_window_expired")
            item = await one(db, """SELECT * FROM WHATSAPP_DELIVERIES WHERE receipt_id=?
                AND state NOT IN ('submitted','sent','delivered','read') ORDER BY ordinal LIMIT 1""", (receipt_id,))
            if item is None:
                await db.execute("UPDATE WHATSAPP_RECEIPTS SET state='submitted' WHERE receipt_id=?", (receipt_id,))
                await db.commit()
                return
            if item["state"] != "prepared":
                raise ReceiptHeld("delivery_result_uncertain" if item["state"] in {"requesting", "uncertain"} else "delivery_failed")
            # Revalidate under the same lock as deletion and the request marker.
            if state is not None:
                await state.service.revalidate(db, state.admission, require_current_identity=True)
                if state.operation is not None:
                    from integrations.applications.billing import revalidate_application_operation
                    await revalidate_application_operation(state.operation, connection=db)
            await db.execute("UPDATE WHATSAPP_DELIVERIES SET state='requesting',request_started_at=?,updated_at=? WHERE delivery_id=?",
                             (time.time(), time.time(), item["delivery_id"]))
            await db.commit()
        result = None
        try:
            result = await client.send_message(**json.loads(item["payload_json"]),
                status_callback=callback_base + "/" + item["delivery_id"])
            async with get_db_connection() as db:
                await db.execute("BEGIN IMMEDIATE")
                await owned(db, receipt_id, owner)
                current = await one(db, "SELECT * FROM WHATSAPP_DELIVERIES WHERE delivery_id=?", (item["delivery_id"],))
                await record_status(db, current, result.get("sid"), result.get("status"), result=result)
                await db.commit()
        except Exception as exc:
            definite = isinstance(exc, TwilioAPIError) and 400 <= exc.status_code < 500
            async with get_db_connection() as db:
                await db.execute("""UPDATE WHATSAPP_DELIVERIES SET state=?,error=?,updated_at=?,
                    provider_result_json=COALESCE(?,provider_result_json)
                    WHERE delivery_id=? AND state='requesting' AND provider_sid IS NULL""",
                    ("failed" if definite else "uncertain", type(exc).__name__, time.time(),
                     encoded(result) if result is not None else None, item["delivery_id"]))
                await sync_native_delivery(db, receipt_id)
                await db.commit()
                current = await one(db, "SELECT state FROM WHATSAPP_DELIVERIES WHERE delivery_id=?", (item["delivery_id"],))
            # A signed callback can win the race with a lost POST response.
            if current["state"] not in {"submitted", "sent", "delivered", "read"}:
                raise ReceiptHeld("delivery_failed" if definite else "delivery_result_uncertain") from exc
