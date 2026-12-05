#!/usr/bin/env python3
"""Conservative OCI A1 capacity retry worker. Default mode is read-only."""
import argparse
import fcntl
import hashlib
import json
import logging
import os
import random
import sys
import time
import uuid
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import oci
from dotenv import load_dotenv

HERE = Path(__file__).resolve().parent
LOG = logging.getLogger("oracle-vm")
SHAPE = "VM.Standard.A1.Flex"
# Conservative documented Always Free allocation, checked 2026-10-18.
FREE_CPU, FREE_RAM, FREE_STORAGE = 2, 12, 200
TOKEN_MAX_AGE = 23 * 3600  # Stop before OCI's 24-hour idempotency window expires.


class Halt(Exception):
    pass


def all_pages(method, *args, **kwargs):
    return oci.pagination.list_call_get_all_results(method, *args, **kwargs).data


def select_shape(preferences):
    for cpu, ram in preferences:
        if cpu > FREE_CPU or ram > FREE_RAM:
            LOG.warning("Skipping %s OCPUs / %s GB: exceeds documented Always Free limit", cpu, ram)
        elif cpu >= 1 and ram >= cpu and ram <= cpu * 64:
            return cpu, ram
    raise Halt("No requested shape size fits the documented Always Free allocation.")


def save_state(path, state):
    temp = path.with_suffix(".tmp")
    with open(temp, "w", opener=lambda p, flags: os.open(p, flags, 0o600)) as f:
        json.dump(state, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    temp.replace(path)


def classify(error):
    if isinstance(error, oci.exceptions.ServiceError):
        if error.status == 429:
            return "rate"
        msg = error.message.lower()
        if error.status in (500, 503) and any(s in msg for s in (
                "out of host capacity", "out of capacity", "out of hostcapacity")):
            return "capacity"
        if error.status >= 500:
            return "uncertain"
    if isinstance(error, (oci.exceptions.RequestException, TimeoutError, ConnectionError)):
        return "uncertain"
    return "fatal"


def delay(attempt, base, error=None):
    seconds = min(900, base * 2 ** min(attempt, 4) + random.uniform(1, 30))
    if error is not None:
        try:
            seconds = max(seconds, float(error.headers.get("retry-after", 0)))
        except (AttributeError, TypeError, ValueError):
            pass
    LOG.info("Waiting %.0f seconds", seconds)
    time.sleep(seconds)


class Cloud:
    def __init__(self, settings):
        self.s = settings
        try:
            self.cfg = oci.config.from_file(profile_name=settings.get("profile", "DEFAULT"))
        except (OSError, oci.exceptions.ConfigFileNotFound, oci.exceptions.ProfileNotFound, oci.exceptions.InvalidConfig):
            raise Halt("OCI auth missing/invalid. Configure ~/.oci/config and its API signing key first.") from None
        self.cfg["region"] = settings["region"]
        self.root = self.cfg["tenancy"]
        self.identity = oci.identity.IdentityClient(self.cfg)
        self.compute, self.network, self.storage = self.clients(settings["region"])

    def clients(self, region):
        cfg = dict(self.cfg, region=region)
        opts = {"retry_strategy": oci.retry.NoneRetryStrategy(), "timeout": (10, 60)}
        return (oci.core.ComputeClient(cfg, **opts), oci.core.VirtualNetworkClient(cfg, **opts),
                oci.core.BlockstorageClient(cfg, **opts))

    def inventory(self):
        regions = all_pages(self.identity.list_region_subscriptions, self.root)
        home = [r.region_name for r in regions if r.is_home_region]
        if home != [self.s["region"]]:
            raise Halt("Stockholm must be the tenancy home region for Always Free resources.")
        # ANY requires tenancy-wide inspect permissions; ACCESSIBLE could omit resources.
        compartments = [self.root] + [c.id for c in all_pages(
            self.identity.list_compartments, self.root, compartment_id_in_subtree=True,
            access_level="ANY", lifecycle_state="ACTIVE")]
        instances, storage = [], 0
        ads = all_pages(self.identity.list_availability_domains, self.root)
        for region in regions:
            compute, _, block = self.clients(region.region_name)
            for compartment in compartments:
                instances += all_pages(compute.list_instances, compartment)
                if region.region_name == self.s["region"]:
                    for volume in all_pages(block.list_volumes, compartment_id=compartment):
                        if volume.lifecycle_state != "TERMINATED":
                            storage += volume.size_in_gbs
                    for ad in ads:
                        for volume in all_pages(block.list_boot_volumes, availability_domain=ad.name, compartment_id=compartment):
                            if volume.lifecycle_state != "TERMINATED":
                                storage += volume.size_in_gbs
        return instances, storage, ads

    def discover(self, ads, cpu, ram):
        ad = unique([a for a in ads if a.name.endswith(self.s["availability_domain_suffix"])], "AD")
        vcn = unique([v for v in all_pages(self.network.list_vcns, self.root)
                      if v.display_name == self.s["vcn_name"] and v.lifecycle_state == "AVAILABLE"], "VCN")
        subnet = unique([s for s in all_pages(self.network.list_subnets, self.root, vcn_id=vcn.id)
                         if s.display_name == self.s["subnet_name"] and s.lifecycle_state == "AVAILABLE"], "subnet")
        if subnet.prohibit_public_ip_on_vnic or (subnet.availability_domain and subnet.availability_domain != ad.name):
            raise Halt("Subnet must permit public IPv4 and match the requested AD.")
        routes = self.network.get_route_table(subnet.route_table_id).data.route_rules
        gateways = all_pages(self.network.list_internet_gateways, self.root, vcn_id=vcn.id)
        enabled = {g.id for g in gateways if g.is_enabled and g.lifecycle_state == "AVAILABLE"}
        if not any(r.destination == "0.0.0.0/0" and r.network_entity_id in enabled for r in routes):
            raise Halt("Subnet needs a 0.0.0.0/0 route to an enabled internet gateway. Configure it in OCI.")
        # Platform images only. Pin the requested build, OS and A1 compatibility; no paid/custom image fallback.
        images = all_pages(self.compute.list_images, self.root, shape=SHAPE,
                          operating_system="Canonical Ubuntu", operating_system_version="24.04")
        image = unique([i for i in images if i.compartment_id is None and i.lifecycle_state == "AVAILABLE"
                        and i.display_name.startswith("Canonical-Ubuntu-24.04-aarch64-")
                        and i.display_name.endswith(self.s["image_build"])], "Ubuntu ARM platform image")
        public_key = Path(self.s["ssh_public_key_path"]).expanduser().read_text().strip()
        if not public_key.startswith("ssh-ed25519 ") or "PRIVATE KEY" in public_key:
            raise Halt("Expected an ED25519 SSH public key (.pub).")
        details = oci.core.models.LaunchInstanceDetails(
            compartment_id=self.root, availability_domain=ad.name,
            display_name=self.s["display_name"], shape=SHAPE,
            shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(ocpus=cpu, memory_in_gbs=ram),
            source_details=oci.core.models.InstanceSourceViaImageDetails(
                image_id=image.id, boot_volume_size_in_gbs=50, boot_volume_vpus_per_gb=10),
            create_vnic_details=oci.core.models.CreateVnicDetails(subnet_id=subnet.id, assign_public_ip=True),
            metadata={"ssh_authorized_keys": public_key})
        return self.compute.base_client.sanitize_for_serialization(details)


def unique(items, label):
    if len(items) != 1:
        raise Halt(f"Expected exactly one {label}; found {len(items)}. No launch attempted.")
    return items[0]


def check_allocation(instances, storage, cpu, ram, job):
    matches = [i for i in instances if (i.freeform_tags or {}).get("capacity-worker") == job]
    if len(matches) > 1:
        raise Halt("Multiple matching instances exist; inspect OCI manually.")
    if matches:
        if matches[0].lifecycle_state in ("TERMINATED", "TERMINATING"):
            raise Halt("Worker instance was terminated; refusing to recreate automatically.")
        return matches[0]
    # 2/12 uses the complete free allocation. Stopped/terminating instances still block launch.
    if any(i.shape == SHAPE and i.lifecycle_state != "TERMINATED" for i in instances):
        raise Halt("An A1 instance already exists in the tenancy. Refusing to consume additional allocation.")
    if storage + 50 > FREE_STORAGE:
        raise Halt(f"Boot + block storage would exceed {FREE_STORAGE} GB ({storage} GB already allocated).")
    if cpu > FREE_CPU or ram > FREE_RAM:
        raise Halt("Requested compute exceeds free allocation.")
    return None


def telegram(method, extra=None):
    token, chat = os.getenv("BOT_TOKEN"), os.getenv("ADMIN_USER_ID")
    if not token or not chat or not chat.isdigit():
        raise Halt("BOT_TOKEN and a positive ADMIN_USER_ID are required in the repository .env.")
    req = Request(f"https://api.telegram.org/bot{token}/{method}",
                  data=urlencode({"chat_id": chat, **(extra or {})}).encode())
    try:
        with urlopen(req, timeout=30) as response:
            result = json.load(response)
    except (HTTPError, URLError, TimeoutError):
        # Never expose exception URLs: Telegram's token is part of the URL.
        raise Halt("Telegram request failed. Check bot token and start a private chat with the bot.") from None
    if not result.get("ok"):
        raise Halt("Telegram rejected the request; check the bot's private chat access.")
    return result["result"]


def run(settings, state_path, launch):
    cpu, ram = select_shape(settings["shape_preferences"])
    base = settings.get("retry_seconds", 300)
    if base < 60:
        raise Halt("Retry interval must be at least 60 seconds.")
    fingerprint = hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    if state and state.get("config_hash") != fingerprint:
        raise Halt("Configuration changed since the previous run. Inspect saved launch state before changing it.")
    if state.get("notified"):
        LOG.info("Already provisioned and notified: %s", state["instance_id"])
        return
    cloud = Cloud(settings)
    telegram("getChat")  # Read-only: validate destination before any resource creation.
    attempt = 0
    while True:
        try:
            if state.get("instance_id"):
                instance = cloud.compute.get_instance(state["instance_id"]).data
            else:
                instances, storage, ads = cloud.inventory()
                instance = check_allocation(instances, storage, cpu, ram, state.get("job", ""))
                if not instance:
                    if state.get("pending"):
                        if time.time() - state["token_created"] >= TOKEN_MAX_AGE:
                            raise Halt("Unresolved launch is approaching token expiry. Inspect OCI; no new token will be generated.")
                        details = state["details"]  # Byte-equivalent request across retries/restarts.
                    else:
                        details = cloud.discover(ads, cpu, ram)
                    LOG.info("Preflight passed: %s OCPUs, %s GB RAM, 50 GB boot; existing storage %s GB", cpu, ram, storage)
                    if not launch:
                        print(json.dumps(details, indent=2))
                        LOG.info("Read-only check complete. Use --run to provision.")
                        return
                    if not state:
                        state = {"config_hash": fingerprint, "job": str(uuid.uuid4())}
                    may_have_launched = state.get("pending", False)
                    if not state.get("pending"):
                        details["freeformTags"] = {"capacity-worker": state["job"]}
                        state.update(token=str(uuid.uuid4()), token_created=time.time(), details=details, pending=True)
                        save_state(state_path, state)  # Must reach disk BEFORE the network call.
                    try:
                        instance = cloud.compute.launch_instance(details, opc_retry_token=state["token"]).data
                    except Exception as exc:
                        kind = classify(exc)
                        if kind in ("capacity", "rate") and not may_have_launched:
                            state["pending"] = False  # Explicit rejection: no resource was accepted.
                            save_state(state_path, state)
                        raise
            state["instance_id"] = instance.id
            if launch:
                save_state(state_path, state)
            if instance.lifecycle_state in ("TERMINATED", "TERMINATING"):
                raise Halt("Created instance is terminating. No replacement will be launched.")
            if instance.lifecycle_state != "RUNNING":
                LOG.info("Instance %s is %s; no further launches", instance.id, instance.lifecycle_state)
                time.sleep(30)
                continue
            # A notification failure retains instance_id; notification retries never launch compute.
            attachments = all_pages(cloud.compute.list_vnic_attachments, cloud.root, instance_id=instance.id)
            addresses = [cloud.network.get_vnic(a.vnic_id).data.public_ip
                         for a in attachments if a.lifecycle_state == "ATTACHED"]
            message = (f"OCI VM is RUNNING\n{instance.display_name}\n{instance.id}\n"
                       f"Region: {settings['region']}\n{cpu} OCPUs / {ram} GB RAM\n"
                       f"Public IPv4: {', '.join(a for a in addresses if a) or 'not available'}")
            if not launch:
                LOG.info("Existing worker instance is RUNNING. Use --run to send pending notification.")
                return
            try:
                telegram("sendMessage", {"text": message})
            except Halt:
                LOG.warning("VM is RUNNING; Telegram delivery failed. Retrying notification only in 60s.")
                time.sleep(60)
                continue
            state["notified"] = True
            save_state(state_path, state)
            LOG.info("VM is RUNNING; Telegram notification delivered. %s", instance.id)
            return
        except Halt:
            raise
        except Exception as exc:  # noqa: BLE001 - stop safely without exposing credentials in SDK errors
            kind = classify(exc)
            if kind == "fatal":
                if isinstance(exc, oci.exceptions.ServiceError):
                    raise Halt(f"OCI rejected request: HTTP {exc.status}, code {exc.code}. No automatic retry.") from None
                raise Halt(f"Unexpected {type(exc).__name__}; stopped with launch state preserved.") from None
            LOG.warning("OCI %s; retrying with saved launch state", kind)
            if not launch:
                raise Halt("Read-only check interrupted by a transient OCI error. Run check again.") from None
            delay(attempt, base, exc)
            attempt += 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=HERE / "config.json")
    parser.add_argument("--state", type=Path, default=HERE / "state.json")
    parser.add_argument("--run", action="store_true", help="Launch/retry and notify; default is read-only check")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    load_dotenv(HERE.parent.parent / ".env")
    try:
        # A shared lock protects this machine. Never run a second worker/state path for this tenancy.
        with args.state.with_suffix(".lock").open("w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Halt("Another worker with this state path is already running.") from None
            run(json.loads(args.config.read_text()), args.state, args.run)
    except (Halt, OSError, ValueError) as exc:
        LOG.error("%s", exc)
        return 1
    except KeyboardInterrupt:
        LOG.info("Stopped. Rerun with the same config and state to resume safely.")
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
