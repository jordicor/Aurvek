"""Fund native media before dispatch and settle authoritative provider usage."""

import asyncio
import math

from billing import usage_reservations as ledger
from integrations.telephony.gemini_live_billing import calculate_api_cost


class LiveUsageMeter:
    def __init__(self, *, user_id, prompt_id, kind, byok=False):
        self.user_id, self.prompt_id = user_id, prompt_id
        self.kind, self.byok = kind, byok
        self.reservation = None
        self.api_cost = 0.0
        self.tokens = 0
        self.reserved = 0.0
        self.seconds = 0.0
        self._connection_seconds = {}
        self.seen = set()
        self.started = False
        self._lock = asyncio.Lock()
        self._pending_observations = []

    async def cover(self):
        async with self._lock:
            await self._cover()

    async def _cover(self):
        # Gemini's entire bounded 128k context at its highest input rate,
        # plus 2048 output tokens; GPT Live has at most 30s between checks.
        headroom = .5 if self.kind == "gemini_live" else .05
        amount = await ledger.estimate_customer_charge_from_api_cost(
            user_id=self.user_id, prompt_id=self.prompt_id,
            api_cost=0 if self.byok else self.api_cost + headroom,
            maximum_tokens=self.tokens + (133120 if self.kind == "gemini_live" else 0))
        if self.reservation is None:
            self.reservation = await ledger.reserve_ai_usage(user_id=self.user_id, maximum_amount=amount)
        elif amount > self.reserved:
            await ledger.extend_ai_reservation(reservation_id=self.reservation, user_id=self.user_id,
                                               additional_amount=amount - self.reserved)
        self.reserved = max(amount, self.reserved)

    async def provider_started(self):
        if self.reservation and not self.started:
            await ledger.mark_ai_reservation_provider_started(reservation_id=self.reservation, user_id=self.user_id)
        self.started = True

    async def observe(self, event):
        async with self._lock:
            self._pending_observations.append(event)
            write = asyncio.create_task(self._drain_observations())
            try:
                await asyncio.shield(write)
            except asyncio.CancelledError:
                await asyncio.shield(write)
                raise

    async def _drain_observations(self):
        while self._pending_observations:
            await self._observe(self._pending_observations[0])
            self._pending_observations.pop(0)

    async def _observe(self, event):
        if self.kind == "gemini_live":
            usage, key = event["usage"], event["usage_id"]
            inputs, outputs = usage.input_tokens, usage.output_tokens
            cost = calculate_api_cost(usage)
        else:
            seconds = float(event["usage"]["seconds"])
            connection = event.get("provider_session_id") or "initial"
            key = f"{connection}:seconds:{seconds}"
            if key in self.seen:
                return
            previous = self._connection_seconds.get(connection, 0.0)
            if not math.isfinite(seconds) or seconds < previous:
                raise ValueError("Live usage moved backwards")
            inputs = outputs = 0
            cost = (seconds - previous) * .05 / 60
        if key in self.seen:
            return
        if self.reservation:
            await ledger.accumulate_ai_reservation_usage(
                reservation_id=self.reservation, user_id=self.user_id,
                input_tokens=inputs, output_tokens=outputs,
                component={"input_tokens": inputs, "output_tokens": outputs,
                           "input_cost_per_million": 0, "output_cost_per_million": 0,
                           "prompt_id": self.prompt_id, "byok": self.byok,
                           "override_api_cost": 0 if self.byok else cost,
                           "idempotency_key": key})
        # A canceled or failed ledger write remains retryable. If its commit
        # raced cancellation, the durable idempotency key resolves that retry.
        self.seen.add(key)
        if self.kind != "gemini_live":
            self._connection_seconds[connection] = seconds
            self.seconds += seconds - previous
        self.api_cost += cost
        self.tokens += inputs + outputs

    async def close(self, *, confirmed):
        async with self._lock:
            await self._close(confirmed=confirmed)

    async def _close(self, *, confirmed):
        # Gemini turn usage has already left its event queue. Keep and retry a
        # failed write here before settlement; never silently lose that turn.
        await self._drain_observations()
        if not self.reservation:
            return
        if not self.started or confirmed and not self.seen:
            await ledger.refund_fixed_usage(self.reservation)
        elif confirmed:
            await ledger.settle_accumulated_ai_reservation_usage(
                reservation_id=self.reservation, user_id=self.user_id,
                input_cost_per_million=0, output_cost_per_million=0,
                prompt_id=self.prompt_id, byok=self.byok)
        # An unconfirmed provider boundary remains reserved for reconciliation.
