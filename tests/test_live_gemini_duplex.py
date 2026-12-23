"""Offline wire, renewal, and wallet checks for Live Interactions."""

import asyncio
import base64
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest

from billing import usage_reservations as ledger
from integrations.live.billing import LiveUsageMeter
from integrations.live.errors import LiveContinuityError
from integrations.live.gemini_duplex import GeminiLiveDuplexClient
from integrations.telephony.gemini_live_billing import calculate_duplex_api_cost
from tests.financial_fixtures import billing_db


class Socket:
    def __init__(self, *, usage=None, rotate_on_complete=False):
        self.incoming = asyncio.Queue()
        self.sent = []
        self.closed = False
        self.close_code = None
        self.audio_sent = asyncio.Event()
        self.usage = {"total_audio_seconds": 20} if usage is None else usage
        self.rotate_on_complete = rotate_on_complete

    def event(self, **value):
        self.incoming.put_nowait(SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=json.dumps(value)))

    def rotate(self):
        self.event(event_type="interaction.requires_reconnection")
        self.close_code = 1000
        self.incoming.put_nowait(SimpleNamespace(type=aiohttp.WSMsgType.CLOSE, data=1000))

    async def send_json(self, value):
        self.sent.append(value)
        kind = value["event_type"]
        if kind == "interaction.create":
            self.event(event_type="interaction.created", interaction_id="duplex-test")
        elif kind == "interaction.connect":
            self.event(event_type="interaction.connected")
        elif kind == "input.audio.append":
            self.audio_sent.set()
        elif kind == "interaction.complete":
            if self.rotate_on_complete:
                self.rotate()
            else:
                self.event(event_type="interaction.completed", usage=self.usage)

    async def receive(self):
        return await self.incoming.get()

    async def close(self):
        self.closed = True


class Http:
    def __init__(self, sockets):
        self.sockets = sockets
        self.requests = []
        self.closed = False

    async def ws_connect(self, url, **options):
        self.requests.append((url, options))
        return self.sockets[len(self.requests) - 1]

    async def close(self):
        self.closed = True


def client_for(*sockets, history=None, validator=None):
    http = Http(sockets)
    client = GeminiLiveDuplexClient(api_key_provider=lambda: "test-key", http_factory=lambda **_: http,
        resume_validator=validator, session_loader=AsyncMock(return_value={
            "instructions": "Synthetic interview", "audio": {"output": {"voice": "Kore"}},
            "input": history or []}))
    return client, http


async def until(events, kind):
    async with asyncio.timeout(1):
        while True:
            event = await anext(events)
            if event["type"] == kind:
                return event


@pytest.mark.asyncio
async def test_create_clock_camera_overlapping_transcripts_and_owned_tool():
    socket = Socket()
    history = [{"role": "assistant", "content": [{"type": "text", "text": "Reference " * 1500}]}]
    client, http = client_for(socket, history=history)
    await client.connect()
    events = client.events().__aiter__()
    try:
        create = socket.sent[0]
        assert create["model"] == "gemini-live-duplex-1" and create["store"] is False
        assert create["input_mode"] == "silent" and history[0]["content"][0]["text"] in create["input"]
        assert create["generation_config"] == {"thinking_level": "medium",
            "audio_config": {"input_stream": "audio/pcm;rate=16000"}, "speech_config": [{"voice": "Kore"}]}
        assert [tool["name"] for tool in create["tools"]] == ["ask_aurvek"]
        assert http.requests[0][1]["headers"] == {"x-goog-api-key": "test-key"}
        await asyncio.wait_for(socket.audio_sent.wait(), 1)
        assert base64.b64decode(socket.sent[-1]["data"]) == bytes(3200)
        await client.send_audio(b"\x01\x00" * 320)
        assert await client.send_video(b"synthetic-jpeg")
        assert not await client.send_video(b"too-soon")
        socket.event(events=[
            {"event_type": "step.input", "data": "informational"},
            {"event_type": "output.transcript.start", "transcript_id": "u", "source": "user"},
            {"event_type": "output.transcript.start", "transcript_id": "b", "source": "model"},
            {"event_type": "output.transcript.delta", "transcript_id": "u", "transcription_type": "interim", "text": "Draft"},
            {"event_type": "output.transcript.delta", "transcript_id": "b", "transcription_type": "final", "text": "Tell me."},
            {"event_type": "output.transcript.delta", "transcript_id": "u", "transcription_type": "final", "text": "My story."},
            {"event_type": "output.transcript.stop", "transcript_id": "b"},
            {"event_type": "output.transcript.stop", "transcript_id": "u"},
            {"event_type": "output.audio.append", "data": base64.b64encode(bytes(960)).decode()},
            {"event_type": "function_call", "call_id": "a", "name": "ask_aurvek", "arguments": {"request": "Recall the context"}},
        ])
        received = [await asyncio.wait_for(anext(events), 1) for _ in range(4)]
        assert [(event["type"], event.get("delta")) for event in received[:2]] == [
            ("session.output_transcript.delta", "Tell me."), ("session.input_transcript.delta", "My story.")]
        assert base64.b64decode(received[2]["delta"]) == bytes(960)  # No gate inside the adapter.
        assert received[3]["delegation"]["target"] == "client"
        async with client._send_lock:
            submissions = [asyncio.create_task(client.commentary("Verified result", delegation_id="a"))
                           for _ in range(2)]
            await asyncio.sleep(0)
        assert sorted(await asyncio.gather(*submissions)) == [False, True]
        assert sum(value["event_type"] == "function_result" for value in socket.sent) == 1
        result = next(value for value in socket.sent if value["event_type"] == "function_result")
        assert result == {"event_type": "function_result", "call_id": "a", "name": "ask_aurvek",
                          "is_error": False, "result": {"result": "Verified result"}}
    finally:
        await client.close()
    assert client.final_usage_confirmed and socket.closed and http.closed
    assert socket.sent[-1]["event_type"] == "interaction.complete"


@pytest.mark.asyncio
@pytest.mark.parametrize("close_crossing", [False, True])
async def test_announced_rotation_preserves_context_and_completion(close_crossing):
    first, second = Socket(rotate_on_complete=close_crossing), Socket()
    entered, release = asyncio.Event(), asyncio.Event()

    async def validate():
        entered.set()
        await release.wait()

    client, http = client_for(first, second, validator=validate)
    await client.connect()
    events = client.events().__aiter__()
    closing = asyncio.create_task(client.close()) if close_crossing else None
    if not close_crossing:
        first.event(event_type="output.transcript.start", transcript_id="u", source="user")
        first.event(event_type="interaction.requires_reconnection")
        first.event(event_type="output.transcript.delta", transcript_id="u", transcription_type="final", text="Retained before detach.")
        first.close_code = 1000
        first.incoming.put_nowait(SimpleNamespace(type=aiohttp.WSMsgType.CLOSE, data=1000))
    await asyncio.wait_for(entered.wait(), 1)
    assert client.media_paused
    # A stale image must return immediately rather than wait for the new socket.
    assert not await asyncio.wait_for(client.send_video(b"stale-jpeg"), .1)
    assert not await asyncio.wait_for(client.send_audio(bytes(320)), .1)
    release.set()
    if closing:
        await closing
    else:
        assert (await until(events, "session.input_transcript.delta"))["delta"] == "Retained before detach."
        await until(events, "session.connection.resumed")
        await client.close()
    assert len(http.requests) == 2 and first.closed and second.closed and http.closed
    assert second.sent[0] == {"event_type": "interaction.connect", "id": "duplex-test"}
    assert all(value["event_type"] != "input.video.append" for value in second.sent)
    assert second.sent[-1]["event_type"] == "interaction.complete"
    assert client.final_usage_confirmed


@pytest.mark.asyncio
@pytest.mark.parametrize("close_at", ["before_rotation", "validator", "attachment"])
async def test_completion_budget_includes_one_announced_slow_renewal(monkeypatch, close_at):
    from integrations.live import gemini_duplex as runtime
    monkeypatch.setattr(runtime, "CLOSE_TIMEOUT_SECONDS", .02)
    monkeypatch.setattr(runtime, "RECONNECT_TIMEOUT_SECONDS", .2)
    monkeypatch.setattr(runtime, "CONNECT_TIMEOUT_SECONDS", .2)
    first, second = Socket(rotate_on_complete=close_at == "before_rotation"), Socket()
    entered, release = asyncio.Event(), asyncio.Event()

    async def validate():
        if close_at != "attachment":
            entered.set()
            await release.wait()

    client, http = client_for(first, second, validator=validate)
    await client.connect()
    connect = http.ws_connect

    async def slow_connect(*args, **kwargs):
        entered.set()
        await release.wait()
        return await connect(*args, **kwargs)

    if close_at == "attachment":
        http.ws_connect = slow_connect
    closing = asyncio.create_task(client.close()) if close_at == "before_rotation" else None
    if closing is None:
        first.rotate()
    await asyncio.wait_for(entered.wait(), 1)
    if closing is None:
        closing = asyncio.create_task(client.close())
    try:
        await asyncio.sleep(.04)  # Longer than the ordinary completion budget.
        assert not closing.done()
    finally:
        release.set()
        await closing
    assert client.final_usage_confirmed and len(http.requests) == 2 and http.closed


@pytest.mark.asyncio
async def test_terminal_transport_cannot_attach_after_a_delayed_validator():
    first = Socket()
    entered, release = asyncio.Event(), asyncio.Event()

    async def validate():
        entered.set()
        await release.wait()

    client, http = client_for(first, validator=validate)
    await client.connect()
    first.rotate()
    await asyncio.wait_for(entered.wait(), 1)
    client._error = LiveContinuityError("Audio clock timed out")
    client._closed.set()
    release.set()
    await asyncio.wait_for(client._receiver, 1)
    with pytest.raises(LiveContinuityError, match="unconfirmed"):
        await client.close()
    assert len(http.requests) == 1 and http.closed and not client.final_usage_confirmed


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed", [False, True])
@pytest.mark.parametrize("cache_first", [False, True])
async def test_sparse_usage_exact_wallet_and_unconfirmed_reserve(billing_db, monkeypatch, confirmed, cache_first):
    import common
    monkeypatch.setattr(common, "get_db_connection", ledger.get_db_connection)
    monkeypatch.setattr(common, "get_pricing_config", AsyncMock(return_value={
        "margin_free": 0, "margin_paid": 0, "margin_personal": 0, "commission": 0, "min_payout": 50}))
    meter = LiveUsageMeter(user_id=1, prompt_id=None, kind="gemini_live_duplex")
    await meter.cover()
    await meter.provider_started()
    socket = Socket(usage={"total_audio_seconds": 29, "total_audio_video_seconds": 1})
    client, _ = client_for(socket)
    await client.connect()
    events = client.events().__aiter__()
    token_updates = [{"total_input_tokens": 1000}, {"total_cached_tokens": 800}]
    if cache_first:
        token_updates.reverse()
    for usage in [{"total_audio_seconds": 10}, *token_updates,
                  {"total_output_tokens": 10, "total_thought_tokens": 40,
                   "total_audio_seconds": 15, "total_tool_use_tokens": 2}]:
        socket.event(event_type="interaction.status_update", usage=usage)
        event = await until(events, "session.usage.updated")
        await meter.observe(event)
        await meter.observe(event)
        await meter.cover()
    assert meter.api_cost == pytest.approx(.0225 + 52 * 7.5 / 1_000_000)
    if confirmed:
        await client.close()
        for event in client.drain_events():
            if event["type"] == "session.usage.updated":
                await meter.observe(event)
    else:
        socket.event(event_type="error", error={"message": "private interview and test-key"})
        with pytest.raises(LiveContinuityError, match="ValueError") as failure:
            await anext(events)
        assert "private" not in str(failure.value) and "test-key" not in str(failure.value)
        with pytest.raises(LiveContinuityError):
            await client.close()
    await meter.close(confirmed=client.final_usage_confirmed)
    with sqlite3.connect(billing_db) as db:
        status = db.execute("SELECT status FROM BILLING_USAGE_RESERVATIONS WHERE id=?", (meter.reservation,)).fetchone()[0]
        balance = db.execute("SELECT balance FROM USER_DETAILS WHERE user_id=1").fetchone()[0]
    assert status == ("settled" if confirmed else "active")
    expected = .04525 + (200 * 1.5 + 800 * .075 + 52 * 7.5) / 1_000_000
    assert balance == pytest.approx(1 - expected if confirmed else 1 - meter.reserved)


@pytest.mark.parametrize("usage", [
    {"total_audio_seconds": -1}, {"total_audio_seconds": float("inf")},
    {"total_input_tokens": True}, {"total_cached_tokens": 2, "total_input_tokens": 1},
    {"total_video_seconds": 1},
])
def test_invalid_usage_fails_fast(usage):
    with pytest.raises(ValueError):
        calculate_duplex_api_cost(usage)


@pytest.mark.asyncio
async def test_backwards_usage_and_missing_final_duration_fail_closed():
    socket = Socket(usage={"total_input_tokens": 20})
    client, http = client_for(socket)
    await client.connect()
    socket.event(event_type="interaction.status_update", usage={"total_audio_seconds": 10})
    await until(client.events().__aiter__(), "session.usage.updated")
    with pytest.raises(ValueError, match="backwards"):
        client._observe_usage({"usage": {"total_audio_seconds": 9}})
    with pytest.raises(LiveContinuityError):
        await client.close()
    assert not client.final_usage_confirmed and http.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("validator", [None, "denied"])
async def test_rotation_requires_successful_access_validation(validator):
    socket = Socket()
    validate = AsyncMock(side_effect=PermissionError("revoked")) if validator else None
    client, http = client_for(socket, validator=validate)
    await client.connect()
    socket.rotate()
    with pytest.raises(LiveContinuityError):
        async for _ in client.events():
            pass
    with pytest.raises(LiveContinuityError):
        await client.close()
    assert len(http.requests) == 1 and http.closed and not client.final_usage_confirmed


@pytest.mark.asyncio
@pytest.mark.parametrize("initial", [False, True])
async def test_error_after_completion_invalidates_confirmation(initial):
    class RejectedCompletion(Socket):
        async def send_json(self, value):
            if value["event_type"] == ("interaction.create" if initial else "interaction.complete"):
                opening = [{"event_type": "interaction.created", "interaction_id": "duplex-test"}] if initial else []
                self.event(events=[*opening, {"event_type": "interaction.completed", "usage": self.usage},
                                   {"event_type": "error", "message": "private detail"}])
            else:
                await super().send_json(value)

    client, http = client_for(RejectedCompletion())
    if initial:
        with pytest.raises(LiveContinuityError):
            await client.connect()
        await client.close()
    else:
        await client.connect()
        with pytest.raises(LiveContinuityError):
            await client.close()
    assert not client.final_usage_confirmed and http.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("writer", ["clock", "audio", "tool"])
async def test_write_reset_defers_to_announced_rotation(writer):
    class RotatingSocket(Socket):
        async def send_json(self, value):
            if value["event_type"] == ("function_result" if writer == "tool" else "input.audio.append"):
                self.event(event_type="interaction.requires_reconnection")
                self.event(event_type="output.transcript.start", transcript_id="u", source="user")
                self.event(event_type="output.transcript.delta", transcript_id="u",
                           transcription_type="final", text="Retained during rotation.")
                self.close_code = 1000
                self.incoming.put_nowait(SimpleNamespace(type=aiohttp.WSMsgType.CLOSE, data=1000))
                raise ConnectionResetError("private transport detail")
            await super().send_json(value)

    first, second = RotatingSocket(), Socket()
    validate = AsyncMock()
    client, http = client_for(first, second, validator=validate)
    await client.connect()
    events = client.events().__aiter__()
    if writer == "audio":
        assert not await client.send_audio(bytes(320))
    elif writer == "tool":
        first.event(event_type="function_call", call_id="a", name="ask_aurvek", arguments={"request": "Recall"})
        await until(events, "session.delegation.created")
        assert await client.commentary("Result", delegation_id="a")
    assert (await until(events, "session.input_transcript.delta"))["delta"] == "Retained during rotation."
    await until(events, "session.connection.resumed")
    validate.assert_awaited_once()
    await client.close()
    assert client.final_usage_confirmed and http.closed
    if writer == "tool":
        assert sum(value["event_type"] == "function_result" for value in second.sent) == 1


@pytest.mark.asyncio
async def test_canceled_usage_waiting_for_coverage_keeps_real_wallet_charge(billing_db, monkeypatch):
    import common
    monkeypatch.setattr(common, "get_db_connection", ledger.get_db_connection)
    monkeypatch.setattr(common, "get_pricing_config", AsyncMock(return_value={
        "margin_free": 0, "margin_paid": 0, "margin_personal": 0, "commission": 0, "min_payout": 50}))
    meter = LiveUsageMeter(user_id=1, prompt_id=None, kind="gemini_live_duplex")
    await meter.cover()
    await meter.provider_started()
    entered, release = asyncio.Event(), asyncio.Event()
    estimate = ledger.estimate_customer_charge_from_api_cost

    async def blocked_estimate(**kwargs):
        entered.set()
        await release.wait()
        return await estimate(**kwargs)

    monkeypatch.setattr(ledger, "estimate_customer_charge_from_api_cost", blocked_estimate)
    coverage = asyncio.create_task(meter.cover())
    await entered.wait()
    observation = asyncio.create_task(meter.observe({"usage_id": "duplex:1", "final": False,
        "usage": {"total_audio_seconds": 10}, "cumulative_usage": {"total_audio_seconds": 10}}))
    await asyncio.sleep(0)
    observation.cancel()
    await asyncio.gather(observation, return_exceptions=True)
    release.set()
    await coverage
    await meter.observe({"usage_id": "duplex:2", "final": True,
        "usage": {"total_audio_seconds": 2}, "cumulative_usage": {"total_audio_seconds": 12}})
    await meter.close(confirmed=True)
    with sqlite3.connect(billing_db) as db:
        balance = db.execute("SELECT balance FROM USER_DETAILS WHERE user_id=1").fetchone()[0]
    assert balance == pytest.approx(1 - 12 * .0015)
