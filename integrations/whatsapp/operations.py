"""Local operator inspection/requeue; does not force uncertain work to repeat."""
import argparse
import asyncio
import json

from database import get_db_connection
from integrations.whatsapp.durable import enqueue_pending, forget_unbound_receipt, one


async def inspect_receipt(receipt_id):
    async with get_db_connection(readonly=True) as db:
        receipt = await one(db, """SELECT receipt_id,receiver_id,message_sid,state,reason,
            operation_id,user_message_id,assistant_message_id,created_at,updated_at,lease_until
            FROM WHATSAPP_RECEIPTS WHERE receipt_id=?""", (receipt_id,))
        if receipt is None:
            raise ValueError("Receipt not found")
        cursor = await db.execute("""SELECT delivery_id,ordinal,state,provider_sid,provider_status,
            request_started_at,error FROM WHATSAPP_DELIVERIES WHERE receipt_id=? ORDER BY ordinal""", (receipt_id,))
        receipt["deliveries"] = [dict(zip((item[0] for item in cursor.description), row))
                                 for row in await cursor.fetchall()]
        return receipt


async def recover():
    total, after = 0, None
    while True:
        result = await enqueue_pending(after=after)
        total += result["enqueued"]
        after = result["next_cursor"]
        if after is None:
            return {"enqueued": total}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status").add_argument("receipt_id")
    commands.add_parser("recover", help="Enqueue recoverable receipts using the existing broker")
    forget = commands.add_parser("forget-unbound", help="Erase one unbound envelope; retain its anti-replay tombstone")
    forget.add_argument("receiver_id")
    forget.add_argument("receipt_id")
    args = parser.parse_args()
    if args.command == "status":
        operation = inspect_receipt(args.receipt_id)
    elif args.command == "forget-unbound":
        operation = forget_unbound_receipt(args.receiver_id, args.receipt_id)
    else:
        operation = recover()
    result = asyncio.run(operation)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
