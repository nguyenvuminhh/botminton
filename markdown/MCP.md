# Manage Botminton from ChatGPT

Botminton has an optional private MCP interface at `https://YOUR_BACKEND/mcp`.
For this group's deployment, the connection URL is
`https://botminton.duckdns.org/mcp` and `MCP_PUBLIC_URL` is
`https://botminton.duckdns.org`.
It runs inside the existing FastAPI process and uses the same MongoDB records,
services, calculations, Telegram identities and admin permissions. The dashboard
and Telegram commands remain available. No OpenAI API key or extra AI backend is
required: ChatGPT calls these tools through your private connection.

MCP is disabled by default. The public repository contains no usable credentials.
For this workspace, private client credentials and the deployment origin have
been prepared in the ignored local `.env`. Copy those MCP settings to the
deployment's secret configuration; fill in the exact ChatGPT callback and enable
MCP only after the deployment is ready. Existing application settings are kept.

## Configure the deployment

Use the backend's public HTTPS origin, not the frontend development URL. Keep the
current database, bot token, JWT secret, webhook and group settings.

Add these deployment environment variables (see [example.env](../example.env)):

```dotenv
MCP_ENABLED=true
MCP_PUBLIC_URL=https://YOUR_BACKEND
MCP_CLIENT_ID=YOUR_PRIVATE_CLIENT_ID
MCP_CLIENT_SECRET=YOUR_RANDOM_CLIENT_SECRET
MCP_REDIRECT_URIS=https://chatgpt.com/connector_platform_oauth_redirect
MCP_ALLOWED_ADMIN_IDS=YOUR_TELEGRAM_USER_ID
```

Generate a random client ID and secret locally, then save them in your deployment's
secret settings and ChatGPT's OAuth settings. For example:

```sh
python -c 'import secrets; print("Client ID:", secrets.token_urlsafe(24)); print("Client secret:", secrets.token_urlsafe(48))'
```

Do not commit these values or paste them into a conversation. This server publishes
issuer identification and returns `iss` in authorization responses, allowing
ChatGPT's fixed callback above. The callback must
be an exact HTTPS URL on `chatgpt.com`, matching the connection configuration;
there are no callback wildcards and no public dynamic client registration.
Comma-separated callback URLs are supported if you have more than one private
connection. `MCP_PUBLIC_URL` must be an HTTPS origin without a path.

If `MCP_ALLOWED_ADMIN_IDS` is empty or omitted, only the existing `ADMIN_USER_ID`
can connect. Adding another ID also requires that person to be an existing admin;
being allowlisted alone grants no access. Only the existing super admin can change
admin roles.

Install the updated requirements and restart the existing API deployment. A
misconfigured enabled MCP interface refuses to start rather than accepting
unauthenticated requests. Existing deployments with MCP disabled start normally.

The proxy must preserve `Host` for this origin and forward the `Authorization`
header and the MCP request/response bodies. Configure trusted proxy headers so
the backend sees the real client IP for rate limits; never trust arbitrary
forwarded headers. Only the configured origin is accepted as a browser origin
at `/mcp`. Credentials must not appear in proxy/access logs; configure query
redaction for `/authorize` and `/mcp/login` and never log token endpoint bodies.

Period finalization requires MongoDB replica-set transactions (including Atlas).
On standalone MongoDB, ordinary tools still work, but finalization fails without
partially writing accounting records. No extra worker or database is required.

## Connect ChatGPT

Create a custom MCP connection/plugin in ChatGPT with:

| Setting | Value |
| --- | --- |
| Server URL | `https://YOUR_BACKEND/mcp` |
| Authentication | OAuth |
| Client registration | Preconfigured/static client credentials |
| Client ID and secret | The deployment values above |
| Authorization endpoint, if requested | `https://YOUR_BACKEND/authorize` |
| Token endpoint, if requested | `https://YOUR_BACKEND/token` |

Use the fixed callback `https://chatgpt.com/connector_platform_oauth_redirect`.
If ChatGPT shows a different exact callback, add that URL to `MCP_REDIRECT_URIS`;
never use a wildcard. Select/install the connection for your chat.

When ChatGPT opens the Botminton authorization page, enter your Telegram user ID,
request a code, and enter the code from the bot **on that page**. Review the
requested permissions and explicitly consent. Never give the login code to the
assistant. The OAuth grant is tied to your account and this client.

ChatGPT availability and workspace permissions vary. Follow the current official
[custom MCP connection guide](https://developers.openai.com/api/docs/guides/custom-mcp-server)
and [OAuth guide](https://developers.openai.com/plugins/build/auth) for your account.

## Everyday use

Try requests such as:

- “Show our current period and who has not paid.”
- “Create a session for 2026-10-16 at our usual venue, with six court-hour slots.”
- “Add Minh and one guest to that session.”
- “Record a purchase of three shuttlecock tubes for 36 euros.”
- “Assign two tubes from that purchase to the current period.”
- “Add a 12-euro expense and split it equally between these four players.”
- “Preview closing this period on 2026-10-31 and starting the next on 2026-11-01.”
- “Export the current period's cost report.”

The assistant should resolve names to exact player IDs before writes. Dates use
`YYYY-MM-DD`; current-session calculations retain the existing server timezone
convention. Player registration still uses real Telegram IDs; no identity
migration is introduced.

Tool coverage includes players, sessions, attendance/guests, periods, payment
amounts and paid/unpaid corrections, venues, schedule defaults, shuttlecock
purchases/consumption, additional expenses and weighted shares, reports/exports,
admin access, connection revocation, and operation history. Tool schemas returned
by `tools/list` are the authoritative argument definitions.

Every write requires a `request_id` identifying one intended operation. Retrying
with the same ID and arguments returns a saved successful result. Reusing the ID
with different arguments is rejected. Requests left running or failed are not
automatically replayed: inspect the records and audit history before issuing a
new ID. These retry records and audit events persist in MongoDB.

Deleting records, changing admin access, publishing a Telegram summary, and
revoking connections require `preview_change`, followed by the exact target tool
with its account-bound, single-use `confirmation_token`. A preview expires after
ten minutes. The assistant should show the preview to you before applying it;
the token binds the operation, but does not itself prove human approval.

For period finalization, use `preview_period_finalization`, inspect its report
and dates, then call `finalize_period` with its `preview_token`. Any intervening
change to calculation inputs invalidates the preview. Payment amounts, the
closed period, the new period and the preview result commit in one transaction;
existing paid flags are preserved. Repeating a committed preview returns its
result. Finalization does not send Telegram messages. Use `post_period_summary`
explicitly to publish one, including the existing public share link.

`update_session(is_poll_open=...)` changes the existing registration flag. It
does not create or stop a Telegram poll; the existing Telegram poll commands
remain available for that integration.

## Access controls and revocation

- OAuth authorization code + S256 PKCE; exact client and callback checks.
- Separate opaque MCP credentials: dashboard JWTs are rejected by MCP.
- Server-specific resource/issuer binding; credentials only in bearer headers.
- Access tokens expire after 15 minutes; grants expire after 30 days even if
  refreshed. Refresh rotation invalidates the old access and refresh tokens;
  reuse of an old refresh token revokes its entire connection.
- Codes, OTPs, login requests and credentials expire; credentials are stored as
  hashes. OTP verification is browser-bound, requires consent, and allows at most
  five attempts. Rate limits persist across restarts/workers.
- Every request and tool execution rechecks the deployment allowlist and current
  admin status. Tools also require read/write/access scopes; access management
  remains super-admin-only. Insufficient scopes trigger ChatGPT reauthorization.
- Nested expenses and consumption records must belong to the requested period.
- MCP operation history is stored separately from optional Telegram logs.

Use `revoke_my_connections` to disconnect every MCP grant for your account. For
emergency revocation, run on the backend with its existing environment:

```sh
python -m backend.mcp.revoke YOUR_TELEGRAM_USER_ID
```

This preserves dashboard and Telegram login. Disabling `MCP_ENABLED` stops MCP
access entirely. Rotating only the OAuth client secret does not revoke already
issued access tokens; revoke grants as well when responding to credential loss.

## Verification

Offline tests use mocked Telegram delivery and disposable MongoDB mocks:

```sh
python -m unittest tests.test_mcp tests.test_admin_auth tests.test_calculations_unit tests.test_period_matrix_unit
```

For transaction tests, start a **disposable local** replica set, then set
`MCP_TEST_MONGODB_URI` to its `mongodb://127.0.0.1:PORT/?replicaSet=NAME` URI before
running `tests.test_mcp`. Each database test creates and drops its own uniquely
named test database. These tests must never point to the group's deployment.

The suite checks OAuth linking, PKCE, callbacks/resources, code replay, scopes,
expiry, revoked admins, refresh replay, revocation, CSRF/consent, tool discovery,
write retries/previews, existing routes, real services, stale finalization
previews, atomic finalization and payment-status preservation.

The native-browser regression uses two temporary local HTTPS servers with mocked
Telegram and a local stand-in for ChatGPT's callback. It verifies both form
submissions, the cross-origin redirect, token exchange and authenticated tool use:

```sh
python -m playwright install chromium
python -m unittest tests.test_mcp_browser
```


## Telegram workflow equivalents

ChatGPT can perform every registered Telegram command through the tools below.
When asked to open a poll, use `open_poll`: changing `is_poll_open` only changes
registration and does not publish a Telegram message. An existing registration-only
session is reused, preserving its attendees. Times are local to Europe/Helsinki;
one-off poll details do not change preferences.

`open_poll` needs no settings update: omit schedule arguments for next Saturday,
15:00–17:00 at Unisport, closing the preceding Thursday at 23:59 Helsinki time.
The configured Unisport tariff is reused for billing. Override `session_date`,
`start_time`, `end_time`, `location`, `venue_id` (exact venue name or ID), `slots`,
and `close_at` directly in the same call. For example:

```json
{
  "session_date": "2026-11-22",
  "start_time": "14:00",
  "end_time": "16:00",
  "location": "Unisport",
  "close_at": "2026-11-20T18:30:00+02:00"
}
```

The poll displays its actual closing time and date in Europe/Helsinki. For late
publication after the normal Thursday deadline, the default closes at play start;
supply `close_at` for an earlier cutoff. Old open flags are recovered from saved
closing deadlines or past session dates, preserving attendance. Genuine future
open polls and uncertain publication guards still block a second poll.
Edited command messages and message reactions never execute commands. Votes are
matched by Telegram poll ID and attributed to the voter.

| Telegram command | ChatGPT workflow |
| --- | --- |
| `/printgroupchatid`, `/printuserid` | `get_telegram_context` |
| `/testadmin` | `get_my_access` |
| `/openpoll` | `open_poll` (optional date, start/end, location, venue, slots, closing timestamp) |
| `/closepoll` | `close_poll` (optional session date) |
| `/addplayer` | Find the open session and player, then `add_participant` |
| `/removeplayer` | Find the participant, preview, then `remove_participant` |
| `/addplusone`, `/removeplusone` | Read attendance, then set the new exact guest count with `update_participant` |
| `/setslots`, `/setvenue` | Read the open session, then `update_session` |
| `/setschedule` | `get_settings`, then `update_settings` |
| `/listvenues`, `/addvenue` | `list_venues`, `create_venue` |
| `/periodsummary` | Read the current period, preview, then `post_period_summary` |
| `/endcurrentandstartnewperiod` | Preview and finalize the period, then explicitly publish its summary; use `create_period` if no period exists |
| `/addshuttlecock` | `record_shuttlecock_purchase` with one price per tube; records and consumes the tubes into the selected/current period |
| `/paymentstatus` | `get_payment_status`, defaulting to the latest closed period |
| `/markpaid`, `/confirmpaid` | Show selected players/amounts, then `mark_payment_paid` for each stable Telegram user ID |

Publishing a summary also saves the calculated payment records and refreshes the
shared report. Telegram and ChatGPT share a persistent publication guard. If a poll
send has an uncertain outcome, inspect the group, session IDs and
`mcp_telegram_delivery` before clearing the guard; do not automatically resend.
Request IDs, admin scopes, audit records and destructive-change previews apply to
the new workflows as they do to the existing tools.

After a server update, refresh the Botminton connection in ChatGPT and start a
new conversation to load the new tools and instructions. See
[official OpenAI metadata refresh instructions](https://developers.openai.com/plugins/deploy/connect-chatgpt#refresh-metadata).


## Player ChatGPT opt-out

In the dashboard, open **Settings → Players** and enable **Exclude from ChatGPT**
for a player. This privacy preference is managed outside ChatGPT. Existing and
new players are included by default until an administrator opts them out.

The MCP server hides opted-out player, attendance, payment and expense-participant
records, blocks actions targeting those records, and omits their session attendance
counts. Combined financial reports, exports, previews, finalization and summary
publication are blocked when the period contains opted-out data; use the dashboard
for those workflows. Ordinary Telegram and dashboard access continues.

Existing MCP operation caches and audit history cannot bypass an opt-out. The
server retains a minimal identifier-only privacy record after a player is deleted,
so old cached identities stay protected if the account is removed. Re-registering
the same Telegram account retains its opt-out until an admin disables it.
Opted-out admins also cannot connect through MCP. ChatGPT tools cannot enable or
disable this flag. The protection applies to future responses; it cannot retract
information already delivered in earlier chats, or control manually shared data
and pre-existing public links.
