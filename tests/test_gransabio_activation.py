"""Activation validates durable settings before any configuration write."""

import json
import sqlite3
import sys
import time
from contextlib import asynccontextmanager, closing

import aiosqlite
import pytest

import app
import gransabio_config
from tests.test_admin_ai_config_i18n import Admin, request


@pytest.fixture
def config_db(tmp_path, monkeypatch):
    path = tmp_path / "settings.sqlite"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE SYSTEM_CONFIG (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)")
        conn.executemany("INSERT INTO SYSTEM_CONFIG(key,value) VALUES (?,?)", [
            ("gransabio_enabled", "false"),
            ("gransabio_default_generator", "fixture-generator"),
            ("gransabio_default_gran_sabio_fallback", "false"),
        ])

    @asynccontextmanager
    async def connect(readonly=False):
        async with aiosqlite.connect(path) as conn:
            yield conn

    monkeypatch.setattr(app, "get_db_connection", connect)
    monkeypatch.setattr(gransabio_config, "get_db_connection", connect)
    monkeypatch.setattr(gransabio_config, "_config_cache", {
        **gransabio_config.GRANSABIO_DEFAULTS,
        "gransabio_default_generator": "stale-generator",
        "gransabio_default_gran_sabio_fallback": "false",
    })
    monkeypatch.setattr(gransabio_config, "_config_cache_time", time.time())
    return path


def stored_config(path):
    with closing(sqlite3.connect(path)) as conn:
        return dict(conn.execute("SELECT key,value FROM SYSTEM_CONFIG"))


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["read", "missing_module", "invalid_stored_config"])
async def test_activation_failure_keeps_durable_settings(config_db, monkeypatch, failure):
    if failure == "read":
        @asynccontextmanager
        async def unavailable(readonly=False):
            raise sqlite3.OperationalError("synthetic database unavailable")
            yield
        monkeypatch.setattr(gransabio_config, "get_db_connection", unavailable)
    elif failure == "missing_module":
        monkeypatch.setitem(sys.modules, "gransabio_service", None)
    else:
        with closing(sqlite3.connect(config_db)) as conn, conn:
            conn.execute("UPDATE SYSTEM_CONFIG SET value='' WHERE key='gransabio_default_generator'")

    before = stored_config(config_db)
    response = await app.admin_gransabio_post(request({"enabled": True}), Admin())
    assert response.status_code == 400
    assert json.loads(response.body)["success"] is False
    assert stored_config(config_db) == before
    assert b"synthetic database" not in response.body


@pytest.mark.asyncio
async def test_activation_merges_saved_settings_and_updates_without_mutating_cache(config_db):
    old_cache = gransabio_config._config_cache
    response = await app.admin_gransabio_post(
        request({"enabled": True, "generator_model": "updated-generator"}), Admin(),
    )
    assert response.status_code == 200
    assert json.loads(response.body)["success"] is True
    saved = stored_config(config_db)
    assert saved["gransabio_enabled"] == "true"
    assert saved["gransabio_default_generator"] == "updated-generator"
    assert saved["gransabio_default_gran_sabio_fallback"] == "false"
    assert old_cache["gransabio_default_generator"] == "stale-generator"
