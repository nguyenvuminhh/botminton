"""Enforce dashboard-managed opt-outs at the MCP boundary, including cached data.

The Telegram bot and authenticated dashboard use the ordinary services. Only MCP
has this boundary; ChatGPT cannot change the privacy flag through any tool.
"""

import re
from datetime import date, datetime

from bson import ObjectId
from fastapi import HTTPException

PRIVACY_MESSAGE = "This action is unavailable through ChatGPT because of player privacy settings. Use the admin dashboard."
DROP = object()

# Explicit classification means future tools must be reviewed before exposing data
# in a group with privacy opt-outs.
APPROVED_TOOLS = {
    "list_players",
    "get_player",
    "create_player",
    "update_player",
    "delete_player",
    "set_admin_access",
    "list_periods",
    "get_current_period",
    "get_period",
    "get_period_matrix",
    "create_period",
    "update_period",
    "delete_period",
    "post_period_summary",
    "list_sessions",
    "get_current_session",
    "get_open_session",
    "get_session",
    "create_session",
    "update_session",
    "delete_session",
    "list_participants",
    "add_participant",
    "update_participant",
    "remove_participant",
    "list_payments",
    "get_period_report",
    "upsert_payment",
    "mark_payment_paid",
    "mark_payment_unpaid",
    "list_venues",
    "get_venue",
    "create_venue",
    "update_venue",
    "delete_venue",
    "get_settings",
    "update_settings",
    "list_shuttlecock_batches",
    "create_shuttlecock_batch",
    "delete_shuttlecock_batch",
    "list_shuttlecock_uses",
    "record_shuttlecock_use",
    "remove_shuttlecock_use",
    "list_additional_costs",
    "create_additional_cost",
    "update_additional_cost",
    "delete_additional_cost",
    "list_cost_participants",
    "set_cost_participant",
    "remove_cost_participant",
    "preview_change",
    "get_my_access",
    "revoke_my_connections",
    "list_audit_events",
    "preview_period_finalization",
    "finalize_period",
    "list_unpaid_payments",
    "export_period_report",
    "open_poll",
    "close_poll",
    "get_telegram_context",
    "get_payment_status",
    "record_shuttlecock_purchase",
}
GROUP_TOOLS = {
    "get_period_matrix",
    "get_period_report",
    "export_period_report",
    "preview_period_finalization",
    "finalize_period",
    "post_period_summary",
    "delete_period",
    "update_period",
    "delete_session",
    "delete_venue",
    "list_additional_costs",
    "create_additional_cost",
    "update_additional_cost",
    "delete_additional_cost",
}


def canonical_identifier(value):
    text = str(value)
    return text.lower() if ObjectId.is_valid(text) else text


class MCPPrivacy:
    def __init__(self, db):
        self.db = db
        self.users = list(db.users.find({"chatgpt_opt_out": True}))
        for record in db.chatgpt_privacy.find({}):
            for user_id in record.get("user_ids", []):
                self.users.append(
                    {"_id": ObjectId(user_id), "telegram_id": record["_id"]}
                )

        self.user_ids = {u["_id"] for u in self.users}
        self.identifiers = {str(u["_id"]) for u in self.users} | {
            str(u["telegram_id"]) for u in self.users
        }
        if not self.users:
            self.aliases = set()
            self.related = self.payments = self.cost_people = []
            self.session_ids = self.period_ids = self.venue_ids = set()
            return
        self.aliases = {
            str(u[field]).lstrip("@")
            for u in self.users
            for field in ("full_name", "telegram_user_name")
            if u.get(field)
        }
        self.related = list(
            db.session_participants.find({"user": {"$in": list(self.user_ids)}})
        )
        self.payments = list(
            db.period_moneys.find({"user": {"$in": list(self.user_ids)}})
        )
        self.cost_people = list(
            db.additional_cost_participants.find({"user": {"$in": list(self.user_ids)}})
        )
        self.identifiers |= {
            str(row["_id"]) for row in self.related + self.payments + self.cost_people
        }
        self.session_ids = {row["session"] for row in self.related}
        sessions = list(db.sessions.find({"_id": {"$in": list(self.session_ids)}}))
        costs = list(
            db.additional_costs.find(
                {"_id": {"$in": [row["additional_cost"] for row in self.cost_people]}}
            )
        )
        self.period_ids = {row["period"] for row in sessions + self.payments + costs}
        self.venue_ids = {row["venue"] for row in sessions if row.get("venue")}

    def deny(self):
        raise HTTPException(403, PRIVACY_MESSAGE)

    def private_reference(self, value):
        if isinstance(value, dict):
            return any(self.private_reference(v) for v in value.values())
        if isinstance(value, (list, tuple)):
            return any(self.private_reference(v) for v in value)
        return (
            isinstance(value, (str, ObjectId))
            and canonical_identifier(value) in self.identifiers
        )

    def check(self, name, values):
        if not self.users:
            return
        if name not in APPROVED_TOOLS or name == "list_audit_events":
            self.deny()
        if self.private_reference(values):
            self.deny()
        if name == "preview_change":
            self.check(values.get("tool_name", ""), values.get("arguments", {}))
            return
        if name not in GROUP_TOOLS:
            return
        if name == "finalize_period":
            from .oauth import digest

            preview = self.db.mcp_finalizations.find_one(
                {"_id": digest(values.get("preview_token", ""))}
            )
            if preview:
                if self.private_reference(preview.get("report", {})):
                    self.deny()
                values = {"start_date": preview["start_date"]}
        if name == "delete_session":
            session = self.db.sessions.find_one(
                {
                    "date": datetime.combine(
                        date.fromisoformat(values["date"]), datetime.min.time()
                    )
                }
            )
            if session and session["_id"] in self.session_ids:
                self.deny()
        elif name == "delete_venue":
            venue = self.db.venues.find_one({"name": values["name"]})
            if venue and venue["_id"] in self.venue_ids:
                self.deny()
        else:
            start = values.get("start_date") or values.get("period_start_date")
            if start:
                period = self.db.periods.find_one(
                    {
                        "start_date": datetime.combine(
                            date.fromisoformat(start), datetime.min.time()
                        )
                    }
                )
                if period and (
                    period["_id"] in self.period_ids
                    or self.private_reference(period.get("share_snapshot", {}))
                ):
                    self.deny()

    def _clean(self, value):
        if isinstance(value, dict):
            # Drop complete personal records, not just their names or IDs.
            if any(
                canonical_identifier(value.get(key, "")) in self.identifiers
                for key in (
                    "id",
                    "_id",
                    "telegram_id",
                    "user_telegram_id",
                    "person_id",
                    "user",
                )
            ):
                return DROP
            clean = {}
            private_session = canonical_identifier(value.get("id", "")) in {
                str(sid) for sid in self.session_ids
            }
            for key, child in value.items():
                if private_session and key == "people_count":
                    continue
                if canonical_identifier(key) in self.identifiers:
                    continue
                item = self._clean(child)
                if item is not DROP:
                    clean[key] = item
            return clean
        if isinstance(value, list):
            return [item for child in value if (item := self._clean(child)) is not DROP]
        if isinstance(value, str):
            if canonical_identifier(value) in self.identifiers:
                return DROP
            for alias in sorted(self.aliases, key=len, reverse=True):
                value = re.sub(
                    r"(?<!\w)@?" + re.escape(alias) + r"(?!\w)",
                    "[private]",
                    value,
                    flags=re.IGNORECASE,
                )
            for identifier in sorted(self.identifiers, key=len, reverse=True):
                value = re.sub(
                    r"(?<!\w)" + re.escape(identifier) + r"(?!\w)", "[private]", value
                )
            return value
        return value

    def sanitize(self, name, values, payload):
        self.check(name, values)
        if not self.users:
            return payload
        cleaned = self._clean(payload)
        if cleaned is DROP:
            self.deny()
        return cleaned


def check_privacy(db, name, values):
    MCPPrivacy(db).check(name, values)


def sanitize_private_result(db, name, values, payload):
    return MCPPrivacy(db).sanitize(name, values, payload)


def sanitize_private_error(db, payload):
    privacy = MCPPrivacy(db)
    return privacy._clean(payload) if privacy.users else payload
