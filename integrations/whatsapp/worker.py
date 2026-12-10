"""Dramatiq execution around the existing application messaging runtime."""
from __future__ import annotations

import json
import os
import time

from database import get_db_connection
from integrations.applications.channel_models import ChannelAdmission
from integrations.applications.channels import get_application_channel_service
from integrations.applications.messaging import ApplicationMessagingState, application_messaging_turn
from integrations.embed.models import EmbedError
from integrations.whatsapp import durable


async def receiver_client(receiver_id, *, allow_disabled=False):
    from twilio_async import AsyncTwilioClient
    receiver = await get_application_channel_service().get_receiver(receiver_id)
    if receiver is None or receiver.channel != "whatsapp" or (not receiver.enabled and not allow_disabled):
        raise EmbedError("channel_receiver_unavailable", 403)
    if receiver.twilio_integration_id:
        from integrations.telephony.integrations import resolve_account
        account = await resolve_account(receiver.twilio_integration_id, allow_inactive=allow_disabled)
        if (account.app_id, account.account_sid) != (receiver.app_id, receiver.provider_account_id):
            raise EmbedError("channel_receiver_mismatch", 403)
        token = account.auth_token
    else:
        token = os.environ.get(receiver.twilio_auth_token_env or "", "")
    if not token:
        raise EmbedError("channel_authentication_unavailable", 503)
    return receiver, token, AsyncTwilioClient(receiver.provider_account_id, token)


async def operation_for(receipt, state):
    from integrations.applications.billing import admit_application_billing_in_transaction, load_application_operation
    async with get_db_connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        row = await durable.owned(db, receipt["receipt_id"], receipt["owner"])
        scope = await state.service.revalidate(db, state.admission)
        if row["operation_id"]:
            operation = await load_application_operation(db, row["operation_id"])
        else:
            operation = await admit_application_billing_in_transaction(db, scope)
            await db.execute("UPDATE WHATSAPP_RECEIPTS SET operation_id=? WHERE receipt_id=?",
                             (operation.operation_id, row["receipt_id"]))
        await db.commit()
        return operation


async def run_receipt(receipt_id):
    from common import PRIMARY_APP_DOMAIN
    from integrations.whatsapp.routes import _process_whatsapp_message
    receipt = await durable.claim(receipt_id)
    if receipt is None:
        return
    client, state = None, None
    try:
        receiver, _, client = await receiver_client(receipt["receiver_id"])
        if not receiver.whatsapp_durable:
            raise EmbedError("whatsapp_durable_disabled", 403)
        if (receiver.version != receipt["receiver_version"]
                or receiver.provider_account_id != receipt["account_sid"]
                or receiver.receiver_key != receipt["receiver_key"]):
            raise EmbedError("channel_receiver_changed", 403)
        if time.time() >= receipt["created_at"] + durable.SERVICE_WINDOW:
            raise durable.ReceiptHeld("service_window_expired")
        if receipt["admission_json"]:
            state = ApplicationMessagingState(get_application_channel_service(),
                ChannelAdmission.from_dict(json.loads(receipt["admission_json"])))
            receipt = await durable.prepare_command(receipt, state)
            if receipt["control_reply"] is None:
                state.operation = await operation_for(receipt, state)
            await state.check()
        turn = durable.Turn(receipt, state)
        if receipt["state"] == "working":
            if receipt["control_reply"] is not None:
                await turn.send_message(body=receipt["control_reply"],
                    from_="whatsapp:" + receipt["receiver_key"], to="whatsapp:" + receipt["sender"])
            elif state is None:
                raise EmbedError("application_channel_unavailable", 403)
            else:
                # The middleware's persistent loop runs the same native runtime,
                # reservation guards and commits as the synchronous adapter.
                async with application_messaging_turn(state, operation=state.operation):
                    result = await _process_whatsapp_message(None, json.loads(receipt["payload_json"]),
                        application_state=state, twilio_client=turn, durable_turn=turn)
                if isinstance(result, dict) and result.get("status") in {"denied", "error"}:
                    raise durable.ReceiptHeld("runtime_rejected")
        if receipt["state"] not in {"ready", "delivery_uncertain"}:
            await durable.prepare_response(receipt_id, receipt["owner"])
        await durable.deliver(receipt_id, receipt["owner"], state, client,
            f"https://{PRIMARY_APP_DOMAIN}/whatsapp/{receipt['receiver_id']}/status")
        await durable.finish(receipt_id, receipt["owner"])
    except (durable.ReceiptHeld, EmbedError) as exc:
        reason = exc.code if isinstance(exc, EmbedError) else str(exc)
        if reason == "runtime_result_uncertain":
            async with get_db_connection(readonly=True) as db:
                committed = await durable.one(db, "SELECT state FROM WHATSAPP_RECEIPTS WHERE receipt_id=?", (receipt_id,))
            if committed and committed["state"] == "committed":
                # The stream may fail after the canonical transaction committed.
                # Retry the actor from that commit, never the provider call.
                await durable.finish(receipt_id, receipt["owner"], reason="runtime_stream_interrupted")
                raise
        status = "delivery_uncertain" if reason == "delivery_result_uncertain" else "held"
        await durable.finish(receipt_id, receipt["owner"], state=status, reason=reason)
    except BaseException:
        # A committed reply is recoverable without another generation. A
        # generation with no native commit may have spent money: retain it.
        async with get_db_connection(readonly=True) as db:
            current = await durable.one(db, "SELECT state,runtime_started FROM WHATSAPP_RECEIPTS WHERE receipt_id=?", (receipt_id,))
        uncertain = current and current["state"] == "working" and current["runtime_started"]
        await durable.finish(receipt_id, receipt["owner"], state="held" if uncertain else None,
                             reason="runtime_result_uncertain" if uncertain else "worker_interrupted")
        raise
    finally:
        if client is not None:
            await client.close()
