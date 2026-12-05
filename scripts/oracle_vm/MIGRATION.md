# Botminton Oracle deployment

Provisioned on 2026-10-26 in Stockholm AD-1:

- Instance name: `botminton-micro`
- Shape: `VM.Standard.E2.1.Micro`, 1 GB RAM, AMD x86-64
- Public IPv4: `158.179.204.205`
- OS: Canonical Ubuntu 24.04, image build `2026.09.18-0`
- Storage: 50 GB boot volume; 2 GiB swap file on that volume
- HTTPS: `https://botminton.duckdns.org`

DuckDNS must point `botminton.duckdns.org` to `158.179.204.205` for clients
to reach Oracle directly. This A record and a successful certificate-renewal
dry run were verified on 2026-10-26. The old AWS endpoint still forwards to Oracle
for clients with cached DNS.

Use `make connect` from this repository, or:

```sh
ssh -i ~/.ssh/id_ed25519 ubuntu@158.179.204.205
```

The container is `botminton`, running `botminton:poll-recovery-20261116`,
patched from `botminton:poll-defaults-20261115`, which was
patched from `botminton:chatgpt-privacy-20261026` and derived from the original production image `botminton:native-poll-20261018`
(image ID
`sha256:e70312a517a5587f85d22dc87b61d4ce37f719753d11a66c134c07691c371451`).
It restarts unless stopped, publishes port 8000 on loopback only, and limits
Docker logs to three 10 MB files. Docker and nginx start on boot.

Production environment variables are stored with mode 600 in
`/home/ubuntu/.config/botminton/production.env`. The deployed source is in
`/home/ubuntu/botminton-releases/poll-recovery-20261116`; `/home/ubuntu/botminton`
points to it. Its `.env` points to the private environment file. The Telegram workflow patch was deployed over the original production image;
unrelated local application changes were not included.

The 2026-11-16 recovery patch changes only `services/poll_schedule.py`. For
past sessions, Telegram's exact `Poll can't be stopped` response now retires
the stale open flag, just like `Poll has already been closed`. Other API errors
still propagate without clearing the flag. The previous container is retained
as `botminton-before-poll-recovery-20261116`, stopped with restart disabled.
Its source remains in `poll-defaults-20261115`. The private deployment snapshot
is in `/home/ubuntu/.config/botminton/deployments/poll-recovery-20261116/`.

The 2026-11-15 poll patch deploys only the eight poll-related Python files listed
in `/home/ubuntu/botminton-deploy/poll-defaults-20261115/manifest.json`. It provides
Saturday 15:00–17:00 Unisport defaults, Thursday 23:59 Helsinki closing, one-call
MCP overrides, expired-poll recovery and protection against edited-command replay.
The effective container environment, port binding, restart policy and log limits
were preserved and verified. The private deployment snapshot is in
`/home/ubuntu/.config/botminton/deployments/poll-defaults-20261115/`.

The stopped container `botminton-before-poll-defaults-20261115` retains the exact
previous release. The additional stopped container
`botminton-rollback-poll-defaults-20261115` uses
`botminton:poll-rollback-compatible-20261115`: previous application behavior with
only the new `poll_close_at` schema declaration backported, so it can read sessions
saved after this deployment. Its matching source is in
`/home/ubuntu/botminton-releases/poll-rollback-compatible-20261115`.

To roll back this poll patch, stop and rename the current container, rename
`botminton-rollback-poll-defaults-20261115` to `botminton`, restore its
`unless-stopped` restart policy, start it, and point `/home/ubuntu/botminton` to the
compatible rollback source above. Verify the API, OAuth discovery and Telegram
webhook afterwards. Do not delete session data to roll back code.

MongoDB remains on the existing Atlas cluster; no database was copied or
replaced. The original JWT, webhook and MCP configuration is preserved.
nginx uses the existing TLS certificate and Certbot account; `certbot.timer`
handles renewal. OCI and the host firewall allow TCP 22, 80 and 443.

The A1 worker is stopped and its saved launch state remains untouched.
The separate, ignored `state.json.micro` records the accepted Micro launch
and its instance ID. Do not delete launch state or rerun a launcher to deploy
application changes.

## Checks

On the Oracle VM:

```sh
sudo docker ps --filter name=botminton
sudo docker stats --no-stream botminton
sudo nginx -t
sudo systemctl status docker nginx certbot.timer
```

Container logs may contain the Telegram bot token in request URLs. Inspect
them privately and redact credentials before sharing output.

## Previous host and rollback

The previous AWS host is `13.60.32.167`, accessed with
`~/.ssh/Botminton-Key.pem`. Other sites on that host remain in place.
Its Botminton nginx configuration forwards HTTPS to Oracle with upstream
certificate verification, so clients with cached DNS still reach the new bot.
The old Botminton container is stopped with its restart policy set to `no`.

The previous nginx configuration is backed up on AWS at
`/etc/nginx/sites-available/botminton.pre-oci-20261026`. For rollback, stop
Oracle's bot first, restore that nginx configuration on AWS, validate/reload
nginx, and start the old container with `docker update --restart=unless-stopped
botminton` followed by `docker start botminton`. Restore DuckDNS to
`13.60.32.167` and re-register the Telegram webhook against that IP. Keep
the existing database and secrets. Do not terminate the AWS host: it also
serves unrelated sites.

Privacy opt-outs require the privacy-enabled schema and MCP boundary. Do not
roll back to a pre-privacy image after opting players out; retain enforcement
when preparing a rollback build. Privacy settings are managed at Settings > Players.
