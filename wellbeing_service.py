"""Usage wellbeing tracking and break reminder policy helpers."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

import aiosqlite

from database import get_db_connection
from log_config import logger


UTC_FORMAT = "%Y-%m-%d %H:%M:%S.%f"
DEFAULT_PAUSE_MINUTES = 5
# The chat samples interaction and ongoing calls at most once per minute.
ACTIVITY_SAMPLE_SECONDS = 60
LEVELS = ("normal", "soft", "intense", "prolonged", "strong")
CLIENT_ACTIVITY_TYPES = {"user_interaction", "voice_call_active"}


DEFAULT_CONFIG: dict[str, tuple[str, str]] = {
    "wellbeing_enabled": ("1", "Enable break reminder nudges."),
    "wellbeing_idle_gap_minutes": ("25", "Idle minutes before a continuous session is closed."),
    "wellbeing_soft_minutes": ("120", "Gentle reminder after active minutes."),
    "wellbeing_intense_minutes": ("240", "Intense session reminder after active minutes."),
    "wellbeing_prolonged_minutes": ("360", "Prolonged session reminder after active minutes."),
    "wellbeing_strong_minutes": ("600", "Strong reminder after active minutes."),
    "wellbeing_snooze_minutes": ("10", "Default reminder snooze minutes."),
    "wellbeing_allow_snooze": ("1", "Allow users to snooze break reminders."),
    "wellbeing_mode": ("informational", "Reminder mode: informational or strict."),
    "wellbeing_notice_text_soft": (
        "You have been using the chat continuously for a while. Consider taking a short break.",
        "Soft reminder copy.",
    ),
    "wellbeing_notice_text_intense": (
        "This session is getting intense. It may be a good moment to rest before continuing.",
        "Intense reminder copy.",
    ),
    "wellbeing_notice_text_prolonged": (
        "You have been active for several hours. Consider taking a longer break.",
        "Prolonged session reminder copy.",
    ),
    "wellbeing_notice_text_strong": (
        "You have had a lot of continuous activity. We recommend stopping for a few minutes before continuing.",
        "Strong reminder copy.",
    ),
}

STRICT_MIN_PAUSE_MINUTES = 5


CONFIG_TYPES: dict[str, str] = {
    "wellbeing_enabled": "bool",
    "wellbeing_idle_gap_minutes": "int",
    **{f"wellbeing_{level}_minutes": "int" for level in LEVELS[1:]},
    "wellbeing_snooze_minutes": "int",
    "wellbeing_allow_snooze": "bool",
    "wellbeing_mode": "choice",
    **{f"wellbeing_notice_text_{level}": "text" for level in LEVELS[1:]},
}

CONFIG_INT_BOUNDS: dict[str, tuple[int, int]] = {
    "wellbeing_idle_gap_minutes": (5, 240),
    "wellbeing_soft_minutes": (5, 1440),
    "wellbeing_intense_minutes": (10, 2880),
    "wellbeing_prolonged_minutes": (11, 4320),
    "wellbeing_strong_minutes": (15, 4320),
    "wellbeing_snooze_minutes": (1, 240),
}

PREFERENCE_DEFAULTS = {
    "reminders_enabled": True,
    "intense_reminders_enabled": True,
    "preferred_soft_minutes": None,
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _dt_to_str(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime(UTC_FORMAT)


def _parse_dt(value: Any) -> Optional[datetime]:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    raw = str(value)
    for fmt in (UTC_FORMAT, "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S"):
        try:
            parsed = datetime.strptime(raw.replace("Z", ""), fmt)
            return parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError:
        logger.debug("Could not parse wellbeing timestamp: %s", raw)
        return None


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in {"1", "true", "yes", "on", "enabled"}


def _int_or_default(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_json(value: Any) -> str:
    try:
        return json.dumps(value or {}, ensure_ascii=True, separators=(",", ":"))
    except TypeError:
        return "{}"


def _row_to_dict(row: Any) -> dict[str, Any]:
    if row is None:
        return {}
    if isinstance(row, dict):
        return row
    try:
        return dict(row)
    except Exception:
        return {key: row[key] for key in row.keys()}


def _extract_text_parts(value: Any) -> Iterable[str]:
    if value is None:
        return
    if isinstance(value, bytes):
        try:
            value = value.decode("utf-8", errors="ignore")
        except Exception:
            return
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return
        try:
            parsed = json.loads(stripped)
        except (json.JSONDecodeError, TypeError):
            yield stripped
            return
        if isinstance(parsed, (dict, list)):
            yield from _extract_text_parts(parsed)
        elif isinstance(parsed, str):
            yield parsed
        else:
            yield stripped
        return
    if isinstance(value, list):
        for item in value:
            yield from _extract_text_parts(item)
        return
    if isinstance(value, dict):
        if isinstance(value.get("responses"), list):
            for response in value["responses"]:
                yield from _extract_text_parts(response)
            return

        if value.get("type") == "text_file":
            return
        for key in ("text", "content", "message", "transcript", "answer"):
            if key in value and isinstance(value[key], str):
                yield value[key]
                break
        return


def _text_from_message(value: Any) -> str:
    return "\n".join(part for part in _extract_text_parts(value) if part)


def _word_count(value: Any) -> int:
    text = _text_from_message(value)
    if not text:
        return 0
    return len(re.findall(r"\b[\w']+\b", text, flags=re.UNICODE))


async def _column_names(conn: aiosqlite.Connection, table: str) -> set[str]:
    cursor = await conn.execute(f"PRAGMA table_info({table})")
    rows = await cursor.fetchall()
    return {row[1] for row in rows}


async def _ensure_column(conn: aiosqlite.Connection, table: str, column: str, definition: str) -> None:
    columns = await _column_names(conn, table)
    if column not in columns:
        await conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


async def ensure_wellbeing_schema(conn: Optional[aiosqlite.Connection] = None) -> None:
    """Create additive wellbeing tables and default config values."""

    if conn is not None:
        await _ensure_wellbeing_schema(conn)
        return

    async with get_db_connection() as local_conn:
        await _ensure_wellbeing_schema(local_conn)
        await local_conn.commit()


async def _ensure_wellbeing_schema(conn: aiosqlite.Connection) -> None:
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS SYSTEM_CONFIG (
            key TEXT PRIMARY KEY,
            value TEXT,
            description TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    await _ensure_column(conn, "SYSTEM_CONFIG", "description", "TEXT")
    system_config_columns = await _column_names(conn, "SYSTEM_CONFIG")
    if "updated_at" not in system_config_columns:
        await conn.execute("ALTER TABLE SYSTEM_CONFIG ADD COLUMN updated_at TEXT")
    await conn.execute("UPDATE SYSTEM_CONFIG SET updated_at = CURRENT_TIMESTAMP WHERE updated_at IS NULL")

    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS USER_ACTIVITY_SESSIONS (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            started_at TEXT NOT NULL,
            last_activity_at TEXT NOT NULL,
            active_seconds REAL NOT NULL DEFAULT 0,
            rest_seconds REAL NOT NULL DEFAULT 0,
            ended_at TEXT,
            status TEXT NOT NULL DEFAULT 'active',
            user_messages_count INTEGER NOT NULL DEFAULT 0,
            assistant_messages_count INTEGER NOT NULL DEFAULT 0,
            user_word_count INTEGER NOT NULL DEFAULT 0,
            assistant_word_count INTEGER NOT NULL DEFAULT 0,
            conversation_count INTEGER NOT NULL DEFAULT 0,
            voice_call_seconds INTEGER NOT NULL DEFAULT 0,
            reminders_shown INTEGER NOT NULL DEFAULT 0,
            last_reminder_at TEXT,
            last_reminder_severity TEXT NOT NULL DEFAULT 'normal',
            snoozed_until TEXT,
            pause_until TEXT,
            pause_reason TEXT,
            current_severity TEXT NOT NULL DEFAULT 'normal',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    await _ensure_column(conn, "USER_ACTIVITY_SESSIONS", "pause_reason", "TEXT")
    await _ensure_column(conn, "USER_ACTIVITY_SESSIONS", "active_seconds", "REAL NOT NULL DEFAULT 0")
    await _ensure_column(conn, "USER_ACTIVITY_SESSIONS", "rest_seconds", "REAL NOT NULL DEFAULT 0")
    await _ensure_column(conn, "USER_ACTIVITY_SESSIONS", "last_reminder_severity", "TEXT NOT NULL DEFAULT 'normal'")
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS USER_ACTIVITY_SESSION_CONVERSATIONS (
            session_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            conversation_id INTEGER NOT NULL,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            PRIMARY KEY (session_id, conversation_id)
        )
        """
    )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS USER_WELLBEING_EVENTS (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            session_id INTEGER,
            conversation_id INTEGER,
            event_type TEXT NOT NULL,
            severity TEXT,
            threshold_key TEXT,
            threshold_value REAL,
            observed_value REAL,
            user_action TEXT,
            metadata_json TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS USER_WELLBEING_PREFERENCES (
            user_id INTEGER PRIMARY KEY,
            reminders_enabled INTEGER NOT NULL DEFAULT 1,
            intense_reminders_enabled INTEGER NOT NULL DEFAULT 1,
            preferred_soft_minutes INTEGER,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_activity_sessions_user_last ON USER_ACTIVITY_SESSIONS(user_id, last_activity_at)"
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_activity_sessions_status_last ON USER_ACTIVITY_SESSIONS(status, last_activity_at)"
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_wellbeing_events_user_created ON USER_WELLBEING_EVENTS(user_id, created_at)"
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_wellbeing_events_type_created ON USER_WELLBEING_EVENTS(event_type, created_at)"
    )

    # Upgrade legacy schedules only once. Preserve custom operator thresholds.
    cursor = await conn.execute("SELECT key, value FROM SYSTEM_CONFIG WHERE key GLOB 'wellbeing_*_minutes'")
    stored = dict(await cursor.fetchall())
    defaults = DEFAULT_CONFIG.copy()
    if "wellbeing_prolonged_minutes" not in stored:
        old_keys = ("wellbeing_soft_minutes", "wellbeing_intense_minutes", "wellbeing_strong_minutes")
        previous = tuple(stored.get(key) for key in old_keys)
        if previous in {("90", "180", "360"), ("180", "360", "720")}:
            await conn.executemany(
                "UPDATE SYSTEM_CONFIG SET value = ?, updated_at = CURRENT_TIMESTAMP WHERE key = ?",
                [(defaults[key][0], key) for key in old_keys],
            )
        elif all(previous):
            intense, strong = int(previous[1]), int(previous[2])
            if strong == intense + 1:
                # Make room for one intermediate minute without advancing the strict limit.
                strong += 1
                await conn.execute(
                    "UPDATE SYSTEM_CONFIG SET value = ?, updated_at = CURRENT_TIMESTAMP WHERE key = ?",
                    (str(strong), old_keys[2]),
                )
            midpoint = (intense + strong) // 2
            defaults["wellbeing_prolonged_minutes"] = (str(midpoint), defaults["wellbeing_prolonged_minutes"][1])

    for key, (value, description) in defaults.items():
        await conn.execute(
            """
            INSERT OR IGNORE INTO SYSTEM_CONFIG (key, value, description, updated_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
            """,
            (key, value, description),
        )


def _normalize_config_value(key: str, value: Any) -> str:
    if key not in DEFAULT_CONFIG:
        raise ValueError(f"Unknown wellbeing config key: {key}")

    value_type = CONFIG_TYPES.get(key, "text")
    if value_type == "bool":
        return "1" if _as_bool(value) else "0"
    if value_type == "int":
        default = int(DEFAULT_CONFIG[key][0])
        normalized = _int_or_default(value, default)
        low, high = CONFIG_INT_BOUNDS[key]
        normalized = max(low, min(high, normalized))
        return str(normalized)
    if value_type == "choice":
        mode = str(value or "").strip().lower()
        return mode if mode in {"informational", "strict"} else DEFAULT_CONFIG[key][0]
    text = str(value or "").strip()
    if not text:
        return DEFAULT_CONFIG[key][0]
    return text[:1000]


def _typed_config_value(key: str, value: Any) -> Any:
    value_type = CONFIG_TYPES.get(key, "text")
    if value_type == "bool":
        return _as_bool(value)
    if value_type == "int":
        return _int_or_default(value, int(DEFAULT_CONFIG[key][0]))
    return value


async def get_wellbeing_config() -> dict[str, Any]:
    async with get_db_connection(readonly=True) as conn:
        conn.row_factory = aiosqlite.Row
        cursor = await conn.execute(
            "SELECT key, value, description FROM SYSTEM_CONFIG WHERE key LIKE 'wellbeing_%'"
        )
        rows = await cursor.fetchall()

    values = {key: value for key, (value, _) in DEFAULT_CONFIG.items()}
    descriptions = {key: desc for key, (_, desc) in DEFAULT_CONFIG.items()}
    for row in rows:
        values[row["key"]] = row["value"]
        descriptions[row["key"]] = row["description"] or descriptions.get(row["key"], "")

    return {
        key: {
            "value": _typed_config_value(key, values[key]),
            "raw_value": values[key],
            "type": CONFIG_TYPES.get(key, "text"),
            "description": descriptions.get(key, ""),
        }
        for key in DEFAULT_CONFIG
    }


async def update_wellbeing_config(payload: dict[str, Any]) -> dict[str, Any]:
    updates = {}
    for key, value in payload.items():
        if key in DEFAULT_CONFIG:
            updates[key] = _normalize_config_value(key, value)

    if not updates:
        return await get_wellbeing_config()

    async with get_db_connection() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        values = await _config_values(conn)
        values.update(updates)
        limits = [int(values[f"wellbeing_{level}_minutes"]) for level in LEVELS[1:]]
        if any(a >= b for a, b in zip(limits, limits[1:])):
            raise ValueError("Reminder thresholds must increase with severity")
        for key, value in updates.items():
            description = DEFAULT_CONFIG[key][1]
            await conn.execute(
                """
                INSERT INTO SYSTEM_CONFIG (key, value, description, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    description = excluded.description,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (key, value, description),
            )
        await conn.commit()

    return await get_wellbeing_config()


async def _config_values(conn: aiosqlite.Connection) -> dict[str, Any]:
    conn.row_factory = aiosqlite.Row
    cursor = await conn.execute(
        "SELECT key, value FROM SYSTEM_CONFIG WHERE key LIKE 'wellbeing_%'"
    )
    rows = await cursor.fetchall()
    values = {key: value for key, (value, _) in DEFAULT_CONFIG.items()}
    values.update({row["key"]: row["value"] for row in rows})
    return {key: _typed_config_value(key, value) for key, value in values.items()}


async def _get_preferences(conn: aiosqlite.Connection, user_id: int) -> dict[str, Any]:
    conn.row_factory = aiosqlite.Row
    cursor = await conn.execute(
        """
        SELECT reminders_enabled, intense_reminders_enabled, preferred_soft_minutes
        FROM USER_WELLBEING_PREFERENCES
        WHERE user_id = ?
        """,
        (user_id,),
    )
    row = await cursor.fetchone()
    if not row:
        return dict(PREFERENCE_DEFAULTS)
    return {
        "reminders_enabled": bool(row["reminders_enabled"]),
        "intense_reminders_enabled": bool(row["intense_reminders_enabled"]),
        "preferred_soft_minutes": row["preferred_soft_minutes"],
    }


async def get_user_preferences(user_id: int) -> dict[str, Any]:
    async with get_db_connection(readonly=True) as conn:
        return await _get_preferences(conn, int(user_id))


async def update_user_preferences(user_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    reminders_enabled = _as_bool(payload.get("reminders_enabled", PREFERENCE_DEFAULTS["reminders_enabled"]))
    intense_reminders_enabled = _as_bool(
        payload.get("intense_reminders_enabled", PREFERENCE_DEFAULTS["intense_reminders_enabled"])
    )
    preferred_soft_minutes = payload.get("preferred_soft_minutes")
    if preferred_soft_minutes in ("", None):
        preferred_soft_minutes = None
    else:
        preferred_soft_minutes = _int_or_default(preferred_soft_minutes, 0)

    async with get_db_connection() as conn:
        if preferred_soft_minutes is not None:
            config = await _config_values(conn)
            if not 5 <= preferred_soft_minutes <= min(1440, config["wellbeing_intense_minutes"] - 1):
                raise ValueError("The first reminder must precede the intense reminder")
        await conn.execute(
            """
            INSERT INTO USER_WELLBEING_PREFERENCES
                (user_id, reminders_enabled, intense_reminders_enabled, preferred_soft_minutes, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                reminders_enabled = excluded.reminders_enabled,
                intense_reminders_enabled = excluded.intense_reminders_enabled,
                preferred_soft_minutes = excluded.preferred_soft_minutes,
                updated_at = excluded.updated_at
            """,
            (
                int(user_id),
                1 if reminders_enabled else 0,
                1 if intense_reminders_enabled else 0,
                preferred_soft_minutes,
                _dt_to_str(_now()),
            ),
        )
        await conn.commit()

    return await get_user_preferences(user_id)


async def _insert_event(
    conn: aiosqlite.Connection,
    *,
    user_id: int,
    event_type: str,
    session_id: Optional[int] = None,
    conversation_id: Optional[int] = None,
    severity: Optional[str] = None,
    threshold_key: Optional[str] = None,
    threshold_value: Optional[float] = None,
    observed_value: Optional[float] = None,
    user_action: Optional[str] = None,
    metadata: Optional[dict[str, Any]] = None,
    created_at: Optional[datetime] = None,
) -> None:
    await conn.execute(
        """
        INSERT INTO USER_WELLBEING_EVENTS
            (user_id, session_id, conversation_id, event_type, severity,
             threshold_key, threshold_value, observed_value, user_action,
             metadata_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            int(user_id),
            session_id,
            conversation_id,
            event_type,
            severity,
            threshold_key,
            threshold_value,
            observed_value,
            user_action,
            _safe_json(metadata),
            _dt_to_str(created_at or _now()),
        ),
    )


async def _load_active_session(conn: aiosqlite.Connection, user_id: int) -> Optional[dict[str, Any]]:
    conn.row_factory = aiosqlite.Row
    cursor = await conn.execute(
        """
        SELECT *
        FROM USER_ACTIVITY_SESSIONS
        WHERE user_id = ? AND status = 'active'
        ORDER BY last_activity_at DESC, id DESC
        LIMIT 1
        """,
        (int(user_id),),
    )
    row = await cursor.fetchone()
    return _row_to_dict(row) if row else None


async def _load_latest_pause_session(
    conn: aiosqlite.Connection,
    user_id: int,
) -> Optional[dict[str, Any]]:
    conn.row_factory = aiosqlite.Row
    cursor = await conn.execute(
        """
        SELECT *
        FROM USER_ACTIVITY_SESSIONS
        WHERE user_id = ?
          AND pause_until IS NOT NULL
        ORDER BY pause_until DESC, id DESC
        LIMIT 1
        """,
        (int(user_id),),
    )
    row = await cursor.fetchone()
    return _row_to_dict(row) if row else None


async def _load_active_pause_session(
    conn: aiosqlite.Connection,
    user_id: int,
    now: datetime,
) -> Optional[dict[str, Any]]:
    session = await _load_latest_pause_session(conn, user_id)
    pause_until = _parse_dt(session.get("pause_until")) if session else None
    if pause_until and pause_until > now:
        return session
    return None


async def _close_session(
    conn: aiosqlite.Connection,
    session: dict[str, Any],
    *,
    ended_at: datetime,
    reason: str,
) -> bool:
    # A status read can overlap another tab's activity or another stale read.
    cursor = await conn.execute(
        """
        UPDATE USER_ACTIVITY_SESSIONS
        SET status = 'closed', ended_at = ?, updated_at = ?
        WHERE id = ? AND status = 'active' AND last_activity_at = ?
        """,
        (_dt_to_str(ended_at), _dt_to_str(_now()), session["id"], session["last_activity_at"]),
    )
    if not cursor.rowcount:
        return False
    await _insert_event(
        conn,
        user_id=int(session["user_id"]),
        session_id=int(session["id"]),
        event_type="session_closed",
        severity=session.get("current_severity"),
        metadata={"reason": reason},
        created_at=ended_at,
    )
    return True


async def _create_session(conn: aiosqlite.Connection, user_id: int, now: datetime) -> dict[str, Any]:
    timestamp = _dt_to_str(now)
    cursor = await conn.execute(
        """
        INSERT INTO USER_ACTIVITY_SESSIONS
            (user_id, started_at, last_activity_at, active_seconds, status, current_severity, created_at, updated_at)
        VALUES (?, ?, ?, 0, 'active', 'normal', ?, ?)
        """,
        (int(user_id), timestamp, timestamp, timestamp, timestamp),
    )
    session_id = cursor.lastrowid
    await _insert_event(
        conn,
        user_id=int(user_id),
        session_id=session_id,
        event_type="session_started",
        severity="normal",
        created_at=now,
    )
    cursor = await conn.execute(
        "SELECT * FROM USER_ACTIVITY_SESSIONS WHERE id = ?",
        (session_id,),
    )
    return _row_to_dict(await cursor.fetchone())


async def _get_or_create_current_session(
    conn: aiosqlite.Connection,
    user_id: int,
    config: dict[str, Any],
    now: datetime,
) -> dict[str, Any]:
    session = await _load_active_session(conn, user_id)
    if not session:
        return await _create_session(conn, user_id, now)

    last_activity = _parse_dt(session.get("last_activity_at")) or now
    idle_gap = max(1, int(config["wellbeing_idle_gap_minutes"]))
    if now - last_activity >= timedelta(minutes=idle_gap):
        await _close_session(conn, session, ended_at=last_activity, reason="idle_gap")
        return await _create_session(conn, user_id, now)

    return session


async def _close_stale_active_sessions(
    conn: aiosqlite.Connection,
    config: dict[str, Any],
    *,
    user_id: Optional[int] = None,
    now: Optional[datetime] = None,
) -> int:
    now = now or _now()
    idle_gap = max(1, int(config["wellbeing_idle_gap_minutes"]))
    threshold = now - timedelta(minutes=idle_gap)
    params: list[Any] = [_dt_to_str(threshold)]
    user_clause = ""
    if user_id is not None:
        user_clause = "AND user_id = ?"
        params.append(int(user_id))

    conn.row_factory = aiosqlite.Row
    cursor = await conn.execute(
        f"""
        SELECT *
        FROM USER_ACTIVITY_SESSIONS
        WHERE status = 'active'
          AND last_activity_at <= ?
          {user_clause}
        """,
        tuple(params),
    )
    rows = await cursor.fetchall()
    closed = 0
    for row in rows:
        session = _row_to_dict(row)
        last_activity = _parse_dt(session.get("last_activity_at")) or threshold
        if last_activity <= threshold:
            closed += await _close_session(
                conn,
                session,
                ended_at=last_activity,
                reason="idle_gap_read",
            )
    return closed


def _active_minutes(session: dict[str, Any]) -> int:
    return int(session["active_seconds"] // 60)


def _continuous_minutes(session: dict[str, Any]) -> int:
    return int(max(0, session["active_seconds"] - session["rest_seconds"]) // 60)


def _session_level(
    session: dict[str, Any],
    config: dict[str, Any],
    preferences: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    """Only sampled use can advance a reminder, regardless of message or file size."""
    minutes = _continuous_minutes(session)
    for level in reversed(LEVELS[1:]):
        key = f"wellbeing_{level}_minutes"
        limit = config[key]
        if level == "soft":
            limit = preferences.get("preferred_soft_minutes") or limit
        if minutes >= limit:
            return level, {"threshold_key": key, "threshold_value": limit, "observed_value": minutes}
    return "normal", {}


def _requires_pause(session: dict[str, Any], config: dict[str, Any]) -> bool:
    return (config["wellbeing_enabled"] and config["wellbeing_mode"] == "strict"
            and _continuous_minutes(session) >= config["wellbeing_strong_minutes"])


def _reminder_copy(config: dict[str, Any], severity: str) -> dict[str, str]:
    config_key = f"wellbeing_notice_text_{severity}"
    default_text = DEFAULT_CONFIG[config_key][0]
    text = config.get(config_key) or default_text
    copy = {"text": text}
    if text == default_text:
        copy.update({
            "text_key": f"notice_{severity}",
            "text_source": "platform_default",
        })
    else:
        copy["text_source"] = "admin_configured"
    return copy


def _build_status_payload(
    session: Optional[dict[str, Any]],
    config: dict[str, Any],
    preferences: dict[str, Any],
    now: datetime,
    *,
    pause_session: Optional[dict[str, Any]] = None,
    allow_reminder: bool = True,
) -> dict[str, Any]:
    reminder = {"should_show": False}
    # A later admin change may have lowered the second threshold. Keep the
    # saved preference intact in case the operator raises it again.
    max_soft = min(1440, config["wellbeing_intense_minutes"] - 1)
    if (preferences.get("preferred_soft_minutes") or 0) > max_soft:
        preferences = {**preferences, "preferred_soft_minutes": max_soft}
    pause_source = pause_session or session
    pause_until = _parse_dt(pause_source.get("pause_until")) if pause_source else None
    snoozed_until = _parse_dt(session.get("snoozed_until")) if session else None
    active_pause = bool(pause_until and pause_until > now)
    if session:
        severity, trigger = _session_level(session, config, preferences)
        required = _requires_pause(session, config)
        last_level = session["last_reminder_severity"]
        # An explicit request to be reminded again survives a short rest, even
        # if the continuity counter dropped below that level in the meantime.
        reminder_level = severity
        if snoozed_until and LEVELS.index(last_level) > LEVELS.index(severity):
            reminder_level = last_level
            key = f"wellbeing_{last_level}_minutes"
            limit = preferences.get("preferred_soft_minutes") if last_level == "soft" else None
            trigger = {"threshold_key": key, "threshold_value": limit or config[key],
                       "observed_value": _continuous_minutes(session)}
        if active_pause:
            reminder["reason"] = "pause_active"
        elif not allow_reminder:
            reminder["reason"] = "client_inactive"
        elif not config["wellbeing_enabled"]:
            reminder["reason"] = "disabled_by_admin"
        elif not required and not preferences.get("reminders_enabled", True):
            reminder["reason"] = "disabled_by_user"
        elif reminder_level == "normal":
            reminder["reason"] = "normal"
        elif not required and reminder_level != "soft" and not preferences.get("intense_reminders_enabled", True):
            reminder["reason"] = "intense_disabled_by_user"
        elif not required and snoozed_until and snoozed_until > now:
            reminder["reason"] = "snoozed"
            reminder["snoozed_until"] = snoozed_until.isoformat()
        elif not required and not snoozed_until and LEVELS.index(severity) <= LEVELS.index(last_level):
            reminder["reason"] = "already_shown"
        else:
            reminder = {
                "should_show": True,
                "severity": reminder_level,
                **_reminder_copy(config, reminder_level),
                "allow_snooze": not required and bool(config["wellbeing_allow_snooze"]),
                "snooze_minutes": int(config["wellbeing_snooze_minutes"]),
                "mode": config["wellbeing_mode"],
                "requires_pause": required,
                **trigger,
            }

    payload = {
        "server_time": now.isoformat(timespec="microseconds"),
        "enabled": bool(config["wellbeing_enabled"]),
        "preferences": preferences,
        "session": None,
        "reminder": reminder,
        "active_pause": active_pause,
        "pause_until": pause_until.isoformat() if active_pause else None,
        "pause_session_id": pause_source["id"] if active_pause else None,
        "snoozed_until": snoozed_until.isoformat() if snoozed_until else None,
        "mode": config["wellbeing_mode"],
        "idle_gap_minutes": int(config["wellbeing_idle_gap_minutes"]),
        "max_preferred_soft_minutes": max_soft,
    }

    if session:
        payload["session"] = {
            "id": session["id"],
            "started_at": session.get("started_at"),
            "last_activity_at": session.get("last_activity_at"),
            "active_minutes": _active_minutes(session),
            "continuous_minutes": _continuous_minutes(session),
            "user_messages_count": int(session.get("user_messages_count") or 0),
            "assistant_messages_count": int(session.get("assistant_messages_count") or 0),
            "user_word_count": int(session.get("user_word_count") or 0),
            "assistant_word_count": int(session.get("assistant_word_count") or 0),
            "conversation_count": int(session.get("conversation_count") or 0),
            "voice_call_seconds": int(session.get("voice_call_seconds") or 0),
            "reminders_shown": int(session.get("reminders_shown") or 0),
            "last_reminder_at": session.get("last_reminder_at"),
            "current_severity": severity,
        }
    return payload


async def get_status(
    user_id: int,
    conversation_id: Optional[int] = None,
    *,
    allow_reminder: bool = True,
) -> dict[str, Any]:
    del conversation_id
    now = _now()
    async with get_db_connection() as conn:
        config = await _config_values(conn)
        await _close_stale_active_sessions(conn, config, user_id=int(user_id), now=now)
        preferences = await _get_preferences(conn, int(user_id))
        session = await _load_active_session(conn, int(user_id))
        pause_session = await _load_latest_pause_session(conn, int(user_id))
        await conn.commit()
    return _build_status_payload(
        session,
        config,
        preferences,
        now,
        pause_session=pause_session,
        allow_reminder=allow_reminder,
    )


async def record_activity(
    *,
    user_id: int,
    conversation_id: Optional[int] = None,
    activity_type: str = "chat_presence",
    user_text: Any = None,
    assistant_text: Any = None,
    user_messages_delta: int = 0,
    assistant_messages_delta: int = 0,
    voice_seconds: int = 0,
    metadata: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    activity_type = str(activity_type or "chat_presence").strip().lower()
    user_id = int(user_id)
    if conversation_id is not None:
        conversation_id = int(conversation_id)

    user_word_delta = _word_count(user_text)
    assistant_word_delta = _word_count(assistant_text)
    if user_text is not None and user_messages_delta == 0:
        user_messages_delta = 1
    if assistant_text is not None and assistant_messages_delta == 0:
        assistant_messages_delta = 1
    voice_seconds = max(0, _int_or_default(voice_seconds, 0))
    if not user_messages_delta and not voice_seconds and activity_type not in CLIENT_ACTIVITY_TYPES:
        # A background response, hidden tab or idle timer is not an interaction.
        return await get_status(user_id, allow_reminder=False)

    async with get_db_connection() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        now = _now()
        config = await _config_values(conn)
        preferences = await _get_preferences(conn, user_id)
        active_pause_session = await _load_active_pause_session(conn, user_id, now)
        if active_pause_session:
            session = await _load_active_session(conn, user_id)
            await conn.commit()
            return _build_status_payload(
                session,
                config,
                preferences,
                now,
                pause_session=active_pause_session,
                allow_reminder=False,
            )

        session = await _get_or_create_current_session(conn, user_id, config, now)

        last = _parse_dt(session["last_activity_at"]) or now
        pause_end = _parse_dt(session["pause_until"])
        # One interval per account, even for simultaneous tabs and chat turns.
        # Idle gaps and time spent on a voluntary break must not accrue as use.
        elapsed = (now - last).total_seconds()
        active_seconds = session["active_seconds"]
        rest_seconds = session["rest_seconds"]
        if elapsed >= DEFAULT_PAUSE_MINUTES * 60 and not _requires_pause(session, config):
            # Credit a real break once, on return. Do not erase the usage statistics.
            rest_seconds = min(active_seconds, rest_seconds + elapsed)
        elif 0 < elapsed < 2 * ACTIVITY_SAMPLE_SECONDS and (not pause_end or pause_end <= last):
            active_seconds += min(ACTIVITY_SAMPLE_SECONDS, elapsed)
        timestamp = _dt_to_str(now)
        conversation_count = session["conversation_count"]
        if conversation_id is not None:
            cursor = await conn.execute(
                """
                INSERT OR IGNORE INTO USER_ACTIVITY_SESSION_CONVERSATIONS
                    (session_id, user_id, conversation_id, first_seen_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (session["id"], user_id, conversation_id, timestamp, timestamp),
            )
            if cursor.rowcount:
                conversation_count += 1
            else:
                await conn.execute(
                    """
                    UPDATE USER_ACTIVITY_SESSION_CONVERSATIONS SET last_seen_at = ?
                    WHERE session_id = ? AND conversation_id = ?
                    """,
                    (timestamp, session["id"], conversation_id),
                )

        await conn.execute(
            """
            UPDATE USER_ACTIVITY_SESSIONS
            SET last_activity_at = ?,
                active_seconds = ?,
                rest_seconds = ?,
                user_messages_count = user_messages_count + ?,
                assistant_messages_count = assistant_messages_count + ?,
                user_word_count = user_word_count + ?,
                assistant_word_count = assistant_word_count + ?,
                voice_call_seconds = voice_call_seconds + ?,
                conversation_count = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                timestamp,
                active_seconds,
                rest_seconds,
                int(user_messages_delta),
                int(assistant_messages_delta),
                int(user_word_delta),
                int(assistant_word_delta),
                int(voice_seconds),
                int(conversation_count),
                timestamp,
                session["id"],
            ),
        )

        cursor = await conn.execute("SELECT * FROM USER_ACTIVITY_SESSIONS WHERE id = ?", (session["id"],))
        updated_session = _row_to_dict(await cursor.fetchone())
        status = _build_status_payload(updated_session, config, preferences, now)
        severity = status["session"]["current_severity"]
        if severity != updated_session.get("current_severity"):
            await conn.execute(
                "UPDATE USER_ACTIVITY_SESSIONS SET current_severity = ?, updated_at = ? WHERE id = ?",
                (severity, _dt_to_str(now), updated_session["id"]),
            )
            await _insert_event(
                conn,
                user_id=user_id,
                session_id=updated_session["id"],
                conversation_id=conversation_id,
                event_type="severity_changed",
                severity=severity,
                metadata={"previous": updated_session.get("current_severity"), "activity_type": activity_type},
                created_at=now,
            )

        await conn.commit()

    return status


async def record_chat_turn(
    *,
    user_id: int,
    conversation_id: int,
    user_message: Any = None,
    assistant_message: Any = None,
) -> dict[str, Any]:
    return await record_activity(
        user_id=int(user_id),
        conversation_id=int(conversation_id),
        activity_type="chat_turn",
        user_text=user_message,
        assistant_text=assistant_message,
    )


def _transcript_seconds(transcript: list[dict[str, Any]]) -> int:
    starts: list[float] = []
    ends: list[float] = []
    for turn in transcript:
        for key in ("start_time", "start", "start_ms"):
            value = turn.get(key)
            if isinstance(value, (int, float)):
                starts.append(float(value) / (1000 if key.endswith("_ms") else 1))
                break
        for key in ("end_time", "end", "end_ms"):
            value = turn.get(key)
            if isinstance(value, (int, float)):
                ends.append(float(value) / (1000 if key.endswith("_ms") else 1))
                break
    if starts and ends:
        return max(0, int(max(ends) - min(starts)))
    offsets = [t["time_in_call_secs"] for t in transcript if isinstance(t.get("time_in_call_secs"), (int, float))]
    if offsets:
        return max(0, int(max(offsets)))
    return max(0, len(transcript) * 8)


async def record_voice_transcript_activity(
    *,
    user_id: int,
    conversation_id: int,
    transcript: list[dict[str, Any]],
    session_id: Optional[str] = None,
) -> dict[str, Any]:
    user_parts = []
    assistant_parts = []
    user_roles = {"user", "customer", "client", "speaker", "human", "caller"}
    for turn in transcript or []:
        text = _text_from_message(turn.get("message") or turn.get("text") or turn.get("content") or "").strip()
        if not text:
            continue
        role = str(turn.get("role") or "").lower()
        if role in user_roles:
            user_parts.append(text)
        else:
            assistant_parts.append(text)

    user_text = "\n".join(user_parts) if user_parts else None
    assistant_text = "\n".join(assistant_parts) if assistant_parts else None
    return await record_activity(
        user_id=int(user_id),
        conversation_id=int(conversation_id),
        activity_type="voice_transcript",
        user_text=user_text,
        assistant_text=assistant_text,
        user_messages_delta=len([part for part in user_parts if part]),
        assistant_messages_delta=len([part for part in assistant_parts if part]),
        voice_seconds=_transcript_seconds(transcript or []),
        metadata={"elevenlabs_session_id": session_id},
    )


async def record_user_action(
    *,
    user_id: int,
    action: str,
    session_id: Optional[int] = None,
    conversation_id: Optional[int] = None,
    severity: Optional[str] = None,
    threshold_key: Optional[str] = None,
    threshold_value: Optional[float] = None,
    observed_value: Optional[float] = None,
    snooze_minutes: Optional[int] = None,
    pause_minutes: Optional[int] = None,
    metadata: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    valid_actions = {
        "reminder_shown",
        "reminder_dismissed",
        "reminder_snoozed",
        "pause_started",
        "pause_completed",
        "session_reset",
    }
    if action not in valid_actions:
        raise ValueError(f"Unsupported wellbeing action: {action}")

    user_id = int(user_id)
    if conversation_id is not None:
        conversation_id = int(conversation_id)
    if action == "session_reset":
        return await reset_user_session(user_id, conversation_id)

    async with get_db_connection() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        now = _now()
        config = await _config_values(conn)
        await _close_stale_active_sessions(conn, config, user_id=user_id, now=now)
        preferences = await _get_preferences(conn, user_id)
        active = await _load_active_session(conn, user_id)
        pause = await _load_latest_pause_session(conn, user_id)
        status = _build_status_payload(active, config, preferences, now, pause_session=pause)
        session = pause if action == "pause_completed" else active
        # A delayed dialog or timer must never create a session or affect its successor.
        if (not session or (session_id is not None and int(session_id) != session["id"])
                or (action != "pause_completed" and status["active_pause"])
                or (metadata and "reminder_at" in metadata
                    and metadata["reminder_at"] != session["last_reminder_at"])):
            await conn.commit()
            return status

        required = _requires_pause(session, config)
        timestamp = _dt_to_str(now)
        if action == "reminder_shown":
            # Claim once across tabs, using the current policy and server counters.
            reminder = status["reminder"]
            if not reminder["should_show"]:
                await conn.commit()
                return status
            severity = reminder["severity"]
            if required and session["last_reminder_severity"] == severity:
                await conn.commit()
                return {**status, "shown_reminder": reminder}
            threshold_key = reminder["threshold_key"]
            threshold_value = reminder["threshold_value"]
            observed_value = reminder["observed_value"]
            await conn.execute(
                """UPDATE USER_ACTIVITY_SESSIONS SET reminders_shown = reminders_shown + 1,
                   last_reminder_at = ?, last_reminder_severity = ?, snoozed_until = NULL,
                   updated_at = ? WHERE id = ?""",
                (timestamp, severity, timestamp, session["id"]),
            )
        elif action == "reminder_snoozed":
            if required or not config["wellbeing_allow_snooze"]:
                raise ValueError("This reminder cannot be snoozed")
            minutes = max(1, min(240, int(snooze_minutes or config["wellbeing_snooze_minutes"])))
            await conn.execute(
                "UPDATE USER_ACTIVITY_SESSIONS SET snoozed_until = ?, updated_at = ? WHERE id = ?",
                (_dt_to_str(now + timedelta(minutes=minutes)), timestamp, session["id"]),
            )
        elif action == "pause_started":
            minutes = max(1, min(240, int(pause_minutes or DEFAULT_PAUSE_MINUTES)))
            if required:
                minutes = max(minutes, STRICT_MIN_PAUSE_MINUTES)
            await conn.execute(
                """UPDATE USER_ACTIVITY_SESSIONS SET pause_until = ?, pause_reason = ?,
                   snoozed_until = NULL, updated_at = ? WHERE id = ?""",
                (_dt_to_str(now + timedelta(minutes=minutes)), "strict_strong" if required else "voluntary",
                 timestamp, session["id"]),
            )
            if required:
                await _close_session(conn, session, ended_at=now, reason=action)
        elif action == "pause_completed":
            if status["active_pause"]:
                raise ValueError("Pause cannot be completed before pause_until")
            completed = await conn.execute(
                """SELECT 1 FROM USER_WELLBEING_EVENTS WHERE user_id = ? AND session_id = ?
                   AND event_type = 'pause_completed' AND created_at >= ? LIMIT 1""",
                (user_id, session["id"], session["pause_until"]),
            )
            if await completed.fetchone():
                await conn.commit()
                return status

        await _insert_event(
            conn,
            user_id=user_id,
            session_id=session["id"],
            conversation_id=conversation_id,
            event_type=action,
            severity=severity or session["current_severity"],
            threshold_key=threshold_key,
            threshold_value=threshold_value,
            observed_value=observed_value,
            user_action=action,
            metadata=metadata,
            created_at=now,
        )
        if action in {"reminder_shown", "reminder_snoozed", "pause_started"}:
            active = await _load_active_session(conn, user_id)
            if action == "pause_started":
                pause = await _load_latest_pause_session(conn, user_id)
            status = _build_status_payload(active, config, preferences, now, pause_session=pause)
        await conn.commit()
        if action == "reminder_shown":
            status["shown_reminder"] = reminder
        return status


async def reset_user_session(user_id: int, conversation_id: Optional[int] = None) -> dict[str, Any]:
    user_id = int(user_id)
    async with get_db_connection() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        now = _now()
        config = await _config_values(conn)
        await _close_stale_active_sessions(conn, config, user_id=user_id, now=now)
        session = await _load_active_session(conn, user_id)
        if session and _requires_pause(session, config):
            raise ValueError("Current strict break session cannot be reset before a completed pause")
        if session:
            await _close_session(conn, session, ended_at=now, reason="user_reset")
        await _insert_event(
            conn,
            user_id=user_id,
            session_id=int(session["id"]) if session else None,
            conversation_id=conversation_id,
            event_type="session_reset",
            severity=session.get("current_severity") if session else None,
            user_action="session_reset",
            created_at=now,
        )
        await conn.commit()
    return await get_status(user_id, conversation_id)


async def get_active_pause(user_id: int) -> Optional[dict[str, Any]]:
    now = _now()
    async with get_db_connection() as conn:
        config = await _config_values(conn)
        await _close_stale_active_sessions(conn, config, user_id=int(user_id), now=now)
        session = await _load_active_session(conn, int(user_id))
        pause_session = await _load_latest_pause_session(conn, int(user_id))
        await conn.commit()

    pause_until = _parse_dt(pause_session.get("pause_until")) if pause_session else None
    if pause_until and pause_until > now:
        return {
            "active": True,
            "reason": "pause_active",
            "pause_until": pause_until.isoformat(),
            "session_id": pause_session["id"],
            "severity": pause_session.get("current_severity") or "normal",
            "message": "A break pause is active for this account. You can continue when it ends.",
        }

    if not session:
        return None
    if _requires_pause(session, config):
        return {
            "active": True,
            "reason": "strict_pause_required",
            "pause_until": None,
            "session_id": session["id"],
            "severity": "strong",
            "message": "This session reached the strict break threshold. Start a short pause before continuing.",
        }
    return None


async def get_admin_overview() -> dict[str, Any]:
    async with get_db_connection() as conn:
        conn.row_factory = aiosqlite.Row
        config = await _config_values(conn)
        await _close_stale_active_sessions(conn, config, now=_now())
        cursor = await conn.execute(
            """
            SELECT
                SUM(CASE WHEN status = 'active' THEN 1 ELSE 0 END) AS active_sessions,
                SUM(CASE WHEN status = 'active' AND current_severity IN ('intense', 'prolonged', 'strong') THEN 1 ELSE 0 END) AS intense_sessions,
                COALESCE(SUM(reminders_shown), 0) AS reminders_shown,
                COALESCE(SUM(voice_call_seconds), 0) AS voice_call_seconds
            FROM USER_ACTIVITY_SESSIONS
            """
        )
        row = await cursor.fetchone()
        cursor = await conn.execute(
            """
            SELECT COUNT(*)
            FROM USER_WELLBEING_EVENTS
            WHERE event_type IN ('reminder_shown', 'reminder_snoozed', 'pause_started')
              AND created_at >= datetime('now', '-7 days')
            """
        )
        events_7d = (await cursor.fetchone())[0]
        await conn.commit()
    return {
        "active_sessions": row["active_sessions"] or 0,
        "intense_sessions": row["intense_sessions"] or 0,
        "reminders_shown": row["reminders_shown"] or 0,
        "voice_call_seconds": row["voice_call_seconds"] or 0,
        "events_7d": events_7d or 0,
    }


async def get_admin_live_sessions(limit: int = 50, search: Optional[str] = None) -> list[dict[str, Any]]:
    limit = max(1, min(200, int(limit or 50)))
    params: list[Any] = []
    search_clause = ""
    if search:
        search_clause = "AND (u.username LIKE ? OR CAST(s.user_id AS TEXT) = ?)"
        params.extend([f"%{search}%", search])

    async with get_db_connection() as conn:
        conn.row_factory = aiosqlite.Row
        config = await _config_values(conn)
        await _close_stale_active_sessions(conn, config, now=_now())
        cursor = await conn.execute(
            f"""
            SELECT
                s.*,
                u.username
            FROM USER_ACTIVITY_SESSIONS s
            LEFT JOIN USERS u ON u.id = s.user_id
            WHERE s.status = 'active' {search_clause}
            ORDER BY s.last_activity_at DESC
            LIMIT ?
            """,
            (*params, limit),
        )
        rows = await cursor.fetchall()
        await conn.commit()

    result = []
    for row in rows:
        item = _row_to_dict(row)
        item["active_minutes"] = _active_minutes(item)
        result.append(item)
    return result


async def get_admin_events(
    *,
    page: int = 1,
    per_page: int = 50,
    event_type: Optional[str] = None,
    severity: Optional[str] = None,
    search: Optional[str] = None,
) -> dict[str, Any]:
    page = max(1, int(page or 1))
    per_page = max(1, min(200, int(per_page or 50)))
    offset = (page - 1) * per_page
    clauses = []
    params: list[Any] = []
    if event_type:
        clauses.append("e.event_type = ?")
        params.append(event_type)
    if severity:
        clauses.append("e.severity = ?")
        params.append(severity)
    if search:
        clauses.append("(u.username LIKE ? OR CAST(e.user_id AS TEXT) = ?)")
        params.extend([f"%{search}%", search])
    where_clause = "WHERE " + " AND ".join(clauses) if clauses else ""

    async with get_db_connection(readonly=True) as conn:
        conn.row_factory = aiosqlite.Row
        cursor = await conn.execute(
            f"""
            SELECT COUNT(*)
            FROM USER_WELLBEING_EVENTS e
            LEFT JOIN USERS u ON u.id = e.user_id
            {where_clause}
            """,
            tuple(params),
        )
        total = (await cursor.fetchone())[0]
        cursor = await conn.execute(
            f"""
            SELECT
                e.*,
                u.username
            FROM USER_WELLBEING_EVENTS e
            LEFT JOIN USERS u ON u.id = e.user_id
            {where_clause}
            ORDER BY e.created_at DESC, e.id DESC
            LIMIT ? OFFSET ?
            """,
            (*params, per_page, offset),
        )
        rows = await cursor.fetchall()

    return {
        "page": page,
        "per_page": per_page,
        "total": total,
        "events": [_row_to_dict(row) for row in rows],
    }


async def get_user_wellbeing_summary(user_id: int, days: int = 30) -> dict[str, Any]:
    days = max(1, min(3650, int(days or 30)))
    async with get_db_connection() as conn:
        conn.row_factory = aiosqlite.Row
        config = await _config_values(conn)
        await _close_stale_active_sessions(conn, config, user_id=int(user_id), now=_now())
        cursor = await conn.execute(
            """
            SELECT
                COUNT(*) AS sessions,
                COALESCE(SUM(user_messages_count), 0) AS user_messages,
                COALESCE(SUM(assistant_messages_count), 0) AS assistant_messages,
                COALESCE(SUM(user_word_count), 0) AS user_words,
                COALESCE(SUM(assistant_word_count), 0) AS assistant_words,
                COALESCE(SUM(voice_call_seconds), 0) AS voice_call_seconds,
                COALESCE(SUM(reminders_shown), 0) AS reminders_shown,
                SUM(CASE
                    WHEN current_severity IN ('intense', 'prolonged', 'strong')
                      OR active_seconds >= ?
                    THEN 1 ELSE 0 END
                ) AS long_sessions
            FROM USER_ACTIVITY_SESSIONS
            WHERE user_id = ? AND started_at >= datetime('now', ?)
            """,
            (config["wellbeing_intense_minutes"] * 60, int(user_id), f"-{days} days"),
        )
        totals = _row_to_dict(await cursor.fetchone())
        preferences = await _get_preferences(conn, int(user_id))
        active_session = await _load_active_session(conn, int(user_id))
        await conn.commit()

    now = _now()
    return {
        "days": days,
        "sessions": totals.get("sessions") or 0,
        "user_messages": totals.get("user_messages") or 0,
        "assistant_messages": totals.get("assistant_messages") or 0,
        "user_words": totals.get("user_words") or 0,
        "assistant_words": totals.get("assistant_words") or 0,
        "voice_call_seconds": totals.get("voice_call_seconds") or 0,
        "reminders_shown": totals.get("reminders_shown") or 0,
        "long_sessions": totals.get("long_sessions") or 0,
        "active_session": _build_status_payload(
            active_session,
            config,
            preferences,
            now,
        )["session"]
        if active_session
        else None,
    }
