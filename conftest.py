"""Keep every pytest entry point away from the developer's configuration and DBs."""

import os
from pathlib import Path
import sqlite3
import tempfile
from urllib.parse import parse_qs, urlsplit
from urllib.request import url2pathname

import dotenv
import dotenv.main
import pytest


_ROOT = Path(__file__).resolve().parent
_PATCH = pytest.MonkeyPatch()
_TEMP_ROOT = _ROOT / "tmp"
_TEMP_ROOT.mkdir(exist_ok=True)
# DATABASE is relative to db/. Keep the disposable directory on the same
# Windows drive without changing the product's database-path contract.
_TEMP = tempfile.TemporaryDirectory(prefix="aurvek-pytest-", dir=_TEMP_ROOT)
_DATABASE = Path(_TEMP.name) / "Aurvek.db"
_CONNECT = sqlite3.connect


def _ignore_dotenv(*args, **kwargs):
    return False


# python-dotenv 1.0 does not support PYTHON_DOTENV_DISABLED. Install this before
# test modules import application modules, including application_saas/tests.
_PATCH.setattr(dotenv, "load_dotenv", _ignore_dotenv)
_PATCH.setattr(dotenv.main, "load_dotenv", _ignore_dotenv)

# Override exported credentials too; setdefault would retain the owner's keys.
for _name in (
    "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_KEY", "GOOGLE_API_KEY",
    "XAI_KEY", "XAI_API_KEY", "OPENROUTER_API_KEY", "MINIMAX_API_KEY",
    "MOONSHOT_API_KEY", "KIMI_API_KEY", "PERPLEXITY_API_KEY", "IDEOGRAM_KEY",
    "ELEVEN_KEY", "ELEVEN_KEY_1", "ELEVENLABS_API_KEY", "DEEPGRAM_KEY", "DEEPGRAM_API_KEY",
    "STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET", "POSTMARK_SERVER_TOKEN",
    "PAYPAL_CLIENT_ID", "PAYPAL_CLIENT_SECRET", "PAYPAL_CLIENT_ID_SANDBOX",
    "PAYPAL_CLIENT_SECRET_SANDBOX", "TWILIO_AUTH", "TWILIO_AUTH_TOKEN",
    "TWILIO_SID", "SERVICE_SID", "CLOUDFLARE_API_KEY", "CLOUDFLARE_API_TOKEN",
    "CLOUDFLARE_SECRET", "GOOGLE_CLIENT_SECRET", "GOOGLE_CLIENT_ID",
    "MEM0_API_KEY", "ATAGIA_API_KEY", "GRANSABIO_API_KEY",
    "TELEGRAM_BOT_TOKEN", "TELEGRAM_WEBHOOK_SECRET", "POE_API_KEY",
    "AURVEK_MUSIC_ELEVENLABS_KEY", "TYPESAFE_API_KEY",
    "APPLE_PRIVATE_KEY", "APPLE_PRIVATE_KEY_PATH",
    "TURNSTILE_SECRET_KEY", "RECAPTCHA_SECRET_KEY",
    "GOOGLE_MAPS_API_KEY", "GPTSUB_ENCRYPTION_KEY", "GRANSABIO_LEGACY_PASSWORD_PEPPER",
    "AURVEK_SAAS_STRIPE_LIVE_SECRET_KEY", "AURVEK_SAAS_STRIPE_LIVE_WEBHOOK_SECRET",
    "AURVEK_SAAS_STRIPE_TEST_SECRET_KEY", "AURVEK_SAAS_STRIPE_TEST_WEBHOOK_SECRET",
):
    _PATCH.setenv(_name, "")

for _name in tuple(os.environ):
    if _name.startswith("ELEVEN_KEY_") and _name.removeprefix("ELEVEN_KEY_").isdigit():
        _PATCH.setenv(_name, "")

for _name, _value in {
    "APP_SECRET_KEY": "pytest-only-secret-not-used-outside-tests",
    "PEPPER": "pytest-only-pepper-not-used-outside-tests",
    "OPENAI_KEY": "pytest-only-openai-key-not-used-outside-tests",
    "DATABASE": os.path.relpath(_DATABASE, _ROOT / "db"),
    "ENVIRONMENT": "test",
    "PRIMARY_APP_DOMAIN": "",
    "SECURITY_REDIS_MODE": "off",
    "REDIS_IMG_TOKEN": "0",
    "USE_EMAIL_SERVICE": "false",
    "ATAGIA_ENABLED": "false",
    "MEMORY_ACTIVE_PROVIDER": "none",
    "AURVEK_SAAS_TOPUP_MODE": "off",
}.items():
    _PATCH.setenv(_name, _value)


def _connect_test_database(database, *args, **kwargs):
    """Fail on accidental access to operational SQLite files, even read-only."""
    name = os.fsdecode(database)
    if name.startswith("file:"):
        parsed = urlsplit(name)
        if parse_qs(parsed.query).get("mode") == ["memory"]:
            return _CONNECT(database, *args, **kwargs)
        uri_path = parsed.path
        if parsed.netloc and parsed.netloc != "localhost":
            uri_path = "//" + parsed.netloc + uri_path
        name = url2pathname(uri_path)
    if name != ":memory:":
        path = Path(name).resolve()
        if (path.is_relative_to(_ROOT / "db")
                or path.is_relative_to(_ROOT / "data")
                or path in {_ROOT / "Aurvek.db", _ROOT / "security.db"}):
            raise RuntimeError("Tests must use a temporary database, not operational data")
    return _CONNECT(database, *args, **kwargs)


_PATCH.setattr(sqlite3, "connect", _connect_test_database)


def pytest_unconfigure(config):
    _PATCH.undo()
    # Remove only this session's uniquely generated directory, never tmp/ itself.
    assert Path(_TEMP.name).resolve().parent == _TEMP_ROOT.resolve()
    _TEMP.cleanup()
