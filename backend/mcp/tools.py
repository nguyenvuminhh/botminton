"""Named tools reuse the dashboard's handlers, with MCP scopes and validation.

Dependencies are supplied from the verified OAuth subject, never from tool input.
"""

import inspect
import json
import logging
import math
import secrets
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, cast, get_type_hints

from fastapi import HTTPException
from fastapi.params import Depends
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.types import CallToolResult, TextContent, Tool, ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, ValidationError, create_model
from starlette.concurrency import run_in_threadpool

from backend.routes import (
    metadata,
    participants,
    payments,
    periods,
    sessions,
    shuttlecocks,
    users,
    venues,
)
from schemas.additional_cost_participants import AdditionalCostParticipants
from schemas.additional_costs import AdditionalCosts
from schemas.period_shuttlecock_uses import PeriodShuttlecockUses
from schemas.users import Users
from services.periods import list_all_periods
from services.users import create_user, get_user
from utils.user import check_admin, check_super_admin

from .oauth import digest, expiry
from .privacy import check_privacy, sanitize_private_error, sanitize_private_result
from .settings import ACCESS, READ, WRITE

logger = logging.getLogger(__name__)


def list_players(limit: int = 100, offset: int = 0, query: str | None = None):
    if query:
        # Search strings are escaped by MongoEngine's icontains operator.
        from mongoengine import Q

        rows = (
            Users.objects(chatgpt_opt_out__ne=True)
            .filter(
                Q(full_name__icontains=query)
                | Q(telegram_user_name__icontains=query)
                | Q(telegram_id=query)
            )
            .skip(offset)
            .limit(limit)
        )
    else:
        rows = Users.objects(chatgpt_opt_out__ne=True).skip(offset).limit(limit)
    return [users.serialize(u) for u in rows]


def create_player(
    telegram_id: str, full_name: str, telegram_user_name: str | None = None
):
    if get_user(telegram_id):
        raise HTTPException(409, "Player already exists")
    user = create_user(telegram_id, telegram_user_name, full_name)
    if not user:
        raise HTTPException(400, "Could not create player")
    return users.serialize(user)


def update_player(
    telegram_id: str,
    full_name: str | None = None,
    telegram_user_name: str | None = None,
):
    changes = {
        k: v
        for k, v in {
            "full_name": full_name,
            "telegram_user_name": telegram_user_name,
        }.items()
        if v is not None
    }
    user = users.update_user(telegram_id, **changes)
    if not user:
        raise HTTPException(404, "Player not found or update failed")
    return users.serialize(user)


def set_admin_access(
    telegram_id: str,
    is_admin: bool,
    actor_telegram_id: str = Depends(users.require_admin),  # type: ignore[assignment]
):
    return users.edit_user(
        telegram_id, users.UpdateUserBody(is_admin=is_admin), actor_telegram_id
    )


def list_periods(limit: int = 100, offset: int = 0):
    return [periods.serialize(p) for p in list_all_periods(limit, offset)]


@dataclass
class ToolSpec:
    name: str
    endpoint: Any
    description: str
    write: bool = False
    destructive: bool = False
    scope: str | None = None

    def __post_init__(self):
        self.dependencies = []
        self.body_name = None
        self.body_model = None
        fields = {}
        hints = get_type_hints(self.endpoint)
        for name, parameter in inspect.signature(self.endpoint).parameters.items():
            if isinstance(parameter.default, Depends):
                self.dependencies.append(name)
                continue
            annotation = hints.get(name, str)
            if isinstance(annotation, type) and issubclass(annotation, BaseModel):
                self.body_name, self.body_model = name, annotation
                for field_name, info in annotation.model_fields.items():
                    fields[field_name] = (info.annotation, deepcopy(info))
            else:
                default = (
                    ...
                    if parameter.default is inspect.Parameter.empty
                    else parameter.default
                )
                fields[name] = (annotation, default)
        self.domain_fields = set(fields)
        if self.destructive:
            fields["confirmation_token"] = (
                str,
                Field(
                    description="Token returned by preview_change for these exact arguments."
                ),
            )
        if self.write:
            fields["request_id"] = (
                str,
                Field(
                    min_length=8,
                    max_length=128,
                    description="Unique ID for this intended change. Reuse it on retries; never reuse it for another change.",
                ),
            )
        self.model = create_model(
            self.name + "Input", __config__=ConfigDict(extra="forbid"), **fields
        )

    @property
    def required_scope(self):
        return self.scope or (WRITE if self.write else READ)

    def definition(self):
        security = [
            {
                "type": "oauth2",
                "scopes": list(dict.fromkeys([READ, self.required_scope])),
            }
        ]
        return Tool.model_validate(
            {
                "name": self.name,
                "description": self.description,
                "inputSchema": self.model.model_json_schema(),
                "annotations": ToolAnnotations(
                    readOnlyHint=not self.write,
                    destructiveHint=self.destructive or self.name == "finalize_period",
                    idempotentHint=not self.write,
                    openWorldHint=self.name
                    in {"post_period_summary", "open_poll", "close_poll"},
                ),
                "_meta": {"securitySchemes": security},
                "securitySchemes": security,
            }
        )


def catalog():
    # One stable, named tool per operation; no arbitrary HTTP/database execution.
    return [
        ToolSpec(
            "list_players",
            list_players,
            "List/search players by name or Telegram ID. Paginate with limit and offset.",
        ),
        ToolSpec(
            "get_player",
            users.get_user_by_id,
            "Get a player by their exact Telegram ID.",
        ),
        ToolSpec(
            "create_player",
            create_player,
            "Register a player using their real Telegram ID and name.",
            True,
        ),
        ToolSpec(
            "update_player",
            update_player,
            "Update a player's display name or Telegram username.",
            True,
        ),
        ToolSpec(
            "delete_player",
            users.remove_user,
            "Delete a non-admin player and dependent attendance/payment records. Preview first.",
            True,
            True,
        ),
        ToolSpec(
            "set_admin_access",
            set_admin_access,
            "Super admin only: grant/revoke existing dashboard and Telegram admin access. MCP access also requires deployment allowlisting. Preview first.",
            True,
            True,
            ACCESS,
        ),
        ToolSpec(
            "list_periods", list_periods, "List accounting periods with pagination."
        ),
        ToolSpec(
            "get_current_period",
            periods.get_current,
            "Get the currently active accounting period.",
        ),
        ToolSpec(
            "get_period", periods.get_period_by_date, "Get a period by ISO start_date."
        ),
        ToolSpec(
            "get_period_matrix",
            periods.get_period_matrix,
            "Get attendance, shared costs, and individual balances for a period.",
        ),
        ToolSpec(
            "create_period", periods.add_period, "Create an accounting period.", True
        ),
        ToolSpec(
            "update_period",
            periods.edit_period,
            "Edit period dates/total. Supply only fields to change.",
            True,
        ),
        ToolSpec(
            "delete_period",
            periods.remove_period,
            "Delete a period and its dependent records. Preview first.",
            True,
            True,
        ),
        ToolSpec(
            "post_period_summary",
            periods.resend_summary,
            "Explicitly publish the period summary and share link to the Telegram group.",
            True,
            True,
        ),
        ToolSpec(
            "list_sessions",
            sessions.get_sessions,
            "List sessions for period=<ISO period start date>.",
        ),
        ToolSpec(
            "get_current_session",
            sessions.get_current,
            "Get today's session using the existing server's date convention.",
        ),
        ToolSpec(
            "get_open_session",
            sessions.get_open,
            "Get the session currently marked open for registration/poll responses.",
        ),
        ToolSpec(
            "get_session", sessions.get_session_by_date, "Get a session by ISO date."
        ),
        ToolSpec(
            "create_session",
            sessions.add_session,
            "Create a session. period_id accepts the period's start date or database ID; venue_id accepts name or ID.",
            True,
        ),
        ToolSpec(
            "update_session",
            sessions.edit_session,
            "Update venue, court-hour slots, or registration flag. Changing is_poll_open does not send/stop a Telegram poll.",
            True,
        ),
        ToolSpec(
            "delete_session",
            sessions.remove_session,
            "Delete a session and its attendance records. Preview first.",
            True,
            True,
        ),
        ToolSpec(
            "list_participants",
            participants.get_participants,
            "List session attendance and each player's additional guests.",
        ),
        ToolSpec(
            "add_participant",
            participants.add_participant,
            "Add an existing player and optional additional guests to a session.",
            True,
        ),
        ToolSpec(
            "update_participant",
            participants.edit_participant,
            "Set the exact non-negative number of additional guests.",
            True,
        ),
        ToolSpec(
            "remove_participant",
            participants.remove_participant,
            "Remove attendance by participant_id. Preview first.",
            True,
            True,
        ),
        ToolSpec(
            "list_payments",
            payments.get_payments,
            "List calculated payment records and paid/unpaid status for a period.",
        ),
        ToolSpec(
            "get_period_report",
            payments.get_report,
            "Calculate a period cost report without changing payment records or posting messages.",
        ),
        ToolSpec(
            "upsert_payment",
            payments.upsert_payment,
            "Create/correct the amount owed by a player for a period.",
            True,
        ),
        ToolSpec(
            "mark_payment_paid",
            payments.mark_paid,
            "Mark an existing payment record paid.",
            True,
        ),
        ToolSpec(
            "mark_payment_unpaid",
            payments.mark_unpaid,
            "Correct an existing payment record to unpaid.",
            True,
        ),
        ToolSpec(
            "list_venues",
            venues.get_venues,
            "List registered venues and prices per court-hour slot.",
        ),
        ToolSpec("get_venue", venues.get_venue, "Get a venue by name."),
        ToolSpec(
            "create_venue",
            venues.add_venue,
            "Register a venue, location and price per slot.",
            True,
        ),
        ToolSpec(
            "update_venue",
            venues.edit_venue,
            "Update venue location or slot price.",
            True,
        ),
        ToolSpec(
            "delete_venue",
            venues.remove_venue,
            "Delete a venue. Preview first.",
            True,
            True,
        ),
        ToolSpec(
            "get_settings",
            metadata.read_metadata,
            "Read default venue, location, session times and weekday.",
        ),
        ToolSpec(
            "update_settings",
            metadata.edit_metadata,
            "Update existing group defaults; weekday index is 0=Monday through 6=Sunday.",
            True,
        ),
        ToolSpec(
            "list_shuttlecock_batches",
            shuttlecocks.get_batches,
            "List purchases, unit prices, consumed tubes and remaining inventory.",
        ),
        ToolSpec(
            "create_shuttlecock_batch",
            shuttlecocks.add_batch,
            "Record a purchase with positive tube_count and non-negative total_price.",
            True,
        ),
        ToolSpec(
            "delete_shuttlecock_batch",
            shuttlecocks.remove_batch,
            "Delete an unused purchase by purchase_date. Preview first.",
            True,
            True,
        ),
        ToolSpec(
            "list_shuttlecock_uses",
            periods.list_period_shuttlecocks,
            "List shuttlecock consumption assigned to an accounting period.",
        ),
        ToolSpec(
            "record_shuttlecock_use",
            periods.add_period_shuttlecock,
            "Assign a positive number of available tubes from a purchase to a period.",
            True,
        ),
        ToolSpec(
            "remove_shuttlecock_use",
            periods.remove_period_shuttlecock,
            "Remove a consumption record belonging to this period. Preview first.",
            True,
            True,
        ),
        ToolSpec(
            "list_additional_costs",
            periods.list_period_additional_costs,
            "List a period's extra expenses and participant weights.",
        ),
        ToolSpec(
            "create_additional_cost",
            periods.add_period_additional_cost,
            "Record an extra expense for a period.",
            True,
        ),
        ToolSpec(
            "update_additional_cost",
            periods.edit_period_additional_cost,
            "Update an expense belonging to this period.",
            True,
        ),
        ToolSpec(
            "delete_additional_cost",
            periods.remove_period_additional_cost,
            "Delete an expense belonging to this period. Preview first.",
            True,
            True,
        ),
        ToolSpec(
            "list_cost_participants",
            periods.list_period_additional_cost_people,
            "List the people sharing an expense belonging to this period.",
        ),
        ToolSpec(
            "set_cost_participant",
            periods.add_period_additional_cost_person,
            "Add/update a player's positive share weight for this period's expense.",
            True,
        ),
        ToolSpec(
            "remove_cost_participant",
            periods.remove_period_additional_cost_person,
            "Remove a share belonging to this exact period and expense. Preview first.",
            True,
            True,
        ),
    ]


def validate_domain(values: dict):
    for name, value in values.items():
        if value is None:
            continue
        if (
            name
            in {
                "date",
                "start_date",
                "end_date",
                "new_period_start_date",
                "session_date",
                "period",
                "period_start_date",
                "purchase_date",
            }
            and date.fromisoformat(value).isoformat() != value
        ):
            raise ValueError(f"{name} must be YYYY-MM-DD")
        if name in {
            "slots",
            "amount",
            "total_money",
            "total_amount",
            "total_price",
            "price_per_slot",
            "weight",
            "tubes_used",
            "tube_count",
            "additional_participants",
        } and (
            not math.isfinite(value)
            or value < 0
            or (name in {"weight", "tubes_used", "tube_count"} and value == 0)
        ):
            raise ValueError(f"Invalid {name}")
        if name == "limit" and not 1 <= value <= 100:
            raise ValueError("limit must be between 1 and 100")
        if name == "offset" and value < 0:
            raise ValueError("offset must be non-negative")
        if name == "default_day_of_the_week_index" and not 0 <= value <= 6:
            raise ValueError("weekday index must be between 0 and 6")
        if name in {"default_start_time", "default_end_time"}:
            from datetime import time

            time.fromisoformat(value)
        if (
            name in {"name", "full_name", "telegram_id", "user_telegram_id"}
            and not value.strip()
        ):
            raise ValueError(f"{name} must not be blank")


def check_relationships(name: str, values: dict):
    if "cost_id" in values:
        cost = cast(
            AdditionalCosts | None,
            AdditionalCosts.objects(id=values["cost_id"]).first(),
        )
        if (
            not cost
            or cast(Any, cost.period).start_date.isoformat() != values["start_date"]
        ):
            raise HTTPException(404, "Expense not found in this period")
        if name == "remove_cost_participant":
            participant = AdditionalCostParticipants.objects(
                id=values["participant_id"], additional_cost=cost
            ).first()
            if not participant:
                raise HTTPException(404, "Participant not found in this expense")
    if name == "remove_shuttlecock_use":
        use = cast(
            PeriodShuttlecockUses | None,
            PeriodShuttlecockUses.objects(id=values["use_id"]).first(),
        )
        if (
            not use
            or cast(Any, use.period).start_date.isoformat() != values["start_date"]
        ):
            raise HTTPException(404, "Consumption not found in this period")
    if name == "record_shuttlecock_use":
        from schemas.shuttlecock_batches import ShuttlecockBatches
        from services.period_shuttlecock_uses import get_consumed_for_batch

        batch = cast(
            ShuttlecockBatches | None,
            ShuttlecockBatches.objects(id=values["batch_id"]).first(),
        )
        if not batch or values["tubes_used"] > cast(
            int, batch.tube_count
        ) - get_consumed_for_batch(values["batch_id"]):
            raise HTTPException(400, "Insufficient shuttlecock inventory")
    if name == "delete_shuttlecock_batch":
        from schemas.shuttlecock_batches import ShuttlecockBatches

        batch = ShuttlecockBatches.objects(
            purchase_date=date.fromisoformat(values["purchase_date"])
        ).first()
        if batch and PeriodShuttlecockUses.objects(batch=batch).first():
            raise HTTPException(
                409, "Cannot delete a purchase with consumption records"
            )
    if name == "delete_player" and check_admin(values["telegram_id"]):
        raise HTTPException(
            403,
            "Revoke admin access before deleting an administrator; the super admin cannot be deleted",
        )


class ToolRegistry:
    def __init__(self, provider):
        self.provider = provider
        self.specs = {spec.name: spec for spec in catalog()}
        self.specs["preview_change"] = ToolSpec(
            "preview_change",
            self.preview_change,
            "Preview a destructive tool's exact arguments, excluding request_id and confirmation_token. Show the affected records to the user before applying the change.",
        )
        self.specs["get_my_access"] = ToolSpec(
            "get_my_access",
            self.get_my_access,
            "Inspect this connection's identity, scopes and current admin status.",
        )
        self.specs["revoke_my_connections"] = ToolSpec(
            "revoke_my_connections",
            self.revoke_my_connections,
            "Revoke all your MCP connections, including this one. Existing dashboard and Telegram login remain available.",
            True,
            True,
        )
        self.specs["list_audit_events"] = ToolSpec(
            "list_audit_events",
            self.list_audit_events,
            "Read MCP operation history with pagination; credentials are never included.",
        )

    def initialize(self):
        self.provider.db.mcp_previews.create_index("expires", expireAfterSeconds=0)
        self.provider.db.mcp_finalizations.create_index("expires", expireAfterSeconds=0)
        self.provider.db.mcp_audit.create_index("created_at")

    def identity(self, scope=READ):
        token = get_access_token()
        if (
            not token
            or not token.subject
            or token.resource != self.provider.settings.resource
            or not self.provider.permitted(token.subject)
        ):
            raise HTTPException(401, "A current, allowed admin connection is required")
        if scope not in token.scopes:
            raise HTTPException(403, f"Required scope: {scope}")
        if scope == ACCESS and not check_super_admin(token.subject):
            raise HTTPException(403, "Only the super admin can manage access")
        return token

    def get_my_access(self):
        token = self.identity()
        return {
            "telegram_id": token.subject,
            "scopes": token.scopes,
            "is_super_admin": check_super_admin(cast(str, token.subject)),
        }

    def revoke_my_connections(self):
        return {"revoked": self.provider.revoke_subject(self.identity(WRITE).subject)}

    def list_audit_events(self, limit: int = 50, offset: int = 0):
        rows = (
            self.provider.db.mcp_audit.find({}, {"_id": False})
            .sort("created_at", -1)
            .skip(offset)
            .limit(limit)
        )
        return [{**row, "created_at": row["created_at"].isoformat()} for row in rows]

    def preview_change(self, tool_name: str, arguments: dict[str, Any]):
        spec = self.specs.get(tool_name)
        if not spec or not spec.destructive:
            raise ValueError("Only destructive tools require preview_change")
        token = self.identity(spec.required_scope)
        if set(arguments) - spec.domain_fields:
            raise ValueError("Supply only the target tool's domain arguments")
        values = spec.model.model_validate(
            {
                **arguments,
                "request_id": "preview-only",
                "confirmation_token": "preview-only",
            }
        ).model_dump()
        values = {key: values[key] for key in spec.domain_fields}
        validate_domain(values)
        check_relationships(tool_name, values)
        from .previews import impact
        from .workflows import source_fingerprint

        fingerprint = source_fingerprint(self.provider.db)
        affected = impact(self.provider, tool_name, values, token.subject)
        if fingerprint != source_fingerprint(self.provider.db):
            raise ValueError("Group data changed during preview; preview again")
        confirmation = secrets.token_urlsafe(32)
        self.provider.db.mcp_previews.insert_one(
            {
                "_id": digest(confirmation),
                "subject": token.subject,
                "tool": tool_name,
                "arguments": values,
                "fingerprint": fingerprint,
                "expires": expiry(600),
            }
        )
        return {
            "tool": tool_name,
            "arguments": values,
            "description": spec.description,
            "impact": affected,
            "confirmation_token": confirmation,
            "expires_in": 600,
        }

    async def call(self, name: str, arguments: dict | None):
        operation_id = None
        audit = None
        operation_done = False
        try:
            spec = self.specs.get(name)
            if not spec:
                raise ValueError("Unknown tool")
            token = await run_in_threadpool(self.identity, spec.required_scope)
            await run_in_threadpool(
                check_privacy, self.provider.db, name, arguments or {}
            )
            model = spec.model.model_validate(arguments or {})
            values = model.model_dump()
            domain = {key: values[key] for key in spec.domain_fields}
            validate_domain(domain)
            if spec.write:
                operation_id = digest(f"{token.subject}:{name}:{values['request_id']}")
                fingerprint = digest(json.dumps(domain, sort_keys=True))
                cached = await run_in_threadpool(
                    self.provider.db.mcp_operations.find_one, {"_id": operation_id}
                )
                if cached:
                    if cached["fingerprint"] != fingerprint:
                        raise ValueError(
                            "request_id was already used for different arguments"
                        )
                    if cached["status"] == "succeeded":
                        payload = await run_in_threadpool(
                            sanitize_private_result,
                            self.provider.db,
                            name,
                            domain,
                            cached["result"],
                        )
                        return self.result(payload)
                    raise ValueError(
                        "This request is running or failed. Inspect the audit/state before issuing a new request_id."
                    )
                if spec.destructive:
                    preview = await run_in_threadpool(
                        self.provider.db.mcp_previews.find_one_and_delete,
                        {
                            "_id": digest(values["confirmation_token"]),
                            "subject": token.subject,
                            "tool": name,
                            "arguments": domain,
                            "expires": {"$gt": datetime.now(UTC)},
                        },
                    )
                    if not preview:
                        raise ValueError(
                            "Preview expired, already used, or does not match this change"
                        )
                    from .workflows import source_fingerprint

                    current = await run_in_threadpool(
                        source_fingerprint, self.provider.db
                    )
                    if current != preview["fingerprint"]:
                        raise ValueError(
                            "Group data changed since preview; preview again"
                        )
                # Unique _id serializes retries; no automatic replay after partial failure.
                await run_in_threadpool(
                    self.provider.db.mcp_operations.insert_one,
                    {
                        "_id": operation_id,
                        "fingerprint": fingerprint,
                        "subject": token.subject,
                        "tool": name,
                        "status": "running",
                    },
                )
                audit = {
                    "subject": token.subject,
                    "tool": name,
                    "arguments": {
                        key: value
                        for key, value in domain.items()
                        if not key.endswith("token")
                    },
                    "request_id": values["request_id"],
                    "created_at": datetime.now(UTC),
                    "status": "running",
                }
                await run_in_threadpool(self.provider.db.mcp_audit.insert_one, audit)
            await run_in_threadpool(check_relationships, name, domain)
            kwargs = {key: value for key, value in domain.items()}
            if spec.body_model:
                body_values = {
                    key: kwargs.pop(key) for key in spec.body_model.model_fields
                }
                # Preserve omitted fields: updating one period field must not clear another.
                supplied = (arguments or {}).keys()
                kwargs[spec.body_name] = spec.body_model(
                    **{
                        key: value
                        for key, value in body_values.items()
                        if key in supplied
                    }
                )
            kwargs.update(
                {dependency: token.subject for dependency in spec.dependencies}
            )
            await run_in_threadpool(check_privacy, self.provider.db, name, domain)
            if inspect.iscoroutinefunction(spec.endpoint):
                result = await spec.endpoint(**kwargs)
            else:
                result = await run_in_threadpool(spec.endpoint, **kwargs)
            payload = result if result is not None else {"ok": True}
            payload = await run_in_threadpool(
                sanitize_private_result, self.provider.db, name, domain, payload
            )
            if spec.write:
                assert audit is not None
                await run_in_threadpool(
                    self.provider.db.mcp_operations.update_one,
                    {"_id": operation_id},
                    {"$set": {"status": "succeeded", "result": payload}},
                )
                await run_in_threadpool(
                    self.provider.db.mcp_audit.update_one,
                    {"_id": audit["_id"]},
                    {"$set": {"status": "succeeded"}},
                )
                operation_done = True
            payload = await run_in_threadpool(
                sanitize_private_result, self.provider.db, name, domain, payload
            )
            return self.result(payload)
        except (HTTPException, ValueError, ValidationError) as error:
            detail = error.detail if isinstance(error, HTTPException) else str(error)
            if audit and not operation_done:
                await run_in_threadpool(
                    self.provider.db.mcp_operations.update_one,
                    {"_id": operation_id},
                    {"$set": {"status": "failed"}},
                )
                await run_in_threadpool(
                    self.provider.db.mcp_audit.update_one,
                    {"_id": audit["_id"]},
                    {"$set": {"status": "failed", "error": detail}},
                )
            error_payload = await run_in_threadpool(
                sanitize_private_error, self.provider.db, {"error": detail}
            )
            response = self.result(error_payload, error=True)
            if isinstance(error, HTTPException) and (
                error.status_code == 401 or str(detail).startswith("Required scope:")
            ):
                scope = (
                    str(detail).removeprefix("Required scope: ")
                    if str(detail).startswith("Required scope:")
                    else READ
                )
                response.meta = {
                    "mcp/www_authenticate": [
                        f'Bearer resource_metadata="{self.provider.settings.public_url}/.well-known/oauth-protected-resource/mcp", scope="{READ} {scope}"'
                    ]
                }
            return response
        except Exception:
            logger.exception("MCP tool %s failed", name)
            if audit and not operation_done:
                await run_in_threadpool(
                    self.provider.db.mcp_operations.update_one,
                    {"_id": operation_id},
                    {"$set": {"status": "failed"}},
                )
                await run_in_threadpool(
                    self.provider.db.mcp_audit.update_one,
                    {"_id": audit["_id"]},
                    {"$set": {"status": "failed"}},
                )
            return self.result(
                {
                    "error": "Operation failed. Inspect current state before retrying with a new request_id."
                },
                error=True,
            )

    @staticmethod
    def result(payload, error=False):
        structured = payload if isinstance(payload, dict) else {"items": payload}
        return CallToolResult(
            content=[
                TextContent(type="text", text=json.dumps(structured, default=str))
            ],
            structuredContent=structured,
            isError=error,
        )
