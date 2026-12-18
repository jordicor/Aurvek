"""Browser audio reaches canonical turns; only played segments are confirmed."""
import asyncio
import base64
import io
import json
import wave
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.websockets import WebSocket

from ai_runtime.channel_turns import ChannelContext, TurnKey
from integrations.applications import browser_voice as voice
from integrations.applications.runtime import admit_application_turn
from integrations.embed.models import EmbedError
from tests.test_application_runtime import application
from tests.test_voice_resolution import _connect, voice_db


@pytest.mark.asyncio
async def test_browser_voice_resolves_exact_conversation_model_and_prompt_voice(voice_db):
    async with _connect(voice_db) as conn:
        await conn.executescript("""
            CREATE TABLE LLM(id INTEGER PRIMARY KEY, machine TEXT, model TEXT, enabled INTEGER);
            INSERT INTO LLM VALUES
                (1, 'GPT', 'gpt-4o', 1),
                (2, 'GPT', 'gpt-realtime-2.1-mini', 1),
                (3, 'GPTSub', 'gpt-6-luna', 1),
                (4, 'GPT', 'gpt-4o-mini', 0);
        """)
        scope = application(prompt_id=100)
        selected = await voice.voice_configuration(conn, scope, 1)
        assert (selected.provider, selected.voice_code) == ("elevenlabs", "el-other")
        for model_id in (2, 3, 4, 99):
            with pytest.raises(EmbedError, match="browser_voice_model_unavailable"):
                await voice.voice_configuration(conn, scope, model_id)


def recording(frames=3200, sample=b"\0\0"):
    output = io.BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16000)
        audio.writeframes(sample * frames)
    return output.getvalue()


def test_voice_pcm_duration_is_derived_and_incomplete_data_rejected():
    audio = recording()
    assert voice.decode_utterance(base64.b64encode(audio).decode()) == (audio, 0.2)
    with pytest.raises(ValueError):
        voice.decode_utterance(base64.b64encode(audio[:-2]).decode())
    with pytest.raises(ValueError):
        voice.decode_utterance(base64.b64encode(recording(16000 * 60 + 1)).decode())


def test_continuous_speech_keeps_one_wav_and_cannot_switch_scope():
    scope = application()
    speech = voice.ContinuousSpeech(scope, 7)
    try:
        speech.append(recording(16_000 * 55), "First part.")
        with pytest.raises(EmbedError, match="application_scope_changed"):
            speech.check_next(application(conversation_id=99), 7, 15)
        speech.check_next(scope, 7, 15)
        speech.append(recording(16_000 * 15), "Final part.")
        assert speech.text == "First part. Final part."
        speech.file.seek(0)
        assert speech.file.read() == recording(16_000 * 70)
    finally:
        speech.close()


def test_missing_transcript_marks_audible_gap_but_not_silent_tail():
    speech = voice.ContinuousSpeech(application(), 7)
    try:
        speech.append(recording(16_000), "First part.")
        speech.append(recording(16_000), "")
        assert speech.missing is None
        speech.append(recording(16_000 * 55, b"\0\x20"), "")
        speech.append(recording(16_000), "Final part.")
        assert speech.missing == (2, 57)
        speech.file.seek(0)
        with wave.open(speech.file, "rb") as combined:
            assert combined.getnframes() == 16_000 * 58
            combined.setpos(16_000 * 2)
            assert combined.readframes(1) == b"\0\x20"
    finally:
        speech.close()


@pytest.mark.asyncio
async def test_stop_drains_short_active_and_queued_utterances_without_new_replies():
    started = asyncio.Event()
    stopping = asyncio.Event()
    events = iter([3200, 4800, None])
    completed = []

    async def receive():
        frames = next(events)
        if frames == 4800:
            await started.wait()
        if frames is None:
            stopping.set()
            return '{"event":"stop"}'
        return json.dumps({"event": "utterance", "generation": 0,
            "audio": base64.b64encode(recording(frames)).decode()})

    socket = SimpleNamespace(receive_text=receive, send_json=AsyncMock())
    active = voice.BrowserVoiceSession(socket, 1, SimpleNamespace(id=5), object())

    async def capture_input(recording):
        # Exercise only transport scheduling. No STT response or model output.
        started.set()
        await stopping.wait()
        completed.append((recording[1], active.closed))

    active._run_turn = capture_input
    await asyncio.wait_for(active.run(), 2)
    assert completed == [(.2, True), (.3, True)]
    assert active.pending is None


@pytest.mark.asyncio
async def test_live_voice_requires_voice_stt_and_tts_in_same_application():
    scope = application(capabilities={key: True for key in ("text", "voice", "stt", "tts")})
    service = SimpleNamespace(authorize_runtime_conversation=AsyncMock(return_value=scope))
    context = ChannelContext(channel="web", input_origin="web.live_voice",
        input_perception="transcript_only", persistence="deferred", turn_key=TurnKey("browser", "1"))
    assert (await admit_application_turn(None, conversation_id=1, user_id=5,
        channel_context=context, service=service)).application == scope
    service.authorize_runtime_conversation.return_value = application(capabilities={"text": True, "voice": True, "stt": True})
    with pytest.raises(EmbedError, match="application_capability_denied"):
        await admit_application_turn(None, conversation_id=1, user_id=5, channel_context=context, service=service)


@pytest.mark.asyncio
async def test_ws_request_adapter_preserves_origin_csrf_and_empty_form(monkeypatch):
    websocket = WebSocket({"type": "websocket", "scheme": "wss", "path": "/ws/conversations/1/voice",
        "query_string": b"", "server": ("aurvek.example", 443), "client": ("127.0.0.1", 1),
        "headers": [(b"host", b"aurvek.example"), (b"origin", b"https://aurvek.example")],
        "session": {"gptsub_csrf_token": "s" * 40}, "state": {}}, AsyncMock(), AsyncMock())
    request = voice._http_request(websocket, "s" * 40)
    import request_security
    monkeypatch.setattr(request_security, "PRIMARY_APP_DOMAIN", "")
    from request_security import validate_mutation_request
    assert validate_mutation_request(request) is None
    assert not await request.form()
    assert validate_mutation_request(voice._http_request(websocket, "x" * 40)) is not None


@pytest.fixture
def session(monkeypatch):
    from integrations.applications.web_audio import VoiceRecording
    monkeypatch.setattr(VoiceRecording, "retain_input", AsyncMock())
    monkeypatch.setattr(VoiceRecording, "retain_reply", AsyncMock())
    monkeypatch.setattr(VoiceRecording, "discard_pending", AsyncMock())
    websocket = SimpleNamespace(headers={}, scope={"state": {}}, send_json=AsyncMock())
    session = voice.BrowserVoiceSession(websocket, 1, SimpleNamespace(id=5), object())
    scope = application(capabilities={key: True for key in ("text", "voice", "stt", "tts")})
    monkeypatch.setattr(session, "check_access", AsyncMock(return_value=(scope, 7, None)))
    @asynccontextmanager
    async def operation(_scope, principal):
        yield SimpleNamespace(scope=scope)
    monkeypatch.setattr(voice, "_voice_operation", operation)
    from integrations import media
    monkeypatch.setattr(media, "transcribe_external_audio_detailed", AsyncMock(return_value=SimpleNamespace(text="Transfer me.")))
    monkeypatch.setattr(voice, "voice_configuration", AsyncMock(return_value=object()))
    @asynccontextmanager
    async def connection(**_kwargs):
        yield object()
    monkeypatch.setattr(voice, "get_db_connection", connection)
    return session


def canonical_turn(monkeypatch, text, *, handoff=None):
    from integrations.telephony import transport
    class Runtime:
        def __init__(self):
            self.handle = SimpleNamespace(committed=False)
            self.confirmed = None
            self.interrupted = None
            self.handoff_result = None
            self.handoff_failure = None
        async def events_until_draft(self):
            yield SimpleNamespace(content=text, persistence_error=False)
        async def confirm_audible(self, prefix, *, played_ms):
            self.confirmed = (prefix, played_ms)
            self.handle.committed = True
            self.handoff_result = handoff
        async def interrupt(self, prefix, *, played_ms, reason):
            self.interrupted = (prefix, played_ms)
            self.handle.committed = True
    runtime = Runtime()
    monkeypatch.setattr(transport, "start_canonical_voice_turn", AsyncMock(return_value=runtime))
    return runtime


@pytest.mark.asyncio
async def test_voice_handoff_follows_confirmation_and_keeps_session(session, monkeypatch):
    text = "I will connect you with the other assistant."
    runtime = canonical_turn(monkeypatch, text, handoff={"conversation_id": 2, "assistant_id": "other"})
    async def played(segment, _voice):
        assert runtime.confirmed is None
        assert session.conversation_id == 1
        return 1200
    monkeypatch.setattr(session, "_speak", played)
    original_session = session.session_id
    await session._run_turn((recording(), .2))
    from integrations.telephony import transport
    context = transport.start_canonical_voice_turn.await_args.kwargs["channel_context"]
    assert context.on_commit_in_transaction is not None
    assert runtime.confirmed == (text, 1200)
    assert session.conversation_id == 2 and session.generation == 1
    assert session.session_id == original_session
    events = [call.args[0]["event"] for call in session.websocket.send_json.call_args_list]
    assert events[-2:] == ["handoff", "ready"]


@pytest.mark.asyncio
async def test_barge_in_keeps_only_previously_played_segments(session, monkeypatch):
    first = "This sentence was completely played. "
    runtime = canonical_turn(monkeypatch, first + "This next sentence was interrupted.")
    async def played(segment, _voice):
        if segment == first:
            return 1100
        session.interrupted.set()
        return None
    monkeypatch.setattr(session, "_speak", played)
    await session._run_turn((recording(), .2))
    assert runtime.interrupted == (first, 1100)
    assert runtime.confirmed is None
    assert session.conversation_id == 1


@pytest.mark.asyncio
async def test_audio_is_not_confirmed_merely_when_sent(session, monkeypatch, tmp_path):
    from tools import tts
    from integrations.applications.web_audio import VoiceRecording
    session.recording = VoiceRecording(session.conversation_id, session.user.id)
    path = tmp_path / "voice.ogg"
    path.write_bytes(b"audio")
    monkeypatch.setattr(tts, "handle_tts_request", AsyncMock(return_value=(str(path), None)))
    sent = asyncio.Event()
    async def send(event, **_data):
        if event == "audio":
            sent.set()
    monkeypatch.setattr(session, "send", send)
    pending = asyncio.create_task(session._speak("Hello.", object()))
    await asyncio.wait_for(sent.wait(), 1)
    assert not pending.done()
    assert not session.recording.played_segments
    session.ack.set_result(450)
    assert await pending == 450
    assert session.recording.played_segments == [b"audio"]


@pytest.mark.asyncio
async def test_hosted_voice_does_not_bypass_application_runtime(monkeypatch):
    from integrations.elevenlabs import service
    from integrations.applications import runtime
    monkeypatch.setattr(runtime, "authorize_application_read", AsyncMock(return_value=application()))
    with pytest.raises(ValueError, match="shared voice"):
        await service._reject_application_hosted_voice(None, 1, 5)


@pytest.mark.asyncio
async def test_transfer_rechecks_input_after_destination_preparation(session, monkeypatch):
    prepared = voice.PreparedBrowserHandoff(session, object(), (7, "elevenlabs", "same-voice"))
    async def prepare(*_args):
        session.interrupted.set()
        return prepared.configuration
    monkeypatch.setattr(session, "_prepare_destination", prepare)
    with pytest.raises(EmbedError, match="handoff_source_interrupted"):
        await prepared.commit(None, application(), application(conversation_id=2))


@pytest.mark.asyncio
async def test_socket_cancellation_settles_before_releasing_funding(session, monkeypatch):
    held = []
    @asynccontextmanager
    async def operation(scope, principal):
        held.append(True)
        try:
            yield SimpleNamespace(scope=scope)
        finally:
            held.clear()
    monkeypatch.setattr(voice, "_voice_operation", operation)
    runtime = canonical_turn(monkeypatch, "This answer has not played yet.")
    interrupt = runtime.interrupt
    async def settle(*args, **kwargs):
        assert held
        return await interrupt(*args, **kwargs)
    runtime.interrupt = settle
    speaking = asyncio.Event()
    async def speak(*_args):
        speaking.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(session, "_speak", speak)
    session.turn_task = asyncio.create_task(session._run_turn((recording(), .2)))
    await asyncio.wait_for(speaking.wait(), 1)
    session.closed = True
    session._interrupt()
    with pytest.raises(asyncio.CancelledError):
        await session.turn_task
    assert runtime.interrupted == ("", 0)
    assert not held


def test_embed_voice_socket_requires_frame_and_checks_csrf_before_start(monkeypatch):
    from dataclasses import replace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect
    from integrations.embed.middleware import EmbedHostMiddleware
    from integrations.embed.models import EMBED_COOKIE_NAME
    from tests.test_embed_route_security import ScopedStore, FRAME_A, ORIGIN, COOKIE, CSRF
    from marketplace.middleware import custom_domains
    monkeypatch.setattr(custom_domains, "_primary_domains", {"aurvek.example"})
    store = ScopedStore()
    principal = store.frames[FRAME_A]
    scope = application(user_id=principal.user_id, conversation_id=principal.conversation_id)
    store.frames[FRAME_A] = replace(principal, capabilities={"text": True, "voice": True}, application=scope)
    monkeypatch.setattr(voice, "get_embed_user", AsyncMock(return_value=SimpleNamespace(id=1)))
    pause = AsyncMock(return_value=None)
    monkeypatch.setattr("wellbeing_service.get_active_pause", pause)
    monkeypatch.setattr(voice.BrowserVoiceSession, "check_access", AsyncMock(return_value=(scope, 7, principal)))
    monkeypatch.setattr(voice, "voice_configuration", AsyncMock())
    @asynccontextmanager
    async def connection(**_kwargs):
        yield object()
    monkeypatch.setattr(voice, "get_db_connection", connection)
    entered = []
    async def run(session):
        assert session.request.state.admitted_voice_user == session.user.id
        entered.append(session.conversation_id)
        await session.send("ready")
    monkeypatch.setattr(voice.BrowserVoiceSession, "run", run)
    app = FastAPI()
    app.include_router(voice.router)
    app.add_middleware(EmbedHostMiddleware, store=store)
    with TestClient(app, base_url=ORIGIN) as client:
        client.cookies.set(EMBED_COOKIE_NAME, COOKIE)
        path = ORIGIN.replace("https:", "wss:") + f"/ws/conversations/101/voice?embed_frame={FRAME_A}"
        with client.websocket_connect(path, headers={"Origin": ORIGIN}) as websocket:
            websocket.send_json({"csrf_token": CSRF})
            assert websocket.receive_json()["event"] == "ready"
        pause.return_value = {"reason": "strict_pause_required"}
        with client.websocket_connect(path, headers={"Origin": ORIGIN}) as websocket:
            websocket.send_json({"csrf_token": CSRF})
            assert websocket.receive_json()["message"] == "wellbeing_pause_required"
        with client.websocket_connect(path, headers={"Origin": ORIGIN}) as websocket:
            websocket.send_json({"csrf_token": "x" * 48})
            assert websocket.receive_json()["event"] == "error"
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(path.replace("/101/", "/102/")):
                pass
    assert entered == [101]


@pytest.mark.asyncio
async def test_browser_voice_active_session_outlives_ninety_minutes(monkeypatch):
    """Advance only the transport clock; no ASR, model or TTS is invoked."""
    loop = asyncio.get_running_loop()
    clock = loop.time
    elapsed = 0
    received = 0
    audio = base64.b64encode(recording()).decode()

    async def receive():
        nonlocal elapsed, received
        if received == 182:
            return json.dumps({"event": "stop"})
        elapsed += 30
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        received += 1
        return json.dumps({"event": "utterance", "generation": 0, "audio": audio})

    socket = SimpleNamespace(receive_text=receive, send_json=AsyncMock())
    active = voice.BrowserVoiceSession(socket, 1, SimpleNamespace(id=5), object())
    recordings = []
    def admitted(recording):
        recordings.append(recording)
        active._record_activity()
    monkeypatch.setattr(active, "_start", admitted)
    with monkeypatch.context() as context:
        context.setattr(loop, "time", lambda: clock() + elapsed)
        await active.run()
    assert received == len(recordings) == 182
    assert elapsed > 90 * 60 and active.closed
    assert all(duration == 0.2 for _, duration in recordings)


@pytest.mark.asyncio
async def test_browser_voice_still_closes_idle_transport_and_owned_turn(monkeypatch):
    loop = asyncio.get_running_loop()
    clock = loop.time
    elapsed = 0
    cleaned = asyncio.Event()
    turn_started = asyncio.Event()

    async def turn():
        turn_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    async def receive():
        nonlocal elapsed
        await turn_started.wait()
        elapsed = voice.MAX_IDLE_SECONDS + 1
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        await asyncio.Event().wait()

    socket = SimpleNamespace(receive_text=receive, send_json=AsyncMock())
    active = voice.BrowserVoiceSession(socket, 1, SimpleNamespace(id=5), object())
    active.turn_task = asyncio.create_task(turn())
    with monkeypatch.context() as context:
        context.setattr(loop, "time", lambda: clock() + elapsed)
        with pytest.raises(TimeoutError):
            await active.run()
    assert active.closed and active.turn_task.done() and cleaned.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("event", [
    {"event": "ignored"},
    {"event": "played", "id": "another-segment", "played_ms": 200},
    {"event": "utterance", "generation": -1, "audio": "not-decoded"},
    {"event": "interrupt"},
])
async def test_browser_voice_ignored_traffic_does_not_extend_idle_deadline(monkeypatch, event):
    loop = asyncio.get_running_loop()
    clock = loop.time
    elapsed = 0
    received = 0
    cleaned = asyncio.Event()
    started = asyncio.Event()

    async def turn():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    async def receive():
        nonlocal elapsed, received
        await started.wait()
        elapsed += 100
        received += 1
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        # A broken implementation still ends the test with an assertion failure.
        if received == 10:
            return json.dumps({"event": "stop"})
        return json.dumps(event)

    socket = SimpleNamespace(receive_text=receive, send_json=AsyncMock())
    active = voice.BrowserVoiceSession(socket, 1, SimpleNamespace(id=5), object())
    active.turn_task = asyncio.create_task(turn())
    active.segment_id = "current-segment"
    active.ack = loop.create_future()
    # Repeated interruption of an already interrupted turn is no activity.
    active.interrupted.set()
    with monkeypatch.context() as context:
        context.setattr(loop, "time", lambda: clock() + elapsed)
        with pytest.raises(TimeoutError):
            await active.run()
    assert voice.MAX_IDLE_SECONDS <= elapsed <= voice.MAX_IDLE_SECONDS + 100
    assert active.closed and active.turn_task.done() and cleaned.is_set()
    assert not active.ack.done()


@pytest.mark.asyncio
async def test_browser_voice_interrupt_without_a_turn_does_not_extend_deadline(monkeypatch):
    loop = asyncio.get_running_loop()
    clock = loop.time
    elapsed = 0

    async def receive():
        nonlocal elapsed
        elapsed += 100
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return json.dumps({"event": "interrupt" if elapsed < 1000 else "stop"})

    active = voice.BrowserVoiceSession(SimpleNamespace(receive_text=receive, send_json=AsyncMock()),
        1, SimpleNamespace(id=5), object())
    with monkeypatch.context() as context:
        context.setattr(loop, "time", lambda: clock() + elapsed)
        with pytest.raises(TimeoutError):
            await active.run()
    assert voice.MAX_IDLE_SECONDS <= elapsed <= voice.MAX_IDLE_SECONDS + 100
    assert active.closed and not active.interrupted.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("event", [
    {"event": "played", "id": "current-segment", "played_ms": 200},
    {"event": "interrupt"},
])
async def test_browser_voice_current_playback_or_first_interrupt_extends_deadline(monkeypatch, event):
    loop = asyncio.get_running_loop()
    clock = loop.time
    elapsed = 0
    started = asyncio.Event()
    cleaned = asyncio.Event()

    async def turn():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    async def receive():
        nonlocal elapsed
        await started.wait()
        elapsed = 500 if elapsed == 0 else 800
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return json.dumps(event if elapsed == 500 else {"event": "stop"})

    active = voice.BrowserVoiceSession(SimpleNamespace(receive_text=receive, send_json=AsyncMock()),
        1, SimpleNamespace(id=5), object())
    active.turn_task = asyncio.create_task(turn())
    active.segment_id = "current-segment"
    active.ack = loop.create_future()
    with monkeypatch.context() as context:
        context.setattr(loop, "time", lambda: clock() + elapsed)
        await active.run()
    assert elapsed == 800 and active.closed and cleaned.is_set()
    if event["event"] == "played":
        assert active.ack.result() == 200
    else:
        assert active.interrupted.is_set()
