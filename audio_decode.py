"""Bounded decoding shared by voice input and conversation audio exports."""

import subprocess

from pydub import AudioSegment

MAX_AUDIO_SECONDS = 15 * 60
_ATTACHMENT_DECODE_SAMPLE_RATE = 16_000
_ATTACHMENT_DECODE_SAMPLE_WIDTH = 2
_ATTACHMENT_DECODE_CHANNELS = 1
_ATTACHMENT_DECODE_TIMEOUT_SECONDS = 120
_ATTACHMENT_DECODE_MAX_SECONDS = MAX_AUDIO_SECONDS + 1
_MAX_ATTACHMENT_DECODED_BYTES = (
    _ATTACHMENT_DECODE_MAX_SECONDS
    * _ATTACHMENT_DECODE_SAMPLE_RATE
    * _ATTACHMENT_DECODE_SAMPLE_WIDTH
    * _ATTACHMENT_DECODE_CHANNELS
)


def decode_bounded_audio(
    data: bytes,
    audio_format: str | None,
) -> AudioSegment:
    """Decode untrusted compressed audio into bounded, normalized PCM."""
    command = [
        AudioSegment.converter,
        "-v",
        "error",
        "-nostdin",
        "-max_alloc",
        str(64 * 1024 * 1024),
        "-threads",
        "1",
    ]
    if audio_format:
        command.extend(("-f", audio_format))
    command.extend(
        (
            "-i",
            "pipe:0",
            "-map",
            "0:a:0",
            "-vn",
            "-sn",
            "-dn",
            "-t",
            str(_ATTACHMENT_DECODE_MAX_SECONDS),
            "-ac",
            str(_ATTACHMENT_DECODE_CHANNELS),
            "-ar",
            str(_ATTACHMENT_DECODE_SAMPLE_RATE),
            "-acodec",
            "pcm_s16le",
            "-f",
            "s16le",
            "pipe:1",
        )
    )
    result = subprocess.run(
        command,
        input=data,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
        timeout=_ATTACHMENT_DECODE_TIMEOUT_SECONDS,
    )
    if result.returncode != 0 or not result.stdout:
        raise RuntimeError("bounded attachment audio decode failed")
    if len(result.stdout) > _MAX_ATTACHMENT_DECODED_BYTES:
        raise RuntimeError("bounded attachment audio decode exceeded its limit")
    return AudioSegment(
        data=result.stdout,
        sample_width=_ATTACHMENT_DECODE_SAMPLE_WIDTH,
        frame_rate=_ATTACHMENT_DECODE_SAMPLE_RATE,
        channels=_ATTACHMENT_DECODE_CHANNELS,
    )
