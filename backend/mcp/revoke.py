"""Server-side emergency revocation: python -m backend.mcp.revoke TELEGRAM_ID."""

import argparse

from utils.database import db_manager

from .oauth import GroupOAuthProvider
from .settings import MCPSettings


def main():
    parser = argparse.ArgumentParser(
        description="Revoke all MCP grants for an admin; dashboard and Telegram remain available."
    )
    parser.add_argument("telegram_id")
    args = parser.parse_args()
    settings = MCPSettings.from_env()
    if settings is None:
        parser.error(
            "Set MCP_ENABLED=true and configure MCP before revoking connections"
        )
    try:
        db_manager.connect()
        count = GroupOAuthProvider(settings).revoke_subject(args.telegram_id)
        print(f"Revoked {count} MCP connection(s).")
    finally:
        db_manager.disconnect()


if __name__ == "__main__":
    main()
