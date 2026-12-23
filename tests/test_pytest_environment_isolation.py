"""Exercise the shared guard through both actual pytest collection roots."""

import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


@pytest.mark.parametrize("test_directory", ["tests", "application_saas/tests"])
def test_collection_isolates_dotenv_credentials_and_databases(tmp_path, test_directory):
    root = Path(__file__).resolve().parents[1]
    shutil.copyfile(root / "conftest.py", tmp_path / "conftest.py")
    (tmp_path / ".env").write_text("AURVEK_DOTENV_SENTINEL=must-not-load\n", encoding="utf-8")
    database_dir = tmp_path / "db"
    database_dir.mkdir()
    protected = database_dir / "Aurvek.db"
    protected.write_bytes(b"synthetic-private-database-must-not-be-opened")
    test_path = tmp_path / test_directory / "test_guard.py"
    test_path.parent.mkdir(parents=True)
    test_path.write_text('''
import os
from pathlib import Path
import sqlite3
from contextlib import closing
import dotenv
import dotenv.main
import pytest

def test_guard():
    assert dotenv.load_dotenv('.env', override=True) is False
    assert dotenv.main.load_dotenv('.env', override=True) is False
    assert 'AURVEK_DOTENV_SENTINEL' not in os.environ
    assert os.environ['OPENAI_KEY'].startswith('pytest-only-')
    assert os.environ['STRIPE_SECRET_KEY'] == ''
    for key in ('TELEGRAM_BOT_TOKEN', 'AURVEK_SAAS_STRIPE_LIVE_SECRET_KEY',
                'AURVEK_MUSIC_ELEVENLABS_KEY', 'ELEVEN_KEY_12', 'APPLE_PRIVATE_KEY_PATH'):
        assert os.environ[key] == ''
    assert os.environ['AURVEK_SAAS_TOPUP_MODE'] == 'off'
    assert os.environ['ENVIRONMENT'] == 'test'
    assert os.environ['PRIMARY_APP_DOMAIN'] == ''
    assert os.environ['SECURITY_REDIS_MODE'] == 'off'
    absolute_uri = (Path.cwd() / 'db' / 'Aurvek.db').as_uri()
    for uri in ('file:db/Aurvek.db', absolute_uri,
                absolute_uri.replace('file:///', 'file://localhost/')):
        with pytest.raises(RuntimeError, match='temporary database'):
            sqlite3.connect(uri + '?mode=ro', uri=True)
    with closing(sqlite3.connect('file:db/' + os.environ['DATABASE'], uri=True)) as conn:
        conn.execute('CREATE TABLE isolated (value TEXT)')
        conn.execute("INSERT INTO isolated VALUES ('synthetic')")
        assert conn.execute('SELECT value FROM isolated').fetchone() == ('synthetic',)
''', encoding="utf-8")
    env = dict(os.environ, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
               OPENAI_KEY="inherited-test-credential", STRIPE_SECRET_KEY="inherited-test-credential",
               DATABASE="Aurvek.db", ENVIRONMENT="production", SECURITY_REDIS_MODE="required",
               PRIMARY_APP_DOMAIN="inherited.example.test")
    env.update({key: 'inherited-test-credential' for key in (
        'TELEGRAM_BOT_TOKEN', 'AURVEK_SAAS_STRIPE_LIVE_SECRET_KEY',
        'AURVEK_MUSIC_ELEVENLABS_KEY', 'ELEVEN_KEY_12', 'APPLE_PRIVATE_KEY_PATH',
    )})
    env['AURVEK_SAAS_TOPUP_MODE'] = 'live'
    result = subprocess.run(
        [sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", str(test_path)],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert protected.read_bytes() == b"synthetic-private-database-must-not-be-opened"
