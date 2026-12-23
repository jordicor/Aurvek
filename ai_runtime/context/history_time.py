"""Sparse, display-independent time hints for a single local chat."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from user_timezone import normalize_user_timezone


SESSION_GAP = timedelta(hours=2)


def history_zone(timezone_name: str | None) -> ZoneInfo:
    try:
        name = normalize_user_timezone(timezone_name)
    except ValueError:
        name = None
    return ZoneInfo(name or "UTC")


def time_guidance(zone: ZoneInfo, now: datetime) -> str:
    local = now.astimezone(zone)
    return (
        f"Chat time labels mark activity boundaries in {zone.key}. Current turn: {local:%Y-%m-%d %H:%M}. "
        "A timestamp applies only to its own message. For an unlabeled message, give the range "
        "between surrounding labels, never an exact time. Do not infer mood, urgency, or impatience from timing."
    )


def _utc(value: str | datetime | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def history_labels(messages: list[dict], zone: ZoneInfo, now: datetime) -> dict[int, str]:
    """Label the start and last user turn of closed blocks. Use UTC for elapsed time."""
    labels = {}
    previous = None
    last_user = None
    for i in range(len(messages) + 1):
        current = i == len(messages)
        stamp = now if current else _utc(messages[i].get("date"))
        if stamp is None:
            continue
        local = stamp.astimezone(zone)
        new_day = previous is None or local.date() != previous.astimezone(zone).date()
        starts_block = new_day or stamp - previous >= SESSION_GAP
        if starts_block:
            if last_user is not None:
                index, sent = last_user
                labels.setdefault(index, sent.astimezone(zone).strftime("%H:%M"))
            if not current:
                labels[i] = local.strftime("%Y-%m-%d %H:%M" if new_day else "%H:%M")
        # A reply can cross midnight. Preserve that date change for the user,
        # but count inactivity only since the last activity by either participant.
        if current and last_user is not None:
            index, sent = last_user
            sent_local = sent.astimezone(zone)
            if stamp >= sent and (starts_block or local.date() != sent_local.date()):
                labels.setdefault(index, sent_local.strftime("%H:%M"))
                hours, minutes = divmod(int((stamp - sent).total_seconds() // 60), 60)
                days, hours = divmod(hours, 24)
                duration = f"{days}d " if days else ""
                labels[index] += f" | {duration}{hours}h {minutes}m before current turn"
        if not current and messages[i].get("type") == "user":
            last_user = (i, stamp)
        previous = stamp
    return labels


def label_message(message: dict, label: str, first_zone: ZoneInfo | None = None) -> dict:
    """Keep role and attachments intact, including leading trusted input markers."""
    if first_zone is not None:
        stamp = _utc(message.get("date"))
        if stamp is not None:
            _, separator, elapsed = label.partition(" | ")
            label = stamp.astimezone(first_zone).strftime("%Y-%m-%d %H:%M") + separator + elapsed
    result = message.copy()
    result.pop("date", None)
    if not label:
        return result
    prefix = f"[{label}]"
    content = message["message"]
    if isinstance(content, list):
        first = content[0] if content else None
        pos = int(isinstance(first, dict) and str(first.get("text", "")).startswith("[AVCTX:"))
        result["message"] = [*content[:pos], {"type": "text", "text": prefix}, *content[pos:]]
    elif isinstance(content, str) and content.startswith("[AVCTX:") and "\n" in content:
        marker, rest = content.split("\n", 1)
        result["message"] = f"{marker}\n{prefix}\n{rest}"
    else:
        result["message"] = f"{prefix}\n{content}"
    return result
