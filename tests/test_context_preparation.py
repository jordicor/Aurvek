"""History decoding and shared system prompt behavior."""
from contextlib import asynccontextmanager

import aiosqlite
import pytest

from common import custom_unescape
from ai_runtime.context import assembly, system
from ai_runtime.context.formatting import flatten_multi_ai_context


@pytest.mark.parametrize("text,expected", [
    ("Plain text: á東京", "Plain text: á東京"),
    ("", ""),
    ("&amp;amp; &amp;lt; &amp;nbsp;", "& <  "),
    ("&#38;amp;", "&amp;"),
    ("&unknown; &#x1F642;", "&unknown; 🙂"),
])
def test_history_entities_keep_nested_decoding(text, expected):
    assert custom_unescape(text) == expected


@pytest.mark.parametrize("prefix", ["", " \n\t", "\ufeff", "\u00a0"])
def test_multi_ai_history_preserves_json_whitespace_rules_and_input(prefix):
    raw = prefix + '{"multi_ai":true,"responses":[{"model":"one","content":"Answer"},{"machine":"two","error":true,"content":null}]}'
    original = {"id": 2, "type": "bot", "message": raw}
    ordinary = {"id": 1, "type": "bot", "message": "Plain response"}
    result = flatten_multi_ai_context([ordinary, original])
    assert result[0] is ordinary
    assert original["message"] == raw
    if prefix in ("\ufeff", "\u00a0"):
        assert result[1] is original
    else:
        assert result[1]["message"] == "[Multi-AI Response]\none: Answer\ntwo: [Error: ]\n[End Multi-AI Response]"
        assert result[1]["id"] == 2


def test_external_prompt_assembly_renders_shared_blocks_and_watchdog_hint():
    blocks = [
        {"condition": "always", "position": "pre_prompt", "content": "User level: {user_level}"},
        {"condition": "watchdog_only", "position": "post_prompt", "content": "Guide", "system_key": "watchdog_preamble"},
    ]
    assert assembly.assemble_system_prompt(blocks, {"user_level": "admin"}, "BASE", True, "Hint") == (
        "User level: admin\n\nBASE\n\nGuide\n\nHint"
    )
    assert assembly.assemble_system_prompt(blocks, {"user_level": "admin"}, "BASE", False) == (
        "User level: admin\n\nBASE"
    )


@pytest.mark.asyncio
async def test_external_prompt_blocks_resolve_defaults_and_custom_rows(monkeypatch):
    async with aiosqlite.connect(":memory:") as conn:
        await conn.executescript("""
            CREATE TABLE SYSTEM_PROMPT_BLOCKS (
                id INTEGER PRIMARY KEY, system_key TEXT, content TEXT,
                position TEXT, condition TEXT, is_enabled INTEGER,
                is_system INTEGER, display_order INTEGER);
            INSERT INTO SYSTEM_PROMPT_BLOCKS VALUES
                (1, NULL, 'Custom block', 'pre_prompt', 'always', 1, 0, 0);
        """)

        @asynccontextmanager
        async def connection(readonly=False):
            yield conn

        monkeypatch.setattr(system, "get_db_connection", connection)
        blocks = await assembly.get_effective_blocks()
        assert any(block["content"] == "Custom block" for block in blocks)
        assert set(system.DEFAULT_SYSTEM_BLOCKS) <= {block["system_key"] for block in blocks}
        assert "Custom block" in assembly.assemble_system_prompt(blocks, {}, "BASE", False)
