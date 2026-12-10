"""Maintenance CLI validation must not stop ordinary tool discovery."""
import runpy
import socket
import dotenv
import requests
from pathlib import Path

import pytest


def test_import_without_cloudflare_credentials_is_safe(monkeypatch, capsys):
    configuration_loads = []

    def load_test_configuration(*args, **kwargs):
        configuration_loads.append(True)
        return False

    monkeypatch.setattr(dotenv, "load_dotenv", load_test_configuration)
    def forbidden(*args, **kwargs):
        raise AssertionError("Maintenance test attempted network access")
    monkeypatch.setattr(socket, "gethostbyname", forbidden)
    monkeypatch.setattr(requests.sessions.Session, "request", forbidden)
    for key in ("CLOUDFLARE_API_KEY", "CLOUDFLARE_EMAIL", "CLOUDFLARE_ZONE_ID"):
        monkeypatch.delenv(key, raising=False)
    script = Path(__file__).resolve().parents[1] / "tools/cf_whitelist_admin_ips.py"
    namespace = runpy.run_path(str(script), run_name="maintenance_import_check")
    assert capsys.readouterr().out == ""
    assert configuration_loads == []
    with pytest.raises(SystemExit) as error:
        namespace["main"]()
    assert error.value.code == 1
    assert configuration_loads == [True]
    assert "Missing CLOUDFLARE_API_KEY" in capsys.readouterr().out
