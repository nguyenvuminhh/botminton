"""Offline OAuth/protocol/security tests. Never connects to the deployed DB/bot."""

import base64
import hashlib
import os
import re
import unittest
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

for name, value in {
    "BOT_TOKEN": "test-token",
    "MONGODB_URI": "mongodb://localhost:27017",
    "DATABASE_NAME": "botminton_test",
    "COMMON_GROUP_CHAT_ID": "test-chat",
    "ADMIN_USER_ID": "111",
    "JWT_SECRET": "test-secret",
    "MCP_ENABLED": "false",
}.items():
    os.environ.setdefault(name, value)

import mongomock
from fastapi.testclient import TestClient
from starlette.applications import Starlette

from backend.mcp.oauth import digest
from backend.mcp.server import MCPInterface
from backend.mcp.settings import ACCESS, READ, WRITE, MCPSettings
from backend.mcp.tools import ToolSpec

CALLBACK = "https://chatgpt.com/connector_platform_oauth_redirect"
ORIGIN = "https://botminton.example.com"


def matched(pattern, text):
    match = re.search(pattern, text)
    assert match is not None, "Expected value missing from response"
    return match[1]


class TelegramClient:
    sent: ClassVar[list] = []

    def __init__(self, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def post(self, url, json):
        self.sent.append(json)
        return SimpleNamespace(status_code=200)


class MCPHarness(unittest.TestCase):
    def make_database(self):
        return mongomock.MongoClient().botminton_test

    def setUp(self):
        self.db = self.make_database()
        self.settings = MCPSettings(
            ORIGIN, "private-chatgpt", "test-secret-" * 4, (CALLBACK,), ("111", "222")
        )
        self.interface = MCPInterface(self.settings, self.db)
        self.admin_patch = patch("backend.mcp.oauth.check_admin", return_value=True)
        self.admin_patch.start()
        self.addCleanup(self.admin_patch.stop)
        self.telegram_patch = patch(
            "backend.mcp.oauth.httpx.AsyncClient", TelegramClient
        )
        self.telegram_patch.start()
        self.addCleanup(self.telegram_patch.stop)
        TelegramClient.sent.clear()

        @asynccontextmanager
        async def lifespan(app):
            async with self.interface.lifespan():
                yield

        self.client = TestClient(
            Starlette(routes=self.interface.routes, lifespan=lifespan),
            base_url=ORIGIN,
            follow_redirects=False,
        )
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def begin(self, **overrides):
        self.verifier = "x" * 64
        params = {
            "client_id": self.settings.client_id,
            "redirect_uri": CALLBACK,
            "response_type": "code",
            "code_challenge_method": "S256",
            "code_challenge": base64.urlsafe_b64encode(
                hashlib.sha256(self.verifier.encode()).digest()
            )
            .decode()
            .rstrip("="),
            "scope": f"{READ} {WRITE} {ACCESS}",
            "state": "original-state",
            "resource": self.settings.resource,
        }
        params.update(overrides)
        return self.client.get("/authorize", params=params)

    def login_form(self):
        response = self.begin()
        self.assertEqual(response.status_code, 302)
        page = self.client.get(response.headers["location"])
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.headers["referrer-policy"], "same-origin")
        return {
            "transaction": parse_qs(urlsplit(response.headers["location"]).query)[
                "transaction"
            ][0],
            "csrf": matched(r'name="csrf" value="([^"]+)"', page.text),
        }

    def complete_login(self, subject="111"):
        form = self.login_form()
        result = self.client.post(
            "/mcp/login", data={**form, "action": "send", "telegram_id": subject}
        )
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(TelegramClient.sent[-1]["chat_id"], subject)
        otp = matched(r"code: (\d{6})", TelegramClient.sent[-1]["text"])
        response = self.client.post(
            "/mcp/login",
            data={**form, "action": "verify", "consent": "yes", "otp": otp},
        )
        self.assertEqual(response.status_code, 303, response.text)
        query = parse_qs(urlsplit(response.headers["location"]).query)
        self.assertEqual(query["state"], ["original-state"])
        self.assertEqual(query["iss"], [self.settings.issuer])
        self.assertEqual(urlsplit(response.headers["location"]).hostname, "chatgpt.com")
        return query["code"][0]

    def exchange(self, code, **overrides):
        data = {
            "grant_type": "authorization_code",
            "client_id": self.settings.client_id,
            "client_secret": self.settings.client_secret,
            "code": code,
            "code_verifier": self.verifier,
            "redirect_uri": CALLBACK,
            "resource": self.settings.resource,
        }
        data.update(overrides)
        return self.client.post("/token", data=data)

    def connect(self, subject="111"):
        response = self.exchange(self.complete_login(subject))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def rpc(self, method, params=None, access=None, headers=None):
        request_headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        if access:
            request_headers["Authorization"] = "Bearer " + access
        request_headers.update(headers or {})
        return self.client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
            headers=request_headers,
        )

    def call(self, access, name, arguments=None):
        response = self.rpc(
            "tools/call", {"name": name, "arguments": arguments or {}}, access
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["result"]


class MCPTests(MCPHarness):
    def test_discovery_and_no_public_registration(self):
        metadata = self.client.get("/.well-known/oauth-authorization-server").json()
        self.assertEqual(metadata["code_challenge_methods_supported"], ["S256"])
        self.assertTrue(metadata["authorization_response_iss_parameter_supported"])
        self.assertEqual(metadata["issuer"], self.settings.issuer)
        self.assertNotIn("registration_endpoint", metadata)
        self.assertEqual(self.client.post("/register", json={}).status_code, 404)
        resource = self.client.get("/.well-known/oauth-protected-resource/mcp").json()
        self.assertEqual(resource["resource"], self.settings.resource)
        self.assertEqual(resource["authorization_servers"], [metadata["issuer"]])
        self.assertEqual(
            self.client.get("/.well-known/oauth-protected-resource").json(), resource
        )
        response = self.rpc("tools/list")
        self.assertEqual(response.status_code, 401)
        self.assertIn("resource_metadata", response.headers["www-authenticate"])

    def test_full_oauth_protocol_and_tools(self):
        token = self.connect()
        response = self.rpc(
            "initialize",
            {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
            token["access_token"],
        )
        self.assertEqual(response.status_code, 200, response.text)
        definitions = self.rpc("tools/list", access=token["access_token"]).json()[
            "result"
        ]["tools"]
        names = {item["name"] for item in definitions}
        self.assertTrue(
            {
                "open_poll",
                "close_poll",
                "get_telegram_context",
                "get_payment_status",
                "record_shuttlecock_purchase",
            }.issubset(names)
        )
        self.assertTrue(
            {
                "finalize_period",
                "set_admin_access",
                "record_shuttlecock_use",
                "create_player",
            }.issubset(names)
        )
        for definition in definitions:
            self.assertIn("securitySchemes", definition["_meta"])
            self.assertFalse(
                definition["inputSchema"].get("additionalProperties", True)
            )
        result = self.call(token["access_token"], "get_my_access")
        self.assertFalse(result.get("isError", False), result)
        self.assertEqual(result["structuredContent"]["telegram_id"], "111")

    def test_callback_and_resource_are_restricted(self):
        response = self.begin(redirect_uri="https://attacker.example/callback")
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("location", response.headers)
        response = self.begin(resource="https://other.example/mcp")
        self.assertNotIn("/mcp/login", response.headers.get("location", ""))
        self.assertEqual(
            parse_qs(urlsplit(response.headers["location"]).query)["iss"],
            [self.settings.issuer],
        )
        response = self.begin(code_challenge="short")
        self.assertNotIn("/mcp/login", response.headers.get("location", ""))

    def test_code_verifier_secret_redirect_and_resource_validation(self):
        code = self.complete_login()
        for changes in (
            {"code_verifier": "wrong"},
            {"client_secret": "wrong"},
            {"redirect_uri": "https://attacker.example/callback"},
            {"resource": "https://other.example/mcp"},
        ):
            self.assertGreaterEqual(self.exchange(code, **changes).status_code, 400)
        self.assertEqual(self.exchange(code).status_code, 200)
        self.assertEqual(self.exchange(code).status_code, 400)
        self.assertIsNone(self.db.mcp_codes.find_one({"_id": digest(code)}))

    def test_credentials_are_hashed_and_dashboard_token_is_rejected(self):
        from jose import jwt

        from config import JWT_SECRET

        token = self.connect()
        records = str(list(self.db.mcp_tokens.find())) + str(
            list(self.db.mcp_grants.find())
        )
        self.assertNotIn(token["access_token"], records)
        self.assertNotIn(token["refresh_token"], records)
        legacy = jwt.encode(
            {"sub": "111", "exp": int(datetime.now(UTC).timestamp()) + 100},
            JWT_SECRET,
            algorithm="HS256",
        )
        self.assertEqual(self.rpc("tools/list", access=legacy).status_code, 401)

    def test_login_requires_browser_csrf_and_explicit_consent(self):
        form = self.login_form()
        rejected = self.client.post(
            "/mcp/login",
            data={**form, "action": "send", "telegram_id": "111"},
            headers={"Origin": "null"},
        )
        self.assertEqual(rejected.status_code, 403)
        self.assertEqual(
            self.client.post(
                "/mcp/login",
                data={**form, "csrf": "wrong", "action": "send", "telegram_id": "111"},
            ).status_code,
            403,
        )
        self.assertFalse(TelegramClient.sent)
        self.assertEqual(
            self.client.post(
                "/mcp/login",
                data={**form, "action": "send", "telegram_id": "111"},
                headers={"Origin": "https://attacker.example"},
            ).status_code,
            403,
        )
        self.client.post(
            "/mcp/login", data={**form, "action": "send", "telegram_id": "111"}
        )
        otp = matched(r"code: (\d{6})", TelegramClient.sent[-1]["text"])
        self.assertEqual(
            self.client.post(
                "/mcp/login", data={**form, "action": "verify", "otp": otp}
            ).status_code,
            400,
        )
        self.assertEqual(self.db.mcp_codes.count_documents({}), 0)

    def test_unlisted_admin_and_exhausted_otp_attempts(self):
        form = self.login_form()
        self.assertEqual(
            self.client.post(
                "/mcp/login", data={**form, "action": "send", "telegram_id": "999"}
            ).status_code,
            400,
        )
        self.assertFalse(TelegramClient.sent)
        self.client.post(
            "/mcp/login", data={**form, "action": "send", "telegram_id": "111"}
        )
        for _ in range(6):
            response = self.client.post(
                "/mcp/login",
                data={**form, "action": "verify", "consent": "yes", "otp": "wrong"},
            )
            self.assertEqual(response.status_code, 400)
        self.assertEqual(self.db.mcp_codes.count_documents({}), 0)

    def test_expiry_and_removed_admin_are_rejected(self):
        token = self.connect()
        with patch("backend.mcp.oauth.check_admin", return_value=False):
            self.assertEqual(
                self.rpc("tools/list", access=token["access_token"]).status_code, 401
            )
        self.db.mcp_tokens.update_one(
            {"_id": digest(token["access_token"])},
            {"$set": {"expires": datetime.now(UTC) - timedelta(seconds=1)}},
        )
        self.assertEqual(
            self.rpc("tools/list", access=token["access_token"]).status_code, 401
        )

    def test_refresh_rotation_and_replay_revokes_family(self):
        token = self.connect()
        data = {
            "grant_type": "refresh_token",
            "client_id": self.settings.client_id,
            "client_secret": self.settings.client_secret,
            "refresh_token": token["refresh_token"],
            "resource": self.settings.resource,
        }
        self.assertEqual(
            self.client.post(
                "/token", data={**data, "scope": "unrecognized"}
            ).status_code,
            400,
        )
        refreshed = self.client.post("/token", data=data)
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        fresh = refreshed.json()
        self.assertNotEqual(fresh["refresh_token"], token["refresh_token"])
        self.assertEqual(
            self.rpc("tools/list", access=token["access_token"]).status_code, 401
        )
        self.assertEqual(
            self.rpc("tools/list", access=fresh["access_token"]).status_code, 200
        )
        self.assertEqual(self.client.post("/token", data=data).status_code, 400)
        self.assertEqual(
            self.rpc("tools/list", access=fresh["access_token"]).status_code, 401
        )

    def test_revocation_invalidates_access_and_refresh(self):
        token = self.connect()
        result = self.client.post(
            "/revoke",
            data={
                "client_id": self.settings.client_id,
                "client_secret": self.settings.client_secret,
                "token": token["refresh_token"],
            },
        )
        self.assertEqual(result.status_code, 200)
        self.assertEqual(
            self.rpc("tools/list", access=token["access_token"]).status_code, 401
        )

    def test_basic_client_authentication_matches_advertised_metadata(self):
        code = self.complete_login()
        credentials = base64.b64encode(
            f"{self.settings.client_id}:{self.settings.client_secret}".encode()
        ).decode()
        headers = {"Authorization": "Basic " + credentials}
        data = {
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": self.verifier,
            "redirect_uri": CALLBACK,
            "resource": self.settings.resource,
        }
        mixed = self.client.post(
            "/token",
            data={**data, "client_secret": self.settings.client_secret},
            headers=headers,
        )
        self.assertEqual(mixed.status_code, 401)
        response = self.client.post("/token", data=data, headers=headers)
        self.assertEqual(response.status_code, 200, response.text)
        token = response.json()
        revoked = self.client.post(
            "/revoke", data={"token": token["access_token"]}, headers=headers
        )
        self.assertEqual(revoked.status_code, 200)
        self.assertEqual(
            self.rpc("tools/list", access=token["access_token"]).status_code, 401
        )

    def test_read_scope_cannot_write_or_escalate(self):
        token = self.connect()
        self.db.mcp_tokens.update_one(
            {"_id": digest(token["access_token"])}, {"$set": {"scopes": [READ]}}
        )
        result = self.call(
            token["access_token"],
            "create_player",
            {"telegram_id": "333", "full_name": "Player", "request_id": "create-333"},
        )
        self.assertTrue(result["isError"])
        self.assertEqual(self.db.mcp_operations.count_documents({}), 0)
        self.assertIn("mcp/www_authenticate", result["_meta"])
        token = self.connect("222")
        result = self.call(
            token["access_token"],
            "set_admin_access",
            {
                "telegram_id": "333",
                "is_admin": True,
                "request_id": "grant-333",
                "confirmation_token": "anything",
            },
        )
        self.assertTrue(result["isError"])

    def test_write_retries_and_argument_mismatch(self):
        calls = []

        def update(value: int):
            calls.append(value)
            return {"value": value}

        self.interface.tools.specs["test_write"] = ToolSpec(
            "test_write", update, "Test write", True
        )
        token = self.connect()["access_token"]
        args = {"value": 7, "request_id": "test-write-1"}
        first = self.call(token, "test_write", args)
        second = self.call(token, "test_write", args)
        self.assertEqual(first, second)
        self.assertEqual(calls, [7])
        self.assertTrue(self.call(token, "test_write", {**args, "value": 8})["isError"])
        self.assertEqual(self.db.mcp_audit.count_documents({"status": "succeeded"}), 1)

    def test_preview_is_bound_to_subject_arguments_and_single_use(self):
        calls = []

        def remove(value: int):
            calls.append(value)
            return {"removed": value}

        self.interface.tools.specs["test_delete"] = ToolSpec(
            "test_delete", remove, "Test delete", True, True
        )
        owner = self.connect()["access_token"]
        preview = self.call(
            owner,
            "preview_change",
            {"tool_name": "test_delete", "arguments": {"value": 7}},
        )["structuredContent"]
        args = {
            "value": 7,
            "request_id": "delete-value-7",
            "confirmation_token": preview["confirmation_token"],
        }
        other = self.connect("222")["access_token"]
        self.assertTrue(self.call(other, "test_delete", args)["isError"])
        self.assertTrue(
            self.call(owner, "test_delete", {**args, "value": 8})["isError"]
        )
        self.assertFalse(self.call(owner, "test_delete", args).get("isError", False))
        self.assertFalse(self.call(owner, "test_delete", args).get("isError", False))
        self.assertTrue(
            self.call(owner, "test_delete", {**args, "request_id": "another-delete"})[
                "isError"
            ]
        )
        self.assertEqual(calls, [7])

    def test_input_validation_and_transport_origin(self):
        token = self.connect()["access_token"]
        self.assertTrue(
            self.call(
                token,
                "create_session",
                {
                    "date": "bad",
                    "period_id": "2026-01-01",
                    "slots": -1,
                    "request_id": "session-123",
                },
            )["isError"]
        )
        self.assertTrue(
            self.call(token, "get_my_access", {"actor_telegram_id": "999"})["isError"]
        )
        self.assertEqual(
            self.rpc(
                "tools/list",
                access=token,
                headers={"Origin": "https://attacker.example"},
            ).status_code,
            403,
        )


class MCPDatabaseTests(MCPHarness):
    def test_poll_workflow_is_scoped_audited_and_retry_safe(self):
        from datetime import date

        from schemas.metadata import Metadata
        from schemas.sessions import Sessions
        from tests.test_telegram_workflows import RecordingBot

        _player, period, venue, _session = self.seed()
        Metadata(default_venue_id=venue.name).save()
        session = Sessions(
            date=date(2026, 10, 28), period=period, venue=venue, is_poll_open=True
        ).save()
        bot = RecordingBot()
        token = self.connect()["access_token"]
        args = {
            "session_date": "2026-10-28",
            "start_time": "13:00",
            "end_time": "15:00",
            "request_id": "publish-wednesday-poll",
        }
        with (
            patch("backend.mcp.telegram_workflows.Bot", return_value=bot),
            patch(
                "backend.mcp.telegram_workflows.now_utc",
                return_value=datetime(2026, 10, 26, 12, tzinfo=UTC),
            ),
        ):
            first = self.call(token, "open_poll", args)
            self.assertFalse(first.get("isError", False), first)
            self.assertEqual(self.call(token, "open_poll", args), first)
        self.assertEqual(len(bot.polls), 1)
        self.assertEqual(session.reload().telegram_poll_message_id, "42")
        self.assertEqual(
            self.db.mcp_audit.count_documents(
                {"tool": "open_poll", "status": "succeeded"}
            ),
            1,
        )
        self.db.mcp_tokens.update_one(
            {"_id": digest(token)}, {"$set": {"scopes": [READ]}}
        )
        self.assertTrue(
            self.call(
                token,
                "close_poll",
                {"session_date": "2026-10-28", "request_id": "close-read-only-poll"},
            )["isError"]
        )
        self.assertTrue(session.reload().is_poll_open)

    def make_database(self):
        import uuid

        from mongoengine import connect, disconnect, get_db

        disconnect()
        name = "botminton_mcp_test_" + uuid.uuid4().hex
        uri = os.environ.get("MCP_TEST_MONGODB_URI")
        if uri:
            # Only a disposable local replica set can be used by this test suite.
            self.assertEqual(urlsplit(uri).hostname, "127.0.0.1")
            connection = connect(name, host=uri, serverSelectionTimeoutMS=5000)
        else:
            connection = connect(
                name,
                host="mongodb://localhost",
                mongo_client_class=mongomock.MongoClient,
            )
        self.addCleanup(disconnect)
        self.addCleanup(connection.drop_database, name)
        return get_db()

    def seed(self):
        from datetime import date

        from schemas.periods import Periods
        from schemas.session_participants import SessionParticipants
        from schemas.sessions import Sessions
        from schemas.users import Users
        from schemas.venues import Venues

        player = Users(
            telegram_id="333", telegram_user_name="player", full_name="Player"
        ).save()
        period = Periods(
            start_date=date(2026, 1, 1), share_token="seed-period-one"
        ).save()
        venue = Venues(name="Court", location="Helsinki", price_per_slot=10).save()
        session = Sessions(
            date=date(2026, 1, 8), period=period, venue=venue, slots=2
        ).save()
        SessionParticipants(
            user=player, session=session, additional_participants=0
        ).save()
        return player, period, venue, session

    def test_real_services_for_players_sessions_attendance_and_reports(self):
        _player, _period, _venue, _session = self.seed()
        token = self.connect()["access_token"]
        result = self.call(
            token, "get_period_report", {"period_start_date": "2026-01-01"}
        )
        self.assertFalse(result.get("isError", False), result)
        self.assertEqual(result["structuredContent"]["total_period_money"], 20)
        created = self.call(
            token,
            "create_player",
            {
                "telegram_id": "444",
                "full_name": "New Player",
                "request_id": "create-player-444",
            },
        )
        self.assertFalse(created.get("isError", False), created)
        added = self.call(
            token,
            "add_participant",
            {
                "user_telegram_id": "444",
                "session_date": "2026-01-08",
                "additional_participants": 1,
                "request_id": "attendance-444",
            },
        )
        self.assertFalse(added.get("isError", False), added)
        listed = self.call(token, "list_participants", {"session_date": "2026-01-08"})
        self.assertEqual(len(listed["structuredContent"]["items"]), 2)
        updated = self.call(
            token,
            "update_session",
            {"date": "2026-01-08", "slots": 3, "request_id": "update-court-slots"},
        )
        self.assertFalse(updated.get("isError", False), updated)
        result = self.call(
            token, "get_period_report", {"period_start_date": "2026-01-01"}
        )
        self.assertEqual(result["structuredContent"]["total_period_money"], 30)

    def test_partial_period_update_preserves_end_date(self):
        from datetime import date

        _, period, _, _ = self.seed()
        period.end_date = date(2026, 1, 31)
        period.save()
        token = self.connect()["access_token"]
        result = self.call(
            token,
            "update_period",
            {
                "start_date": "2026-01-01",
                "total_money": 35,
                "request_id": "update-period-total",
            },
        )
        self.assertFalse(result.get("isError", False), result)
        self.assertEqual(result["structuredContent"]["end_date"], "2026-01-31")

    def test_nested_expenses_cannot_cross_periods(self):
        from datetime import date

        from schemas.additional_costs import AdditionalCosts
        from schemas.periods import Periods

        _, period, _, _ = self.seed()
        Periods(start_date=date(2026, 2, 1), share_token="seed-period-two").save()
        cost = AdditionalCosts(
            period=period, name="Other expense", total_amount=5
        ).save()
        token = self.connect()["access_token"]
        result = self.call(
            token,
            "update_additional_cost",
            {
                "start_date": "2026-02-01",
                "cost_id": str(cost.pk),
                "total_amount": 100,
                "request_id": "cross-period-cost",
            },
        )
        self.assertTrue(result["isError"])
        cost.reload()
        self.assertEqual(cost.total_amount, 5)

    def test_preview_finalization_does_not_change_periods_or_send_telegram(self):
        _, period, _, _ = self.seed()
        token = self.connect()["access_token"]
        result = self.call(
            token,
            "preview_period_finalization",
            {
                "start_date": "2026-01-01",
                "end_date": "2026-01-31",
                "new_period_start_date": "2026-02-01",
            },
        )
        self.assertFalse(result.get("isError", False), result)
        period.reload()
        self.assertIsNone(period.end_date)
        self.assertEqual(
            result["structuredContent"]["report"]["total_period_money"], 20
        )
        self.assertEqual(len(TelegramClient.sent), 1)  # Only connection OTP.

    @unittest.skipUnless(
        os.environ.get("MCP_TEST_MONGODB_URI"),
        "Requires a disposable local MongoDB replica set",
    )
    def test_atomic_finalization_and_retry_preserve_paid_status(self):
        from schemas.period_moneys import PeriodMoneys
        from schemas.periods import Periods

        player, period, _, _ = self.seed()
        PeriodMoneys(user=player, period=period, amount=10, has_paid=True).save()
        token = self.connect()["access_token"]
        preview = self.call(
            token,
            "preview_period_finalization",
            {
                "start_date": "2026-01-01",
                "end_date": "2026-01-31",
                "new_period_start_date": "2026-02-01",
            },
        )
        self.assertFalse(preview.get("isError", False), preview)
        args = {
            "preview_token": preview["structuredContent"]["preview_token"],
            "request_id": "finalize-january",
        }
        first = self.call(token, "finalize_period", args)
        self.assertFalse(first.get("isError", False), first)
        second = self.call(token, "finalize_period", args)
        self.assertEqual(first, second)
        third = self.call(
            token, "finalize_period", {**args, "request_id": "retry-finalize-january"}
        )
        self.assertEqual(first, third)
        period.reload()
        self.assertEqual(period.end_date.isoformat(), "2026-01-31")
        self.assertEqual(Periods.objects.count(), 2)
        payment = self.db.period_moneys.find_one(
            {"user": player.pk, "period": period.pk}
        )
        assert payment is not None
        self.assertEqual(payment["amount"], 20)
        self.assertTrue(payment["has_paid"])
        self.assertEqual(len(TelegramClient.sent), 1)

    @unittest.skipUnless(
        os.environ.get("MCP_TEST_MONGODB_URI"),
        "Requires a disposable local MongoDB replica set",
    )
    def test_changed_data_invalidates_finalization_preview(self):
        from schemas.periods import Periods

        _, period, _, session = self.seed()
        token = self.connect()["access_token"]
        preview = self.call(
            token,
            "preview_period_finalization",
            {
                "start_date": "2026-01-01",
                "end_date": "2026-01-31",
                "new_period_start_date": "2026-02-01",
            },
        )
        self.assertFalse(preview.get("isError", False), preview)
        session.slots = 5
        session.save()
        result = self.call(
            token,
            "finalize_period",
            {
                "preview_token": preview["structuredContent"]["preview_token"],
                "request_id": "changed-finalization",
            },
        )
        self.assertTrue(result["isError"])
        period.reload()
        self.assertIsNone(period.end_date)
        self.assertEqual(Periods.objects.count(), 1)
        self.assertEqual(self.db.period_moneys.count_documents({}), 0)

    @unittest.skipUnless(
        os.environ.get("MCP_TEST_MONGODB_URI"),
        "Requires a disposable local MongoDB replica set",
    )
    def test_finalization_rolls_back_if_new_period_creation_fails(self):
        from pymongo.collection import Collection

        _, period, _, _ = self.seed()
        token = self.connect()["access_token"]
        preview = self.call(
            token,
            "preview_period_finalization",
            {
                "start_date": "2026-01-01",
                "end_date": "2026-01-31",
                "new_period_start_date": "2026-02-01",
            },
        )
        self.assertFalse(preview.get("isError", False), preview)
        original_insert = Collection.insert_one

        def fail_next_period(collection, document, *args, **kwargs):
            if collection.name == "periods":
                raise ValueError("Simulated next-period failure")
            return original_insert(collection, document, *args, **kwargs)

        with patch.object(Collection, "insert_one", fail_next_period):
            result = self.call(
                token,
                "finalize_period",
                {
                    "preview_token": preview["structuredContent"]["preview_token"],
                    "request_id": "rollback-finalization",
                },
            )
        self.assertTrue(result["isError"])
        period.reload()
        self.assertIsNone(period.end_date)
        self.assertEqual(self.db.periods.count_documents({}), 1)
        self.assertEqual(self.db.period_moneys.count_documents({}), 0)

    def test_destructive_preview_shows_dependencies_and_rejects_stale_state(self):
        _, _, _, session = self.seed()
        token = self.connect()["access_token"]
        preview = self.call(
            token,
            "preview_change",
            {
                "tool_name": "delete_session",
                "arguments": {"date": "2026-01-08"},
            },
        )
        self.assertFalse(preview.get("isError", False), preview)
        details = preview["structuredContent"]
        self.assertEqual(
            details["impact"]["dependent_record_counts"]["session_participants"], 1
        )
        session.slots = 3
        session.save()
        result = self.call(
            token,
            "delete_session",
            {
                "date": "2026-01-08",
                "request_id": "delete-stale-session",
                "confirmation_token": details["confirmation_token"],
            },
        )
        self.assertTrue(result["isError"])
        self.assertEqual(self.db.sessions.count_documents({}), 1)


class MCPConfigurationTests(unittest.TestCase):
    def test_disabled_by_default_and_fails_closed(self):
        with patch.dict(os.environ, {"MCP_ENABLED": "false"}):
            self.assertIsNone(MCPSettings.from_env())
        with (
            patch.dict(
                os.environ,
                {"MCP_ENABLED": "true", "MCP_PUBLIC_URL": "http://insecure.example"},
            ),
            self.assertRaises(ValueError),
        ):
            MCPSettings.from_env()

    def test_existing_routes_remain_available(self):
        from backend.app import create_app

        with (
            patch.dict(os.environ, {"MCP_ENABLED": "false"}),
            patch("backend.app.os.path.isdir", return_value=False),
        ):
            app = create_app()
        client = TestClient(app)
        with patch("backend.auth.list_admin_login_options", return_value=[]):
            self.assertEqual(client.get("/api/auth/admins").status_code, 200)
        self.assertEqual(client.post("/mcp").status_code, 404)
        self.assertIsNone(app.state.mcp_interface)

    def test_enabled_interface_lifespan_preserves_existing_api(self):
        from mongoengine import connect, disconnect

        from backend.app import create_app

        disconnect()
        connect(
            "botminton_mcp_startup_test",
            host="mongodb://localhost",
            mongo_client_class=mongomock.MongoClient,
        )
        self.addCleanup(disconnect)
        env = {
            "MCP_ENABLED": "true",
            "MCP_PUBLIC_URL": ORIGIN,
            "MCP_CLIENT_ID": "private",
            "MCP_CLIENT_SECRET": "random-test-secret-" * 3,
            "MCP_REDIRECT_URIS": CALLBACK,
            "MCP_ALLOWED_ADMIN_IDS": "111",
        }
        with (
            patch.dict(os.environ, env),
            patch("backend.app.os.path.isdir", return_value=False),
        ):
            app = create_app()
        with (
            patch("backend.app.db_manager.connect"),
            patch("backend.app.db_manager.disconnect"),
            patch("backend.app.WEBHOOK_URL", None),
            TestClient(app, base_url=ORIGIN) as client,
        ):
            self.assertEqual(
                client.get("/.well-known/oauth-protected-resource/mcp").status_code, 200
            )
            self.assertEqual(client.post("/mcp").status_code, 401)
            with patch("backend.auth.list_admin_login_options", return_value=[]):
                self.assertEqual(client.get("/api/auth/admins").status_code, 200)

    def test_dashboard_fallback_and_assets_remain_available_with_mcp(self):
        import tempfile
        from pathlib import Path

        from backend.app import create_app

        env = {
            "MCP_ENABLED": "true",
            "MCP_PUBLIC_URL": ORIGIN,
            "MCP_CLIENT_ID": "private",
            "MCP_CLIENT_SECRET": "random-test-secret-" * 3,
            "MCP_REDIRECT_URIS": CALLBACK,
            "MCP_ALLOWED_ADMIN_IDS": "111",
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "backend").mkdir()
            (root / "frontend" / "dist" / "assets").mkdir(parents=True)
            (root / "frontend" / "dist" / "index.html").write_text("existing dashboard")
            (root / "frontend" / "dist" / "assets" / "test.js").write_text(
                "existing asset"
            )
            with (
                patch.dict(os.environ, env),
                patch("backend.app.__file__", str(root / "backend" / "app.py")),
            ):
                app = create_app()
            client = TestClient(app, base_url=ORIGIN)
            self.assertEqual(client.get("/periods").text, "existing dashboard")
            self.assertEqual(client.get("/assets/test.js").text, "existing asset")
            self.assertEqual(
                client.get("/.well-known/oauth-protected-resource/mcp").status_code, 200
            )


if __name__ == "__main__":
    unittest.main()
