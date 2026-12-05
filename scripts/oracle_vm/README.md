# OCI A1 capacity worker

**Deployment update, 2026-10-26:** the A1 retry worker is stopped. Botminton
has moved to the 1 GB AMD `VM.Standard.E2.1.Micro` instance at
`158.179.204.205`. See [deployment and recovery notes](MIGRATION.md).
Do not restart the A1 worker as part of normal bot deployment.

The preserved A1 worker configuration is **2 OCPUs / 12 GB** in Stockholm AD-1,
Canonical Ubuntu 24.04 ARM build `2026.09.18-0`, a 50 GB API boot disk
(approximately 46.6 GiB), and public IPv4. There is no larger-size fallback.

The worker enforces Oracle's documented Always Free A1 allocation of 2 OCPUs /
12 GB and 200 GB combined boot/block storage. Its 4/24 guard remains in place.
The enabled internet gateway and default route for `public-subnet` have been
configured and verified through the API. OCI authentication and Telegram
private-chat access have also been verified.

Source: https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm

## Local setup

From the repository root (the environment has already been installed here):

```sh
uv venv scripts/oracle_vm/.venv
uv pip install --python scripts/oracle_vm/.venv/bin/python -r scripts/oracle_vm/requirements.txt
cp scripts/oracle_vm/config.example.json scripts/oracle_vm/config.json
```

Configure OCI API-key authentication in `~/.oci/config` using the DEFAULT
profile. You can use OCI Console > Profile > My profile > API keys to add an
API signing key and obtain the configuration snippet. Keep the private API key
on this Mac and set its file permissions to 600. The API signing key is separate
from the VM's ED25519 SSH key. Use the root tenancy OCID for the root compartment.
The SDK reads the standard OCI CLI config; installing OCI CLI is optional.

The account must be able to inspect compartments and compute throughout the
tenancy and read home-region boot/block volumes, images, and networking. Any
API error stops provisioning or triggers a transient-error retry; incomplete
inventory is not accepted deliberately. Run as a tenancy administrator to obtain
complete usage visibility. The script checks all subscribed regions for existing
A1 instances, including stopped or terminating instances, and all active
compartments for home-region boot/block storage.

Edit `config.json` to select the profile and correct `.pub` key path. Discovery
uses the root compartment and resolves the exact VCN/subnet names and Ubuntu
platform image build. Zero or multiple matches block launch. Stockholm must be
the home region. The subnet must allow public IPs and have a default route to an
enabled internet gateway. The worker does not modify networking. Security-list
rules, SSH ingress access, and end-to-end connectivity need to be configured
in OCI separately; a RUNNING instance notification is not an SSH readiness check.

The repository `.env` supplies `BOT_TOKEN` and `ADMIN_USER_ID`. Start a private
conversation with the bot first. The worker calls `getChat` to check access
before launching, and only sends a message after the instance is RUNNING.

## Check and run

Read-only preflight, when the cost policy allows the configuration:

```sh
scripts/oracle_vm/.venv/bin/python scripts/oracle_vm/provision.py
```

Launch/retry and notify:

```sh
caffeinate -i scripts/oracle_vm/.venv/bin/python scripts/oracle_vm/provision.py --run
```

Keep the Mac awake, online, connected to power, and the terminal open. Closing
the lid can suspend the worker. Ctrl-C stops it; rerun the same command to resume.
The active 2/12 configuration passes the compute size guard. Do not change the
free limits merely to allow a larger instance.

The detached worker writes `scripts/oracle_vm/worker.log` and stores its process
ID in `scripts/oracle_vm/worker.pid`. To watch progress from the repository root:

```sh
tail -f scripts/oracle_vm/worker.log
```

It runs under `caffeinate -i` to inhibit idle sleep while active. Keep the laptop
lid open and the Mac online. It does not automatically restart after a reboot;
resume with the same config/state using the command above. When the instance is
RUNNING and Telegram delivery succeeds, the worker exits.

## Retry and recovery

- Capacity and rate-limit errors use bounded exponential backoff with jitter,
  starting at five minutes and capped at 15 minutes including jitter. An explicit
  numeric `Retry-After` header from OCI can require a longer wait.
- A local lock, persistent job tag, saved exact request body, and OCI retry token
  protect against duplicates across restarts. Do not run parallel launchers,
  use alternate state files, delete state to restart, or launch manually while
  the worker is active. Inventory is not an atomic reservation against external
  changes to the tenancy.
- An uncertain launch response reuses its token and request. If it remains
  unresolved near the token's 24-hour expiry, the worker stops for manual OCI
  inspection instead of generating a potentially duplicate request.
- As soon as OCI accepts a launch, its instance ID is saved. Subsequent calls
  only poll that instance and retry Telegram delivery. A terminated instance
  never triggers an automatic replacement.
- Telegram delivery is retried separately. If Telegram accepts a message but its
  response is lost, a duplicate notification is possible; duplicate VM creation
  is not triggered by notification failures.
- Other authentication, configuration, quota, image, and permission errors stop
  the worker. Saved state remains available for inspection and resumption.

The worker only creates one compute instance and its boot disk/VNIC. It neither
creates paid fallback resources nor proves that the entire account bill is €0.
Existing services, past monthly usage, concurrent changes, and future traffic
are outside this script's cost checks. Keep any account-side resource quotas
and spending restrictions in force.

Offline tests:

```sh
scripts/oracle_vm/.venv/bin/python -m unittest discover -s scripts/oracle_vm -p 'test_*.py' -v
```
