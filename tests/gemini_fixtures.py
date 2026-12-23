"""Synthetic Gemini streams used by chat, search, and tool-call tests."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from ai_runtime.providers import gemini


def chunk(parts=None, finish=None, usage=None):
    return gemini.genai_types.GenerateContentResponse(
        candidates=[gemini.genai_types.Candidate(
            content=gemini.genai_types.Content(role="model", parts=parts or []),
            finish_reason=finish,
        )] if parts is not None or finish else [],
        usage_metadata=usage,
    )


def setup_gemini(monkeypatch, chunks, *, error=None):
    captured = []

    class Models:
        async def generate_content_stream(self, **kwargs):
            captured.append(kwargs)
            async def stream():
                for chunk in chunks:
                    yield chunk
                if error is not None:
                    raise error
            return stream()

    monkeypatch.setattr(gemini.google_genai, "Client", lambda **kwargs:
        SimpleNamespace(aio=SimpleNamespace(models=Models(), aclose=AsyncMock())))
    monkeypatch.setattr(gemini, "record_provider_success_for_label", AsyncMock())
    monkeypatch.setattr(gemini, "record_provider_error_for_label", AsyncMock())
    monkeypatch.setattr(gemini, "stop_signals", {})
    return gemini, captured
