"""Use the real service, a temporary SQLite database and a controlled UTC clock."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio

import database
import wellbeing_service as wellbeing


pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def advance(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "db").mkdir()
    (tmp_path / "db" / "test.db").touch()
    monkeypatch.setattr(database, "dbname", "test.db")
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(wellbeing, "_now", lambda: now)
    await wellbeing.ensure_wellbeing_schema()

    def advance(minutes):
        nonlocal now
        now += timedelta(minutes=minutes)

    return advance


async def interact(conversation=1, kind="user_interaction"):
    return await wellbeing.record_activity(user_id=1, conversation_id=conversation, activity_type=kind)


async def act(status, action):
    return await wellbeing.record_user_action(user_id=1, action=action, session_id=status["session"]["id"])


async def test_tab_changes_and_passive_polls_do_not_end_extend_or_age_the_account(advance):
    assert (await interact(kind="heartbeat"))["session"] is None
    initial = await interact()
    advance(1)
    current = await interact(2)
    advance(10)
    for kind in ("focus_lost", "visibility_hidden", "client_idle", "chat_presence"):
        passive = await interact(kind=kind)
        assert passive["session"] == current["session"]
        assert not passive["reminder"]["should_show"]
    assert (await wellbeing.get_status(1))["session"]["active_minutes"] == 1
    resumed = await interact()
    assert resumed["session"]["id"] == initial["session"]["id"]
    assert resumed["session"]["conversation_count"] == 2
    assert resumed["session"]["active_minutes"] == 1
    advance(25)
    assert (await wellbeing.get_status(1))["session"] is None
    assert (await interact())["session"]["id"] != initial["session"]["id"]


async def test_live_time_preference_and_voice_samples(advance):
    await interact()
    for _ in range(5):
        advance(1)
        await interact(kind="voice_call_active")
    await wellbeing.update_user_preferences(1, {"preferred_soft_minutes": 5})
    status = await wellbeing.get_status(1)
    assert status["reminder"]["threshold_key"] == "wellbeing_soft_minutes"
    assert status["reminder"]["observed_value"] == 5
    assert not (await wellbeing.get_status(1, allow_reminder=False))["reminder"]["should_show"]
    await wellbeing.update_user_preferences(1, {"preferred_soft_minutes": 30})
    assert (await wellbeing.get_status(1))["session"]["current_severity"] == "normal"


async def test_personal_reminder_precedes_even_a_lowered_second_level(advance):
    with pytest.raises(ValueError):
        await wellbeing.update_user_preferences(1, {"preferred_soft_minutes": 300})
    await wellbeing.update_user_preferences(1, {"preferred_soft_minutes": 210, "intense_reminders_enabled": False})
    await wellbeing.update_wellbeing_config({"wellbeing_intense_minutes": 180})
    await interact()
    await set_active_minutes(179)
    status = await wellbeing.get_status(1)
    assert status["preferences"]["preferred_soft_minutes"] == status["max_preferred_soft_minutes"] == 179
    assert status["reminder"]["severity"] == "soft"


async def set_active_minutes(minutes):
    async with database.get_db_connection() as conn:
        await conn.execute(
            "UPDATE USER_ACTIVITY_SESSIONS SET active_seconds = ? WHERE status = 'active'",
            (minutes * 60,),
        )
        await conn.commit()


async def test_long_manuscripts_files_and_short_chats_never_trigger_by_volume(advance):
    assert (await wellbeing.record_chat_turn(
        user_id=1, conversation_id=1, assistant_message="background",
    ))["session"] is None
    status = await wellbeing.record_chat_turn(
        user_id=1, conversation_id=1,
        user_message=[{"type": "text_file", "text_file": {"content": "attached " * 2000}},
                      {"type": "text", "text": "物語。 " * 80000}],
    )
    assert status["session"]["user_word_count"] == 80000
    assert not status["reminder"]["should_show"]
    advance(1)
    status = await wellbeing.record_voice_transcript_activity(
        user_id=1, conversation_id=1,
        transcript=[{"role": "user", "message": "xD", "time_in_call_secs": i} for i in range(600)],
    )
    assert status["session"]["user_messages_count"] == 601
    assert status["session"]["voice_call_seconds"] == 599
    assert status["session"]["active_minutes"] == 1
    assert not status["reminder"]["should_show"]
    await set_active_minutes(25)
    assert not (await wellbeing.get_status(1))["reminder"]["should_show"]


async def test_each_time_level_once_and_no_repeat_after_a_break(advance):
    await interact()
    for minutes, level in [(120, "soft"), (240, "intense"), (360, "prolonged"), (600, "strong")]:
        await set_active_minutes(minutes - 1)
        assert not (await wellbeing.get_status(1))["reminder"]["should_show"]
        advance(1)
        current = await interact()
        assert current["reminder"]["threshold_key"] == f"wellbeing_{level}_minutes"
        assert current["reminder"]["observed_value"] == minutes
        shown = await act(current, "reminder_shown")
        assert shown["reminder"]["reason"] == "already_shown"
    advance(15)
    resumed = await interact()
    assert resumed["session"]["active_minutes"] == 600
    assert resumed["session"]["continuous_minutes"] == 585
    await set_active_minutes(615)
    assert not (await wellbeing.get_status(1))["reminder"]["should_show"]


async def test_snooze_repeats_once_at_ten_minutes_even_after_a_rest(advance):
    await interact()
    await set_active_minutes(120)
    shown = await act(await wellbeing.get_status(1), "reminder_shown")
    await act(shown, "reminder_snoozed")
    advance(9)
    assert (await wellbeing.get_status(1))["reminder"]["reason"] == "snoozed"
    advance(1)
    again = await interact()
    assert again["reminder"]["should_show"]
    assert again["reminder"]["observed_value"] == 110
    await act(again, "reminder_shown")
    await set_active_minutes(130)
    assert (await wellbeing.get_status(1))["reminder"]["reason"] == "already_shown"


async def test_concurrent_activity_and_modal_actions_do_not_duplicate_or_revive_sessions(advance):
    statuses = await asyncio.gather(
        wellbeing.record_chat_turn(user_id=1, conversation_id=1, user_message="Hello"), interact(2),
    )
    assert statuses[0]["session"]["id"] == statuses[1]["session"]["id"]
    await set_active_minutes(120)
    status = await wellbeing.get_status(1)
    claims = await asyncio.gather(act(status, "reminder_shown"), act(status, "reminder_shown"))
    assert sum("shown_reminder" in claim for claim in claims) == 1
    assert (await wellbeing.get_status(1))["session"]["reminders_shown"] == 1
    advance(25)
    fresh = await interact()
    assert fresh["session"]["id"] != status["session"]["id"]
    await act(status, "pause_started")
    assert await wellbeing.get_active_pause(1) is None
    assert (await wellbeing.get_status(1))["session"] == fresh["session"]


async def test_voluntary_pause_excludes_rest_and_cannot_replace_strict_pause(advance):
    await wellbeing.update_wellbeing_config({"wellbeing_mode": "strict"})
    await interact()
    await set_active_minutes(120)
    first = await act(await wellbeing.get_status(1), "reminder_shown")
    assert (await act(first, "pause_started"))["active_pause"]
    advance(4)
    assert (await interact())["active_pause"]
    advance(1)
    await act(first, "pause_completed")
    second = await interact()
    assert second["session"]["active_minutes"] == 120
    assert second["session"]["continuous_minutes"] == 115
    await set_active_minutes(605)
    await wellbeing.update_user_preferences(1, {"reminders_enabled": False})
    strict = await wellbeing.get_status(1)
    assert strict["reminder"]["requires_pause"]
    await interact(kind="focus_lost")
    assert (await wellbeing.get_active_pause(1))["reason"] == "strict_pause_required"
    with pytest.raises(ValueError):
        await wellbeing.reset_user_session(1)
    paused = await act(strict, "pause_started")
    assert paused["active_pause"] and paused["session"] is None
    advance(5)
    assert await wellbeing.get_active_pause(1) is None
    assert (await interact())["session"]["user_messages_count"] == 0


async def test_legacy_production_schedule_migrates_once_without_resetting_later_edits(advance):
    from migration_wellbeing_active_seconds import migrate

    async with database.get_db_connection() as conn:
        await conn.execute("DELETE FROM SYSTEM_CONFIG WHERE key = 'wellbeing_prolonged_minutes'")
        await conn.executemany("UPDATE SYSTEM_CONFIG SET value = ? WHERE key = ?", [
            ("180", "wellbeing_soft_minutes"), ("360", "wellbeing_intense_minutes"),
            ("720", "wellbeing_strong_minutes"),
        ])
        await conn.commit()
    await migrate("db/test.db")
    values = await wellbeing.get_wellbeing_config()
    assert [values[f"wellbeing_{key}_minutes"]["value"] for key in wellbeing.LEVELS[1:]] == [120, 240, 360, 600]
    await wellbeing.update_wellbeing_config({"wellbeing_soft_minutes": 130})
    await migrate("db/test.db")
    assert (await wellbeing.get_wellbeing_config())["wellbeing_soft_minutes"]["value"] == 130
    with pytest.raises(ValueError):
        await wellbeing.update_wellbeing_config({"wellbeing_intense_minutes": 365})


@pytest.mark.parametrize("intense, expected", [(10, [5, 10, 12, 15]), (14, [5, 14, 15, 16])])
async def test_custom_legacy_schedule_stays_editable(advance, intense, expected):
    async with database.get_db_connection() as conn:
        await conn.execute("DELETE FROM SYSTEM_CONFIG WHERE key = 'wellbeing_prolonged_minutes'")
        await conn.executemany("UPDATE SYSTEM_CONFIG SET value = ? WHERE key = ?", [
            ("5", "wellbeing_soft_minutes"), (str(intense), "wellbeing_intense_minutes"),
            ("15", "wellbeing_strong_minutes"),
        ])
        await conn.commit()
    await wellbeing.ensure_wellbeing_schema()
    config = await wellbeing.get_wellbeing_config()
    limits = {f"wellbeing_{level}_minutes": config[f"wellbeing_{level}_minutes"]["value"]
              for level in wellbeing.LEVELS[1:]}
    assert list(limits.values()) == expected
    await wellbeing.update_wellbeing_config(limits)
