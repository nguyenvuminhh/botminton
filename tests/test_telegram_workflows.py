"""Offline tests for ChatGPT workflows; Telegram is a recording transport."""

import os
import unittest
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("BOT_TOKEN", "123:test")
os.environ.setdefault("ADMIN_USER_ID", "111")
os.environ.setdefault("COMMON_GROUP_CHAT_ID", "-100123")

import mongomock
from fastapi import HTTPException
from mongoengine import connect, disconnect, get_db

from backend.mcp import telegram_workflows as workflows
from schemas.metadata import Metadata
from schemas.period_moneys import PeriodMoneys
from schemas.period_shuttlecock_uses import PeriodShuttlecockUses
from schemas.periods import Periods
from schemas.session_participants import SessionParticipants
from schemas.sessions import Sessions
from schemas.users import Users
from schemas.venues import Venues


class RecordingBot:
    def __init__(self):
        self.polls = []
        self.stopped = []
        self.messages = []
        self.fail_send = False
        self.fail_stop = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def send_poll(self, **payload):
        self.polls.append(payload)
        if self.fail_send:
            raise TimeoutError("uncertain delivery")
        return SimpleNamespace(message_id=42, poll=SimpleNamespace(id="poll-42"))

    async def stop_poll(self, **payload):
        if self.fail_stop:
            raise TimeoutError("uncertain stop")
        self.stopped.append(payload)

    async def send_message(self, **payload):
        self.messages.append(payload)
        return SimpleNamespace(message_id=43)


class TelegramWorkflowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        disconnect()
        connect(
            "parity_tests",
            host="mongodb://localhost",
            mongo_client_class=mongomock.MongoClient,
        )
        self.addCleanup(disconnect)
        self.period = Periods(start_date=date(2026, 10, 1)).save()
        self.venue = Venues(
            name="UniSport", location="UniSport", price_per_slot=12.5
        ).save()
        Metadata(default_venue_id="UniSport", default_day_of_the_week_index=2).save()
        self.session = Sessions(
            date=date(2026, 10, 28),
            period=self.period,
            venue=self.venue,
            slots=2,
            is_poll_open=True,
        ).save()
        self.user = Users(
            telegram_id="111", telegram_user_name="tester", full_name="Test"
        ).save()
        SessionParticipants(user=self.user, session=self.session).save()
        registry = SimpleNamespace(
            provider=SimpleNamespace(db=get_db()),
            identity=lambda *args: SimpleNamespace(subject="111"),
        )
        self.workflow = workflows.TelegramWorkflow(registry)
        self.bot = RecordingBot()
        self.bot_patch = patch.object(workflows, "Bot", return_value=self.bot)
        self.bot_patch.start()
        self.addCleanup(self.bot_patch.stop)
        self.clock_patch = patch.object(
            workflows, "now_utc", return_value=datetime(2026, 10, 26, 12, tzinfo=UTC)
        )
        self.clock_patch.start()
        self.addCleanup(self.clock_patch.stop)

    async def test_open_poll_publishes_existing_registration_and_preserves_attendance(
        self,
    ):
        result = await self.workflow.open_poll(
            "2026-10-28", "13:00", "15:00", "UniSport"
        )
        self.session.reload()
        self.assertEqual(len(self.bot.polls), 1)
        self.assertEqual(
            self.bot.polls[0]["question"].splitlines()[0], "T4 28/10 13:00 - 15:00 @ UniSport"
        )
        self.assertFalse(self.bot.polls[0]["is_anonymous"])
        self.assertEqual(self.session.telegram_poll_message_id, "42")
        self.assertEqual(self.session.telegram_poll_id, "poll-42")
        self.assertTrue(result["group_posted"])
        self.assertEqual(SessionParticipants.objects.count(), 1)
        self.assertEqual(self.session.slots, 2)
        self.assertEqual(Metadata.get().default_start_time, "15:00")
        self.assertLessEqual(
            self.bot.polls[0]["close_date"], datetime(2026, 10, 28, 11, tzinfo=UTC)
        )
        again = await self.workflow.open_poll(
            "2026-10-28", "13:00", "15:00", "UniSport"
        )
        self.assertTrue(again["already_published"])
        self.assertEqual(len(self.bot.polls), 1)

    async def test_sunday_defaults_ignore_old_settings_and_retire_yesterdays_poll(self):
        self.session.update(date=date(2026, 11, 14), telegram_poll_message_id="41",
                            telegram_poll_id="old-poll")
        with patch.object(workflows, "now_utc", return_value=datetime(2026, 11, 15, 12, tzinfo=UTC)):
            result = await self.workflow.open_poll()
        self.assertEqual(result["session_date"], "2026-11-21")
        self.assertIn("15:00 - 17:00 @ UniSport", result["question"])
        self.assertEqual(datetime.fromisoformat(result["close_at"]),
                         datetime.fromisoformat("2026-11-19T23:59:00+02:00"))
        self.assertIn("23:59 19/11/2026", result["question"])
        self.assertFalse(self.session.reload().is_poll_open)
        self.assertEqual(len(self.bot.stopped), 1)
        self.assertEqual(SessionParticipants.objects.count(), 1)
        self.assertEqual(Metadata.get().default_day_of_the_week_index, 2)

    async def test_telegram_command_recovers_past_poll_on_sunday(self):
        from commands import poll

        self.session.update(date=date(2026, 11, 14), telegram_poll_message_id="41",
                            telegram_poll_id="old-poll")
        update = SimpleNamespace(effective_chat=SimpleNamespace(id=111),
                                 effective_user=SimpleNamespace(id=111))
        with patch.object(poll, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 11, 15, 12, tzinfo=UTC)
            await poll.open_poll.__wrapped__(update, SimpleNamespace(bot=self.bot))
        self.assertFalse(self.session.reload().is_poll_open)
        new_session = Sessions.objects.get(date=date(2026, 11, 21))
        self.assertTrue(new_session.is_poll_open)
        self.assertEqual(new_session.telegram_poll_id, "poll-42")
        self.assertIn("15:00 - 17:00 @ Unisport", self.bot.polls[0]["question"])
        self.assertIn("23:59 19/11/2026", self.bot.messages[0]["text"])

    async def test_expired_deadline_recovered_without_telegram_update(self):
        self.session.update(telegram_poll_message_id="41", telegram_poll_id="old-poll")
        # Write raw to model a closure update missed by the server.
        get_db().sessions.update_one({"_id": self.session.id}, {"$set": {
            "poll_close_at": datetime(2026, 10, 25, 12, tzinfo=UTC)}})
        result = await self.workflow.open_poll("2026-10-31")
        self.assertTrue(result["group_posted"])
        self.assertFalse(self.session.reload().is_poll_open)

    async def test_one_call_overrides_date_times_venue_and_deadline(self):
        other = Venues(name="Other", location="Other court", price_per_slot=10).save()
        self.session.update(is_poll_open=False)
        result = await self.workflow.open_poll(
            session_date="2026-11-01", start_time="10:00", end_time="12:00",
            venue_id=other.name, close_at="2026-10-30T18:30:00+02:00")
        self.assertIn("10:00 - 12:00 @ Other court", result["question"])
        self.assertIn("18:30 30/10/2026", result["question"])
        self.assertEqual(Sessions.objects.get(date=date(2026, 11, 1)).venue, other)

    async def test_defaults_work_without_preferences(self):
        Metadata.drop_collection()
        self.session.update(is_poll_open=False)
        result = await self.workflow.open_poll()
        self.assertEqual(result["session_date"], "2026-10-31")
        self.assertIn("15:00 - 17:00 @ UniSport", result["question"])
        self.assertEqual(Sessions.objects.get(date=date(2026, 10, 31)).venue, self.venue)

    async def test_failed_legacy_stop_keeps_old_poll_open_and_does_not_publish(self):
        self.session.update(date=date(2026, 10, 24), telegram_poll_message_id="41")
        self.bot.fail_stop = True
        with self.assertRaises((HTTPException, TimeoutError)):
            await self.workflow.open_poll()
        self.assertTrue(self.session.reload().is_poll_open)
        self.assertEqual(self.bot.polls, [])
        self.assertIsNone(get_db().mcp_telegram_delivery.find_one())

    async def test_uncertain_send_blocks_duplicate_with_new_request(self):
        self.bot.fail_send = True
        with self.assertRaises(HTTPException):
            await self.workflow.open_poll("2026-10-28", "13:00", "15:00")
        self.bot.fail_send = False
        with self.assertRaises(HTTPException):
            await self.workflow.open_poll("2026-10-28", "13:00", "15:00")
        self.assertEqual(len(self.bot.polls), 1)

    async def test_invalid_times_and_missing_venue_do_not_send(self):
        for args in [
            ("2026-10-28", "15:00", "13:00", None, None),
            ("2026-10-28", "13:00", "15:00", None, "missing"),
            ("2026-10-25", "13:00", "15:00", None, None),
        ]:
            with (
                self.subTest(args=args),
                self.assertRaises((ValueError, HTTPException)),
            ):
                await self.workflow.open_poll(*args)
        self.assertEqual(self.bot.polls, [])

    async def test_conflicting_open_session_does_not_publish(self):
        Sessions(date=date(2026, 10, 29), period=self.period, is_poll_open=True).save()
        with self.assertRaises(HTTPException):
            await self.workflow.open_poll("2026-10-28", "13:00", "15:00")
        self.assertEqual(self.bot.polls, [])

    async def test_stop_failure_keeps_registration_open(self):
        await self.workflow.open_poll("2026-10-28", "13:00", "15:00")
        self.bot.fail_stop = True
        with self.assertRaises(HTTPException):
            await self.workflow.close_poll("2026-10-28")
        self.assertTrue(self.session.reload().is_poll_open)
        self.bot.fail_stop = False
        result = await self.workflow.close_poll("2026-10-28")
        self.assertFalse(self.session.reload().is_poll_open)
        self.assertTrue(result["telegram_poll_stopped"])
        self.assertEqual(self.bot.stopped[0]["message_id"], 42)

    async def test_close_stops_telegram_even_if_registration_flag_was_cleared(self):
        await self.workflow.open_poll("2026-10-28", "13:00", "15:00")
        self.session.reload().update(is_poll_open=False)
        result = await self.workflow.close_poll("2026-10-28")
        self.assertTrue(result["telegram_poll_stopped"])
        self.assertEqual(len(self.bot.stopped), 1)

    async def test_telegram_command_honors_uncertain_mcp_publication_guard(self):
        from commands import poll

        self.bot.fail_send = True
        with self.assertRaises(HTTPException):
            await self.workflow.open_poll("2026-10-28", "13:00", "15:00")
        self.bot.fail_send = False
        update = SimpleNamespace(
            effective_chat=SimpleNamespace(id=111),
            effective_user=SimpleNamespace(id=111),
        )
        with (
            patch.object(poll, "get_open_session", return_value=None),
            patch.object(poll, "create_session", return_value=self.session),
            patch.object(poll, "get_next_day", return_value=date(2026, 10, 28)),
        ):
            await poll.open_poll.__wrapped__(update, SimpleNamespace(bot=self.bot))
        self.assertEqual(len(self.bot.polls), 1)

    async def test_shuttlecock_purchase_consumes_into_current_period(self):
        result = self.workflow.record_shuttlecock_purchase([11.4, 12.0], "2026-10-26")
        use = PeriodShuttlecockUses.objects.get()
        self.assertEqual(use.tubes_used, 2)
        self.assertAlmostEqual(use.batch.total_price, 23.4)
        self.assertEqual(result["period_start_date"], "2026-10-01")
        with self.assertRaises(ValueError):
            self.workflow.record_shuttlecock_purchase([-1.0], "2026-10-26")

    async def test_summary_persists_owed_amounts_and_posts_to_group(self):
        self.period.share_snapshot = {"old": True}
        self.period.save()
        result = await self.workflow.post_period_summary("2026-10-01")
        self.assertTrue(result["group_posted"])
        self.assertEqual(PeriodMoneys.objects.get().amount, 25)
        self.assertNotIn("old", self.period.reload().share_snapshot)
        self.assertGreaterEqual(len(self.bot.messages), 1)

    async def test_payment_status_defaults_to_latest_closed_period(self):
        self.period.end_date = date(2026, 10, 25)
        self.period.save()
        PeriodMoneys(
            period=self.period, user=self.user, amount=25, has_paid=False
        ).save()
        result = self.workflow.get_payment_status()
        self.assertEqual(result["period_start_date"], "2026-10-01")
        self.assertEqual(result["payments"][0]["user_telegram_id"], "111")
        self.assertEqual(result["payments"][0]["amount"], 25)

    async def test_every_telegram_command_has_discoverable_equivalent(self):
        from backend.mcp.server import MCPInterface
        from backend.mcp.settings import MCPSettings
        from constants import Commands

        interface = MCPInterface(
            MCPSettings(
                "https://example.com",
                "client",
                "secret" * 8,
                ("https://chatgpt.com/connector_platform_oauth_redirect",),
                ("111",),
            ),
            get_db(),
        )
        self.assertEqual(set(workflows.TELEGRAM_WORKFLOW_TOOLS), set(Commands))
        for command, names in workflows.TELEGRAM_WORKFLOW_TOOLS.items():
            self.assertTrue(set(names) <= set(interface.tools.specs), str(command))
        for name in ("open_poll", "close_poll", "post_period_summary"):
            self.assertTrue(
                interface.tools.specs[name].definition().annotations.openWorldHint
            )
