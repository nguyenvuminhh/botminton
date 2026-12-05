"""Preview and transactional period finalization for MCP only.

The existing dashboard/bot finalization behavior is preserved. MongoDB Atlas
transactions commit accounting records and both periods together; standalone
MongoDB installations fail before any writes instead of partially finalizing.
"""

import json
import secrets
from datetime import UTC, date, datetime

from bson import ObjectId, json_util
from fastapi import HTTPException
from pymongo import ReadPreference
from pymongo.read_concern import ReadConcern
from pymongo.write_concern import WriteConcern

from backend.routes import payments
from services.calculations import calculate_period_report
from services.period_matrix import build_period_matrix
from services.periods import get_period

from .oauth import digest, expiry
from .settings import WRITE
from .tools import ToolSpec

# Include every calculation dependency. A group is small; a complete snapshot
# also detects concurrent edits through the old dashboard or Telegram interface.
SOURCES = (
    "periods",
    "sessions",
    "session_participants",
    "users",
    "venues",
    "additional_costs",
    "additional_cost_participants",
    "shuttlecock_batches",
    "period_shuttlecock_uses",
    "period_moneys",
    "metadata",
)


def source_fingerprint(db, session=None):
    snapshot = {
        name: list(db[name].find({}, session=session).sort("_id", 1))
        for name in SOURCES
    }
    return digest(json_util.dumps(snapshot, sort_keys=True))


def mongo_date(value):
    return datetime.combine(date.fromisoformat(value), datetime.min.time())


class PeriodWorkflow:
    def __init__(self, registry):
        self.registry = registry
        self.provider = registry.provider

    def preview_period_finalization(
        self, start_date: str, end_date: str, new_period_start_date: str
    ):
        actor = self.registry.identity(WRITE)
        if not start_date <= end_date < new_period_start_date:
            raise ValueError(
                "Dates must satisfy start_date <= end_date < new_period_start_date"
            )
        period = get_period(start_date)
        if not period or period.end_date:
            raise HTTPException(409, "An open period is required")
        if get_period(new_period_start_date):
            raise HTTPException(409, "The next period already exists")
        fingerprint = source_fingerprint(self.provider.db)
        report = calculate_period_report(start_date)
        if not report:
            raise HTTPException(400, "Could not calculate report")
        report.period_end_date = date.fromisoformat(end_date)
        period.end_date = date.fromisoformat(end_date)
        matrix = build_period_matrix(period, report=report)
        # Do not persist the temporary end_date used to render the preview.
        if fingerprint != source_fingerprint(self.provider.db):
            raise HTTPException(
                409, "Group data changed during calculation; preview again"
            )
        handle = secrets.token_urlsafe(32)
        self.provider.db.mcp_finalizations.insert_one(
            {
                "_id": digest(handle),
                "subject": actor.subject,
                "status": "preview",
                "start_date": start_date,
                "end_date": end_date,
                "new_period_start_date": new_period_start_date,
                "period_id": period.pk,
                "fingerprint": fingerprint,
                "report": report.model_dump(mode="json"),
                "matrix": matrix,
                "expires": expiry(600),
            }
        )
        return {
            "preview_token": handle,
            "expires_in": 600,
            "report": report.model_dump(mode="json"),
            "new_period_start_date": new_period_start_date,
            "telegram_message_will_be_sent": False,
        }

    def finalize_period(self, preview_token: str):
        actor = self.registry.identity(WRITE)
        db = self.provider.db
        query = {
            "_id": digest(preview_token),
            "subject": actor.subject,
            "expires": {"$gt": datetime.now(UTC)},
        }
        preview = db.mcp_finalizations.find_one(query)
        if not preview:
            raise HTTPException(
                400, "Finalization preview expired or belongs to another account"
            )
        if preview["status"] == "succeeded":
            return preview["result"]

        def commit(session):
            row = db.mcp_finalizations.find_one(query, session=session)
            if not row:
                raise HTTPException(400, "Finalization preview expired")
            if row["status"] == "succeeded":
                return row["result"]
            if row["fingerprint"] != source_fingerprint(db, session):
                raise HTTPException(
                    409, "Group data changed since preview; preview again"
                )
            existing = db.periods.find_one(
                {"start_date": mongo_date(row["new_period_start_date"])},
                session=session,
            )
            if existing:
                raise HTTPException(409, "Next period already exists")
            for entry in row["report"]["personal_period_money"]:
                user = db.users.find_one(
                    {"telegram_id": entry["person_id"]}, session=session
                )
                if not user:
                    raise HTTPException(409, "A report player no longer exists")
                if (
                    db.period_moneys.count_documents(
                        {"period": row["period_id"], "user": user["_id"]},
                        session=session,
                    )
                    > 1
                ):
                    raise HTTPException(
                        409,
                        "Duplicate payment records must be resolved before finalization",
                    )
                db.period_moneys.update_one(
                    {"period": row["period_id"], "user": user["_id"]},
                    {
                        "$set": {"amount": entry["period_money"]},
                        "$setOnInsert": {"has_paid": False},
                    },
                    upsert=True,
                    session=session,
                )
            closed = db.periods.update_one(
                {"_id": row["period_id"], "end_date": None},
                {
                    "$set": {
                        "end_date": mongo_date(row["end_date"]),
                        "share_snapshot": row["matrix"],
                    }
                },
                session=session,
            )
            if not closed.modified_count:
                raise HTTPException(409, "Period is no longer open")
            new_id = ObjectId()
            db.periods.insert_one(
                {
                    "_id": new_id,
                    "start_date": mongo_date(row["new_period_start_date"]),
                    "end_date": None,
                    "total_money": None,
                    "share_token": secrets.token_urlsafe(24),
                },
                session=session,
            )
            result = {
                "closed_period_start_date": row["start_date"],
                "closed_period_end_date": row["end_date"],
                "new_period_start_date": row["new_period_start_date"],
                "new_period_id": str(new_id),
                "entries_upserted": len(row["report"]["personal_period_money"]),
                "group_posted": False,
            }
            db.mcp_finalizations.update_one(
                query,
                {"$set": {"status": "succeeded", "result": result}},
                session=session,
            )
            return result

        with db.client.start_session() as session:
            return session.with_transaction(
                commit,
                read_concern=ReadConcern("snapshot"),
                write_concern=WriteConcern("majority"),
                read_preference=ReadPreference.PRIMARY,
            )

    def list_unpaid_payments(self, period: str):
        return [
            payment
            for payment in payments.get_payments(
                period, self.registry.identity().subject
            )
            if not payment["has_paid"]
        ]

    def export_period_report(self, period_start_date: str):
        report = payments.get_report(
            period_start_date, self.registry.identity().subject
        )
        return {
            "filename": f"botminton-{period_start_date}.json",
            "mime_type": "application/json",
            "contents": json.dumps(report, indent=2, default=str),
        }


def register_workflows(registry):
    workflow = PeriodWorkflow(registry)
    specs = [
        ToolSpec(
            "preview_period_finalization",
            workflow.preview_period_finalization,
            "Calculate and preview closing an open period and starting another. Show the report and dates to the user before calling finalize_period. No Telegram message is sent.",
            scope=WRITE,
        ),
        ToolSpec(
            "finalize_period",
            workflow.finalize_period,
            "Apply an unchanged, authorized preview atomically. Requires MongoDB replica-set transactions. Repeating the same preview returns its result; no Telegram message is sent.",
            True,
        ),
        ToolSpec(
            "list_unpaid_payments",
            workflow.list_unpaid_payments,
            "List existing unpaid payment records for an ISO period start date.",
        ),
        ToolSpec(
            "export_period_report",
            workflow.export_period_report,
            "Export the calculated period report as JSON content.",
        ),
    ]
    for spec in specs:
        registry.specs[spec.name] = spec
