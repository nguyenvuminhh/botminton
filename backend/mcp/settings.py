import os
from dataclasses import dataclass
from urllib.parse import urlsplit

from config import ADMIN_USER_ID

READ = "botminton:read"
WRITE = "botminton:write"
ACCESS = "botminton:access"
SCOPES = [READ, WRITE, ACCESS]


@dataclass(frozen=True)
class MCPSettings:
    public_url: str
    client_id: str
    client_secret: str
    redirect_uris: tuple[str, ...]
    allowed_admin_ids: tuple[str, ...]

    @property
    def resource(self) -> str:
        return self.public_url + "/mcp"

    @property
    def issuer(self) -> str:
        from pydantic import AnyHttpUrl

        return str(AnyHttpUrl(self.public_url))

    @classmethod
    def from_env(cls):
        if os.environ.get("MCP_ENABLED", "false").lower() != "true":
            return None
        settings = cls(
            public_url=os.environ.get("MCP_PUBLIC_URL", "").rstrip("/"),
            client_id=os.environ.get("MCP_CLIENT_ID", ""),
            client_secret=os.environ.get("MCP_CLIENT_SECRET", ""),
            redirect_uris=tuple(
                x.strip()
                for x in os.environ.get("MCP_REDIRECT_URIS", "").split(",")
                if x.strip()
            ),
            allowed_admin_ids=tuple(
                x.strip()
                for x in (
                    os.environ.get("MCP_ALLOWED_ADMIN_IDS") or str(ADMIN_USER_ID)
                ).split(",")
                if x.strip()
            ),
        )
        settings.validate()
        return settings

    def validate(self):
        origin = urlsplit(self.public_url)
        if (
            origin.scheme != "https"
            or not origin.hostname
            or origin.path
            or origin.query
            or origin.fragment
            or origin.username
            or origin.password
        ):
            raise ValueError(
                "MCP_PUBLIC_URL must be an HTTPS origin, e.g. https://botminton.example.com"
            )
        if not self.client_id or len(self.client_secret) < 32:
            raise ValueError(
                "MCP requires a client ID and a random client secret of at least 32 characters"
            )
        if not self.allowed_admin_ids or not self.redirect_uris:
            raise ValueError(
                "MCP requires explicit admin IDs and exact ChatGPT callback URLs"
            )
        for uri in self.redirect_uris:
            parsed = urlsplit(uri)
            if (
                parsed.scheme != "https"
                or parsed.hostname != "chatgpt.com"
                or parsed.username
                or parsed.password
                or parsed.port
                or parsed.fragment
                or parsed.query
                or not parsed.path.startswith("/connector")
                and not parsed.path.startswith("/oauth/")
            ):
                raise ValueError(
                    "MCP_REDIRECT_URIS must contain exact HTTPS ChatGPT OAuth callback URLs"
                )
