"""Admin counters use the full filtered dataset, independent of its page."""
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

import app as aurvek_app


class Admin:
    @property
    async def is_admin(self):
        return True


@pytest.mark.asyncio
@pytest.mark.parametrize("query,total,hints,errors,page,visible", [
    ("page=99", 32, 10, 11, 2, 7),
    ("prompt_id=1&severity=info", 30, 10, 10, 1, 25),
    ("conversation_id=2&event_type=error", 2, 0, 1, 1, 2),
    ("prompt_id=999&page=99", 0, 0, 0, 1, 0),
])
async def test_filtered_watchdog_counts_and_pagination(
    mock_db, db_path, monkeypatch, query, total, hints, errors, page, visible
):
    conn = sqlite3.connect(db_path)
    try:
        conn.executemany("INSERT INTO PROMPTS(id,name) VALUES (?,?)", [(1, "one"), (2, "two")])
        conn.executemany("INSERT INTO CONVERSATIONS(id,user_id,chat_name) VALUES (?,1,?)", [(1, "one"), (2, "two")])
        rows = [(1, 1, "drift", "info", ("hint_generated", "error", None)[i % 3]) for i in range(30)]
        rows += [(2, 2, "error", "alert", "error"), (2, 2, "error", "alert", None)]
        conn.executemany("""INSERT INTO WATCHDOG_EVENTS
            (conversation_id,prompt_id,event_type,severity,action_taken) VALUES (?,?,?,?,?)""", rows)
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setattr(aurvek_app, "get_db_connection", mock_db)
    monkeypatch.setattr(aurvek_app, "get_translator", lambda *_: SimpleNamespace(t=lambda key: key))
    monkeypatch.setattr(aurvek_app, "get_template_context", AsyncMock(return_value={}))
    monkeypatch.setattr(aurvek_app, "templates", SimpleNamespace(TemplateResponse=lambda name, context: context))
    request = Request({"type": "http", "method": "GET", "path": "/admin/watchdog-events",
                       "query_string": query.encode(), "headers": []})
    result = await aurvek_app.admin_watchdog_events(request, Admin())
    assert result["total_events"] == total
    assert result["stats"] == {"hints": hints, "errors": errors}
    assert result["page"] == page
    assert len(result["events"]) == visible
    assert result["showing_start"] == ((page - 1) * 25 + 1 if total else 0)
    assert result["showing_end"] == ((page - 1) * 25 + visible)
