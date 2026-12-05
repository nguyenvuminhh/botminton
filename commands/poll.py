"""
Poll management commands: /open_poll, /close_poll
"""

import logging
from datetime import UTC, datetime, time

from mongoengine import get_db
from pymongo.errors import DuplicateKeyError
from telegram import Update
from telegram.ext import ContextTypes

from config import COMMON_GROUP_CHAT_ID
from constants import ALL_POLL_OPTIONS, PollOptions
from services.metadata import get_metadata
from services.periods import get_current_period
from services.poll_delivery import claim_poll_delivery, release_poll_delivery
from services.poll_schedule import (
    HELSINKI,
    closing_text,
    default_close_at,
    default_poll_venue,
    retire_expired_polls,
)
from services.session_participants import (
    create_participant,
    delete_participant_by_user_and_session,
)
from services.sessions import create_session, get_open_session, update_session
from utils.date import format_to_dd_mm, get_next_day
from utils.decorator import check_admin_middleware, upsert_user
from utils.messages import get_poll_title
from utils.operation_log import send_operation_log

logger = logging.getLogger(__name__)

YES_OPTION_INDEX = ALL_POLL_OPTIONS.index(PollOptions.YES)
NO_OPTION_INDEX  = ALL_POLL_OPTIONS.index(PollOptions.NO)


@check_admin_middleware
async def open_poll(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Create a session for the next play day, send a YES/NO poll with a Telegram-managed closing deadline."""
    if not update.effective_chat:
        return

    user_id = update.effective_user.id if update.effective_user else "unknown"
    logger.info("open_poll called by user_id=%s", user_id)

    period = get_current_period()
    if not period:
        logger.warning("open_poll: no active period")
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="❌ No active period. Create one with /new_period first."
        )
        return

    now = datetime.now(UTC)
    await retire_expired_polls(get_db(), context.bot, COMMON_GROUP_CHAT_ID, now)

    # Check no poll is already open
    open_session = get_open_session()
    if open_session:
        logger.warning("open_poll: poll already open for session=%s", open_session.date)  # type: ignore
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=f"❌ A poll is already open for {open_session.date}."  # type: ignore
        )
        return

    metadata = get_metadata()
    next_play_day = get_next_day(now.astimezone(HELSINKI).date(), 5)  # type: ignore
    session_date_str = next_play_day.isoformat()
    logger.debug("open_poll: next play day=%s", session_date_str)

    period_start_str = period.start_date.isoformat()  # type: ignore

    venue = default_poll_venue(metadata)
    session = create_session(
        date=session_date_str,
        period_id=period_start_str,
        venue_id=venue.name if venue else None,  # type: ignore
    )
    if not session:
        logger.error("open_poll: failed to create session for date=%s (already exists?)", session_date_str)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=f"❌ Could not create session for {session_date_str} (already exists?)."
        )
        return

    close_time = default_close_at(next_play_day, time(15), now)
    poll_title = get_poll_title("15:00", "17:00", "Unisport", 5, target_date=next_play_day)
    poll_title += f"\n{closing_text(close_time)}"
    delivery_db = get_db()
    try:
        claim_poll_delivery(delivery_db, session_date_str, poll_title)
    except DuplicateKeyError:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="❌ A poll publication is in progress or uncertain. Inspect Telegram before retrying."
        )
        return
    poll_message = await context.bot.send_poll(
        chat_id=COMMON_GROUP_CHAT_ID,
        question=poll_title,
        options=[opt.value for opt in ALL_POLL_OPTIONS],
        is_anonymous=False,
        close_date=close_time,
    )
    logger.debug("open_poll: sent poll message_id=%s to group", poll_message.message_id)

    saved = update_session(
        session_date_str,
        is_poll_open=True,
        telegram_poll_message_id=str(poll_message.message_id),
        telegram_poll_id=poll_message.poll.id,
        poll_close_at=close_time,
    )

    if not saved:
        raise RuntimeError("Poll sent but session save failed; inspect Telegram before retrying.")
    release_poll_delivery(delivery_db)

    logger.info("open_poll: poll opened for session=%s, Telegram closes it at %s", session_date_str, close_time)

    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=f"✅ Poll opened for {format_to_dd_mm(next_play_day)}.\n{closing_text(close_time)}"
    )


@check_admin_middleware
async def close_poll(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Manually close the current open poll."""
    if not update.effective_chat:
        return

    user_id = update.effective_user.id if update.effective_user else "unknown"
    logger.info("close_poll called by user_id=%s", user_id)

    session = get_open_session()
    if not session:
        logger.warning("close_poll: no open poll found")
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="❌ No open poll found."
        )
        return

    session_date_str = str(session.date.isoformat())  # type: ignore
    await _do_close_poll(context, session_date_str)
    logger.info("close_poll: manually closed poll for session=%s", session_date_str)
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=f"✅ Poll for {session.date} closed."  # type: ignore
    )


async def handle_poll_update(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Mirror Telegram's native poll closure in the session record."""
    if not update.poll or not update.poll.is_closed:
        return
    session = get_open_session()
    if not session or session.telegram_poll_id != update.poll.id:
        return
    update_session(session.date.isoformat(), is_poll_open=False)
    logger.info("Telegram closed poll %s for session=%s", update.poll.id, session.date)


async def _do_close_poll(context: ContextTypes.DEFAULT_TYPE, session_date_str: str) -> None:
    """Stop the Telegram poll and mark session as closed."""
    from services.sessions import get_session
    session = get_session(session_date_str)
    if not session or not session.is_poll_open:  # type: ignore
        logger.debug("_do_close_poll: session=%s not found or already closed, skipping", session_date_str)
        return

    if session.telegram_poll_message_id:  # type: ignore
        logger.debug("_do_close_poll: stopping Telegram poll message_id=%s", session.telegram_poll_message_id)  # type: ignore
        try:
            await context.bot.stop_poll(
                chat_id=COMMON_GROUP_CHAT_ID,
                message_id=int(session.telegram_poll_message_id),  # type: ignore
            )
            logger.info("_do_close_poll: stopped Telegram poll for session=%s", session_date_str)
        except Exception as e:
            logger.error("_do_close_poll: failed to stop Telegram poll for session=%s: %s", session_date_str, e)

    update_session(session_date_str, is_poll_open=False)
    logger.info("_do_close_poll: session=%s marked as closed", session_date_str)


async def handle_poll_answer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Called on every PollAnswer update.
    Adds or removes the voter from session participants based on their vote.
    """
    if not update.poll_answer:
        return

    poll_answer = update.poll_answer
    voter = poll_answer.user
    if not voter:
        return
    telegram_id = str(voter.id)

    logger.info("handle_poll_answer: voter user_id=%s option_ids=%s", telegram_id, poll_answer.option_ids)

    session = get_open_session()
    if not session or session.telegram_poll_id != poll_answer.poll_id:
        logger.warning("handle_poll_answer: poll answer from user_id=%s but no open session", telegram_id)
        return

    upsert_user(voter)
    session_date_str = session.date.isoformat()  # type: ignore
    voted_yes = YES_OPTION_INDEX in poll_answer.option_ids
    voted_no = NO_OPTION_INDEX in poll_answer.option_ids

    if voted_yes:
        logger.info("handle_poll_answer: user_id=%s voted YES for session=%s", telegram_id, session_date_str)
        create_participant(user_telegram_id=telegram_id, session_date=session_date_str)
    elif voted_no:
        logger.info("handle_poll_answer: user_id=%s voted NO for session=%s", telegram_id, session_date_str)
        delete_participant_by_user_and_session(
            user_telegram_id=telegram_id,
            session_date=session_date_str,
        )
    else:
        # Voted NO or retracted vote
        logger.info("handle_poll_answer: user_id=%s retracted for session=%s", telegram_id, session_date_str)
        delete_participant_by_user_and_session(
            user_telegram_id=telegram_id,
            session_date=session_date_str,
        )

    if voted_yes:
        action = "Voted YES for poll"
    elif voted_no:
        action = "Voted NO for poll"
    else:
        action = "Retracted vote from poll"
    await send_operation_log(
        bot=context.bot,
        actor_first_name=voter.first_name,
        actor_last_name=voter.last_name,
        actor_username=voter.username,
        actor_id=voter.id,
        did_what=action,
        extra_info=f"Session: {session_date_str}",
    )
