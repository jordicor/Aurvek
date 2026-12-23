"""Client locale hints and SMS configuration fail before startup side effects."""

import json
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

import app as app_module


@pytest.mark.asyncio
@pytest.mark.parametrize("header,expected", [
    ("ES", "ES"), (" us ", "US"), ("XX", None), ("T1", None),
    ("", None), ("USA", None), ("12", None), ("\u00e9s", None),
])
async def test_country_uses_visitor_header(header, expected):
    request = Request({"type": "http", "headers": [(b"cf-ipcountry", header.encode("latin-1"))]})
    response = await app_module.get_client_country(request, current_user=object())
    assert response.status_code == 200
    assert json.loads(response.body) == {"country": expected}


@pytest.mark.asyncio
async def test_country_requires_authentication():
    response = await app_module.get_client_country(
        Request({"type": "http", "headers": []}), current_user=None,
    )
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_invalid_sms_limits_abort_startup_before_services(monkeypatch):
    monkeypatch.setenv("SMS_VERIFICATION_MAX_ATTEMPTS", "not-an-integer")
    initialize = AsyncMock()
    monkeypatch.setattr(app_module, "_initialize_tts_billing", initialize)
    with pytest.raises(RuntimeError, match="SMS_VERIFICATION_MAX_ATTEMPTS"):
        async with app_module.lifespan(app_module.app):
            pytest.fail("Invalid SMS configuration must not start the app")
    initialize.assert_not_awaited()
