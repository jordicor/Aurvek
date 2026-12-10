import asyncio

import stripe
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from billing.amounts import usd_to_cents
from billing.connect import handle_account_updated
from billing.creator_payouts import handle_transfer_failed
from billing.discounts import restore_discount_usage_for_expired_session
from billing.wallet import handle_wallet_chargeback, handle_wallet_checkout_completed
from common import STRIPE_WEBHOOK_SECRET
from database import get_db_connection
from billing.earnings_ledger import reinstate_source
from log_config import logger
from marketplace.payments.checkout_webhooks import (
    MARKETPLACE_CHECKOUT_TYPES,
    handle_marketplace_chargeback,
    handle_marketplace_checkout_completed,
)


router = APIRouter()


@router.post("/api/stripe/webhook")
async def stripe_webhook(request: Request):
    if not STRIPE_WEBHOOK_SECRET:
        raise HTTPException(status_code=503, detail="Webhook not configured")

    payload = await request.body()
    sig_header = request.headers.get("stripe-signature")

    try:
        event = stripe.Webhook.construct_event(payload, sig_header, STRIPE_WEBHOOK_SECRET).to_dict()
    except ValueError as exc:
        logger.error("Stripe webhook: Invalid payload")
        raise HTTPException(status_code=400, detail="Invalid payload") from exc
    except stripe.error.SignatureVerificationError as exc:
        logger.error("Stripe webhook: Invalid signature")
        raise HTTPException(status_code=400, detail="Invalid signature") from exc

    event_type = event["type"]

    if event_type in {"checkout.session.completed", "checkout.session.async_payment_succeeded"}:
        response = await _handle_checkout_session_completed(event["data"]["object"])
        if isinstance(response, Response):
            return response
        return JSONResponse(content=response)

    if event_type == "checkout.session.expired":
        response = await restore_discount_usage_for_expired_session(event["data"]["object"])
        return JSONResponse(content=response)

    if event_type == "account.updated":
        await handle_account_updated(event["data"]["object"])

    elif event_type == "transfer.failed":
        await handle_transfer_failed(event["data"]["object"])

    elif event_type in {"charge.dispute.created", "charge.dispute.closed", "charge.dispute.funds_withdrawn"}:
        dispute = event["data"]["object"]
        if event_type == "charge.dispute.closed" and dispute.get("status") not in {"won", "lost"}:
            return JSONResponse(content={"status": "ignored"})
        response = await _handle_charge_dispute_created(dispute)
        if isinstance(response, Response):
            return response
        if response:
            return JSONResponse(content=response)

    return JSONResponse(content={"status": "success"})


async def _handle_checkout_session_completed(session):
    metadata = session.get("metadata", {}) or {}
    if session.get("payment_status") not in {"paid", "no_payment_required"}:
        return {"status": "pending_payment"}
    amount_total = session.get("amount_total")
    try:
        expected_amount_cents = usd_to_cents(metadata.get("final_amount"))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="Checkout amount does not match the purchase") from exc
    if (
        session.get("currency") != "usd"
        or type(amount_total) is not int
        or amount_total != expected_amount_cents
    ):
        raise HTTPException(status_code=409, detail="Checkout amount does not match the purchase")
    checkout_type = metadata.get("type")

    if checkout_type in MARKETPLACE_CHECKOUT_TYPES:
        return await handle_marketplace_checkout_completed(session, metadata)

    return await handle_wallet_checkout_completed(session)


async def _handle_charge_dispute_created(dispute):
    if dispute.get("status", "").startswith("warning_") or dispute.get("status") == "prevented":
        return {"status": "ignored", "reason": "not_a_chargeback"}
    payment_intent_id = dispute.get("payment_intent")
    logger.warning(
        "Chargeback dispute created: %s, payment_intent=%s",
        dispute.get("id"),
        payment_intent_id,
    )

    if not payment_intent_id:
        return {"status": "ignored", "reason": "missing_payment_intent"}

    try:
        sessions = await asyncio.to_thread(
            stripe.checkout.Session.list,
            payment_intent=payment_intent_id,
            limit=1,
        )
        if not sessions or not sessions.data:
            return {"status": "ignored", "reason": "checkout_session_not_found"}

        session = sessions.data[0].to_dict()
        if dispute.get("status") == "won":
            return await _reinstate_won_dispute(session["id"])
        disputed = dispute["amount"]
        paid = session["amount_total"]
        if (type(disputed) is not int or type(paid) is not int or not 0 < disputed <= paid
                or dispute["currency"] != session["currency"] or session["currency"] != "usd"):
            raise ValueError("Dispute does not match the original USD payment")
        metadata = session.get("metadata", {}) or {}
        if metadata.get("type") in MARKETPLACE_CHECKOUT_TYPES:
            result = await handle_marketplace_chargeback(session, metadata, payment_intent_id,
                                                        disputed_units=disputed, paid_units=paid)
        else:
            result = await handle_wallet_chargeback(session, disputed_units=disputed, paid_units=paid)

        if dispute.get("status") == "lost":
            async with get_db_connection() as conn:
                await conn.execute("UPDATE REVERSED_FUNDING_SOURCES SET resolution='lost' WHERE source_ref=? AND resolution='open'",
                                   (session["id"],))
                await conn.commit()
        return result

    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Error processing chargeback")
        raise HTTPException(status_code=500, detail="Error processing chargeback") from exc


async def _reinstate_won_dispute(source_ref):
    async with get_db_connection() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        if not await reinstate_source(conn, source_ref):
            return {"status": "already_reinstated"}
        # Restore only access withdrawn by this dispute. An earlier administrative
        # revocation stays revoked; creator-funded billing requires reassignment.
        await conn.execute("""UPDATE ENTITLEMENTS SET
            status=json_extract(metadata_json,'$.dispute_previous_status'),
            revoked_at=CASE WHEN json_extract(metadata_json,'$.dispute_previous_status')='active'
                            THEN NULL ELSE revoked_at END,
            updated_at=CURRENT_TIMESTAMP,
            metadata_json=json_set(metadata_json,'$.event','charge.dispute.won')
            WHERE source_ref_type='stripe_session' AND source_ref_id=? AND status='refunded'
              AND json_extract(metadata_json,'$.event')='charge.dispute.created'
              AND json_extract(metadata_json,'$.dispute_previous_status') IN ('active','revoked')""", (source_ref,))
        for table in ("PACK_PURCHASES", "PROMPT_PURCHASES"):
            await conn.execute(f"UPDATE {table} SET status='completed' WHERE payment_reference=? AND status='refunded'", (source_ref,))
        await conn.execute("""INSERT INTO CREATOR_EARNINGS
            (creator_id,prompt_id,consumer_id,referral_id,tokens_consumed,gross_amount,
             platform_commission,net_earnings,earning_type,source_ref,pack_id)
            SELECT creator_id,prompt_id,consumer_id,referral_id,0,-gross_amount,
                   -platform_commission,-net_earnings,'dispute_reinstatement',?,pack_id
            FROM CREATOR_EARNINGS WHERE source_ref=?""", ("reinstatement:"+source_ref, "refund:"+source_ref))
        await conn.commit()
    return {"status": "success"}
