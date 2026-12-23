"""Exercise provider requests without credentials in URLs or live network calls."""

import importlib.util
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

import common
import llm_catalog
from tools import llm_caller


_VERDICT = json.dumps({"decision": "ALLOW", "threat_level": "none",
                       "threats_detected": [], "reason": "synthetic verdict"})


class Response:
    status = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self):
        return {"content": [{"text": _VERDICT}],
                "choices": [{"message": {"content": _VERDICT}}],
                "candidates": [{"content": {"parts": [{"text": _VERDICT}]}}]}


class Session(Response):
    def __init__(self, requests):
        self.requests = requests

    def post(self, url, *, headers, json, **kwargs):
        self.requests.append((url, headers))
        return Response()


@pytest.mark.asyncio
async def test_gemini_generation_key_only_in_header(monkeypatch):
    requests = []
    monkeypatch.setattr(llm_caller.aiohttp, "ClientSession", lambda *a, **kw: Session(requests))
    result = await llm_caller._call_gemini("synthetic-model", "system", "hello", 10, 100, "synthetic-key")
    assert result.text == _VERDICT
    assert requests == [("https://generativelanguage.googleapis.com/v1beta/models/synthetic-model:generateContent",
                         {"Content-Type": "application/json", "x-goog-api-key": "synthetic-key"})]


@pytest.mark.asyncio
async def test_gemini_catalog_keeps_key_out_of_paginated_query(monkeypatch):
    request = AsyncMock(side_effect=[{"models": [], "nextPageToken": "next"}, {"models": []}])
    monkeypatch.setattr(llm_catalog, "gemini_key", "synthetic-key")
    monkeypatch.setattr(llm_catalog, "_request_json", request)
    assert await llm_catalog._fetch_google_models() == []
    assert request.await_count == 2
    for call in request.await_args_list:
        assert "key" not in call.kwargs["params"]
        assert call.kwargs["headers"] == {"x-goog-api-key": "synthetic-key"}
    assert request.await_args_list[1].kwargs["params"]["pageToken"] == "next"


_PROVIDERS = [
    ("Claude", "claude_key", "ANTHROPIC_API_KEY", "x-api-key", ""),
    ("GPT", "openai_key", "OPENAI_API_KEY", "Authorization", "Bearer "),
    ("Gemini", "gemini_key", "GOOGLE_API_KEY", "x-goog-api-key", ""),
    ("xAI", "xai_key", "XAI_API_KEY", "Authorization", "Bearer "),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("provider,attribute,alias,header,prefix", _PROVIDERS)
@pytest.mark.parametrize("configured", [True, False])
async def test_guard_prefers_application_keys_and_stops_before_missing_key_request(
        monkeypatch, provider, attribute, alias, header, prefix, configured):
    monkeypatch.setattr(common, attribute, "canonical-key" if configured else "")
    monkeypatch.setenv(alias, "older-key" if configured else "")
    spec = importlib.util.spec_from_file_location("guard_auth_probe", Path(__file__).resolve().parents[1] / "security_guard_llm.py")
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    monkeypatch.setattr(guard, "get_security_guard_config",
                        AsyncMock(return_value={"id": 1, "provider": provider, "model": "synthetic-model"}))
    requests = []
    monkeypatch.setattr(guard.aiohttp, "ClientSession", lambda *a, **kw: Session(requests))
    result = await guard.check_security("A synthetic landing page request")
    assert result["checked"] is configured
    if configured:
        assert len(requests) == 1
        assert requests[0][1][header] == prefix + "canonical-key"
        assert "key=" not in requests[0][0]
    else:
        assert requests == []


@pytest.mark.parametrize("provider,attribute,alias,header,prefix", _PROVIDERS[1:])
def test_guard_retains_previous_environment_aliases(monkeypatch, provider, attribute, alias, header, prefix):
    monkeypatch.setattr(common, attribute, "")
    monkeypatch.setenv(alias, "legacy-test-key")
    spec = importlib.util.spec_from_file_location("guard_legacy_probe", Path(__file__).resolve().parents[1] / "security_guard_llm.py")
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    assert getattr(guard, alias) == "legacy-test-key"
