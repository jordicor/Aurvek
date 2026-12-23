"""Native turn originals use the existing private, quota-accounted attachments."""

import base64
from dataclasses import replace
import io
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
import wave

from fastapi import HTTPException
import pytest
import pytest_asyncio

from ai_runtime.channel_turns import ChannelContext, StaleChannelTurnError
from ai_runtime.persistence import messages as persistence
import file_storage
from integrations.applications.web_audio import load_original_recordings
from integrations.live.session import LiveMediaSession
from tests.test_file_storage import _seed_user_conversation


@pytest_asyncio.fixture
async def live_recording(mock_db, monkeypatch, tmp_path):
    monkeypatch.setattr(file_storage, "FILE_BLOB_ROOT", tmp_path / "blobs")
    monkeypatch.setattr(persistence, "get_db_connection", mock_db)
    monkeypatch.setattr("integrations.live.session.get_db_connection", mock_db)
    monkeypatch.setattr(persistence, "_record_memory_turn_best_effort", AsyncMock())
    monkeypatch.setattr(persistence, "record_chat_turn", AsyncMock())
    monkeypatch.setattr("chat.services.privacy.is_incognito_conversation", AsyncMock(return_value=False))
    async with mock_db() as connection:
        await _seed_user_conversation(connection)
        columns = {row[1] for row in await (await connection.execute("PRAGMA table_info(MESSAGES)")).fetchall()}
        if "citations_json" not in columns:
            await connection.execute("ALTER TABLE MESSAGES ADD COLUMN citations_json TEXT")
        await connection.execute("CREATE TABLE IF NOT EXISTS MESSAGE_INPUT_PROVENANCE "
            "(message_id INTEGER PRIMARY KEY,origin TEXT,perception TEXT)")
        await file_storage.ensure_file_storage_schema(connection)
        await connection.commit()
    session = LiveMediaSession(SimpleNamespace(send_json=AsyncMock()), conversation_id=1,
        user=SimpleNamespace(id=1), request=None, check_identity=AsyncMock())
    session.model_id = 1
    session.settings = {"kind": "gemini_live", "model": {"model": "synthetic-live"},
                        "conversation": {"prompt_id": 1}, "scope": None}
    session.foreground = SimpleNamespace(context=ChannelContext())
    session.client = SimpleNamespace(_aurvek_internal_realtime_bridge=True, send_audio=AsyncMock())
    session.check_access = AsyncMock()
    return session


async def input_events(session, messages):
    session.websocket.receive = AsyncMock(side_effect=messages + [
        {"type": "websocket.receive", "text": '{"event":"stop"}'}])
    await session._input()


async def reply(session, audio, text):
    await session._provider_event({"type": "session.output_audio.delta",
        "delta": base64.b64encode(audio).decode("ascii")})
    await session._provider_event({"type": "session.output_transcript.delta", "delta": text})
    await session._provider_event({"type": "session.turn.completed"})


async def acknowledge(session):
    await input_events(session, [{"type": "websocket.receive", "text": json.dumps({
        "event": "played", "generation": session.generation, "id": mark,
    })} for mark in session.audio_marks])


async def originals(connection):
    return await (await connection.execute(
        "SELECT m.id,m.message,m.type,a.public_id FROM MESSAGES m "
        "LEFT JOIN FILE_ATTACHMENTS a ON a.message_id=m.id ORDER BY m.id")).fetchall()


def capture_rows(rows):
    return [row for row in rows if row["message"].startswith('[{"type": "audio_file"')]


def transcript_rows(rows):
    from integrations.messaging_voice_notes.service import extract_message_text
    return [{**dict(row), "message": extract_message_text(row["message"])}
            for row in rows if row not in capture_rows(rows)]


async def read_wav(reference):
    content, _ = await file_storage.read_attachment_bytes(reference, user_id=1, conversation_id=1)
    with wave.open(io.BytesIO(content), "rb") as recording:
        assert (recording.getnchannels(), recording.getsampwidth()) == (1, 2)
        return recording.getframerate(), recording.readframes(recording.getnframes())


@pytest.mark.asyncio
async def test_duplex_failed_close_drains_literal_text_and_keeps_only_heard_gated_pcm(live_recording, mock_db):
    from integrations.live.errors import LiveContinuityError

    live = live_recording
    live.settings["kind"] = "gemini_live_duplex"
    microphone, speech = b"\x00\x10" * 320, b"\x00\x20" * 2400
    await live._submit_media("audio", microphone)
    await live._provider_event({"type": "session.input_transcript.delta", "delta": "First question."})
    await live._provider_event({"type": "session.interaction.active"})
    for pcm in (bytes(96000), speech, bytes(96000)):
        await live._provider_event({"type": "session.output_audio.delta", "delta": base64.b64encode(pcm).decode()})
    await live._provider_event({"type": "session.output_transcript.delta", "delta": "Heard answer."})
    await acknowledge(live)
    live._last_spoken_at = time.monotonic() - 1
    await live._flush()
    assert not live.pending and live.fragments["bot"] == ["Heard answer."]  # Quiet alone is not idle.
    await live._provider_event({"type": "session.interaction.idle"})
    live.client = SimpleNamespace(_aurvek_internal_realtime_bridge=True,
        close=AsyncMock(side_effect=LiveContinuityError("Unconfirmed completion")),
        final_usage_confirmed=False, drain_events=lambda: iter([
            {"type": "session.input_transcript.delta", "delta": "Final user words."},
            {"type": "session.output_audio.delta", "delta": base64.b64encode(bytes(960)).decode()},
            {"type": "session.output_audio.delta", "delta": base64.b64encode(speech).decode()},
            {"type": "session.output_transcript.delta", "delta": "Unheard answer."},
            {"type": "session.usage.updated", "usage": {}},
        ]))
    live.meter = SimpleNamespace(observe=AsyncMock(), close=AsyncMock(), cover=AsyncMock())
    with pytest.raises(LiveContinuityError):
        await live._finalize()
    live.meter.close.assert_awaited_once_with(confirmed=False)
    live.meter.observe.assert_awaited_once()
    live.meter.cover.assert_not_awaited()
    async with mock_db() as connection:
        rows = await originals(connection)
    assert [(row["type"], row["message"]) for row in transcript_rows(rows)] == [
        ("user", "First question."), ("bot", "Heard answer."), ("user", "Final user words.")]
    captures = {json.loads(row["message"])[0]["audio_file"]["live_capture"]["role"]: row
                for row in capture_rows(rows)}
    assert await read_wav(captures["user"]["public_id"]) == (16000, microphone)
    assert await read_wav(captures["bot"]["public_id"]) == (24000, bytes(7680) + speech + bytes(24000))


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["gemini_live", "openai_live"])
async def test_native_capture_is_separate_from_transcripts_and_output_requires_playback(live_recording, mock_db, kind):
    session = live_recording
    session.settings["kind"] = kind
    user_pcm, bot_pcm = b"\x00\x10" * 320, b"\x00\x20" * 480
    await input_events(session, [{"type": "websocket.receive", "bytes": user_pcm}])
    await session._provider_event({"type": "session.input_transcript.delta", "delta": "Hello"})
    await reply(session, bot_pcm, "Good morning")
    await session._flush()
    async with mock_db() as connection:
        rows = await originals(connection)
    assert [row["message"] for row in transcript_rows(rows)] == ["Hello"]
    assert rows[0]["public_id"] is None
    if kind == "openai_live":
        assert session.client.send_audio.await_args.args[0] != user_pcm  # Playback retains input before resampling.

    await acknowledge(session)
    await session._flush()
    await input_events(session, [{"type": "websocket.receive", "bytes": user_pcm[::-1]}])
    await session._provider_event({"type": "session.input_transcript.delta", "delta": "Another question"})
    await session._flush(final=True)
    async with mock_db() as connection:
        rows = await originals(connection)
        metadata = await load_original_recordings(connection, None, [row["id"] for row in rows],
            conversation_id=1, user_id=1)
        from tools.download_mp3 import _discover_original_audio_sources
        download_sources = await _discover_original_audio_sources(connection, 1)
        assert set(download_sources) == {row["id"] for row in capture_rows(rows)}
        assert all(source.kind == "attachment" for source in download_sources.values())
        assert await load_original_recordings(connection, None, [row["id"] for row in rows],
            conversation_id=1, user_id=2) == {}
        assert await load_original_recordings(connection, None, [row["id"] for row in rows],
            conversation_id=2, user_id=1) == {}
    assert [row["message"] for row in transcript_rows(rows)] == ["Hello", "Good morning", "Another question"]
    # Barge-in can flush confirmed speaker audio before the microphone capture.
    captures = sorted(capture_rows(rows), key=lambda row:
        json.loads(row["message"])[0]["audio_file"]["live_capture"]["role"] != "user")
    assert len(captures) == 2 and len(metadata) == 2
    assert all(item["original_audio_is_capture"] for item in metadata.values())
    assert await read_wav(captures[0]["public_id"]) == (16000, user_pcm + user_pcm[::-1])
    assert await read_wav(captures[1]["public_id"]) == (24000, bot_pcm)
    details = [json.loads(row["message"])[0]["audio_file"]["live_capture"] for row in captures]
    assert details[0]["session_id"] == details[1]["session_id"]
    assert all(item["transcript_alignment"] == "unavailable" for item in details)
    assert [item["delivery"] for item in details] == ["captured_not_provider_acknowledged", "playback_confirmed"]


@pytest.mark.asyncio
async def test_interruption_and_final_drain_never_attach_unplayed_audio(live_recording, mock_db):
    session = live_recording
    heard, unheard, resumed = (value * 480 for value in (b"\x00\x10", b"\x00\x20", b"\x00\x30"))
    await reply(session, heard, "Heard")
    await acknowledge(session)
    await reply(session, unheard, "Canceled")
    await session._provider_event({"type": "session.output_audio.interrupted"})
    await reply(session, resumed, "Resumed")
    await acknowledge(session)
    await session._provider_event({"type": "session.output_audio.delta",
        "delta": base64.b64encode(unheard).decode("ascii")}, draining=True)
    await session._flush(final=True)
    async with mock_db() as connection:
        rows = await originals(connection)
    assert [row["message"] for row in transcript_rows(rows)] == ["Heard", "Resumed"]
    captures = capture_rows(rows)
    assert await read_wav(captures[0]["public_id"]) == (24000, heard)
    assert await read_wav(captures[1]["public_id"]) == (24000, resumed)
    assert json.loads(captures[1]["message"])[0]["audio_file"]["live_capture"]["start_sample"] == 960


@pytest.mark.asyncio
async def test_storage_quota_failure_preserves_text_and_notifies_once(live_recording, mock_db):
    session = live_recording
    async with mock_db() as connection:
        await connection.execute("INSERT INTO USER_DETAILS(user_id,storage_quota_bytes) VALUES(1,1)")
        await connection.commit()
    for text in ("First", "Second"):
        await session._persist(text, "user", audio=b"\x00\x10" * 320)
    async with mock_db() as connection:
        rows = await originals(connection)
        assert (await (await connection.execute("SELECT COUNT(*) FROM FILE_ATTACHMENTS")).fetchone())[0] == 0
    assert [row["message"] for row in transcript_rows(rows)] == ["First", "Second"]
    session.websocket.send_json.assert_awaited_once_with({"event": "notice", "generation": 0,
                                                        "message": "voice_recording_unavailable"})


@pytest.mark.asyncio
async def test_revoked_commit_discards_pending_recording(live_recording, mock_db):
    session = live_recording
    session.foreground.context = replace(session.foreground.context, commit_guard=AsyncMock(return_value=False))
    with pytest.raises(StaleChannelTurnError):
        await session._persist("Stale", "user", audio=b"\x00\x10" * 320)
    async with mock_db() as connection:
        assert await originals(connection) == []
        assert (await (await connection.execute("SELECT COUNT(*) FROM FILE_ATTACHMENTS")).fetchone())[0] == 0
        assert (await (await connection.execute("SELECT COUNT(*) FROM FILE_BLOBS")).fetchone())[0] == 0


@pytest.mark.asyncio
async def test_original_playback_is_private_and_quiet_edges_keep_context(live_recording, mock_db, monkeypatch):
    from chat.routes import attachments
    session = live_recording
    speech = b"\x00\x10" * 16000
    await session._persist("Recorded", "user", audio=b"\x00\x00" * 32000 + speech + b"\x00\x00" * 32000)
    async with mock_db() as connection:
        reference = (await originals(connection))[0]["public_id"]
    assert await read_wav(reference) == (16000, b"\x00\x00" * 8000 + speech + b"\x00\x00" * 8000)

    class Reader:
        id = 1

        @property
        async def is_admin(self):
            return False

    monkeypatch.setattr(attachments, "get_db_connection", mock_db)
    response = await attachments.serve_attachment_file(reference, Reader())
    assert response.media_type == "audio/wav"
    assert response.headers["cache-control"] == "private, no-store, max-age=0"
    Reader.id = 2
    with pytest.raises(HTTPException) as exc:
        await attachments.serve_attachment_file(reference, Reader())
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_capture_quota_failure_preserves_private_retry_and_never_announces_resumed(live_recording, mock_db):
    from integrations.live.errors import LiveCaptureRetentionError
    from integrations.live.recording import read_recovery, recovery_directory
    session = live_recording
    pcm = b"\x01\x00\xff\xff" * 320
    session.audio["user"].extend(pcm)
    session.client.close = AsyncMock()
    session.client.drain_events = lambda: []
    session.client.final_usage_confirmed = False
    session.meter = SimpleNamespace(close=AsyncMock())
    async with mock_db() as connection:
        await connection.execute("INSERT INTO USER_DETAILS(user_id,storage_quota_bytes) VALUES(1,1)")
        await connection.commit()
    with pytest.raises(LiveCaptureRetentionError):
        await session._provider_event({"type": "session.connection.resumed", "input_unconfirmed": True})
    assert session.audio["user"].prefix(len(pcm)) == pcm
    assert not any(call.args[0]["event"] == "resumed" for call in session.websocket.send_json.await_args_list)
    with pytest.raises(LiveCaptureRetentionError):
        await session._finalize()
    directory = recovery_directory(1, 1)
    manifest, = directory.glob("*.json")
    body, retained = read_recovery(manifest)
    assert retained == pcm and body["metadata"]["transcription_confirmation"] == "not_asserted"
    async with mock_db() as connection:
        assert await originals(connection) == []
        await connection.execute("UPDATE USER_DETAILS SET storage_quota_bytes=1000000 WHERE user_id=1")
        await connection.commit()
    # A crash after the attachment commit but before journal removal must not
    # duplicate it. Reconcile that actual durable state on the next start.
    await session._persist_capture(pcm, body["metadata"], recovering=True)
    await session._restore_captures()
    await session._restore_captures()
    async with mock_db() as connection:
        captures = capture_rows(await originals(connection))
    assert len(captures) == 1
    assert await read_wav(captures[0]["public_id"]) == (16000, pcm)
    assert list(directory.iterdir()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("committed", [False, True])
async def test_failed_text_without_pending_pcm_reconciles_known_or_ambiguous_commit(live_recording, mock_db, monkeypatch, committed):
    from integrations.live.errors import LiveCaptureRetentionError
    from integrations.live.recording import read_recovery, recovery_directory
    save = persistence._save_content_to_db_immediate
    async def uncertain_save(*args, **kwargs):
        if committed:
            await save(*args, **kwargs)
        raise OSError("Storage failure")
    monkeypatch.setattr(persistence, "_save_content_to_db_immediate", uncertain_save)
    live_recording.fragments["user"] = ["ASR arrived after its audio checkpoint"]
    with pytest.raises(LiveCaptureRetentionError):
        await live_recording._flush()
    live_recording._preserve_captures()
    manifest, = recovery_directory(1, 1).glob("*.json")
    body, pcm = read_recovery(manifest)
    assert pcm == b"" and body["pending_text"][0]["text"] == live_recording.fragments["user"][0]
    monkeypatch.setattr(persistence, "_save_content_to_db_immediate", save)
    await live_recording._restore_captures()
    assert not manifest.exists()
    assert not live_recording._committed_history
    async with mock_db() as connection:
        rows = await originals(connection)
    assert len(rows) == 1
    assert transcript_rows(rows)[0]["message"] == live_recording.fragments["user"][0]
    assert json.loads(rows[0]["message"])[0]["native_live_checkpoint"]["id"] == body["pending_text"][0]["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_role", ["user", "bot"])
@pytest.mark.parametrize("recover", [False, True])
async def test_continuous_checkpoint_failure_keeps_turn_order_on_close_or_recovery(
        live_recording, mock_db, monkeypatch, failed_role, recover):
    from integrations.live.errors import LiveCaptureRetentionError
    from integrations.live.recording import read_recovery, recovery_directory

    live = live_recording
    live.settings["kind"] = "openai_live"
    save = persistence._save_content_to_db_immediate

    async def failed_save(*args, **kwargs):
        role = "bot" if kwargs["save_assistant_message"] else "user"
        if role == failed_role:
            raise OSError("Synthetic checkpoint failure")
        return await save(*args, **kwargs)

    await live._provider_event({"type": "session.input_transcript.delta", "delta": "First question."})
    await live._provider_event({"type": "session.output_audio.delta",
        "delta": base64.b64encode(b"\x00\x10" * 480).decode()})
    await live._provider_event({"type": "session.output_transcript.delta", "delta": "First answer."})
    await live._provider_event({"type": "session.output_audio.delta",
        "delta": base64.b64encode(b"\0" * 24000).decode()})
    await acknowledge(live)
    monkeypatch.setattr(persistence, "_save_content_to_db_immediate", failed_save)
    with pytest.raises(LiveCaptureRetentionError):
        await live._provider_event({"type": "session.input_transcript.delta", "delta": "Second question."})
    await live._provider_event({"type": "session.input_transcript.delta", "delta": " More detail."}, draining=True)
    if recover:
        with pytest.raises(LiveCaptureRetentionError):
            await live._flush(final=True)
        live._preserve_captures()
        manifest, = recovery_directory(1, 1).glob("*.json")
        body, _ = read_recovery(manifest)
        assert body["pending_text"][-1]["text"] == "Second question. More detail."
    monkeypatch.setattr(persistence, "_save_content_to_db_immediate", save)
    if recover:
        await live._restore_captures()
        await live._restore_captures()
    else:
        await live._flush(final=True)
        assert not live.fragments["user"] and not live._deferred_user_fragments
    async with mock_db() as connection:
        rows = await originals(connection)
    assert [(row["type"], row["message"]) for row in transcript_rows(rows)] == [
        ("user", "First question."), ("bot", "First answer."), ("user", "Second question. More detail.")]


@pytest.mark.asyncio
async def test_final_heard_answer_enters_recovery_before_a_failed_user_write(live_recording, mock_db, monkeypatch):
    from integrations.live.errors import LiveCaptureRetentionError
    from integrations.live.recording import read_recovery, recovery_directory

    live = live_recording
    live.settings["kind"] = "openai_live"
    live.client.close = AsyncMock()
    live.client.drain_events = lambda: []
    live.client.final_usage_confirmed = False
    live.meter = SimpleNamespace(close=AsyncMock())
    await live._provider_event({"type": "session.input_transcript.delta", "delta": "Question."})
    await live._provider_event({"type": "session.output_transcript.delta", "delta": "Heard final answer."})
    for pcm in (b"\x00\x10" * 480, b"\0" * 24000):
        await live._provider_event({"type": "session.output_audio.delta", "delta": base64.b64encode(pcm).decode()})
    await acknowledge(live)
    save = persistence._save_content_to_db_immediate
    monkeypatch.setattr(persistence, "_save_content_to_db_immediate", AsyncMock(side_effect=OSError("Synthetic failure")))
    with pytest.raises(LiveCaptureRetentionError):
        await live._finalize()
    manifest, = recovery_directory(1, 1).glob("*.json")
    body, pcm = read_recovery(manifest)
    assert pcm == b"\x00\x10" * 480 + b"\0" * 24000
    assert [item["text"] for item in body["pending_text"]] == ["Question.", "Heard final answer."]
    monkeypatch.setattr(persistence, "_save_content_to_db_immediate", save)
    await live._restore_captures()
    async with mock_db() as connection:
        rows = await originals(connection)
    assert [(row["type"], row["message"]) for row in transcript_rows(rows)] == [
        ("user", "Question."), ("bot", "Heard final answer.")]


@pytest.mark.asyncio
@pytest.mark.parametrize("denial", ["access", "guard"])
async def test_rejected_access_never_creates_recovery_journal(live_recording, denial):
    from integrations.live.recording import recovery_directory
    from integrations.embed.models import EmbedError
    session = live_recording
    session.audio["user"].extend(b"\x00\x10" * 320)
    session.client.close = AsyncMock()
    session.client.drain_events = lambda: []
    session.client.final_usage_confirmed = False
    session.meter = SimpleNamespace(close=AsyncMock())
    if denial == "access":
        session.check_access.side_effect = EmbedError("unauthenticated", 401)
    else:
        session.foreground.context = replace(session.foreground.context, commit_guard=AsyncMock(return_value=False))
    with pytest.raises((EmbedError, StaleChannelTurnError)):
        await session._finalize()
    assert not recovery_directory(1, 1).exists()


@pytest.mark.asyncio
async def test_recovery_refuses_a_different_authorized_origin(live_recording, mock_db):
    from integrations.live.recording import recovery_directory
    from integrations.embed.models import EmbedError
    live_recording.audio["user"].extend(b"\x00\x10" * 320)
    live_recording._preserve_captures()
    live_recording.settings["conversation"]["prompt_id"] = 2
    with pytest.raises(EmbedError, match="live_capture_origin_changed"):
        await live_recording._restore_captures()
    assert len(list(recovery_directory(1, 1).glob("*.json"))) == 1
    async with mock_db() as connection:
        assert await originals(connection) == []


@pytest.mark.asyncio
async def test_capture_history_uses_scoped_voice_without_general_attachment_permission(live_recording, mock_db, monkeypatch):
    from chat.services.message_rendering import process_message
    from integrations.applications import web_audio
    from tests.test_application_runtime import application
    context = application(user_id=1, capabilities={"text": True, "voice": True, "stt": True, "tts": True})
    pcm = b"\x00\x10" * 320
    live_recording.audio["user"].extend(pcm)
    await live_recording._flush(final=True)
    user = SimpleNamespace(id=1, username="capture-test")
    async with mock_db() as connection:
        row, = await originals(connection)
        metadata = await load_original_recordings(connection, context, [row["id"]])
        for revoked in ({"voice": True}, {"stt": True}):
            assert await load_original_recordings(connection, replace(context, capabilities=revoked), [row["id"]]) == {}
    # This is the real embedded projector: no generic attachment URL escapes.
    rendered = await process_message(row["message"], None, user, conversation_id=1,
        message_id=row["id"], application=context, generated_media_records={})
    assert rendered == "[]"
    item = metadata[row["id"]]
    assert item["original_audio_is_capture"] and item["original_audio_label"].startswith("Live microphone capture")
    assert item["original_audio_url"].startswith("/api/conversations/1/voice/audio?attachment_ref=")
    monkeypatch.setattr(web_audio, "get_db_connection", mock_db)
    access = AsyncMock(return_value=(user, context, None))
    monkeypatch.setattr(web_audio, "_audio_request", access)
    response = await web_audio.read_recording(1, None, row["public_id"])
    assert response.media_type == "audio/wav" and "no-store" in response.headers["cache-control"]
    access.return_value = (user, replace(context, capabilities={"voice": True}), None)
    with pytest.raises(HTTPException):
        await web_audio.read_recording(1, None, row["public_id"])


def test_actual_history_renderer_displays_capture_once_and_plays_original():
    from pathlib import Path
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for the history renderer test")
    harness = r"""
const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert/strict');
const source = fs.readFileSync(process.argv[1], 'utf8');
function actual(name) {const start = source.indexOf('function ' + name + '(');
  return source.slice(start, source.indexOf('\nfunction ', start + 1));}
const nodes = [], played = [];
function element() {const classes = new Set(); const value = {children: [], dataset: {}, style: {},
  classList: {add: (...items) => items.forEach(item => classes.add(item)), contains: item => classes.has(item)},
  appendChild(child) {this.children.push(child);}, addEventListener() {}, setAttribute() {}};
  nodes.push(value); return value;}
const sandbox = {console, currentConversationId: 1, processedMessageIds: new Set(),
  document: {createElement: element}, convertToLocalTime: value => ({originalUtc: value}),
  createAvatar: element, normalizeMessageChannelProvenance: () => null, createMessageChannelBadge: () => null,
  getVoiceInterruptionPresentation: () => null, applyCollapsibleUserMsg() {}, applyCollapsibleCodeBlocks() {},
  accessibleCopyControl() {}, isMyBookmarksView: () => false, initializeNewImages() {},
  renderMarkdownIntoElement: (target, text) => {target.textContent = text;},
  playOriginalAudio: (url, icon, label) => played.push({url, label}),
  window: {AurvekI18n: {t: value => value, bindAttribute() {}, bindValue() {}, bindText() {}}}};
vm.createContext(sandbox);
vm.runInContext(actual('addMessage') + '\n' + actual('processMessage'), sandbox);
for (const embedded of [false, true]) {
  sandbox.window.AurvekEmbed = embedded ? {config: {application: true}} : undefined;
  for (const role of ['user', 'bot']) {
    const container = element(), ids = new Set(), before = nodes.length;
    const message = {id: 7, type: role, date: '2026-11-30 01:00:00', message: embedded ? '[]' : '[{"type":"audio_file"}]',
      original_audio_is_capture: true, original_audio_label: 'Live ' + role + ' capture 0.000-15.000s.wav',
      original_audio_url: embedded ? '/api/conversations/1/voice/audio?attachment_ref=private' : '/api/attachments/private'};
    sandbox.processMessage(message, container, false, ids);
    sandbox.processMessage(message, container, false, ids);
    assert.equal(container.children.length, 1);
    const icons = nodes.slice(before).filter(node => node.dataset.audioSource === 'original');
    assert.equal(icons.length, 1); icons[0].onclick();
    assert.deepEqual(played.at(-1), {url: message.original_audio_url, label: message.original_audio_label});
    assert.ok(nodes.slice(before).some(node => node.textContent === message.original_audio_label));
  }
}
"""
    script = Path(__file__).resolve().parents[1] / "data/static/js/chat/chat.js"
    result = subprocess.run([node, "-e", harness, str(script)], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
