"""SDK-backed OAuth with private client registration and Telegram OTP consent.

Opaque credentials are stored only as SHA-256 hashes. MongoDB atomic updates
prevent code reuse and competing refreshes across workers and restarts.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time
from collections.abc import Callable
from datetime import UTC, datetime
from functools import wraps
from html import escape
from types import CoroutineType
from typing import Any, ParamSpec, TypeVar
from urllib.parse import urlencode, urlsplit

import httpx
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from mongoengine import get_db
from pydantic import AnyUrl
from pymongo import ReturnDocument
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse

from config import BOT_TOKEN
from utils.user import check_admin

from .settings import ACCESS, READ, SCOPES, WRITE, MCPSettings

ACCESS_SECONDS = 900
REFRESH_SECONDS = 30 * 24 * 3600
LOGIN_SECONDS = 600
COOKIE = "__Host-botminton-mcp"
P = ParamSpec("P")
T = TypeVar("T")


def database_operation(
    function: Callable[P, T],
) -> Callable[P, CoroutineType[Any, Any, T]]:
    """Keep MongoDB I/O off the API/webhook event loop."""

    @wraps(function)
    async def wrapped(*args: P.args, **kwargs: P.kwargs) -> T:
        return await run_in_threadpool(function, *args, **kwargs)

    return wrapped


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def expiry(seconds: int) -> datetime:
    return datetime.fromtimestamp(time.time() + seconds, tz=UTC)


class GroupOAuthProvider:
    def __init__(self, settings: MCPSettings, database=None):
        self.settings = settings
        self._database = database

    @property
    def db(self):
        return self._database if self._database is not None else get_db()

    def initialize(self):
        for name in (
            "mcp_login",
            "mcp_codes",
            "mcp_tokens",
            "mcp_grants",
            "mcp_limits",
        ):
            self.db[name].create_index("expires", expireAfterSeconds=0)
        self.db.mcp_tokens.create_index("family")
        self.db.mcp_grants.create_index("subject")

    def permitted(self, subject: str | None) -> bool:
        return (
            bool(subject)
            and subject in self.settings.allowed_admin_ids
            and check_admin(subject)
            and self.db.chatgpt_privacy.find_one({"_id": subject}) is None
            and self.db.users.find_one(
                {"telegram_id": subject, "chatgpt_opt_out": True}
            )
            is None
        )

    def rate_limit(self, key: str, limit: int, window: int = 60):
        bucket = int(time.time()) // window
        record = self.db.mcp_limits.find_one_and_update(
            {"_id": digest(f"{key}:{bucket}")},
            {"$inc": {"count": 1}, "$setOnInsert": {"expires": expiry(window * 2)}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        if record["count"] > limit:
            raise ValueError("Too many attempts. Please try again later.")

    async def get_client(self, client_id: str):
        if client_id != self.settings.client_id:
            return None
        return OAuthClientInformationFull(
            client_id=client_id,
            client_secret=self.settings.client_secret,
            client_name="Your private ChatGPT connection",
            redirect_uris=[AnyUrl(uri) for uri in self.settings.redirect_uris],
            token_endpoint_auth_method="client_secret_post",
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            scope=" ".join(SCOPES),
        )

    async def register_client(self, client_info):
        raise RegistrationError(
            "invalid_client_metadata", "Public client registration is disabled"
        )

    @database_operation
    def authorize(self, client, params: AuthorizationParams):
        if params.resource != self.settings.resource:
            raise AuthorizeError(
                "invalid_request", "The resource must be this server's MCP URL"
            )
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", params.code_challenge):
            raise AuthorizeError(
                "invalid_request", "A valid S256 PKCE challenge is required"
            )
        if str(params.redirect_uri) not in self.settings.redirect_uris:
            raise AuthorizeError("invalid_request", "Callback URL is not registered")
        scopes = params.scopes or [READ]
        if READ not in scopes or not set(scopes).issubset(SCOPES):
            raise AuthorizeError(
                "invalid_scope", "Read access is required; unknown scopes are forbidden"
            )
        handle = secrets.token_urlsafe(32)
        self.db.mcp_login.insert_one(
            {
                "_id": digest(handle),
                "params": params.model_dump(mode="json"),
                "scopes": scopes,
                "client_id": client.client_id,
                "expires": expiry(LOGIN_SECONDS),
                "attempts": 0,
            }
        )
        return (
            self.settings.public_url
            + "/mcp/login?"
            + urlencode({"transaction": handle})
        )

    def _live(self, identifier: str):
        return {"_id": digest(identifier), "expires": {"$gt": datetime.now(UTC)}}

    @database_operation
    def load_authorization_code(self, client, authorization_code):
        row = self.db.mcp_codes.find_one(
            {**self._live(authorization_code), "client_id": client.client_id}
        )
        return (
            AuthorizationCode(code=authorization_code, **row["data"]) if row else None
        )

    @database_operation
    def exchange_authorization_code(self, client, authorization_code):
        row = self.db.mcp_codes.find_one_and_delete(
            {**self._live(authorization_code.code), "client_id": client.client_id}
        )
        if not row or not self.permitted(row["data"]["subject"]):
            raise TokenError("invalid_grant", "Code expired, used, or access revoked")
        return self._issue(
            row["data"]["subject"], client.client_id, row["data"]["scopes"]
        )

    def _issue(self, subject, client_id, scopes, family=None, previous_hash=None):
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        access_hash, refresh_hash = digest(access), digest(refresh)
        if family:
            updated = self.db.mcp_grants.update_one(
                {
                    "_id": family,
                    "active": True,
                    "refresh_hash": previous_hash,
                    "expires": {"$gt": datetime.now(UTC)},
                },
                {"$set": {"access_hash": access_hash, "refresh_hash": refresh_hash}},
            )
            if not updated.modified_count:
                self.db.mcp_grants.update_one(
                    {"_id": family}, {"$set": {"active": False}}
                )
                raise TokenError("invalid_grant", "Refresh token was already used")
            # Do not extend the original grant's absolute lifetime on rotation.
            grant_expiry = self.db.mcp_grants.find_one({"_id": family})["expires"]
        else:
            family = secrets.token_urlsafe(32)
            grant_expiry = expiry(REFRESH_SECONDS)
            self.db.mcp_grants.insert_one(
                {
                    "_id": family,
                    "subject": subject,
                    "client_id": client_id,
                    "active": True,
                    "access_hash": access_hash,
                    "refresh_hash": refresh_hash,
                    "expires": grant_expiry,
                }
            )
        shared = {
            "subject": subject,
            "client_id": client_id,
            "scopes": scopes,
            "resource": self.settings.resource,
            "issuer": self.settings.public_url,
            "family": family,
        }
        self.db.mcp_tokens.insert_many(
            [
                {
                    "_id": access_hash,
                    "kind": "access",
                    "expires": expiry(ACCESS_SECONDS),
                    **shared,
                },
                {
                    "_id": refresh_hash,
                    "kind": "refresh",
                    "expires": grant_expiry,
                    **shared,
                },
            ]
        )
        return OAuthToken(
            access_token=access,
            token_type="Bearer",
            expires_in=ACCESS_SECONDS,
            refresh_token=refresh,
            scope=" ".join(scopes),
        )

    def _token_row(self, token, kind):
        row = self.db.mcp_tokens.find_one(
            {
                **self._live(token),
                "kind": kind,
                "issuer": self.settings.public_url,
                "resource": self.settings.resource,
                "client_id": self.settings.client_id,
            }
        )
        if not row or not self.permitted(row["subject"]):
            return None
        grant = self.db.mcp_grants.find_one(
            {
                "_id": row["family"],
                "active": True,
                "expires": {"$gt": datetime.now(UTC)},
            }
        )
        if not grant:
            return None
        if grant[f"{kind}_hash"] != digest(token):
            if kind == "refresh":
                self.db.mcp_grants.update_one(
                    {"_id": row["family"]}, {"$set": {"active": False}}
                )
            return None
        return row

    @database_operation
    def load_access_token(self, token):
        row = self._token_row(token, "access")
        if not row:
            return None
        return AccessToken(
            token=token,
            client_id=row["client_id"],
            scopes=row["scopes"],
            subject=row["subject"],
            resource=row["resource"],
            expires_at=int(row["expires"].replace(tzinfo=UTC).timestamp()),
        )

    @database_operation
    def load_refresh_token(self, client, refresh_token):
        # A different client cannot revoke a grant by presenting its refresh token.
        row = self.db.mcp_tokens.find_one(
            {"_id": digest(refresh_token), "client_id": client.client_id}
        )
        if not row:
            return None
        row = self._token_row(refresh_token, "refresh")
        if not row:
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=row["client_id"],
            scopes=row["scopes"],
            subject=row["subject"],
            resource=row["resource"],
            expires_at=int(row["expires"].replace(tzinfo=UTC).timestamp()),
        )

    @database_operation
    def exchange_refresh_token(self, client, refresh_token, scopes):
        if READ not in scopes:
            raise TokenError("invalid_scope", "Read access is required")
        row = self._token_row(refresh_token.token, "refresh")
        if (
            not row
            or row["client_id"] != client.client_id
            or not set(scopes).issubset(row["scopes"])
        ):
            raise TokenError("invalid_grant", "Refresh denied")
        return self._issue(
            row["subject"],
            client.client_id,
            scopes,
            row["family"],
            digest(refresh_token.token),
        )

    @database_operation
    def revoke_token(self, token):
        row = self.db.mcp_tokens.find_one({"_id": digest(token.token)})
        if row:
            self.db.mcp_grants.update_one(
                {"_id": row["family"]}, {"$set": {"active": False}}
            )

    def revoke_subject(self, subject: str) -> int:
        return self.db.mcp_grants.update_many(
            {"subject": subject, "active": True}, {"$set": {"active": False}}
        ).modified_count

    def _page(self, handle, csrf, row, message="", status=200):
        callback_origins = " ".join(
            dict.fromkeys(
                f"{urlsplit(uri).scheme}://{urlsplit(uri).netloc}"
                for uri in self.settings.redirect_uris
            )
        )
        scopes = row["scopes"]
        permissions = ["Read group records"]
        if WRITE in scopes:
            permissions.append("Manage sessions, attendance, costs and payments")
        if ACCESS in scopes:
            permissions.append("Manage administrator access (super admin only)")
        hidden = f'<input type="hidden" name="transaction" value="{escape(handle, quote=True)}"><input type="hidden" name="csrf" value="{escape(csrf, quote=True)}">'
        if row.get("subject"):
            fields = f'<p>Code sent to your Telegram account {escape(row["subject"])}.</p><label>Login code <input name="otp" inputmode="numeric" pattern="[0-9]{{6}}" maxlength="6" required autocomplete="one-time-code"></label><p><label><input type="checkbox" name="consent" value="yes" required> Allow this ChatGPT connection the permissions above</label></p><button name="action" value="verify">Connect ChatGPT</button>'
        else:
            fields = '<label>Your Telegram user ID <input name="telegram_id" required maxlength="32" inputmode="numeric"></label><button name="action" value="send">Send login code</button>'
        response = HTMLResponse(
            f'<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>Connect Botminton</title><body><main><h1>Connect Botminton to ChatGPT</h1><p>Authorize your private connection.</p><ul>{"".join(f"<li>{escape(p)}</li>" for p in permissions)}</ul><p>{escape(message)}</p><form method="post" action="/mcp/login">{hidden}{fields}</form></main></body></html>',
            status_code=status,
            headers={
                "Cache-Control": "no-store",
                # no-referrer makes native browser form POSTs send Origin: null.
                # same-origin preserves the origin check and keeps the login URL
                # out of cross-origin referrals.
                "Referrer-Policy": "same-origin",
                # Chromium applies form-action to the POST's redirect, too.
                # Allow the registered client origin, including its internal
                # redirect chain. OAuth still checks the exact callback URL.
                "Content-Security-Policy": "default-src 'none'; form-action 'self' "
                + callback_origins
                + "; frame-ancestors 'none'; base-uri 'none'",
                "X-Content-Type-Options": "nosniff",
            },
        )
        return response

    async def login(self, request: Request):
        form = (
            await request.form() if request.method == "POST" else request.query_params
        )
        handle = str(form.get("transaction", ""))
        row = self.db.mcp_login.find_one(self._live(handle))
        if not row:
            return HTMLResponse(
                "Connection expired. Start again from ChatGPT.", status_code=400
            )
        csrf = request.cookies.get(COOKIE, "")
        if request.method == "GET":
            if row.get("browser_hash"):
                if not csrf or not hmac.compare_digest(
                    row["browser_hash"], digest(csrf)
                ):
                    return HTMLResponse(
                        "Open the connection in the original browser.", status_code=403
                    )
            else:
                csrf = secrets.token_urlsafe(32)
                bound = self.db.mcp_login.update_one(
                    {**self._live(handle), "browser_hash": {"$exists": False}},
                    {"$set": {"browser_hash": digest(csrf)}},
                )
                if not bound.modified_count:
                    return HTMLResponse("Start again from ChatGPT.", status_code=400)
            response = self._page(handle, csrf, row)
            response.set_cookie(
                COOKIE,
                csrf,
                secure=True,
                httponly=True,
                samesite="lax",
                max_age=LOGIN_SECONDS,
                path="/",
            )
            return response
        if (
            not csrf
            or not hmac.compare_digest(str(form.get("csrf", "")), csrf)
            or not hmac.compare_digest(row.get("browser_hash", ""), digest(csrf))
        ):
            return HTMLResponse("Invalid browser session.", status_code=403)
        if request.headers.get("origin") not in (None, self.settings.public_url):
            return HTMLResponse("Invalid origin.", status_code=403)
        try:
            ip = request.client.host if request.client else "unknown"
            self.rate_limit(f"login:{ip}", 10)
            if form.get("action") == "send" and not row.get("subject"):
                subject = str(form.get("telegram_id", "")).strip()
                self.rate_limit(f"otp:{subject}", 3, 300)
                if not self.permitted(subject):
                    raise ValueError("This account cannot connect to Botminton.")
                otp = f"{secrets.randbelow(1_000_000):06d}"
                # OTP cannot be verified until delivery succeeds.
                async with httpx.AsyncClient(timeout=10) as client:
                    result = await client.post(
                        f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                        json={
                            "chat_id": subject,
                            "text": f"Your Botminton ChatGPT connection code: {otp}\nExpires in 5 minutes. Only enter it on your Botminton connection page.",
                        },
                    )
                if result.status_code != 200:
                    raise ValueError("Could not deliver the code. Start again later.")
                self.db.mcp_login.update_one(
                    self._live(handle),
                    {
                        "$set": {
                            "subject": subject,
                            "otp_hash": digest(handle + ":" + otp),
                            "otp_expires": expiry(300),
                        }
                    },
                )
                row["subject"] = subject
                return self._page(handle, csrf, row)
            if form.get("action") != "verify" or form.get("consent") != "yes":
                raise ValueError("Explicit consent is required.")
            row = self.db.mcp_login.find_one_and_update(
                {
                    **self._live(handle),
                    "attempts": {"$lt": 5},
                    "otp_expires": {"$gt": datetime.now(UTC)},
                },
                {"$inc": {"attempts": 1}},
                return_document=ReturnDocument.AFTER,
            )
            if not row:
                return HTMLResponse(
                    "Code expired or attempts exhausted. Start again from ChatGPT.",
                    status_code=400,
                )
            if not hmac.compare_digest(
                row["otp_hash"], digest(handle + ":" + str(form.get("otp", "")))
            ) or not self.permitted(row["subject"]):
                raise ValueError("Invalid code or account access.")
            consumed = self.db.mcp_login.find_one_and_delete(
                {**self._live(handle), "otp_hash": row["otp_hash"]}
            )
            if not consumed:
                raise ValueError("Connection already completed.")
            code = secrets.token_urlsafe(32)
            params = AuthorizationParams.model_validate(row["params"])
            data = AuthorizationCode(
                code=code,
                client_id=row["client_id"],
                scopes=row["scopes"],
                subject=row["subject"],
                expires_at=time.time() + 60,
                code_challenge=params.code_challenge,
                redirect_uri=params.redirect_uri,
                redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                resource=params.resource,
            ).model_dump(mode="json", exclude={"code"})
            self.db.mcp_codes.insert_one(
                {
                    "_id": digest(code),
                    "client_id": row["client_id"],
                    "data": data,
                    "expires": expiry(60),
                }
            )
            response = RedirectResponse(
                construct_redirect_uri(
                    str(params.redirect_uri),
                    code=code,
                    state=params.state,
                    iss=self.settings.issuer,
                ),
                status_code=303,
                headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
            )
            response.delete_cookie(
                COOKIE, secure=True, httponly=True, samesite="lax", path="/"
            )
            return response
        except (ValueError, httpx.HTTPError) as error:
            return self._page(
                handle,
                csrf,
                row,
                str(error)
                if isinstance(error, ValueError)
                else "Could not deliver the code.",
                status=400,
            )
