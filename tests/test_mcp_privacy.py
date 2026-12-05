"""Privacy boundary tests use an in-memory database and authenticated MCP calls."""

from unittest.mock import patch

from backend.routes import users as users_api
from schemas.period_moneys import PeriodMoneys
from schemas.session_participants import SessionParticipants
from schemas.users import Users
from tests import test_mcp as mcp_tests


class MCPPrivacyTests(mcp_tests.MCPHarness):
    make_database = mcp_tests.MCPDatabaseTests.make_database
    seed = mcp_tests.MCPDatabaseTests.seed

    def setUp(self):
        super().setUp()
        self.private, self.period, self.venue, self.session = self.seed()
        self.private.full_name = "Private Person"
        self.private.save()
        self.allowed = Users(
            telegram_id="444", telegram_user_name="visible", full_name="Visible Player"
        ).save()
        self.allowed_part = SessionParticipants(
            user=self.allowed, session=self.session
        ).save()
        self.private_part = SessionParticipants.objects(user=self.private).first()
        PeriodMoneys(user=self.private, period=self.period, amount=10).save()
        PeriodMoneys(user=self.allowed, period=self.period, amount=10).save()
        self.token = self.connect()["access_token"]

    def opt_out(self):
        self.db.users.update_one(
            {"_id": self.private.id}, {"$set": {"chatgpt_opt_out": True}}
        )

    def test_dashboard_flag_persists_and_remains_visible_to_admin(self):
        result = users_api.edit_user(
            "333", users_api.UpdateUserBody(chatgpt_opt_out=True), "111"
        )
        self.assertTrue(result["chatgpt_opt_out"])
        self.assertTrue(
            self.db.users.find_one({"telegram_id": "333"})["chatgpt_opt_out"]
        )
        self.assertTrue(users_api.get_user_by_id("333", "111")["chatgpt_opt_out"])
        result = users_api.edit_user(
            "333", users_api.UpdateUserBody(chatgpt_opt_out=False), "111"
        )
        self.assertFalse(result["chatgpt_opt_out"])

    def test_opted_out_players_attendance_and_payments_are_hidden(self):
        self.opt_out()
        for tool, args in [
            ("list_players", {}),
            ("list_participants", {"session_date": "2026-01-08"}),
            ("list_payments", {"period": "2026-01-01"}),
            ("get_payment_status", {"period": "2026-01-01"}),
        ]:
            with self.subTest(tool=tool):
                result = self.call(self.token, tool, args)
                self.assertFalse(result.get("isError", False), result)
                rendered = str(result)
                self.assertNotIn("333", rendered)
                self.assertNotIn("Private Person", rendered)
                self.assertIn("444", rendered)

    def test_direct_lookup_and_indirect_writes_are_blocked_before_side_effects(self):
        self.opt_out()
        cases = [
            ("get_player", {"telegram_id": "333"}),
            (
                "update_player",
                {
                    "telegram_id": "333",
                    "full_name": "Changed",
                    "request_id": "private-update",
                },
            ),
            (
                "mark_payment_paid",
                {
                    "period_start_date": "2026-01-01",
                    "user_telegram_id": "333",
                    "request_id": "private-payment",
                },
            ),
            (
                "update_participant",
                {
                    "participant_id": str(self.private_part.id),
                    "additional_participants": 5,
                    "request_id": "private-guests",
                },
            ),
        ]
        for name, args in cases:
            with self.subTest(name=name):
                response = self.call(self.token, name, args)
                self.assertTrue(response["isError"])
                self.assertIn("privacy", str(response).lower())
        self.assertFalse(
            self.db.period_moneys.find_one({"user": self.private.id})["has_paid"]
        )
        self.assertEqual(
            self.db.session_participants.find_one({"_id": self.private_part.id})[
                "additional_participants"
            ],
            0,
        )

    def test_reports_exports_finalization_and_previews_do_not_disclose_private_data(
        self,
    ):
        self.opt_out()
        for name, args in [
            ("get_period_report", {"period_start_date": "2026-01-01"}),
            ("get_period_matrix", {"start_date": "2026-01-01"}),
            ("export_period_report", {"period_start_date": "2026-01-01"}),
            (
                "preview_period_finalization",
                {
                    "start_date": "2026-01-01",
                    "end_date": "2026-01-10",
                    "new_period_start_date": "2026-01-11",
                },
            ),
            (
                "preview_change",
                {"tool_name": "delete_player", "arguments": {"telegram_id": "333"}},
            ),
            (
                "preview_change",
                {"tool_name": "delete_session", "arguments": {"date": "2026-01-08"}},
            ),
        ]:
            with self.subTest(name=name):
                result = self.call(self.token, name, args)
                self.assertTrue(result["isError"], result)
                self.assertNotIn("333", str(result))
                self.assertNotIn("Player", str(result))

    def test_old_cached_write_is_not_returned_after_opt_out(self):
        args = {
            "telegram_id": "333",
            "full_name": "Private New Name",
            "request_id": "before-opt-out",
        }
        before = self.call(self.token, "update_player", args)
        self.assertFalse(before.get("isError", False), before)
        self.opt_out()
        after = self.call(self.token, "update_player", args)
        self.assertTrue(after["isError"])
        self.assertNotIn("Private New Name", str(after))

    def test_old_finalization_preview_is_blocked_after_opt_out(self):
        preview = self.call(
            self.token,
            "preview_period_finalization",
            {
                "start_date": "2026-01-01",
                "end_date": "2026-01-10",
                "new_period_start_date": "2026-01-11",
            },
        )
        self.assertFalse(preview.get("isError", False), preview)
        token = preview["structuredContent"]["preview_token"]
        self.opt_out()
        result = self.call(
            self.token,
            "finalize_period",
            {"preview_token": token, "request_id": "old-finalization-preview"},
        )
        self.assertTrue(result["isError"])
        self.assertIn("privacy", str(result).lower())
        self.assertIsNone(self.db.periods.find_one({"_id": self.period.id})["end_date"])

    def test_audit_history_is_not_a_backdoor_after_opt_out(self):
        self.db.mcp_audit.insert_one(
            {
                "created_at": __import__("datetime").datetime.now(),
                "arguments": {"old_name": "Player", "telegram_id": "333"},
            }
        )
        self.opt_out()
        result = self.call(self.token, "list_audit_events")
        self.assertTrue(result["isError"])
        self.assertNotIn("333", str(result))
        self.assertNotIn("Player", str(result))

    def test_allowed_player_updates_still_work_and_privacy_cannot_be_changed_in_mcp(
        self,
    ):
        self.opt_out()
        result = self.call(
            self.token,
            "update_player",
            {
                "telegram_id": "444",
                "full_name": "Public New Name",
                "request_id": "allowed-update",
            },
        )
        self.assertFalse(result.get("isError", False), result)
        result = self.call(
            self.token,
            "update_player",
            {
                "telegram_id": "333",
                "chatgpt_opt_out": False,
                "request_id": "bypass-opt-out",
            },
        )
        self.assertTrue(result["isError"])
        self.assertTrue(
            self.db.users.find_one({"telegram_id": "333"})["chatgpt_opt_out"]
        )

    def test_opted_out_admin_connection_is_denied(self):
        Users(telegram_id="111", full_name="Administrator").save()
        self.db.users.update_one(
            {"telegram_id": "111"}, {"$set": {"chatgpt_opt_out": True}}
        )
        self.assertEqual(self.rpc("tools/list", access=self.token).status_code, 401)

    def test_list_players_filters_before_pagination(self):
        self.opt_out()
        result = self.call(self.token, "list_players", {"limit": 1, "offset": 0})
        self.assertFalse(result.get("isError", False), result)
        self.assertEqual(result["structuredContent"]["items"][0]["telegram_id"], "444")

    def test_uppercase_record_ids_cannot_bypass_privacy_for_updates_or_previews(self):
        from schemas.additional_cost_participants import AdditionalCostParticipants
        from schemas.additional_costs import AdditionalCosts

        cost = AdditionalCosts(
            period=self.period, name="Shared expense", total_amount=10
        ).save()
        person = AdditionalCostParticipants(
            additional_cost=cost, user=self.private, weight=1
        ).save()
        self.opt_out()
        result = self.call(
            self.token,
            "update_participant",
            {
                "participant_id": str(self.private_part.id).upper(),
                "additional_participants": 9,
                "request_id": "uppercase-private-update",
            },
        )
        self.assertTrue(result["isError"])
        self.assertEqual(
            self.db.session_participants.find_one({"_id": self.private_part.id})[
                "additional_participants"
            ],
            0,
        )
        for name, args in (
            (
                "remove_participant",
                {"participant_id": str(self.private_part.id).upper()},
            ),
            (
                "remove_cost_participant",
                {
                    "participant_id": str(person.id).upper(),
                    "cost_id": str(cost.id).upper(),
                    "start_date": "2026-01-01",
                },
            ),
        ):
            with self.subTest(name=name):
                response = self.call(
                    self.token, "preview_change", {"tool_name": name, "arguments": args}
                )
                self.assertTrue(response["isError"], response)

    def test_opt_out_during_cache_persistence_does_not_leak_response(self):
        real_update = self.db.mcp_operations.update_one

        def update_and_opt_out(query, update, **kwargs):
            result = real_update(query, update, **kwargs)
            if update.get("$set", {}).get("status") == "succeeded":
                self.opt_out()
            return result

        with patch.object(
            self.db.mcp_operations, "update_one", side_effect=update_and_opt_out
        ):
            response = self.call(
                self.token,
                "update_player",
                {
                    "telegram_id": "333",
                    "full_name": "Private In Flight",
                    "request_id": "inflight-opt-out",
                },
            )
        self.assertTrue(response["isError"], response)
        self.assertNotIn("Private In Flight", str(response))
        self.assertNotIn("333", str(response))

    def test_sessions_do_not_disclose_opted_out_attendance_counts(self):
        self.opt_out()
        response = self.call(self.token, "get_session", {"date": "2026-01-08"})
        self.assertFalse(response.get("isError", False), response)
        self.assertNotIn("people_count", response["structuredContent"])

    def test_deleting_opted_out_player_does_not_reveal_old_cached_identity(self):
        args = {
            "telegram_id": "333",
            "full_name": "Private Deleted Person",
            "request_id": "cached-before-deletion",
        }
        self.assertFalse(
            self.call(self.token, "update_player", args).get("isError", False)
        )
        users_api.edit_user(
            "333", users_api.UpdateUserBody(chatgpt_opt_out=True), "111"
        )
        users_api.remove_user("333", "111")
        response = self.call(self.token, "update_player", args)
        self.assertTrue(response["isError"], response)
        self.assertNotIn("Private Deleted Person", str(response))
        self.assertNotIn("333", str(response))
        from services.users import create_user

        recreated = create_user("333", "rejoined", "Rejoined Private Person")
        self.assertTrue(recreated.chatgpt_opt_out)
        self.assertTrue(
            self.call(self.token, "get_player", {"telegram_id": "333"})["isError"]
        )
        users_api.edit_user(
            "333", users_api.UpdateUserBody(chatgpt_opt_out=False), "111"
        )
        self.assertFalse(
            self.call(self.token, "get_player", {"telegram_id": "333"}).get(
                "isError", False
            )
        )
