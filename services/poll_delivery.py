"""One persistent publication guard shared by Telegram and MCP.

Never expire this guard automatically: a timed-out send may have succeeded.
Inspect Telegram and the saved session before resolving an uncertain delivery.
"""

from datetime import UTC, datetime


def claim_poll_delivery(database, session_date: str, question: str):
    database.mcp_telegram_delivery.insert_one(
        {
            "_id": "open_poll",
            "session_date": session_date,
            "question": question,
            "created_at": datetime.now(UTC),
        }
    )


def release_poll_delivery(database):
    database.mcp_telegram_delivery.delete_one({"_id": "open_poll"})
