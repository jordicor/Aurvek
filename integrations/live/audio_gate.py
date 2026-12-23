"""Split continuous PCM16 output into audible stretches without dead silence."""

import audioop
from collections import deque


CHUNK_MS = 20
SPEECH_START_RMS = 0.009
SPEECH_KEEP_RMS = 0.002
SPEECH_PREROLL_MS = 160
SPEECH_HANGOVER_MS = 500


class SpeechGate:
    """Acoustic boundaries only; the provider still owns interaction completion."""

    def __init__(self, rate: int = 24000):
        self._frame_bytes = rate * CHUNK_MS // 1000 * 2
        self._preroll = deque(maxlen=SPEECH_PREROLL_MS // CHUNK_MS)
        self._count = 0
        self.reset()

    def reset(self) -> None:
        self._rest = b""
        self._preroll.clear()
        self._quiet_ms = 0
        self.turn = ""

    def feed(self, pcm: bytes) -> list[tuple[str, str, bytes]]:
        data = self._rest + pcm
        whole = len(data) - len(data) % self._frame_bytes
        self._rest = data[whole:]
        pieces = []
        speech = bytearray()
        for start in range(0, whole, self._frame_bytes):
            frame = data[start:start + self._frame_bytes]
            level = audioop.rms(frame, 2) / 32768.0
            if not self.turn:
                if level < SPEECH_START_RMS:
                    self._preroll.append(frame)
                    continue
                self._count += 1
                self.turn = f"speech-{self._count}"
                self._quiet_ms = 0
                speech.extend(b"".join(self._preroll))
                self._preroll.clear()
            speech.extend(frame)
            self._quiet_ms = 0 if level >= SPEECH_KEEP_RMS else self._quiet_ms + CHUNK_MS
            if self._quiet_ms >= SPEECH_HANGOVER_MS:
                pieces.append(("speech", self.turn, bytes(speech)))
                pieces.append(("end", self.turn, b""))
                speech = bytearray()
                self.turn = ""
        if speech:
            pieces.append(("speech", self.turn, bytes(speech)))
        return pieces
