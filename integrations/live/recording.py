"""Bounded-memory native capture; sample clocks never claim ASR alignment."""

import io
import hashlib
import json
import os
import tempfile
import wave


class PCMSpool:
    """A FIFO backed by a private temporary file after 512 KiB in memory."""

    def __init__(self):
        self._file = tempfile.SpooledTemporaryFile(max_size=512 * 1024, mode="w+b")
        self._start = self._end = 0

    def __len__(self):
        return self._end - self._start

    def extend(self, data):
        self._file.seek(self._end)
        self._file.write(data)
        self._end += len(data)

    def prefix(self, size):
        self._file.seek(self._start)
        return self._file.read(min(size, len(self)))

    def consume(self, size):
        if not 0 <= size <= len(self):
            raise ValueError("Invalid PCM capture boundary")
        self._start += size
        if self._start == self._end:
            self.clear()
        elif self._start >= 16 * 1024 * 1024:
            # Compact in bounded chunks; a continuous microphone need never
            # become exactly empty while checkpoint writes are in progress.
            old, start, remaining = self._file, self._start, len(self)
            self._file = tempfile.SpooledTemporaryFile(max_size=512 * 1024, mode="w+b")
            old.seek(start)
            while chunk := old.read(512 * 1024):
                self._file.write(chunk)
            old.close()
            self._start, self._end = 0, remaining

    def clear(self):
        self._file.close()
        self._file = tempfile.SpooledTemporaryFile(max_size=512 * 1024, mode="w+b")
        self._start = self._end = 0

    def close(self):
        self._file.close()


def capture_wav(pcm, *, rate):
    output = io.BytesIO()
    with wave.open(output, "wb") as recording:
        recording.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        recording.writeframes(pcm)
    return output.getvalue()


def recovery_directory(user_id, conversation_id):
    from file_storage import FILE_BLOB_ROOT
    return FILE_BLOB_ROOT.parent / "live_capture_recovery" / str(int(user_id)) / str(int(conversation_id))


def retain_recovery(pcm, metadata, *, user_id, conversation_id, pending_text, origin):
    """A private retry journal outside the attachment quota, never a public URL."""
    directory = recovery_directory(user_id, conversation_id)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    stem = f"{metadata['session_id']}-{metadata['role']}-{metadata['sequence']}"
    raw, manifest = directory / f"{stem}.pcm", directory / f"{stem}.json"
    body = {"metadata": metadata, "size": len(pcm), "sha256": hashlib.sha256(pcm).hexdigest(),
            "pending_text": pending_text, "origin": origin}
    for path, data in ((raw, pcm), (manifest, json.dumps(body, ensure_ascii=True).encode("utf-8"))):
        temporary = path.with_suffix(path.suffix + ".tmp")
        with temporary.open("wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    return manifest


def read_recovery(manifest):
    body = json.loads(manifest.read_text(encoding="utf-8"))
    size = body["size"]
    if type(size) is not int or not 0 <= size <= 48000 * 15:
        raise ValueError("Invalid native capture recovery size")
    with manifest.with_suffix(".pcm").open("rb") as stream:
        pcm = stream.read(size + 1)
    if len(pcm) != size or hashlib.sha256(pcm).hexdigest() != body["sha256"]:
        raise ValueError("Native capture recovery checksum mismatch")
    return body, pcm
