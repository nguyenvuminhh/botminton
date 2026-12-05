import base64
import binascii
from contextlib import asynccontextmanager
from urllib.parse import unquote, urlencode, urlsplit

from mcp.server.auth.middleware.auth_context import AuthContextMiddleware
from mcp.server.auth.middleware.bearer_auth import (
    BearerAuthBackend,
    RequireAuthMiddleware,
)
from mcp.server.auth.provider import ProviderTokenVerifier, construct_redirect_uri
from mcp.server.auth.routes import (
    build_metadata,
    build_resource_metadata_url,
    cors_middleware,
    create_auth_routes,
    create_protected_resource_routes,
)
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import (
    RequestBodyLimitMiddleware,
    TransportSecuritySettings,
)
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .oauth import GroupOAuthProvider
from .settings import READ, SCOPES
from .telegram_workflows import register_telegram_workflows
from .tools import ToolRegistry
from .workflows import register_workflows


class MCPTransport:
    def __init__(self, manager):
        self.manager = manager

    async def __call__(self, scope, receive, send):
        await self.manager.handle_request(scope, receive, send)


class PrivateOAuthBoundary:
    """Resource validation missing from the SDK's token exchange handler.

    Validate before dispatch, then replay the bounded body for the SDK. This also
    rate-limits public OAuth endpoints using shared MongoDB counters.
    """

    def __init__(self, app, provider):
        self.app, self.provider = app, provider

    async def __call__(self, scope, receive, send):
        if (
            scope["type"] != "http"
            or scope["path"] not in {"/authorize", "/token", "/revoke"}
            or scope["method"] == "OPTIONS"
        ):
            return await self.app(scope, receive, send)
        request = Request(scope, receive)
        try:
            await run_in_threadpool(
                self.provider.rate_limit,
                f"oauth:{scope['path']}:{request.client.host if request.client else 'unknown'}",
                60,
            )
        except ValueError:
            return await JSONResponse(
                {"error": "temporarily_unavailable"},
                status_code=429,
                headers={"Retry-After": "60", "Cache-Control": "no-store"},
            )(scope, receive, send)
        body = await request.body()
        # The SDK provider stores one auth method per client. Discovery advertises
        # both Basic and POST, so normalize a valid Basic request to its supported
        # POST representation before the SDK performs constant-time secret checks.
        authorization = request.headers.get("authorization", "")
        if scope["path"] in {"/token", "/revoke"} and authorization.startswith(
            "Basic "
        ):
            form = await request.form()
            try:
                client_id, secret = (
                    base64.b64decode(authorization[6:], validate=True)
                    .decode()
                    .split(":", 1)
                )
                client_id, secret = unquote(client_id), unquote(secret)
                if "client_secret" in form or form.get("client_id") not in (
                    None,
                    client_id,
                ):
                    raise ValueError("Conflicting client credentials")
            except (ValueError, UnicodeError, binascii.Error):
                return await JSONResponse(
                    {"error": "invalid_client"},
                    status_code=401,
                    headers={"Cache-Control": "no-store"},
                )(scope, receive, send)
            body = urlencode(
                {**dict(form), "client_id": client_id, "client_secret": secret}
            ).encode()
        if scope["path"] == "/token":
            form = await request.form()
            if form.get("resource") != self.provider.settings.resource:
                return await JSONResponse(
                    {
                        "error": "invalid_target",
                        "error_description": "resource must match this MCP server",
                    },
                    status_code=400,
                    headers={"Cache-Control": "no-store"},
                )(scope, receive, send)
        delivered = False

        async def replay():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        async def issuer_response(message):
            if (
                scope["path"] == "/authorize"
                and message["type"] == "http.response.start"
            ):
                headers = []
                for key, value in message.get("headers", []):
                    if key.lower() == b"location":
                        location = value.decode("latin-1")
                        base = (
                            urlsplit(location)._replace(query="", fragment="").geturl()
                        )
                        if base in self.provider.settings.redirect_uris:
                            value = construct_redirect_uri(
                                location, iss=self.provider.settings.issuer
                            ).encode("latin-1")
                    headers.append((key, value))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, replay, issuer_response)


class MCPInterface:
    def __init__(self, settings, database=None):
        self.provider = GroupOAuthProvider(settings, database)
        self.tools = ToolRegistry(self.provider)
        register_workflows(self.tools)
        register_telegram_workflows(self.tools)
        server = Server(
            "Botminton",
            version="1.0.0",
            instructions="Manage your existing badminton group. Use ISO dates and exact IDs. Read current state before changing records. Present preview_change or preview_period_finalization results to the user before destructive changes. request_id identifies one intended write and must be reused on retries. Use open_poll to publish a real Telegram poll and close_poll to stop it; changing a registration flag alone does not send or stop a poll. post_period_summary saves payment records and publishes the summary. Read get_settings for defaults; preserve them unless asked to change the recurring schedule. Attendance, guest counts, venues, schedules, payments, purchases and period finalization are available through the named tools. Player privacy opt-outs are enforced server-side. Do not bypass a privacy error or infer hidden player data; privacy settings can only be changed in the admin dashboard.",
        )

        @server.list_tools()
        async def list_tools():
            return [spec.definition() for spec in self.tools.specs.values()]

        @server.call_tool()
        async def call_tool(name, arguments):
            return await self.tools.call(name, arguments)

        host = urlsplit(settings.public_url).netloc
        self.manager = StreamableHTTPSessionManager(
            server,
            json_response=True,
            stateless=True,
            security_settings=TransportSecuritySettings(
                enable_dns_rebinding_protection=True,
                allowed_hosts=[host],
                allowed_origins=[settings.public_url],
            ),
        )
        metadata_url = build_resource_metadata_url(AnyHttpUrl(settings.resource))
        routes = create_auth_routes(
            self.provider,
            AnyHttpUrl(settings.public_url),
            client_registration_options=ClientRegistrationOptions(
                enabled=False, valid_scopes=SCOPES, default_scopes=[READ]
            ),
            revocation_options=RevocationOptions(enabled=True),
        )

        async def authorization_metadata(request):
            document = build_metadata(
                AnyHttpUrl(settings.public_url),
                None,
                ClientRegistrationOptions(
                    enabled=False, valid_scopes=SCOPES, default_scopes=[READ]
                ),
                RevocationOptions(enabled=True),
            ).model_dump(mode="json", exclude_none=True)
            document["authorization_response_iss_parameter_supported"] = True
            return JSONResponse(document)

        routes = [
            route
            for route in routes
            if route.path != "/.well-known/oauth-authorization-server"
        ]
        routes.insert(
            0,
            Route(
                "/.well-known/oauth-authorization-server",
                cors_middleware(authorization_metadata, ["GET", "OPTIONS"]),
                methods=["GET", "OPTIONS"],
            ),
        )
        routes += create_protected_resource_routes(
            AnyHttpUrl(settings.resource),
            [AnyHttpUrl(settings.public_url)],
            scopes_supported=SCOPES,
            resource_name="Botminton private group management",
        )
        resource_route = next(
            route
            for route in routes
            if route.path == "/.well-known/oauth-protected-resource/mcp"
        )
        routes.append(
            Route(
                "/.well-known/oauth-protected-resource",
                resource_route.app,
                methods=["GET", "OPTIONS"],
            )
        )
        routes += [
            Route("/mcp/login", self.provider.login, methods=["GET", "POST"]),
            Route(
                "/mcp",
                RequireAuthMiddleware(MCPTransport(self.manager), [READ], metadata_url),
                methods=["GET", "POST", "DELETE"],
            ),
        ]
        inner = Starlette(
            routes=routes,
            middleware=[
                Middleware(
                    AuthenticationMiddleware,
                    backend=BearerAuthBackend(
                        ProviderTokenVerifier(self.provider),
                        resource_server_url=AnyHttpUrl(settings.resource),
                    ),
                ),
                Middleware(AuthContextMiddleware),
            ],
        )
        self.app = RequestBodyLimitMiddleware(
            PrivateOAuthBoundary(inner, self.provider), 128 * 1024
        )
        # Delegate only these exact paths, leaving every existing API/UI route intact.
        self.routes = [
            Route(route.path, self.app, methods=route.methods) for route in routes
        ]

    @asynccontextmanager
    async def lifespan(self):
        await run_in_threadpool(self.provider.initialize)
        await run_in_threadpool(self.tools.initialize)
        async with self.manager.run():
            yield
