"""ChatGPT equivalents for Telegram workflows with explicit publishing actions."""

import math
from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

from bson import ObjectId
from fastapi import HTTPException
from pymongo.errors import DuplicateKeyError
from telegram import Bot
from telegram.error import BadRequest, TelegramError

from backend.routes import payments
from config import BOT_TOKEN, COMMON_GROUP_CHAT_ID, PUBLIC_BASE_URL
from constants import ALL_POLL_OPTIONS, Commands
from schemas.sessions import Sessions
from services.calculations import calculate_period_report
from services.metadata import get_metadata
from services.period_matrix import build_period_matrix
from services.period_moneys import list_period_moneys_by_period, upsert_period_money
from services.periods import (
    ensure_share_token,
    get_current_period,
    get_last_closed_period,
    get_period,
)
from services.poll_delivery import claim_poll_delivery, release_poll_delivery
from services.poll_schedule import (
    closing_text,
    default_close_at,
    default_poll_venue,
    retire_expired_polls,
)
from services.sessions import (
    create_session,
    get_open_session,
    get_session,
    update_session,
)
from services.shuttlecock_batches import create_batch
from services.venues import get_venue_by_id, get_venue_by_name
from utils.date import get_next_day
from utils.messages import (
    get_day_of_the_week_name,
    get_money_message,
    get_react_after_sending_money_message,
)

from .tools import ToolSpec

# Each entry is a complete equivalent, sometimes composed from existing tools.
TELEGRAM_WORKFLOW_TOOLS = {
    Commands.PRINT_GROUP_CHAT_ID: ("get_telegram_context",),
    Commands.PRINT_USER_ID: ("get_telegram_context",),
    Commands.TEST_ADMIN: ("get_my_access",),
    Commands.OPEN_POLL: ("open_poll",),
    Commands.CLOSE_POLL: ("close_poll",),
    Commands.ADD_PLAYER: ("get_open_session", "list_players", "add_participant"),
    Commands.REMOVE_PLAYER: (
        "get_open_session",
        "list_participants",
        "remove_participant",
    ),
    Commands.ADD_PLUS_ONE: ("list_participants", "update_participant"),
    Commands.REMOVE_PLUS_ONE: ("list_participants", "update_participant"),
    Commands.SET_SLOTS: ("get_open_session", "update_session"),
    Commands.SET_VENUE: ("get_open_session", "list_venues", "update_session"),
    Commands.NEW_PERIOD: (
        "create_period",
        "preview_period_finalization",
        "finalize_period",
        "post_period_summary",
    ),
    Commands.PERIOD_SUMMARY: ("get_current_period", "post_period_summary"),
    Commands.ADD_SHUTTLECOCK: ("record_shuttlecock_purchase",),
    Commands.LIST_VENUES: ("list_venues",),
    Commands.ADD_VENUE: ("create_venue",),
    Commands.SET_SCHEDULE: ("get_settings", "update_settings"),
    Commands.PAYMENT_STATUS: ("get_payment_status",),
    Commands.MARK_PAID: ("get_payment_status", "mark_payment_paid"),
    Commands.CONFIRM_PAID: ("mark_payment_paid",),
}


def now_utc():
    return datetime.now(UTC)


class TelegramWorkflow:
    def __init__(self, registry):
        self.registry = registry

    @property
    def db(self):
        return self.registry.provider.db

    def get_telegram_context(self):
        actor = self.registry.identity()
        return {
            "telegram_user_id": actor.subject,
            "group_chat_id": COMMON_GROUP_CHAT_ID,
            "is_admin": True,
        }

    async def open_poll(
        self,
        session_date: str | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
        location: str | None = None,
        venue_id: str | None = None,
        slots: float | None = None,
        close_at: str | None = None,
    ):
        """Publish a real poll; reuse a session opened through the dashboard/MCP."""
        settings = get_metadata()
        now = now_utc()
        target = (
            date.fromisoformat(session_date)
            if session_date
            else get_next_day(
                now.astimezone(ZoneInfo("Europe/Helsinki")).date(),
                5,
            )
        )
        if target < now.astimezone(ZoneInfo("Europe/Helsinki")).date():
            raise ValueError("Cannot open a poll for a past session")
        start, end = (
            start_time or "15:00",
            end_time or "17:00",
        )
        begin, finish = time.fromisoformat(start), time.fromisoformat(end)
        if begin.tzinfo or finish.tzinfo or finish <= begin:
            raise ValueError("Use local HH:MM times with end_time after start_time")
        if slots is not None and (not math.isfinite(slots) or slots < 0):
            raise ValueError("slots must be finite and non-negative")
        default_deadline = default_close_at(target, begin, now)
        deadline = datetime.fromisoformat(close_at) if close_at else default_deadline
        if (
            deadline.tzinfo is None
            or not 5 <= (deadline - now).total_seconds() <= 2628000
        ):
            raise ValueError(
                "close_at must include a timezone and be 5 seconds to 30 days in the future"
            )
        if deadline > datetime.combine(target, begin, ZoneInfo("Europe/Helsinki")):
            raise ValueError("Poll must close by the session start time")
        session = get_session(target.isoformat())
        if session and session.telegram_poll_message_id:
            return {
                "session_date": target.isoformat(),
                "telegram_poll_message_id": session.telegram_poll_message_id,
                "telegram_poll_id": session.telegram_poll_id,
                "group_posted": True,
                "already_published": True,
                "is_poll_open": bool(session.is_poll_open),
            }
        chosen_venue = None
        if venue_id:
            chosen_venue = get_venue_by_name(venue_id) or (
                get_venue_by_id(venue_id) if ObjectId.is_valid(venue_id) else None
            )
            if not chosen_venue:
                raise HTTPException(
                    404, "Venue not found; use list_venues for its exact name"
                )
        elif session and session.venue:
            chosen_venue = session.venue
        else:
            chosen_venue = default_poll_venue(settings)
        place = (
            location
            or (chosen_venue.location if chosen_venue else None)
            or "Unisport"
        )
        if not place or not place.strip():
            raise ValueError("A location is required")
        question = f"{get_day_of_the_week_name(target.weekday())} {target:%d/%m} {start} - {end} @ {place}\n{closing_text(deadline)}"
        if len(question) > 300:
            raise ValueError("Poll question exceeds Telegram’s 300-character limit")
        try:
            claim_poll_delivery(self.db, target.isoformat(), question)
        except DuplicateKeyError:
            raise HTTPException(
                409,
                "A poll publication is in progress or uncertain. Inspect Telegram and saved delivery state before retrying.",
            ) from None
        delivery_started = False
        saved = False
        try:
            async with Bot(BOT_TOKEN) as bot:
                await retire_expired_polls(self.db, bot, COMMON_GROUP_CHAT_ID, now)
            # Check under the group-wide lock, including registration-only sessions.
            if Sessions.objects(is_poll_open=True, date__ne=target).first():
                raise HTTPException(
                    409, "Another session is open; close its poll first"
                )
            session = get_session(target.isoformat())
            if session and session.telegram_poll_message_id:
                raise HTTPException(409, "This session already has a Telegram poll")
            if not session:
                period = get_current_period()
                if not period:
                    raise HTTPException(409, "Create an active period first")
                session = create_session(
                    target.isoformat(),
                    period.start_date.isoformat(),
                    chosen_venue.name if chosen_venue else None,
                    slots or 0,
                )
                if not session:
                    raise HTTPException(409, "Could not create the session")
            delivery_started = True
            try:
                async with Bot(BOT_TOKEN) as bot:
                    message = await bot.send_poll(
                        chat_id=COMMON_GROUP_CHAT_ID,
                        question=question,
                        options=[option.value for option in ALL_POLL_OPTIONS],
                        is_anonymous=False,
                        close_date=deadline,
                    )
            except (TelegramError, TimeoutError):
                raise HTTPException(
                    502,
                    "Telegram poll delivery failed or is uncertain. Do not resend until Telegram and saved delivery state have been inspected.",
                ) from None
            changes = {
                "is_poll_open": True,
                "telegram_poll_message_id": str(message.message_id),
                "telegram_poll_id": message.poll.id,
                "poll_close_at": deadline,
            }
            if venue_id:
                changes["venue"] = chosen_venue.name
            if slots is not None:
                changes["slots"] = slots
            if not update_session(target.isoformat(), **changes):
                raise HTTPException(
                    500,
                    "Poll was sent but session save failed. Inspect Telegram; do not resend.",
                )
            saved = True
            return {
                "session_date": target.isoformat(),
                "question": question,
                "close_at": deadline.isoformat(),
                "telegram_poll_message_id": str(message.message_id),
                "telegram_poll_id": message.poll.id,
                "group_posted": True,
                "already_published": False,
                "is_poll_open": True,
            }
        finally:
            if not delivery_started or saved:
                release_poll_delivery(self.db)

    async def close_poll(self, session_date: str | None = None):
        session = get_session(session_date) if session_date else get_open_session()
        if not session:
            raise HTTPException(404, "No matching session or open poll")
        if not session.is_poll_open and not session.telegram_poll_message_id:
            return {
                "session_date": session.date.isoformat(),
                "is_poll_open": False,
                "already_closed": True,
                "telegram_poll_stopped": False,
            }
        stopped = False
        if session.telegram_poll_message_id:
            try:
                async with Bot(BOT_TOKEN) as bot:
                    await bot.stop_poll(
                        chat_id=COMMON_GROUP_CHAT_ID,
                        message_id=int(session.telegram_poll_message_id),
                    )
                stopped = True
            except BadRequest as error:
                if "poll has already been closed" not in str(error).lower():
                    raise HTTPException(
                        502,
                        "Telegram refused to stop the poll; registration remains open",
                    ) from None
                stopped = True
            except (TelegramError, TimeoutError):
                raise HTTPException(
                    502,
                    "Could not confirm Telegram poll closure; registration remains open",
                ) from None
        if not update_session(session.date.isoformat(), is_poll_open=False):
            raise HTTPException(
                500, "Poll stopped but session save failed; inspect current state"
            )
        return {
            "session_date": session.date.isoformat(),
            "is_poll_open": False,
            "telegram_poll_stopped": stopped,
            "already_closed": False,
        }

    def get_payment_status(self, period: str | None = None):
        selected = get_period(period) if period else get_last_closed_period()
        if not selected:
            raise HTTPException(
                404, "No matching closed period; supply an explicit period if needed"
            )
        records = sorted(
            list_period_moneys_by_period(selected.start_date.isoformat()),
            key=lambda record: (-record.amount, str(record.user.telegram_id)),
        )
        return {
            "period_start_date": selected.start_date.isoformat(),
            "payments": [payments.serialize(record) for record in records],
        }

    def record_shuttlecock_purchase(
        self,
        tube_prices: list[float],
        purchase_date: str | None = None,
        period_start_date: str | None = None,
    ):
        if not tube_prices or any(not math.isfinite(p) or p < 0 for p in tube_prices):
            raise ValueError("Provide non-negative finite prices, one per tube")
        period = (
            get_period(period_start_date) if period_start_date else get_current_period()
        )
        if not period:
            raise HTTPException(404, "No matching period")
        bought = purchase_date or now_utc().date().isoformat()
        date.fromisoformat(bought)
        batch = create_batch(
            period.start_date.isoformat(), bought, sum(tube_prices), len(tube_prices)
        )
        if not batch:
            raise HTTPException(409, "Could not record shuttlecock purchase")
        return {
            "batch_id": str(batch.id),
            "period_start_date": period.start_date.isoformat(),
            "tube_count": len(tube_prices),
            "total_price": sum(tube_prices),
            "tubes_consumed": len(tube_prices),
        }

    async def post_period_summary(self, start_date: str):
        period = get_period(start_date)
        report = calculate_period_report(start_date) if period else None
        if not report:
            raise HTTPException(404, "Period or report not found")
        for entry in report.personal_period_money:
            if not upsert_period_money(start_date, entry.person_id, entry.period_money):
                raise HTTPException(
                    500, "Could not save all payment records; no summary was sent"
                )
        period.share_snapshot = build_period_matrix(period, report=report)
        period.save()
        message = get_money_message(report)
        if PUBLIC_BASE_URL:
            message += f"\n\nSee here for details: {PUBLIC_BASE_URL}/share/{ensure_share_token(period)}"
        try:
            async with Bot(BOT_TOKEN) as bot:
                await bot.send_message(chat_id=COMMON_GROUP_CHAT_ID, text=message)
                await bot.send_message(
                    chat_id=COMMON_GROUP_CHAT_ID,
                    text=get_react_after_sending_money_message(),
                )
        except (TelegramError, TimeoutError):
            raise HTTPException(
                502,
                "Summary delivery failed or is uncertain; inspect Telegram before retrying",
            ) from None
        return {
            "group_posted": True,
            "entries_upserted": len(report.personal_period_money),
        }


def register_telegram_workflows(registry):
    workflow = TelegramWorkflow(registry)
    for spec in (
        ToolSpec(
            "open_poll",
            workflow.open_poll,
            "Publish a real non-anonymous YES/NO Telegram poll to the configured group. Use this when asked to open a poll; create_session/update_session alone do not publish one. Reuses an existing registration-only session and preserves attendance. One call with no schedule arguments uses next Saturday 15:00–17:00 at Unisport, closing the preceding Thursday at 23:59 Europe/Helsinki. Override session_date, start_time, end_time, location, venue_id (exact venue name or ID), slots, and close_at (timezone-qualified ISO datetime) directly without updating settings. Overrides do not change preferences. Expired past polls are retired automatically. Supply ISO session_date for a specific day. Repeating an already published session returns its IDs without another message.",
            True,
        ),
        ToolSpec(
            "close_poll",
            workflow.close_poll,
            "Stop the actual Telegram poll and close registration for session_date (default: open session). A Telegram failure leaves registration open.",
            True,
        ),
        ToolSpec(
            "get_telegram_context",
            workflow.get_telegram_context,
            "Get your authenticated Telegram user ID, configured group chat ID, and admin status.",
        ),
        ToolSpec(
            "get_payment_status",
            workflow.get_payment_status,
            "Show paid/unpaid records sorted by amount, defaulting to the latest closed period like /paymentstatus. Use stable user_telegram_id values with mark_payment_paid for each selected person.",
        ),
        ToolSpec(
            "record_shuttlecock_purchase",
            workflow.record_shuttlecock_purchase,
            "Like /addshuttlecock: record one price per tube and consume all purchased tubes into the current or selected period. For inventory-only purchases use create_shuttlecock_batch.",
            True,
        ),
        ToolSpec(
            "post_period_summary",
            workflow.post_period_summary,
            "Like /periodsummary: save calculated payment records, then explicitly publish the money summary and share link to the configured Telegram group. Preview first.",
            True,
            True,
        ),
    ):
        registry.specs[spec.name] = spec
