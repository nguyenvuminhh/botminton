# Telegram workflow parity implementation plan

Goal: every registered Telegram command has an equivalent ChatGPT MCP workflow,
including real Telegram poll publication and closure.

Architecture: preserve existing scoped, audited, request-id protected MCP tools.
Add focused workflow adapters over the existing MongoEngine services and Telegram
Bot API. Keep the current production source as the deployment base so unrelated
local edits do not ship.

- [x] Add offline failing tests for real poll publication from registration-only
  sessions, duplicate/uncertain delivery guards, invalid schedules, closure,
  payment status defaults, shuttlecock consumption and summary payment records.
- [x] Implement `backend/mcp/telegram_workflows.py`; register open_poll,
  close_poll, get_telegram_context, get_payment_status and
  record_shuttlecock_purchase. Preserve existing confirmations for summaries.
- [x] Document and test a command-to-tool mapping for every Commands enum member.
  Existing attendance, guest-count, venue, schedule, payment and finalization
  tools remain the equivalents for their Telegram commands.
- [x] Run offline OAuth, workflow, poll and full service tests with mongomock;
  never run the database-clearing integration runner against the configured DB.
- [x] Review, then deploy only the changed backend files over the saved production
  image, retain the previous image for rollback, and verify live tool discovery,
  authenticated reads, webhook routing, TLS and persistent service settings.

Review focus: side effects require explicit workflow calls; scoped auth and
request IDs apply to new tools; uncertain sends cannot duplicate polls; a failed
Telegram stop cannot close registration; existing sessions are reused without
losing attendance or changing defaults; no live poll is published without an
explicit instruction to publish it.

Verification: 53 unittest checks completed, 3 skipped; existing legacy
`test_shuttlecock_batches_crud` fails because `list_batches_by_period` reads
the old batch.period field. Eleven other service groups pass in isolation.
Fresh review found two important issues, both reproduced RED and fixed GREEN:
shared publication guards across Telegram/MCP, and stopping a recorded Telegram
poll even if registration was already marked closed. Live authenticated MCP,
63-tool discovery, webhook delivery, dashboard and TLS renewal verified.
