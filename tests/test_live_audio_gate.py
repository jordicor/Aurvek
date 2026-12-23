"""Continuous audio is gated without losing confirmed testimony or closing."""

import asyncio
import base64
import time
from unittest.mock import AsyncMock

import pytest

from integrations.live.audio_gate import SpeechGate
from integrations.live.errors import LiveCaptureRetentionError
from tests.test_native_live_termination import ack, audio, session, spoken


def test_gate_normalizes_rms_and_preserves_preroll_hangover_and_partial_frames():
    gate = SpeechGate()
    noise = b"\x01\x00" * 24000
    assert gate.feed(noise) == []
    voice = b"\x00\x10" * 480
    assert gate.feed(voice[:100]) == []
    pieces = gate.feed(voice[100:])
    assert pieces == [("speech", "speech-1", noise[-7680:] + voice)]
    pieces = gate.feed(b"\0" * 48000)
    assert pieces == [("speech", "speech-1", b"\0" * 24000), ("end", "speech-1", b"")]
    assert not gate.turn and gate.feed(noise) == []
    gate.reset()
    assert gate.feed(voice) == [("speech", "speech-2", voice)]


@pytest.mark.asyncio
@pytest.mark.parametrize("draining", [False, True])
async def test_continuous_silence_is_not_sent_or_recorded_and_heard_text_is_preserved(draining):
    live = session("openai_live")
    await audio(live, b"\0" * 48000)
    assert not live.websocket.sent and not live.audio["bot"] and live.sent == 0
    await live._provider_event({"type": "session.input_transcript.delta", "delta": "First question."})
    await spoken(live, "The full answer.")
    await audio(live)
    await audio(live, b"\0" * 48000)
    sent = live.sent
    captured = len(live.audio["bot"])
    assert captured == 7680 + 960 + 24000
    await audio(live, b"\0" * 48000)
    assert live.sent == sent and len(live.audio["bot"]) == captured
    await ack(live, *live.audio_marks)
    # Input can arrive before the next maintenance tick queues the heard reply.
    await live._provider_event({"type": "session.input_transcript.delta", "delta": "Next question."}, draining=draining)
    assert live.generation == 0
    assert not any(item["event"] == "interrupted" for item in live.websocket.sent)
    await live._flush(final=True)
    assert [call.args for call in live._persist.await_args_list] == [
        ("First question.", "user"), ("The full answer.", "bot"), ("Next question.", "user")]
    assert len(live._persist_capture.await_args.args[0]) == captured


@pytest.mark.asyncio
async def test_barge_in_cuts_once_and_keeps_only_confirmed_capture():
    live = session("openai_live")
    await spoken(live, "This reply will be interrupted.")
    await audio(live)
    await ack(live, live.sent)
    heard_bytes = live.confirmed_bytes
    await audio(live)
    for text in ("Wait", ", another question."):
        await live._provider_event({"type": "session.input_transcript.delta", "delta": text})
    assert live.generation == 1 and not live._gate.turn
    assert live.sent == live.confirmed == 1
    assert len([item for item in live.websocket.sent if item["event"] == "interrupted"]) == 1
    assert len(live._persist_capture.await_args.args[0]) == heard_bytes
    assert not live.fragments["bot"] and not live.pending and not live.audio["bot"]
    # Accounting skips discarded bytes, without claiming they were heard.
    assert live._capture_consumed["bot"] == live.output_bytes == live.confirmed_bytes


@pytest.mark.asyncio
async def test_quiet_gate_flushes_transcript_after_playback_without_silence_byte_counter():
    live = session("openai_live")
    await spoken(live, "A completed thought.")
    await audio(live)
    await audio(live, b"\0" * 24000)
    live._last_spoken_at = time.monotonic() - .6
    await live._flush()
    live._persist.assert_not_awaited()
    await ack(live, *live.audio_marks)
    await live._flush()
    live._persist.assert_awaited_once_with("A completed thought.", "bot", audio=b"")


@pytest.mark.asyncio
async def test_drained_unplayed_audio_never_enters_gate_or_capture():
    live = session("openai_live")
    await live._provider_event({"type": "session.output_audio.delta",
        "delta": base64.b64encode(b"\x00\x10" * 480).decode()}, draining=True)
    assert live.sent == 0 and not live.audio["bot"] and not live._gate.turn
    assert live._unplayed_tail


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["storage", "cancel"])
async def test_received_input_survives_interruption_checkpoint_failure(failure):
    live = session("openai_live")
    await spoken(live, "Reply.")
    await audio(live)
    await ack(live, live.sent)
    await audio(live)
    entered, release = asyncio.Event(), asyncio.Event()

    async def capture(*_args):
        entered.set()
        await release.wait()
        if failure == "storage":
            raise LiveCaptureRetentionError("Synthetic storage failure")

    live._persist_capture = AsyncMock(side_effect=capture)
    received = asyncio.create_task(live._provider_event({
        "type": "session.input_transcript.delta", "delta": "Please stop."}))
    await asyncio.wait_for(entered.wait(), 1)
    if failure == "cancel":
        received.cancel()
    release.set()
    expected = asyncio.CancelledError if failure == "cancel" else LiveCaptureRetentionError
    with pytest.raises(expected):
        await received
    assert live._deferred_user_fragments == ["Please stop."]
    assert any(item["event"] == "interrupted" for item in live.websocket.sent)
    live._persist_capture = AsyncMock()
    await live._flush(final=True)
    live._persist.assert_awaited_once_with("Please stop.", "user")


@pytest.mark.asyncio
async def test_transcript_before_first_audio_survives_overlapping_input():
    live = session("openai_live")
    await spoken(live, "The start of the answer.")
    live._last_spoken_at = time.monotonic() - .6
    await live._flush()
    await live._provider_event({"type": "session.input_transcript.delta", "delta": "Question tail."})
    assert live.fragments["bot"] == ["The start of the answer."] and live.generation == 0
    await audio(live)
    await audio(live, b"\0" * 24000)
    await ack(live, *live.audio_marks)
    live._last_spoken_at = time.monotonic() - .6
    await live._flush()
    assert [call.args for call in live._persist.await_args_list] == [
        ("Question tail.", "user"), ("The start of the answer.", "bot")]


@pytest.mark.asyncio
async def test_final_flush_keeps_heard_text_without_waiting_for_a_maintenance_tick():
    live = session("openai_live")
    await spoken(live, "The final answer.")
    await audio(live)
    await audio(live, b"\0" * 24000)
    await ack(live, *live.audio_marks)
    await live._flush(final=True)
    live._persist.assert_awaited_once_with("The final answer.", "bot", audio=b"")


@pytest.mark.asyncio
async def test_unheard_audio_between_input_deltas_does_not_split_the_question():
    live = session("openai_live")
    for text in ("Please", " wait."):
        await audio(live)
        await live._provider_event({"type": "session.input_transcript.delta", "delta": text})
    live._persist.assert_not_awaited()
    await live._flush(final=True)
    live._persist.assert_awaited_once_with("Please wait.", "user")


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupted", [False, True])
async def test_input_tail_during_checkpoint_stays_before_the_heard_reply(interrupted):
    live = session("openai_live")
    entered, release = asyncio.Event(), asyncio.Event()
    writes = []

    async def persist(text, role, **_kwargs):
        if not writes:
            entered.set()
            await release.wait()
        writes.append((text, role))

    live._persist.side_effect = persist
    await live._provider_event({"type": "session.input_transcript.delta", "delta": "First question"})
    checkpoint = asyncio.create_task(live._flush())
    await asyncio.wait_for(entered.wait(), 1)
    await live._provider_event({"type": "session.input_transcript.delta", "delta": " with detail."})
    await spoken(live, "First answer.")
    await audio(live)
    await ack(live, *live.audio_marks)
    if interrupted:
        await audio(live)
    else:
        await audio(live, b"\0" * 24000)
        await ack(live, *live.audio_marks)
    next_question = asyncio.create_task(live._provider_event({
        "type": "session.input_transcript.delta", "delta": "Second question."}))
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(checkpoint, next_question)
    await live._flush(final=True)
    expected = [("First question", "user"), (" with detail.", "user")]
    if not interrupted:
        expected.append(("First answer.", "bot"))
    assert writes == expected + [("Second question.", "user")]


@pytest.mark.asyncio
async def test_final_input_after_partially_heard_audio_remains_a_separate_question():
    live = session("openai_live")
    await live._provider_event({"type": "session.input_transcript.delta", "delta": "First question."})
    await spoken(live, "Unfinished reply.")
    await audio(live)
    await ack(live, *live.audio_marks)
    await audio(live)
    await live._provider_event({"type": "session.input_transcript.delta", "delta": "Second question."}, draining=True)
    await live._flush(final=True)
    assert [call.args for call in live._persist.await_args_list] == [
        ("First question.", "user"), ("Second question.", "user")]
