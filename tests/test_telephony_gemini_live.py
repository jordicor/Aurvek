import asyncio
import base64
import json
import sqlite3
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiosqlite
import pytest
from google.genai import types

from integrations.live.gemini import GeminiLiveClient
from integrations.telephony.gemini_live_billing import calculate_api_cost, parse_usage
from tests.financial_fixtures import billing_db

USAGE = {
    "prompt_token_count": 1271, "response_token_count": 38,
    "thoughts_token_count": 78, "total_token_count": 1309,
    "prompt_tokens_details": [{"modality": "TEXT", "token_count": 731}, {"modality": "AUDIO", "token_count": 444}],
    "response_tokens_details": [{"modality": "AUDIO", "token_count": 30}],
}

class FakeSession:
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.sent = []
        self.histories = []
        self.tools = []

    async def send_client_content(self, **value):
        self.histories.append(value)

    async def send_realtime_input(self, **value):
        self.sent.append(value)
        if value.get("audio_stream_end"):
            self.event(server_content={"turn_complete": True}, usage_metadata=USAGE)

    async def send_tool_response(self, **value):
        self.tools.append(value)

    def event(self, **value):
        self.incoming.put_nowait(types.LiveServerMessage(**value))

    async def receive(self):
        while True:
            event = await self.incoming.get()
            yield event
            if event.server_content and event.server_content.turn_complete:
                return

class FakeClient:
    def __init__(self, session):
        self.session, self.connections = session, 0
        self.aio = SimpleNamespace(live=SimpleNamespace(connect=self.connect), aclose=AsyncMock())

    @asynccontextmanager
    async def connect(self, **kwargs):
        self.connections += 1
        self.configuration = kwargs
        yield self.session

@pytest.mark.asyncio
async def test_native_audio_multiturn_video_tools_and_interruption_share_one_socket():
    socket = FakeSession()
    sdk = FakeClient(socket)
    client = GeminiLiveClient(api_key_provider=lambda: "test", client_factory=lambda **_: sdk,
        session_loader=AsyncMock(return_value={"instructions": "Test", "input": [], "audio": {"output": {"voice": "Kore"}}}))
    await client.connect()
    events = client.events().__aiter__()
    try:
        await client.send_audio(b"\x01\x02" * 320)
        await client.send_video(b"jpeg-fixture")
        assert socket.sent[0]["audio"].data == b"\x01\x02" * 320
        assert socket.sent[0]["audio"].mime_type == "audio/pcm;rate=16000"
        assert socket.sent[1]["video"].data == b"jpeg-fixture"
        assert not socket.histories
        for _ in range(2):
            socket.event(server_content={"input_transcription": {"text": "Hello"},
                "output_transcription": {"text": "Hi"}, "turn_complete": True}, usage_metadata=USAGE)
            received = [await asyncio.wait_for(anext(events), 1) for _ in range(4)]
            assert received[-1]["type"] == "session.turn.completed"
        assert sdk.connections == 1
        assert sdk.configuration["config"].speech_config.voice_config.prebuilt_voice_config.voice_name == "Kore"
        socket.event(tool_call={"function_calls": [{"id": "a", "name": "ask_aurvek", "args": {"request": "Search memory"}}]})
        delegation = await asyncio.wait_for(anext(events), 1)
        assert delegation["delegation"]["request"] == "Search memory"
        await client.commentary("Found it", delegation_id="a")
        assert socket.tools[0]["function_responses"][0].response == {"result": "Found it"}
        socket.event(server_content={"interrupted": True})
        assert (await asyncio.wait_for(anext(events), 1))["type"] == "session.output_audio.interrupted"
        socket.event(tool_call_cancellation={"ids": ["a"]})
        assert (await asyncio.wait_for(anext(events), 1))["type"] == "session.delegation.canceled"
        assert await client.commentary("Late", delegation_id="a") is False
    finally:
        await client.close()
    assert client.final_usage_confirmed
    assert sdk.aio.aclose.await_count == 1


def test_video_cost_is_not_charged_at_text_or_audio_rate():
    metadata = types.LiveServerMessage(usage_metadata={"prompt_token_count": 300,
        "response_token_count": 10, "prompt_tokens_details": [
            {"modality": "TEXT", "token_count": 100}, {"modality": "VIDEO", "token_count": 200}],
        "response_tokens_details": [{"modality": "AUDIO", "token_count": 10}]}).usage_metadata
    usage = parse_usage(metadata)
    assert (usage.text_input_tokens, usage.visual_input_tokens) == (100, 200)
    assert calculate_api_cost(usage) == pytest.approx((75 + 200 + 120) / 1e6)

def test_modality_cost_includes_internal_text_and_thinking_once():
    usage = parse_usage(types.LiveServerMessage(usage_metadata=USAGE).usage_metadata)
    assert usage.text_input_tokens == 827
    assert usage.output_tokens == 116
    assert calculate_api_cost(usage) == pytest.approx((827 * .75 + 444 * 3 + 86 * 4.5 + 30 * 12) / 1_000_000)


@pytest.mark.asyncio
@pytest.mark.parametrize("voice", [None, "Kore", "Puck", "marin"])
async def test_phone_editor_accepts_only_the_selected_provider_voices(voice):
    from integrations.realtime.configuration import validate_settings
    from tests.test_telephony_phone_model import _database, _insert_model

    conn = await _database()
    try:
        await _insert_model(conn, 1, machine="Gemini", provider="google", model="gemini-3.8-live")
        await conn.execute("INSERT INTO PROMPTS(id) VALUES(1)")
        selection = dict(llm_id=1, realtime_voice=voice)
        if voice == "marin":
            with pytest.raises(ValueError, match="Gemini Live voice"):
                await validate_settings(conn, **selection)
        else:
            result = await validate_settings(conn, **selection)
            assert result["realtime_voice"] == (voice or "Kore")
            assert result["realtime_backend_llm_id"] is None
    finally:
        await conn.close()


class RawSession(FakeSession):
    """Exercise the installed SDK conversion with actual camelCase wire frames."""
    def __init__(self):
        super().__init__()
        self._ws = self

    async def recv(self):
        return await self.incoming.get()

    def wire(self, **value):
        self.incoming.put_nowait(json.dumps(value))

    def segment(self, status):
        self.wire(serverContent={"turnComplete": True, "interactionStatus": status},
                  usageMetadata=types.UsageMetadata(**USAGE).model_dump(by_alias=True, exclude_none=True))

    async def send_realtime_input(self, **value):
        self.sent.append(value)
        if value.get("audio_stream_end"):
            self.segment("IDLE")


@pytest.mark.asyncio
async def test_reasoning_wire_keeps_segments_open_and_full_reference_history():
    socket = RawSession()
    sdk = FakeClient(socket)
    history = [{"role": role, "content": [{"text": role + " reference " * 1000}]} for role in ("user", "assistant")]
    client = GeminiLiveClient(api_key_provider=lambda: "test", client_factory=lambda **_: sdk,
        model="gemini-live-1", thinking_level="medium", preserve_full_context=True,
        session_loader=AsyncMock(return_value={"instructions": "Test", "input": history,
                                               "audio": {"output": {"voice": "Kore"}}}))
    await client.connect()
    events = client.events().__aiter__()
    try:
        config = sdk.configuration["config"]
        assert config.thinking_config.thinking_level == "MEDIUM"
        assert config.tools[0].function_declarations[0].behavior == "NON_BLOCKING"
        assert config.context_window_compression is None
        sent_history = socket.histories[0]
        assert not sent_history["turn_complete"] and len(sent_history["turns"]) == 1
        assert sent_history["turns"][0].role == "user"
        assert json.dumps(history, ensure_ascii=False) in sent_history["turns"][0].parts[0].text
        socket.wire(toolCall={"functionCalls": [{"id": "search", "name": "ask_aurvek", "args": {"request": "Search memory"}}]})
        assert (await anext(events))["type"] == "session.delegation.created"
        usage_ids = []
        for _ in range(2):
            socket.wire(serverContent={"modelTurn": {"parts": [{"inlineData": {
                "mimeType": "audio/pcm;rate=24000", "data": base64.b64encode(b"\x01\x02" * 24).decode()}}]}})
            socket.segment("IN_PROGRESS")
            received = [await asyncio.wait_for(anext(events), 1) for _ in range(3)]
            assert [e["type"] for e in received] == ["session.output_audio.delta", "session.usage.updated", "session.segment.completed"]
            assert received[1]["usage"].output_tokens == 116
            usage_ids.append(received[1]["usage_id"])
            assert client._response_open and not client.final_usage_confirmed
        assert len(set(usage_ids)) == 2
        await client.commentary("Found it", delegation_id="search")
        socket.segment("IDLE")
        assert (await anext(events))["type"] == "session.usage.updated"
        assert (await anext(events))["type"] == "session.turn.completed"
        assert not client._response_open
    finally:
        await client.close()
    assert client.final_usage_confirmed


@pytest.mark.parametrize("cache_details,expected", [
    ([{"modality": "TEXT", "token_count": 100}, {"modality": "AUDIO", "token_count": 100},
      {"modality": "VIDEO", "token_count": 100}], (100, 100, 100)),
    (None, (200, 0, 100)),
])
def test_cached_modalities_receive_discount_without_counting_thoughts_twice(cache_details, expected):
    metadata = types.UsageMetadata(prompt_token_count=600, response_token_count=10, thoughts_token_count=5,
        cached_content_token_count=300, cache_tokens_details=cache_details,
        prompt_tokens_details=[{"modality": m, "token_count": 200} for m in ("TEXT", "AUDIO", "VIDEO")])
    usage = parse_usage(metadata)
    assert (usage.cached_text_input_tokens, usage.cached_audio_input_tokens, usage.cached_visual_input_tokens) == expected
    assert usage.cached_input_tokens == 300
    expected_cost = (200 * .75 + 200 * 3 + 200 + 15 * 4.5
                     - .95 * (expected[0] * .75 + expected[1] * 3 + expected[2])) / 1e6
    assert calculate_api_cost(usage) == pytest.approx(expected_cost)


@pytest.mark.parametrize("changes", [
    {"cached_content_token_count": 1272},
    {"cached_content_token_count": 100, "cache_tokens_details": [{"modality": "AUDIO", "token_count": 101}]},
    {"cached_content_token_count": 500, "cache_tokens_details": [{"modality": "AUDIO", "token_count": 500}]},
    {"cached_content_token_count": 1, "cache_tokens_details": [{"modality": "MODALITY_UNSPECIFIED", "token_count": 1}]},
])
def test_incoherent_cache_usage_fails_closed(changes):
    with pytest.raises(ValueError):
        parse_usage(types.UsageMetadata(**{**USAGE, **changes}))


@pytest.mark.asyncio
@pytest.mark.parametrize("model,thinking", [("gemini-3.8-live", "default"), ("gemini-4-live", "minimal"), ("gemini-live-1", "medium")])
async def test_phone_constructor_uses_captured_native_model_and_thinking(model, thinking):
    from integrations.telephony.live_session import NativeLivePhoneSession
    from tests.test_telephony_session import context, FakeRepository

    ctx = context()
    ctx = replace(ctx, call_snapshot={**ctx.call_snapshot, "runtime_kind": "gemini_live",
        "runtime_model": model, "runtime_llm_id": 9, "phone_realtime_voice": "Kore",
        "backend_llm_id": 1, "reasoning_selection": {"mode": thinking}})
    phone = NativeLivePhoneSession(ctx, repository=FakeRepository(), current_user_loader=AsyncMock(), hangup_call=AsyncMock())
    assert phone.stt.model == model and phone.stt.pcmu
    assert phone.stt.thinking_level == (None if thinking == "default" else thinking)


async def _reasoning_session():
    socket = RawSession()
    sdk = FakeClient(socket)
    client = GeminiLiveClient(api_key_provider=lambda: "test", client_factory=lambda **_: sdk,
        model="gemini-live-1", thinking_level="medium",
        session_loader=AsyncMock(return_value={"instructions": "Test", "input": [],
                                               "audio": {"output": {"voice": "Kore"}}}))
    await client.connect()
    return client, socket, client.events().__aiter__()


@pytest.mark.asyncio
@pytest.mark.parametrize("canceled", [False, True])
async def test_idle_does_not_finish_before_tool_result_is_sent(canceled):
    client, socket, events = await _reasoning_session()
    socket.wire(toolCall={"functionCalls": [{"id": "a", "name": "ask_aurvek", "args": {"request": "Recall"}}]})
    await anext(events)
    await client._send_lock.acquire()
    pending = asyncio.create_task(client.commentary("Result", delegation_id="a"))
    try:
        await asyncio.sleep(0)
        if canceled:
            socket.wire(toolCallCancellation={"ids": ["a"]})
            assert (await anext(events))["type"] == "session.delegation.canceled"
        socket.segment("IDLE")
        assert (await anext(events))["type"] == "session.usage.updated"
        assert (await anext(events))["type"] == ("session.turn.completed" if canceled else "session.segment.completed")
        assert client._response_open is not canceled
    finally:
        client._send_lock.release()
        delivered = await pending
        await client.close()
    assert delivered is not canceled
    assert len(socket.tools) == (0 if canceled else 1)


@pytest.mark.asyncio
async def test_intermediate_handle_cannot_resume_after_later_segment():
    client, socket, events = await _reasoning_session()
    try:
        socket.segment("IN_PROGRESS")
        socket.wire(sessionResumptionUpdate={"resumable": True, "newHandle": "mid-response"})
        socket.segment("IDLE")
        received = [await asyncio.wait_for(anext(events), 1) for _ in range(4)]
        assert received[-1]["type"] == "session.turn.completed"
        assert not client._can_resume()
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("new_input", [False, True])
async def test_cancellation_after_idle_releases_only_the_completed_response(new_input):
    client, socket, events = await _reasoning_session()
    try:
        socket.wire(toolCall={"functionCalls": [{"id": "a", "name": "ask_aurvek", "args": {"request": "Recall"}}]})
        await anext(events)
        socket.segment("IDLE")
        await anext(events)
        assert (await anext(events))["type"] == "session.segment.completed"
        if new_input:
            await client.send_audio(b"\x01\x02" * 320)
        socket.wire(toolCallCancellation={"ids": ["a"]})
        assert (await anext(events))["type"] == "session.delegation.canceled"
        assert not client._response_open
        assert (await anext(events))["type"] == "session.turn.completed"
        assert client._input_pending is new_input  # Late cancellation cannot acknowledge new microphone input.
    finally:
        await client.close()


@pytest.mark.parametrize("metadata", [
    {**USAGE, "total_token_count": -1},
    {**USAGE, "total_token_count": 1308},
    {"total_token_count": 100},
])
def test_invalid_or_unaccounted_wire_token_totals_fail_fast(metadata):
    with pytest.raises(ValueError):
        parse_usage(types.UsageMetadata(**metadata))


@pytest.mark.asyncio
async def test_phone_preserves_usage_and_stops_on_exhausted_segment_headroom():
    from integrations.telephony.billing import PhoneBillingExhausted
    from integrations.telephony.live_session import NativeLivePhoneSession
    from tests.test_telephony_session import context, FakeRepository

    ctx = context()
    ctx = replace(ctx, call_snapshot={**ctx.call_snapshot, "runtime_kind": "gemini_live",
        "runtime_model": "gemini-live-1", "runtime_llm_id": 9, "phone_realtime_voice": "Kore",
        "backend_llm_id": 1, "reasoning_selection": {"mode": "medium"}})
    phone = NativeLivePhoneSession(ctx, repository=FakeRepository(), current_user_loader=AsyncMock(), hangup_call=AsyncMock())
    phone._ensure_live_billing_coverage = AsyncMock(side_effect=PhoneBillingExhausted("Balance exhausted"))
    event = {"type": "session.usage.updated", "usage_id": "test:1", "usage": parse_usage(types.UsageMetadata(**USAGE))}
    with pytest.raises(PhoneBillingExhausted):
        await phone._provider_event(event, None)
    assert phone._native_usage.api_cost == calculate_api_cost(event["usage"])
    # Cleanup retains the observed segment and does not request another hold.
    await phone._provider_event({**event, "usage_id": "test:2"}, None, draining=True)
    assert phone._native_usage.api_cost == 2 * calculate_api_cost(event["usage"])
    phone._ensure_live_billing_coverage.assert_awaited_once()

    async def final_segment():
        yield {**event, "usage_id": "test:3"}

    phone.stt = SimpleNamespace(events=final_segment)
    phone._terminate_balance_exhausted = AsyncMock()
    await phone._stt_loop(None)
    phone._terminate_balance_exhausted.assert_awaited_once_with(None)
    assert phone._native_usage.api_cost == pytest.approx(3 * calculate_api_cost(event["usage"]))


@pytest.mark.asyncio
async def test_idle_then_cancellation_during_tool_write_cannot_confirm_unsent_work():
    client, socket, events = await _reasoning_session()
    entered, release = asyncio.Event(), asyncio.Event()

    async def blocked_write(**value):
        entered.set()
        await release.wait()
        socket.tools.append(value)

    socket.send_tool_response = blocked_write
    socket.wire(toolCall={"functionCalls": [{"id": "a", "name": "ask_aurvek", "args": {"request": "Recall"}}]})
    await anext(events)
    sending = asyncio.create_task(client.commentary("Result", delegation_id="a"))
    try:
        await entered.wait()
        socket.segment("IDLE")
        socket.wire(toolCallCancellation={"ids": ["a"]})
        received = [await anext(events) for _ in range(3)]
        assert received[-1]["type"] == "session.delegation.canceled"
        assert client._response_open and client._input_pending
        assert client._queue.empty()
    finally:
        release.set()
        await sending
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("new_input", [False, True])
async def test_renewal_after_idle_needs_no_new_turn_when_tool_is_canceled(monkeypatch, billing_db, new_input):
    import common
    from billing import usage_reservations as ledger
    from integrations.live import gemini
    from integrations.live.billing import LiveUsageMeter

    monkeypatch.setattr(common, "get_db_connection", ledger.get_db_connection)
    monkeypatch.setattr(common, "get_pricing_config", AsyncMock(return_value={
        "margin_free": 0, "margin_paid": 0, "margin_personal": 0, "commission": 0, "min_payout": 50}))
    meter = LiveUsageMeter(user_id=1, prompt_id=None, kind="gemini_live")
    meter.reservation = await ledger.reserve_ai_usage(user_id=1, maximum_amount=.5)
    await meter.provider_started()

    class CancelAtEnd(RawSession):
        async def send_realtime_input(self, **value):
            self.sent.append(value)
            if value.get('audio_stream_end'):
                self.wire(toolCallCancellation={'ids': ['a']})
                self.wire(sessionResumptionUpdate={'resumable': True, 'newHandle': 'fresh-idle'})

    socket = CancelAtEnd()
    sdk = FakeClient(socket)
    client = gemini.GeminiLiveClient(api_key_provider=lambda: 'test', client_factory=lambda **_: sdk,
        model='gemini-live-1', thinking_level='medium',
        session_loader=AsyncMock(return_value={'instructions': 'Test', 'input': [], 'audio': {'output': {'voice': 'Kore'}}}))
    monkeypatch.setattr(gemini, 'RENEWAL_TIMEOUT_SECONDS', .1)
    monkeypatch.setattr(gemini, 'CLOSE_DRAIN_SECONDS', .01)
    await client.connect()
    events = client.events().__aiter__()
    try:
        socket.wire(toolCall={'functionCalls': [{'id': 'a', 'name': 'ask_aurvek', 'args': {'request': 'Recall'}}]})
        await anext(events)
        socket.segment('IDLE')
        await meter.observe(await anext(events))
        assert (await anext(events))['type'] == 'session.segment.completed'
        if new_input:
            await client.send_audio(b"\x01\x00" * 320)
        await client.renew()
        assert sdk.connections == 2 and client._turn == 1
        assert sdk.configuration['config'].session_resumption.handle == 'fresh-idle'
        resumed = [event for event in client.drain_events() if event['type'] == 'session.connection.resumed']
        assert resumed[-1]['input_unconfirmed'] is new_input
    finally:
        await client.close()
    await meter.close(confirmed=client.final_usage_confirmed)
    with sqlite3.connect(billing_db) as db:
        state = db.execute("SELECT status FROM BILLING_USAGE_RESERVATIONS WHERE id=?", (meter.reservation,)).fetchone()[0]
        balance = db.execute("SELECT balance FROM USER_DETAILS WHERE user_id=1").fetchone()[0]
    assert state == ("active" if new_input else "settled")
    assert balance == pytest.approx(.5 if new_input else 1 - meter.api_cost)
    assert client.final_usage_confirmed is (not new_input)


@pytest.mark.asyncio
async def test_phone_stop_consumer_records_final_usage_without_new_coverage():
    from integrations.telephony.live_session import NativeLivePhoneSession
    from tests.test_telephony_session import context, FakeRepository
    ctx = context()
    ctx = replace(ctx, call_snapshot={**ctx.call_snapshot, 'runtime_kind': 'gemini_live',
        'runtime_model': 'gemini-live-1', 'runtime_llm_id': 9, 'phone_realtime_voice': 'Kore',
        'backend_llm_id': 1, 'reasoning_selection': {'mode': 'medium'}})
    phone = NativeLivePhoneSession(ctx, repository=FakeRepository(), current_user_loader=AsyncMock(), hangup_call=AsyncMock())
    queue, observed = asyncio.Queue(), asyncio.Event()
    event = {'type': 'session.usage.updated', 'usage_id': 'final:1', 'usage': parse_usage(types.UsageMetadata(**USAGE))}

    class Provider:
        async def events(self):
            while True:
                yield await queue.get()
        async def close(self):
            queue.put_nowait({"type": "session.delegation.created", "delegation": {
                "target": "client", "id": "after-stop", "request": "Search the latest information"}})
            queue.put_nowait({"type": "session.output_audio.interrupted"})
            queue.put_nowait(event)
            await asyncio.wait_for(observed.wait(), 1)
        def drain_events(self):
            return iter(())

    observe = phone._native_usage.observe
    async def record(value):
        await observe(value)
        observed.set()

    phone.stt = Provider()
    phone._native_usage.observe = record
    phone._ensure_live_billing_coverage = AsyncMock()
    phone._flush_transcripts = AsyncMock()
    phone._stream_sid = "MZ" + "a" * 32
    websocket = SimpleNamespace(send_json=AsyncMock())
    consumer = asyncio.create_task(phone._stt_loop(websocket))
    try:
        await phone._drain_twilio_stop(None)
        assert phone._native_usage.api_cost > 0
        phone._ensure_live_billing_coverage.assert_not_awaited()
        assert phone._delegations.empty(), "Stop must not enqueue another paid backend operation"
        websocket.send_json.assert_not_awaited()
    finally:
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)


@pytest.fixture
def gemini_phone():
    from integrations.telephony.live_session import NativeLivePhoneSession
    from tests.test_telephony_session import context, FakeRepository
    ctx = context()
    ctx = replace(ctx, call_snapshot={**ctx.call_snapshot, "runtime_kind": "gemini_live",
        "runtime_model": "gemini-live-1", "runtime_llm_id": 9, "phone_realtime_voice": "Kore",
        "backend_llm_id": 1, "reasoning_selection": {"mode": "medium"}})
    return NativeLivePhoneSession(ctx, repository=FakeRepository(),
        current_user_loader=AsyncMock(), hangup_call=AsyncMock())


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["stop", "stop_caption_only", "interruption", "interruption_failure", "openai_stop"])
async def test_phone_keeps_heard_replies_and_retains_unheard_fragments_privately(tmp_path, gemini_phone, ending):
    from tests.test_telephony_session import STREAM_SID, openai_live_session
    phone = openai_live_session() if ending == "openai_stop" else gemini_phone
    ctx = phone.context
    path = tmp_path / "native-transcripts.sqlite"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE PHONE_CONVERSATION_FOREGROUND(conversation_id INTEGER, current_call_id TEXT,
                epoch INTEGER, lease_owner TEXT, lease_until TEXT);
            CREATE TABLE CONVERSATIONS(id INTEGER, last_activity TEXT);
            CREATE TABLE MESSAGES(id INTEGER PRIMARY KEY, conversation_id INTEGER, user_id INTEGER,
                message TEXT, type TEXT, llm_id INTEGER);
            CREATE TABLE PHONE_CALL_MESSAGE_LINKS(call_id TEXT, message_id INTEGER, participant TEXT,
                turn_id TEXT, origin_channel TEXT, delivery_state TEXT);
            CREATE TABLE PHONE_LIVE_TRANSCRIPTS(id INTEGER PRIMARY KEY, call_id TEXT,
                conversation_id INTEGER, stream_attempt INTEGER, segment_id INTEGER, participant TEXT,
                message_id INTEGER, fragments_json TEXT, audio_bytes_sent INTEGER, audio_bytes_confirmed INTEGER);
        """)
        db.execute("INSERT INTO PHONE_CONVERSATION_FOREGROUND VALUES(?,?,?,?,?)",
            (ctx.conversation_id, ctx.call_id, ctx.foreground_epoch, ctx.foreground_lease_owner, "2099-01-01T00:00:00Z"))
        db.execute("INSERT INTO CONVERSATIONS VALUES(?,NULL)", (ctx.conversation_id,))

    @asynccontextmanager
    async def connection_factory(**_):
        async with aiosqlite.connect(path) as db:
            yield db

    async def audio(data):
        await phone._provider_event({"type": "session.output_audio.delta",
            "delta": base64.b64encode(data).decode()}, None)

    def confirm_queued_audio():
        while not phone._output.empty():
            phone._output.get_nowait()
            phone._output.task_done()
        phone._audio_sent = phone._audio_confirmed = phone._audio_enqueued

    phone.repository.connection_factory = connection_factory
    phone._greeting_done.set()
    await audio(b"\x01" * 1600)
    await phone._provider_event({"type": "session.output_transcript.delta",
        "delta": "Heard prior reply.", "start_ms": 0, "end_ms": 200}, None)
    confirm_queued_audio()
    if ending != "openai_stop":
        await phone._provider_event({"type": "session.segment.completed"}, None)
    tail = b"\xff" * 160 if ending == "openai_stop" else b"\x01" * 160
    wire = [] if ending == "stop_caption_only" else [
        {"type": "session.output_audio.delta", "delta": base64.b64encode(tail).decode()}]
    wire += [{"type": "session.output_transcript.delta", "delta": "Unheard new answer.",
              "start_ms": 200, "end_ms": 400}]
    expected = [("Heard prior reply.", "bot")]
    if not ending.startswith("interruption"):
        queue, drained = asyncio.Queue(), asyncio.Event()
        if ending != "openai_stop":
            wire.append({"type": "session.turn.completed"})

        class Provider:
            async def events(self):
                while True:
                    yield await queue.get()
                    if queue.empty():
                        drained.set()
            async def close(self):
                for event in wire:
                    queue.put_nowait(event)
                await asyncio.wait_for(drained.wait(), 1)
            def drain_events(self):
                return iter(())

        phone.stt = Provider()
        consumer = asyncio.create_task(phone._stt_loop(None))
        try:
            await phone._drain_twilio_stop(None)
        finally:
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)
    else:
        for event in wire:
            await phone._provider_event(event, None)
        if ending == "interruption_failure":
            confirm_queued_audio()  # Only part of this reply reached playback.
            await audio(b"\x02" * 160)
            phone._stream_sid = STREAM_SID
            websocket = SimpleNamespace(send_json=AsyncMock(side_effect=RuntimeError("Closed transport")))
            with pytest.raises(RuntimeError, match="Closed transport"):
                await phone._provider_event({"type": "session.output_audio.interrupted"}, websocket)
        else:
            await phone._provider_event({"type": "session.output_audio.interrupted"}, None)
            await phone._provider_event({"type": "session.output_transcript.delta",
                "delta": "Unheard late tail.", "start_ms": 400, "end_ms": 500}, None)
            await audio(b"\x02" * 160)
            await phone._provider_event({"type": "session.output_transcript.delta",
                "delta": "Heard after interruption.", "start_ms": 500, "end_ms": 600}, None)
            confirm_queued_audio()
            expected.append(("Heard after interruption.", "bot"))
        await phone._provider_event({"type": "session.turn.completed"}, None)
        await phone._flush_transcripts(force=True)
    with sqlite3.connect(path) as db:
        messages = db.execute("SELECT message,type FROM MESSAGES ORDER BY id").fetchall()
        raw = db.execute("SELECT fragments_json,message_id FROM PHONE_LIVE_TRANSCRIPTS ORDER BY id").fetchall()
    assert messages == expected
    withheld = "".join(fragment["delta"] for body, message_id in raw if message_id is None
                       for fragment in json.loads(body))
    assert "Unheard new answer." in withheld
    assert len([message_id for _, message_id in raw if message_id is not None]) == len(expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt_with", ["provider", "notice"])
async def test_phone_interruption_discards_already_dequeued_audio(monkeypatch, gemini_phone, interrupt_with):
    from tests.test_telephony_session import STREAM_SID
    phone = gemini_phone
    phone._stream_sid = STREAM_SID
    phone._greeting_done.set()
    websocket = SimpleNamespace(send_json=AsyncMock())
    pulled, release = asyncio.Event(), asyncio.Event()
    real_sleep = asyncio.sleep

    async def pace(delay):
        if asyncio.current_task().get_name() == "phone-test-output":
            pulled.set()
            await release.wait()
        else:
            await real_sleep(delay)

    monkeypatch.setattr(asyncio, "sleep", pace)
    event = {"type": "session.output_audio.delta", "delta": base64.b64encode(b"\x01" * 160).decode()}
    await phone._provider_event(event, websocket)
    sending = asyncio.create_task(phone._output_loop(websocket), name="phone-test-output")
    try:
        await asyncio.wait_for(pulled.wait(), 1)
        if interrupt_with == "notice":
            phone._notice_loader = AsyncMock(return_value=SimpleNamespace(run=AsyncMock()))
            await phone._play_notice("silence_check", websocket)
        else:
            await phone._provider_event({"type": "session.output_audio.interrupted"}, websocket)
        release.set()
        await asyncio.wait_for(phone._output.join(), 1)
        assert [call.args[0]["event"] for call in websocket.send_json.call_args_list] == ["clear"]
        await phone._provider_event(event, websocket)
        await asyncio.wait_for(phone._output.join(), 1)
        assert [call.args[0]["event"] for call in websocket.send_json.call_args_list] == ["clear", "media", "mark"]
        assert phone._audio_sent == phone._audio_enqueued == 160
    finally:
        release.set()
        sending.cancel()
        await asyncio.gather(sending, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["configuration", "credentials"])
async def test_phone_local_configuration_failure_refunds(billing_db, monkeypatch, gemini_phone, failure):
    import common
    from billing import usage_reservations as ledger
    from integrations.live.billing import LiveUsageMeter
    from integrations.telephony import live_session as runtime
    phone = gemini_phone

    @asynccontextmanager
    async def native_billing_context(*_):
        yield None

    @asynccontextmanager
    async def unavailable_configuration(**_):
        raise ValueError("Invalid local configuration")
        yield

    monkeypatch.setattr(runtime, "phone_billing_context", native_billing_context)
    monkeypatch.setattr(runtime.PhoneMediaSession, "_ensure_live_billing_coverage", AsyncMock())
    monkeypatch.setattr(common, "get_db_connection", ledger.get_db_connection)
    monkeypatch.setattr(common, "get_pricing_config", AsyncMock(return_value={
        "margin_free": 0, "margin_paid": 0, "margin_personal": 0, "commission": 0, "min_payout": 50}))
    phone.repository.connection_factory = unavailable_configuration
    phone._native_usage = LiveUsageMeter(user_id=1, prompt_id=None, kind="gemini_live")
    phone.stt.client_factory = lambda **_: pytest.fail("No provider contact expected")
    if failure == "credentials":
        async def prepared_configuration():
            await phone._native_usage.provider_started()
            return {"instructions": "Synthetic interview", "audio": {"output": {"voice": "Kore"}}}
        phone.stt.session_loader = prepared_configuration
        phone.stt.api_key_provider = lambda: "   "
    await phone._ensure_live_billing_coverage()
    with pytest.raises(ValueError, match="configuration|credentials"):
        await phone.stt.connect()
    await phone._native_usage.close(confirmed=False)
    with sqlite3.connect(billing_db) as db:
        balance = db.execute("SELECT balance FROM USER_DETAILS WHERE user_id=1").fetchone()[0]
        status = db.execute("SELECT status FROM BILLING_USAGE_RESERVATIONS").fetchone()[0]
    assert balance == 1 and status == "refunded"


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt_with", ["provider", "notice"])
async def test_phone_waiting_on_audio_does_not_send_after_stop(gemini_phone, interrupt_with):
    from tests.test_telephony_session import STREAM_SID
    phone = gemini_phone
    phone._stream_sid = STREAM_SID
    phone.stt = SimpleNamespace(close=AsyncMock(), drain_events=lambda: iter(()))
    websocket = SimpleNamespace(send_json=AsyncMock())
    await phone._audio_lock.acquire()
    operation = (phone._provider_event({"type": "session.output_audio.interrupted"}, websocket)
        if interrupt_with == "provider" else phone._play_notice("silence_check", websocket))
    interruption = asyncio.create_task(operation)
    try:
        await asyncio.sleep(0)
        assert not interruption.done()
        await phone._drain_twilio_stop(websocket)
    finally:
        phone._audio_lock.release()
        await interruption
    websocket.send_json.assert_not_awaited()


@pytest.mark.asyncio
async def test_forced_phone_interruption_releases_the_cached_notice_audio_owner(gemini_phone):
    from tests.test_telephony_session import STREAM_SID
    phone = gemini_phone
    phone._stream_sid = STREAM_SID
    websocket = SimpleNamespace(send_json=AsyncMock())
    phone._live_websocket = websocket
    entered, release = asyncio.Event(), asyncio.Event()

    async def play(**_):
        entered.set()
        await release.wait()

    playback = SimpleNamespace(run=play, barge_in=AsyncMock(side_effect=release.set))
    phone._notice_loader = AsyncMock(return_value=playback)
    notice = asyncio.create_task(phone._play_notice("silence_check", websocket))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        await asyncio.wait_for(phone._interrupt_active_output(reason="deadline"), 1)
        playback.barge_in.assert_awaited_once()
        await notice
        assert not phone._audio_lock.locked()
        assert phone._live_suppressed
    finally:
        release.set()
        await asyncio.gather(notice, return_exceptions=True)


@pytest.mark.asyncio
async def test_phone_stop_during_usage_write_does_not_request_more_coverage(gemini_phone):
    phone = gemini_phone
    observe = phone._native_usage.observe

    async def record(event):
        await observe(event)
        phone._native_draining = True

    phone._native_usage.observe = record
    phone._ensure_live_billing_coverage = AsyncMock()
    await phone._provider_event({"type": "session.usage.updated", "usage_id": "last:1",
        "usage": parse_usage(types.UsageMetadata(**USAGE))}, None)
    assert phone._native_usage.api_cost > 0
    phone._ensure_live_billing_coverage.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("delivered", [False, None])
async def test_phone_milestone_is_recorded_only_after_accepted_commentary(gemini_phone, delivered):
    phone = gemini_phone
    directive = SimpleNamespace(source="milestone", crossed_milestones_seconds=(900,))
    phone.clock = SimpleNamespace(poll_deadline=lambda: SimpleNamespace(end_call=None),
        peek_safe_point=lambda: SimpleNamespace(safe_point_directive=directive,
            internal_clock_block=lambda: "Synthetic clock context"), acknowledge_milestones=Mock())
    phone.silence = SimpleNamespace(at_safe_point=lambda: None)
    phone._ensure_live_billing_coverage = AsyncMock()
    phone._greeting_done.set()

    async def commentary(_):
        phone._stopping.set()
        return delivered

    phone.stt = SimpleNamespace(commentary=commentary)
    await asyncio.wait_for(phone._timer_loop(None), 2)
    assert len(phone.repository.milestone_records) == (0 if delivered is False else 1)
    if delivered is False:
        phone.clock.acknowledge_milestones.assert_not_called()
    else:
        phone.clock.acknowledge_milestones.assert_called_once_with((900,))
