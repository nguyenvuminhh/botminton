"""Shared poll defaults and recovery when Telegram's closure update is missed."""
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from bson import ObjectId
from telegram.error import BadRequest

from services.venues import get_venue_by_id, get_venue_by_name, list_all_venues

HELSINKI = ZoneInfo("Europe/Helsinki")


def default_close_at(target: date, begin: time, now: datetime) -> datetime:
    """Thursday 23:59 before play, capped at play start for other weekdays."""
    thursday = target - timedelta(days=(target.weekday() - 3) % 7)
    deadline = datetime.combine(thursday, time(23, 59), HELSINKI)
    play_start = datetime.combine(target, begin, HELSINKI)
    deadline = min(deadline, play_start)
    # Late publication must still give voters until play starts.
    return play_start if deadline <= now else deadline


def closing_text(deadline: datetime) -> str:
    return f"Closes at {deadline.astimezone(HELSINKI):%H:%M %d/%m/%Y} (Europe/Helsinki)"


async def retire_expired_polls(database, bot, group_chat_id, now):
    """Recover expired flags; stop legacy past polls before allowing a new one."""
    today = now.astimezone(HELSINKI).date()
    for session in database.sessions.find({"is_poll_open": True}):
        deadline = session.get("poll_close_at")
        if deadline and deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=UTC)
        expired = deadline is not None and deadline <= now
        if not expired and session["date"].date() >= today:
            continue
        message_id = session.get("telegram_poll_message_id")
        if message_id and not expired:
            try:
                await bot.stop_poll(chat_id=group_chat_id, message_id=int(message_id))
            except BadRequest as error:
                # Telegram also returns "Poll can't be stopped" for legacy
                # polls it can no longer close. This path only retires past
                # sessions; keep other API failures visible for a safe retry.
                if str(error).lower() not in (
                    "poll has already been closed",
                    "poll can't be stopped",
                ):
                    raise
        database.sessions.update_one(
            {"_id": session["_id"], "is_poll_open": True},
            {"$set": {"is_poll_open": False}},
        )


def default_poll_venue(settings):
    """Prefer the configured Unisport tariff when there are multiple tariffs."""
    configured = getattr(settings, "default_venue_id", None)
    if configured:
        venue = get_venue_by_name(configured) or (
            get_venue_by_id(configured) if ObjectId.is_valid(configured) else None
        )
        if venue and "unisport" in f"{venue.name} {venue.location}".lower():
            return venue
    matches = [venue for venue in list_all_venues()
               if str(venue.name).casefold() == "unisport"]
    return matches[0] if len(matches) == 1 else None
