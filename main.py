"""
Safe Oracle ARM capacity poller.

- Tries to launch exactly one VM.Standard.A1.Flex instance (2 OCPU / 12 GB).
- Waits 2 minutes between launch attempts.
- Checks before every attempt whether an A1 instance already exists,
  so it never creates a duplicate.
- Retries only on "Out of host capacity" and rate-limit (429) errors.
  Any other error (auth, quota, limit, bad subnet, ...) stops the run
  immediately instead of looping blindly for hours.
- Never prints OCIDs, keys, or config contents to the log.
- Sends a Telegram alert (own bot token, from env/secret only) when a
  server is created, already exists, or a hard error stops the run.
  The token is never logged, not even inside an error message.
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

import oci

SHAPE = "VM.Standard.A1.Flex"
OCPUS = 2
MEMORY_GBS = 12
BOOT_VOLUME_GBS = 50
RETRY_GAP_SECONDS = 120  # 2 minute gap between attempts
MAX_DURATION_SECONDS = int(5.5 * 3600)  # one GitHub Actions run
INSTANCE_NAME = os.environ.get("INSTANCE_NAME", "free-arm-server").strip() or "free-arm-server"

# States in which an existing A1 instance still counts as "already have one".
ACTIVE_STATES = {
    "PROVISIONING",
    "STARTING",
    "RUNNING",
    "STOPPING",
    "STOPPED",
    "CREATING_IMAGE",
}

SSH_KEY_RE = re.compile(
    r"^(ssh-rsa|ssh-ed25519|ecdsa-sha2-nistp256|ecdsa-sha2-nistp384|"
    r"ecdsa-sha2-nistp521|sk-ssh-ed25519@openssh\.com|"
    r"sk-ecdsa-sha2-nistp256@openssh\.com)\s+[A-Za-z0-9+/=]+"
)


def log(message):
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def validate_ssh_key(ssh_key):
    """Fail fast: never create a server you cannot log in to."""
    if not ssh_key:
        raise SystemExit(
            "SSH_PUBLIC_KEY secret khali hai. Bina SSH key ke server banega "
            "lekin login nahi hoga, isliye ruk raha hu."
        )
    if not SSH_KEY_RE.match(ssh_key):
        raise SystemExit(
            "SSH_PUBLIC_KEY sahi format me nahi lag rahi "
            "(ssh-ed25519 / ssh-rsa se shuru honi chahiye). Ruk raha hu."
        )
    return ssh_key


OCID_RE = re.compile(r"ocid1\.[A-Za-z0-9._\-]+")
BOT_TOKEN_RE = re.compile(r"\d{5,}:[A-Za-z0-9_\-]{20,}")


def sanitize(text):
    """Strip OCIDs and anything token-shaped before logging/alerting."""
    text = OCID_RE.sub("[ocid]", str(text))
    text = BOT_TOKEN_RE.sub("[token]", text)
    return text[:500]


def now_ist():
    return datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%d %b, %I:%M %p IST")


def validate_telegram(token, chat_id):
    """Both or neither. Half-configured alerts fail fast, before the run."""
    if bool(token) != bool(chat_id):
        raise SystemExit(
            "TELEGRAM_BOT_TOKEN aur TELEGRAM_CHAT_ID dono set karo, "
            "ya dono khali rakho. Ek hi set hai, ruk raha hu."
        )
    return token, chat_id


def send_telegram(token, chat_id, text, opener=urllib.request.urlopen):
    """Send one Telegram message. Never logs the token or the URL.

    On failure only a generic line is logged: the raw exception can
    contain the full api.telegram.org URL with the bot token in it.
    """
    if not token or not chat_id:
        return False
    payload = json.dumps({
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }).encode("utf-8")
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with opener(request, timeout=15) as response:
            return response.status == 200
    except Exception:
        log("Telegram alert bhejna fail hua (token/chat id check karo).")
        return False


def load_config():
    config_path = os.path.expanduser("~/.oci/config")
    key_path = os.path.expanduser("~/.oci/key.pem")
    if not os.path.isfile(config_path) or not os.path.isfile(key_path):
        raise SystemExit("~/.oci/config ya ~/.oci/key.pem nahi mila. Secrets check karo.")
    config = oci.config.from_file(config_path)
    config["key_file"] = key_path
    for field in ("tenancy", "user", "fingerprint", "region"):
        if not config.get(field):
            raise SystemExit(f"OCI config me '{field}' missing hai. Ruk raha hu.")
    return config


def find_existing_arm_instance(compute_client, tenancy_id):
    """Return an existing A1 instance (any active state), or None."""
    instances = compute_client.list_instances(compartment_id=tenancy_id).data
    for instance in instances:
        if instance.shape == SHAPE and instance.lifecycle_state in ACTIVE_STATES:
            return instance
    return None


def choose_public_subnet(vcn_client, tenancy_id):
    """Pick a subnet that allows public IPs. Never pick a private one."""
    subnets = vcn_client.list_subnets(tenancy_id).data
    if not subnets:
        raise SystemExit(
            "Koi subnet nahi mila. Pehle Oracle Console me VCN/subnet banao."
        )
    for subnet in subnets:
        if not subnet.prohibit_public_ip_on_vnic:
            log(f"Public subnet mila: {subnet.display_name}")
            return subnet.id
    raise SystemExit(
        "Sirf private subnet mila, public IP wala subnet nahi hai. "
        "Console me public subnet banao, phir chalao."
    )


def choose_image(compute_client, tenancy_id):
    images = compute_client.list_images(
        compartment_id=tenancy_id,
        shape=SHAPE,
        operating_system="Canonical Ubuntu",
        sort_by="TIMECREATED",
        sort_order="DESC",
    ).data
    if not images:
        raise SystemExit("Ubuntu ARM image nahi mili. Ruk raha hu.")
    log(f"Image: {images[0].display_name}")
    return images[0].id


def is_capacity_error(error):
    message = (error.message or "").lower()
    return "out of host capacity" in message


def is_rate_limit_error(error):
    return error.status == 429 or "toomanyrequests" in (error.code or "").lower()


def build_launch_details(tenancy_id, ad_name, subnet_id, image_id, ssh_key):
    return oci.core.models.LaunchInstanceDetails(
        compartment_id=tenancy_id,
        availability_domain=ad_name,
        shape=SHAPE,
        shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
            ocpus=OCPUS,
            memory_in_gbs=MEMORY_GBS,
        ),
        source_details=oci.core.models.InstanceSourceViaImageDetails(
            image_id=image_id,
            boot_volume_size_in_gbs=BOOT_VOLUME_GBS,
        ),
        create_vnic_details=oci.core.models.CreateVnicDetails(
            subnet_id=subnet_id,
            assign_public_ip=True,
        ),
        display_name=INSTANCE_NAME,
        metadata={"ssh_authorized_keys": ssh_key},
    )


def run(compute_client, identity_client, vcn_client, tenancy_id, ssh_key,
        sleep_fn=time.sleep, now_fn=time.time,
        max_duration=MAX_DURATION_SECONDS, gap=RETRY_GAP_SECONDS,
        account_label="Oracle", telegram_token="", telegram_chat_id="",
        alert_on_start=False):
    def notify(text):
        send_telegram(telegram_token, telegram_chat_id, text)

    if alert_on_start:
        notify(
            f"▶️ Oracle poller start ho gaya\n"
            f"Account: {account_label}\n"
            f"Server: {OCPUS} OCPU / {MEMORY_GBS} GB, har {gap // 60} minute me try\n"
            f"Time: {now_ist()}"
        )
    ad_names = [ad.name for ad in
                identity_client.list_availability_domains(tenancy_id).data]
    if not ad_names:
        raise SystemExit("Koi Availability Domain nahi mila.")
    log(f"Availability Domains: {ad_names}")

    subnet_id = choose_public_subnet(vcn_client, tenancy_id)
    image_id = choose_image(compute_client, tenancy_id)

    log(f"Poller start: {OCPUS} OCPU / {MEMORY_GBS} GB, har {gap // 60} minute me 1 attempt.")
    start = now_fn()
    attempt = 0
    rate_limit_waits = 0

    while now_fn() - start < max_duration:
        # Duplicate protection: checked before EVERY attempt, so even if a
        # server gets created by some other route mid-run, we stop.
        existing = find_existing_arm_instance(compute_client, tenancy_id)
        if existing is not None:
            log(
                f"A1 server pehle se hai: {existing.display_name} "
                f"({existing.lifecycle_state}). Dusra nahi bana raha, ruk gaya."
            )
            notify(
                f"✅ Oracle server pehle se hai\n"
                f"Account: {account_label}\n"
                f"Name: {existing.display_name} ({existing.lifecycle_state})\n"
                f"Time: {now_ist()}\n"
                f"GitHub workflow disable kar do, warna ye alert har run aayega."
            )
            return "exists"

        ad_name = ad_names[attempt % len(ad_names)]
        attempt += 1
        log(f"Attempt #{attempt} on {ad_name}...")

        try:
            response = compute_client.launch_instance(
                build_launch_details(tenancy_id, ad_name, subnet_id, image_id, ssh_key)
            )
            instance = response.data
            log("=" * 50)
            log("Server ban gaya!")
            log(f"Name: {instance.display_name} | State: {instance.lifecycle_state}")
            log("Public IP Oracle Console me instance page par milega.")
            log("=" * 50)
            notify(
                f"🎉 Oracle server ban gaya!\n"
                f"Account: {account_label}\n"
                f"Name: {instance.display_name} ({instance.lifecycle_state})\n"
                f"Size: {OCPUS} OCPU / {MEMORY_GBS} GB\n"
                f"Time: {now_ist()}\n"
                f"Public IP Oracle Console me instance page par milega. "
                f"GitHub workflow disable kar do."
            )
            return "created"
        except oci.exceptions.ServiceError as error:
            if is_capacity_error(error):
                rate_limit_waits = 0
                log(f"Capacity nahi mili ({ad_name}). {gap // 60} minute wait...")
                sleep_fn(gap)
            elif is_rate_limit_error(error):
                # Back off harder on rate limits: 2, 4, 8... max 10 minute.
                rate_limit_waits += 1
                wait = min(gap * (2 ** (rate_limit_waits - 1)), 600)
                log(f"Rate limit (429). {wait // 60} minute wait...")
                sleep_fn(wait)
            else:
                # Auth / quota / limit / config error: retrying will not fix
                # it, and blind retries can get the account throttled.
                log(f"Ruk raha hu, ye capacity error nahi hai: "
                    f"[{error.status} {error.code}] {sanitize(error.message)}")
                notify(
                    f"⚠️ Oracle poller ruk gaya\n"
                    f"Account: {account_label}\n"
                    f"Error: [{error.status} {error.code}] {sanitize(error.message)}\n"
                    f"Time: {now_ist()}\n"
                    f"Ye capacity error nahi hai, check karna padega."
                )
                return "error"

    log("Is run ka time khatm. Agla scheduled run phir try karega.")
    return "timeout"


def main():
    ssh_key = validate_ssh_key(os.environ.get("SSH_PUBLIC_KEY", "").strip())
    telegram_token, telegram_chat_id = validate_telegram(
        os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
        os.environ.get("TELEGRAM_CHAT_ID", "").strip(),
    )
    account_label = os.environ.get("ACCOUNT_LABEL", "Oracle").strip() or "Oracle"
    alert_on_start = os.environ.get("ALERT_ON_START", "").strip().lower() in ("1", "true")
    config = load_config()
    tenancy_id = config["tenancy"]

    compute_client = oci.core.ComputeClient(config)
    identity_client = oci.identity.IdentityClient(config)
    vcn_client = oci.core.VirtualNetworkClient(config)

    log("Oracle Cloud se connect ho rahe hain...")
    result = run(
        compute_client, identity_client, vcn_client, tenancy_id, ssh_key,
        account_label=account_label,
        telegram_token=telegram_token,
        telegram_chat_id=telegram_chat_id,
        alert_on_start=alert_on_start,
    )
    # Capacity na milna normal hai, workflow fail nahi karna.
    # Sirf asli error (auth/quota/config) par fail karo taaki pata chale.
    return 1 if result == "error" else 0


if __name__ == "__main__":
    sys.exit(main())
