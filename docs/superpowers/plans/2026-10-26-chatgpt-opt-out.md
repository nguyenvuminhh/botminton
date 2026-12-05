# Player ChatGPT opt-out

Goal: administrators can exclude each player's data from ChatGPT while retaining
normal Telegram and dashboard access.

- Add a persistent chatgpt_opt_out boolean, default false for existing/new players.
- Add an authenticated dashboard toggle in Settings > Players. MCP cannot change it.
- Enforce the privacy decision centrally before tool invocation, on cached
  responses, and immediately before responses leave the server.
- Exclude opted-out player/attendance/payment rows and deny direct/indirect writes.
  Block combined financial reports, previews, publications and finalization when
  those periods contain opted-out data; do not present incomplete accounting.
- Prevent audit history, old operation caches and stored previews from bypassing
  a later opt-out. Deny opted-out admins' MCP connections.
- Test with mongomock and protocol calls; build and inspect the existing dashboard
  UI. Deploy only privacy changes over the current production image, retain a
  rollback image, and verify live dashboard/API/MCP/webhook operation.

Limits: future responses are restricted; data already delivered in earlier chats
cannot be retracted. Public share links are not exposed through MCP when a report
contains opted-out data, but existing links and manually pasted material are
outside this server's control.

Completed: 67 unittest checks (64 passed, 3 skipped), frontend production build,
recorded browser save/reload/failure checks, and fresh security review. Fixed
ObjectId case bypasses and a late opt-out response race with RED/GREEN tests.
A deletion/re-registration regression also verifies identifier-only opt-out
retention prevents old cached responses from resurfacing. Deployment image:
`botminton:chatgpt-privacy-20261026`; existing player flags were not changed.
