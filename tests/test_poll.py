"""Offline tests for Telegram-managed poll closing."""
import os
import unittest
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("BOT_TOKEN", "test-token")

from commands import poll


class NativePollTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import mongomock
        database = mongomock.MongoClient().poll_tests
        db_patch = patch.object(poll, "get_db", return_value=database)
        db_patch.start()
        self.addCleanup(db_patch.stop)

    async def test_open_poll_sends_native_deadline_without_job_queue(self):
        deadline = datetime.fromisoformat("2026-10-22T23:59:00+03:00")
        metadata = SimpleNamespace(default_day_of_the_week_index=5, default_venue_id=None,
                                   default_start_time="18:00", default_end_time="20:00",
                                   default_location="Court")
        bot = SimpleNamespace(send_poll=AsyncMock(return_value=SimpleNamespace(
            message_id=42, poll=SimpleNamespace(id="poll-42"))), send_message=AsyncMock())
        context = SimpleNamespace(bot=bot)  # Deliberately has no job queue.
        update = SimpleNamespace(effective_chat=SimpleNamespace(id=1),
                                 effective_user=SimpleNamespace(id=2))
        with (patch.object(poll, "get_current_period", return_value=SimpleNamespace(start_date=date(2026, 1, 1))),
              patch.object(poll, "get_open_session", return_value=None),
              patch.object(poll, "get_metadata", return_value=metadata),
              patch.object(poll, "default_poll_venue", return_value=None),
              patch.object(poll, "create_session", return_value=object()),
              patch.object(poll, "update_session") as save,
              patch.object(poll, "default_close_at", return_value=deadline),
              patch.object(poll, "get_next_day", return_value=date(2026, 10, 24))):
            await poll.open_poll.__wrapped__(update, context)
        self.assertEqual(bot.send_poll.call_args.kwargs["close_date"], deadline)
        self.assertEqual(save.call_args.kwargs["telegram_poll_id"], "poll-42")
        self.assertIn("23:59 22/10/2026", bot.send_message.call_args.kwargs["text"])
        self.assertEqual(save.call_args.kwargs["poll_close_at"], deadline)

    async def test_closed_poll_updates_matching_session(self):
        session = SimpleNamespace(date=date(2026, 10, 24), telegram_poll_id="poll-42")
        with (patch.object(poll, "get_open_session", return_value=session),
              patch.object(poll, "update_session") as save):
            await poll.handle_poll_update(SimpleNamespace(poll=SimpleNamespace(id="poll-42", is_closed=True)), None)
        save.assert_called_once_with("2026-10-24", is_poll_open=False)

    async def test_unrelated_or_open_poll_does_not_close_session(self):
        session = SimpleNamespace(date=date(2026, 10, 24), telegram_poll_id="poll-42")
        with (patch.object(poll, "get_open_session", return_value=session),
              patch.object(poll, "update_session") as save):
            for payload in (None, SimpleNamespace(id="old-poll", is_closed=True),
                            SimpleNamespace(id="poll-42", is_closed=False)):
                await poll.handle_poll_update(SimpleNamespace(poll=payload), None)
        save.assert_not_called()

    async def test_repeated_close_with_no_open_session_is_ignored(self):
        with (patch.object(poll, "get_open_session", return_value=None),
              patch.object(poll, "update_session") as save):
            await poll.handle_poll_update(SimpleNamespace(poll=SimpleNamespace(id="poll-42", is_closed=True)), None)
        save.assert_not_called()


class PollAttributionTests(unittest.IsolatedAsyncioTestCase):
    async def test_unrelated_poll_vote_is_ignored_before_upserting_user(self):
        update = SimpleNamespace(poll_answer=SimpleNamespace(
            poll_id="old-poll", user=SimpleNamespace(id=123, first_name="Voter", last_name=None, username="voter"), option_ids=[0]))
        with (patch.object(poll, "get_open_session", return_value=SimpleNamespace(
                telegram_poll_id="current-poll", date=date(2026, 11, 21))),
              patch.object(poll, "upsert_user") as upsert,
              patch.object(poll, "create_participant") as create):
            await poll.handle_poll_answer(update, SimpleNamespace(bot=None))
        upsert.assert_not_called()
        create.assert_not_called()

    async def test_vote_is_attributed_to_voter(self):
        voter = SimpleNamespace(id=123, first_name="Voter", last_name=None, username="voter")
        update = SimpleNamespace(poll_answer=SimpleNamespace(
            poll_id="current-poll", user=voter, option_ids=[0]))
        with (patch.object(poll, "get_open_session", return_value=SimpleNamespace(
                telegram_poll_id="current-poll", date=date(2026, 11, 21))),
              patch.object(poll, "upsert_user"),
              patch.object(poll, "create_participant") as create,
              patch.object(poll, "send_operation_log", new_callable=AsyncMock) as log):
            await poll.handle_poll_answer(update, SimpleNamespace(bot=None))
        create.assert_called_once_with(user_telegram_id="123", session_date="2026-11-21")
        self.assertEqual(log.call_args.kwargs["actor_id"], 123)

    async def test_edited_command_cannot_run_again(self):
        from telegram import Bot, Update, User
        from telegram.ext import Application

        from bot_app import GROUP, _register
        bot = Bot("123:test")
        bot._bot_user = User(id=999, first_name="Bot", is_bot=True, username="testbot")
        app = Application.builder().bot(bot).build()
        handler = AsyncMock()
        _register(app, "openpoll", handler, GROUP)
        original = {"message_id": 1, "date": 1794744000,
                    "chat": {"id": -100123, "type": "supergroup", "title": "Group"},
                    "from": {"id": 111, "is_bot": False, "first_name": "Admin"},
                    "text": "/openpoll", "entities": [{"type": "bot_command", "offset": 0, "length": 9}]}
        update = Update.de_json({"update_id": 2, "edited_message": original}, bot)
        self.assertFalse(app.handlers[0][0].check_update(update))
        original_update = Update.de_json({"update_id": 1, "message": original}, bot)
        self.assertTrue(app.handlers[0][0].check_update(original_update))
        reaction = Update.de_json({"update_id": 3, "message_reaction": {
            "chat": original["chat"], "message_id": 1, "date": 1794744100,
            "user": {"id": 222, "is_bot": False, "first_name": "Reactor"},
            "old_reaction": [], "new_reaction": [{"type": "emoji", "emoji": "👍"}]}}, bot)
        self.assertFalse(app.handlers[0][0].check_update(reaction))


class PollScheduleTests(unittest.TestCase):
    def test_thursday_cutoff_uses_helsinki_summer_and_winter_offsets(self):
        from datetime import time

        from services.poll_schedule import default_close_at
        for target, now, expected in (
            (date(2026, 10, 24), "2026-10-18T12:00:00+00:00", "2026-10-22T23:59:00+03:00"),
            (date(2026, 10, 31), "2026-10-25T12:00:00+00:00", "2026-10-29T23:59:00+02:00"),
        ):
            with self.subTest(target=target):
                self.assertEqual(default_close_at(target, time(15), datetime.fromisoformat(now)),
                                 datetime.fromisoformat(expected))

    def test_late_opening_closes_by_session_start(self):
        from datetime import time

        from services.poll_schedule import default_close_at
        self.assertEqual(default_close_at(date(2026, 11, 21), time(15),
                                         datetime.fromisoformat("2026-11-20T12:00:00+00:00")),
                         datetime.fromisoformat("2026-11-21T15:00:00+02:00"))


class LegacyPollRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_unstoppable_past_poll_is_retired_but_future_poll_is_preserved(self):
        import mongomock
        from telegram.error import BadRequest
        from services.poll_schedule import retire_expired_polls

        for error in ("Poll can't be stopped", "Poll has already been closed"):
            with self.subTest(error=error):
                db = mongomock.MongoClient().poll_tests
                db.sessions.insert_many([
                    {"_id": "past", "date": datetime(2026, 11, 14),
                     "is_poll_open": True, "telegram_poll_message_id": "712"},
                    {"_id": "future", "date": datetime(2026, 11, 21),
                     "is_poll_open": True, "telegram_poll_message_id": "713"},
                ])
                bot = SimpleNamespace(stop_poll=AsyncMock(side_effect=BadRequest(error)))
                await retire_expired_polls(db, bot, "group", datetime.fromisoformat("2026-11-15T20:22:00+00:00"))
                self.assertFalse(db.sessions.find_one({"_id": "past"})["is_poll_open"])
                self.assertTrue(db.sessions.find_one({"_id": "future"})["is_poll_open"])
                bot.stop_poll.assert_awaited_once_with(chat_id="group", message_id=712)

    async def test_other_telegram_errors_preserve_state_for_retry(self):
        import mongomock
        from telegram.error import BadRequest, TimedOut
        from services.poll_schedule import retire_expired_polls

        for error in (BadRequest("Chat not found"), TimedOut()):
            with self.subTest(error=str(error)):
                db = mongomock.MongoClient().poll_tests
                db.sessions.insert_one({"_id": "past", "date": datetime(2026, 11, 14),
                                        "is_poll_open": True, "telegram_poll_message_id": "712"})
                bot = SimpleNamespace(stop_poll=AsyncMock(side_effect=error))
                with self.assertRaises(type(error)):
                    await retire_expired_polls(db, bot, "group", datetime.fromisoformat("2026-11-15T20:22:00+00:00"))
                self.assertTrue(db.sessions.find_one({"_id": "past"})["is_poll_open"])
