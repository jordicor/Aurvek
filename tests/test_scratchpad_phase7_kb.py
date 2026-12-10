"""Phase 7 verification: Scratchpad Help KB articles across all 7 locales, ingestion, and live lookup."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import aiosqlite
import pytest

from ingest_help_articles import DOCS_DIR, ingest, parse_article
from tools.platform_help import lookup_platform_help


HELP_ROOT = Path(DOCS_DIR)
VARIANT_LOCALES = ("es", "de", "fr", "it", "ja", "pt")


def test_parse_article_all_seven_locales_and_hashes():
    for article_id in ("chat_scratchpad", "chat_incognito"):
        base = parse_article(str(HELP_ROOT / f"{article_id}.md"), "en")
        assert base["article_id"] == article_id
        assert base["category"] == "chat"
        assert base["approval_status"] == "approved"
        assert base["tool_visible"] == 1
        assert base["required_role"] is None
        assert len(base["tool_text"]) <= 2000

        for loc in VARIANT_LOCALES:
            var = parse_article(str(HELP_ROOT / loc / f"{article_id}.md"), loc)
            assert var["article_id"] == article_id
            assert var["category"] == base["category"]
            assert var["approval_status"] == "approved"
            assert var["tool_visible"] == 1
            assert var["required_role"] is None
            assert var["base_source_hash"] == base["source_hash"]
            assert len(var["tool_text"]) <= 2000


@pytest.mark.asyncio
async def test_ingest_and_platform_help_lookup_across_locales(tmp_path):
    db_path = tmp_path / "help_kb_phase7.db"

    counts = ingest(
        rebuild=True,
        article_ids=("chat_scratchpad", "chat_incognito"),
        db_path=str(db_path),
    )
    assert counts["errors"] == 0
    assert counts["stale"] == 0
    assert counts["inserted"] == 14  # 2 articles * 7 locales

    with sqlite3.connect(db_path) as conn:
        base_ids = {
            row[0]
            for row in conn.execute(
                "SELECT article_id FROM HELP_ARTICLES WHERE knowledge_scope = 'platform' AND is_active = 1"
            ).fetchall()
        }
        assert base_ids == {"chat_scratchpad", "chat_incognito"}
        sp_locales = {
            row[0]
            for row in conn.execute(
                """
                SELECT v.locale
                FROM HELP_ARTICLE_VARIANTS v
                JOIN HELP_ARTICLES a ON a.id = v.article_pk
                WHERE a.article_id = 'chat_scratchpad' AND v.is_active = 1
                """
            ).fetchall()
        }
        assert sp_locales == set(VARIANT_LOCALES)

    async with aiosqlite.connect(db_path) as conn:
        conn.row_factory = aiosqlite.Row

        # English queries
        for query in ("scratchpad", "extract thread"):
            formatted, count, top_id = await lookup_platform_help(
                conn, query, category="chat", user_role="customer", locale="en"
            )
            assert count >= 1
            assert top_id == "chat_scratchpad"
            assert "content_language=en; english_fallback=no" in formatted

        # Spanish queries (Spain Spanish terminology)
        for query in ("cajón de sastre", "extraer hilo"):
            formatted, count, top_id = await lookup_platform_help(
                conn, query, category="chat", user_role="customer", locale="es"
            )
            assert count >= 1
            assert top_id == "chat_scratchpad"
            assert "content_language=es; english_fallback=no" in formatted
            assert "Cajón de sastre" in formatted

        # Spot-check remaining 5 localized variants resolve natively without English fallback.
        for loc, query in (
            ("de", "Notizchat"),
            ("fr", "Bloc-notes"),
            ("it", "Taccuino"),
            ("ja", "スクラッチパッド"),
            ("pt", "Rascunho"),
        ):
            formatted, count, top_id = await lookup_platform_help(
                conn, query, category="chat", user_role="customer", locale=loc
            )
            assert count >= 1, f"No hit for {loc}:{query}"
            assert top_id == "chat_scratchpad", f"Unexpected top_id={top_id} for {loc}:{query}"
            assert f"content_language={loc}; english_fallback=no" in formatted
