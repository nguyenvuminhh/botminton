"""Describe affected records without exposing authentication collections."""

import json
from datetime import date, datetime

from bson import ObjectId
from fastapi import HTTPException


def impact(provider, name, values, subject):
    db = provider.db
    if name == "revoke_my_connections":
        return {
            "telegram_id": subject,
            "active_connections": db.mcp_grants.count_documents(
                {"subject": subject, "active": True}
            ),
        }
    target = None
    if name in {"delete_player", "set_admin_access"}:
        target = ("users", {"telegram_id": values["telegram_id"]})
    elif name in {"delete_period", "post_period_summary"}:
        target = (
            "periods",
            {
                "start_date": datetime.combine(
                    date.fromisoformat(values["start_date"]), datetime.min.time()
                )
            },
        )
    elif name == "delete_session":
        target = (
            "sessions",
            {
                "date": datetime.combine(
                    date.fromisoformat(values["date"]), datetime.min.time()
                )
            },
        )
    elif name == "delete_venue":
        target = ("venues", {"name": values["name"]})
    elif name == "delete_shuttlecock_batch":
        target = (
            "shuttlecock_batches",
            {
                "purchase_date": datetime.combine(
                    date.fromisoformat(values["purchase_date"]), datetime.min.time()
                )
            },
        )
    elif name == "remove_participant":
        target = ("session_participants", {"_id": ObjectId(values["participant_id"])})
    elif name == "remove_shuttlecock_use":
        target = ("period_shuttlecock_uses", {"_id": ObjectId(values["use_id"])})
    elif name == "delete_additional_cost":
        target = ("additional_costs", {"_id": ObjectId(values["cost_id"])})
    elif name == "remove_cost_participant":
        target = (
            "additional_cost_participants",
            {"_id": ObjectId(values["participant_id"])},
        )
    if not target:
        return {}
    collection, query = target
    record = db[collection].find_one(query)
    if not record:
        raise HTTPException(404, "The target record does not exist")
    # Share tokens are bearer capabilities, not needed in an operation preview.
    shown = {
        key: value
        for key, value in record.items()
        if key not in {"share_token", "share_snapshot"}
    }
    result = {"current_record": json.loads(json.dumps(shown, default=str))}
    references = {
        "users": [
            ("session_participants", "user"),
            ("period_moneys", "user"),
            ("additional_cost_participants", "user"),
        ],
        "periods": [
            ("sessions", "period"),
            ("period_moneys", "period"),
            ("period_shuttlecock_uses", "period"),
            ("additional_costs", "period"),
        ],
        "sessions": [("session_participants", "session")],
        "venues": [("sessions", "venue")],
        "additional_costs": [("additional_cost_participants", "additional_cost")],
    }
    result["dependent_record_counts"] = {
        other: db[other].count_documents({field: record["_id"]})
        for other, field in references.get(collection, [])
    }
    if name == "post_period_summary":
        result["publication"] = (
            "Send the summary to the configured Telegram group, with the existing public share link."
        )
    return result
