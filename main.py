"""
GitHub Actions se Oracle stack par Apply karwane wala poller.

Ye direct naya server NAHI banata. Ye sirf pehle se bane hue Resource
Manager stack (jisme SSH key, shape, subnet sab pehle se set hai) par
baar-baar Apply job chalata hai, jab tak capacity milkar server na ban
jaye.

- Har Apply job khatm hone ke baad 2 minute gap, phir agli try.
  Rate limit (429) aaye to gap apne aap 2 → 3 → 4 minute badhta hai
  (max 10), aur Apply job safal bante hi wapas 2 minute ho jata hai.
- Saare alert Telegram par: start, capacity fail, rate limit,
  server ready, error, run khatm.
- Ek time par ek hi Apply job: pehle se koi job chal raha hai to usi ka
  wait karta hai, dusra nahi banata.
- Apply SUCCEEDED ho jaye to ruk jata hai aur Telegram alert bhejta hai.
- Capacity / rate-limit par retry, asli error (auth/config) par ruk kar
  alert bhejta hai.
- Log/alert me koi OCID, key ya bot token nahi chhapta.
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

RETRY_GAP_SECONDS = 120  # 2 minute gap har Apply try ke beech
JOB_POLL_SECONDS = 30
MAX_DURATION_SECONDS = int(5.5 * 3600)  # ek GitHub Actions run

RUNNING_STATES = {"ACCEPTED", "IN_PROGRESS", "CANCELING"}
FAILED_STATES = {"FAILED", "CANCELED"}


def log(message):
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


OCID_RE = re.compile(r"ocid1\.[A-Za-z0-9._\-]+")
BOT_TOKEN_RE = re.compile(r"\d{5,}:[A-Za-z0-9_\-]{20,}")


def sanitize(text):
    text = OCID_RE.sub("[ocid]", str(text))
    text = BOT_TOKEN_RE.sub("[token]", text)
    return text[:500]


def now_ist():
    return datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%d %b, %I:%M %p IST")


def validate_telegram(token, chat_id):
    if bool(token) != bool(chat_id):
        raise SystemExit(
            "TELEGRAM_BOT_TOKEN aur TELEGRAM_CHAT_ID dono set karo, "
            "ya dono khali rakho. Ek hi set hai, ruk raha hu."
        )
    return token, chat_id


def send_telegram(token, chat_id, text, opener=urllib.request.urlopen):
    """Ek Telegram message bhejo. Token/URL kabhi log nahi hota."""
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
    except urllib.error.HTTPError as error:
        # Sirf Telegram ka error code/description chhapo, token wala URL kabhi nahi.
        description = ""
        try:
            description = json.loads(error.read().decode("utf-8")).get("description", "")
        except Exception:
            pass
        log(f"Telegram alert fail: HTTP {error.code} {sanitize(description)} "
            f"(token/chat id check karo, bot ko pehle /start bheja hai na?)")
        return False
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


def find_stack(rm_client, tenancy_id, stack_name):
    stacks = rm_client.list_stacks(compartment_id=tenancy_id).data
    for stack in stacks:
        if stack.display_name == stack_name and stack.lifecycle_state == "ACTIVE":
            return stack
    names = [s.display_name for s in stacks]
    raise SystemExit(f"Stack '{stack_name}' nahi mila. Mile hue stack: {names}")


def latest_apply_job(rm_client, tenancy_id, stack_id):
    jobs = rm_client.list_jobs(
        compartment_id=tenancy_id, stack_id=stack_id,
        sort_by="TIMECREATED", sort_order="DESC", limit=10,
    ).data
    apply_jobs = [j for j in jobs if j.operation == "APPLY"]
    if not apply_jobs:
        return None
    # time_created sabse naya pehle rakho (None wale akhir me)
    apply_jobs.sort(key=lambda j: str(j.time_created or ""), reverse=True)
    return apply_jobs[0]


def create_apply_job(rm_client, stack_id):
    details = oci.resource_manager.models.CreateJobDetails(
        stack_id=stack_id,
        display_name="github-auto-apply",
        operation="APPLY",
        job_operation_details=oci.resource_manager.models.CreateApplyJobOperationDetails(
            operation="APPLY",
            execution_plan_strategy="AUTO_APPROVED",
        ),
    )
    return rm_client.create_job(details).data


def is_retryable_failure(text):
    lowered = str(text).lower()
    return any(word in lowered for word in (
        "out of host capacity",
        "capacity",
        "toomanyrequests",
        "too many requests",
        "429",
        "internalerror",
        "internal error",
        "service unavailable",
        "503",
        # Capacity fail par Oracle aksar sirf ye generic code deta hai,
        # asli wajah (Out of host capacity) job log me hoti hai.
        "terraform_execution_error",
        "terraform configuration",
    ))


def failure_reason(rm_client, job):
    """Job log se asli wajah nikalo (capacity wagera). Fail ho to khali."""
    try:
        entries = rm_client.get_job_logs(
            job.id, level_greater_than_or_equal_to="ERROR", limit=50,
        ).data
    except Exception:
        return ""
    messages = [str(getattr(e, "message", "") or "") for e in entries]
    for message in messages:
        if "capacity" in message.lower():
            return sanitize(message)[:300]
    for message in reversed(messages):
        if message.strip():
            return sanitize(message)[:300]
    return ""


def run(rm_client, tenancy_id, stack_name,
        sleep_fn=time.sleep, now_fn=time.time,
        max_duration=MAX_DURATION_SECONDS, gap=RETRY_GAP_SECONDS,
        account_label="Oracle", telegram_token="", telegram_chat_id="",
        alert_on_start=False):
    def notify(text):
        send_telegram(telegram_token, telegram_chat_id, text)

    stack = find_stack(rm_client, tenancy_id, stack_name)
    log(f"Stack mila: {stack.display_name} ({account_label})")

    # Saare alert Telegram par jayenge: start, capacity fail, rate limit,
    # server ready, error, run khatm.
    notify(
        f"▶️ Stack Apply poller start ho gaya\n"
        f"Account: {account_label}\n"
        f"Stack: {stack_name}\n"
        f"Har {gap // 60} minute gap par Apply try hoga\n"
        f"Rate limit aaya to gap apne aap badhega: 2 → 3 → 4 minute...\n"
        f"Time: {now_ist()}"
    )

    start = now_fn()
    attempt = 0
    current_gap = gap  # rate limit par +1 minute, safal Apply par wapas 2

    def handle_rate_limit():
        nonlocal current_gap
        current_gap = min(current_gap + 60, 600)  # 2 → 3 → 4 ... max 10
        log(f"Rate limit (429). Gap ab {current_gap // 60} minute, wait...")
        notify(
            f"⏳ Rate limit aa gaya (429)\n"
            f"Account: {account_label}\n"
            f"Gap apne aap {current_gap // 60} minute kar diya hai\n"
            f"Agli Apply try {current_gap // 60} minute baad\n"
            f"Time: {now_ist()}"
        )
        sleep_fn(current_gap)

    while now_fn() - start < max_duration:
        # Pehle dekho: koi Apply job chal to nahi raha, ya pehle hi
        # succeed to nahi ho gaya. Duplicate Apply kabhi nahi.
        try:
            latest = latest_apply_job(rm_client, tenancy_id, stack.id)
        except oci.exceptions.ServiceError as error:
            if error.status == 429:
                handle_rate_limit()
                continue
            log(f"Ruk raha hu: [{error.status} {error.code}] {sanitize(error.message)}")
            notify(
                f"⚠️ Stack Apply poller ruk gaya\n"
                f"Account: {account_label}\n"
                f"Error: [{error.status} {error.code}] {sanitize(error.message)}\n"
                f"Time: {now_ist()}"
            )
            return "error"

        if latest is not None and latest.lifecycle_state == "SUCCEEDED":
            log("Apply pehle hi SUCCEEDED hai. Server ban chuka hoga, ruk gaya.")
            notify(
                f"🎉 Oracle server ban gaya! (Stack Apply SUCCEEDED)\n"
                f"Account: {account_label}\n"
                f"Stack: {stack_name}\n"
                f"Time: {now_ist()}\n"
                f"Public IP Oracle Console me instance page par milega. "
                f"GitHub workflow disable kar do."
            )
            return "succeeded"

        if latest is not None and latest.lifecycle_state in RUNNING_STATES:
            log(f"Apply job pehle se chal raha hai ({latest.lifecycle_state}), wait...")
            sleep_fn(JOB_POLL_SECONDS)
            continue

        attempt += 1
        log(f"Apply attempt #{attempt} ({account_label})...")
        try:
            job = create_apply_job(rm_client, stack.id)
            current_gap = gap  # Apply job ban gaya, gap wapas 2 minute
        except oci.exceptions.ServiceError as error:
            if error.status == 429 or "toomanyrequests" in (error.code or "").lower():
                handle_rate_limit()
                continue
            if error.status == 409:
                log("Ek job pehle se chal raha hai (409). Wait karke phir check karunga.")
                notify(
                    f"ℹ️ Ek Apply job pehle se chal raha hai\n"
                    f"Account: {account_label}\n"
                    f"{current_gap // 60} minute baad phir check karunga\n"
                    f"Time: {now_ist()}"
                )
                sleep_fn(current_gap)
                continue
            log(f"Ruk raha hu: [{error.status} {error.code}] {sanitize(error.message)}")
            notify(
                f"⚠️ Stack Apply poller ruk gaya\n"
                f"Account: {account_label}\n"
                f"Error: [{error.status} {error.code}] {sanitize(error.message)}\n"
                f"Time: {now_ist()}\n"
                f"Ye capacity error nahi hai, check karna padega."
            )
            return "error"

        # Job khatm hone tak poll karo
        while now_fn() - start < max_duration:
            sleep_fn(JOB_POLL_SECONDS)
            try:
                job = rm_client.get_job(job.id).data
            except oci.exceptions.ServiceError as error:
                log(f"Job status check fail: [{error.status}] {sanitize(error.message)}")
                continue
            log(f"Job status: {job.lifecycle_state}")
            if job.lifecycle_state == "SUCCEEDED":
                notify(
                    f"🎉 Oracle server ban gaya! (Stack Apply SUCCEEDED)\n"
                    f"Account: {account_label}\n"
                    f"Stack: {stack_name}\n"
                    f"Time: {now_ist()}\n"
                    f"Public IP Oracle Console me instance page par milega. "
                    f"GitHub workflow disable kar do."
                )
                return "succeeded"
            if job.lifecycle_state in FAILED_STATES:
                failure = sanitize(getattr(job, "failure_details", "") or "")
                reason = failure_reason(rm_client, job)
                log(f"Apply fail: {reason or failure or job.lifecycle_state}")
                if failure and not is_retryable_failure(failure + " " + reason):
                    notify(
                        f"⚠️ Stack Apply fail ho gaya, retry nahi kar raha\n"
                        f"Account: {account_label}\n"
                        f"Stack: {stack_name}\n"
                        f"Error: {reason or failure}\n"
                        f"Time: {now_ist()}"
                    )
                    return "error"
                title = ("❌ Capacity nahi mili, Apply fail"
                         if "capacity" in (failure + reason).lower()
                         else "❌ Apply fail (Terraform error, capacity ho sakti hai)")
                notify(
                    f"{title}\n"
                    f"Account: {account_label}\n"
                    f"Attempt: #{attempt}\n"
                    + (f"Wajah: {reason}\n" if reason else "")
                    + f"Agli try {current_gap // 60} minute baad\n"
                    f"Time: {now_ist()}"
                )
                break

        log(f"{current_gap // 60} minute wait, phir agli Apply try...")
        sleep_fn(current_gap)

    log("Is run ka time khatm. Agla scheduled run phir try karega.")
    notify(
        f"🕐 Is run ka time khatm ho gaya\n"
        f"Account: {account_label}\n"
        f"Total Apply attempts: {attempt}\n"
        f"Agla scheduled run apne aap phir try karega\n"
        f"Time: {now_ist()}"
    )
    return "timeout"


def main():
    telegram_token, telegram_chat_id = validate_telegram(
        os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
        os.environ.get("TELEGRAM_CHAT_ID", "").strip(),
    )
    account_label = os.environ.get("ACCOUNT_LABEL", "Oracle").strip() or "Oracle"
    stack_name = os.environ.get("STACK_NAME", "").strip()
    if not stack_name:
        raise SystemExit("STACK_NAME set nahi hai. Workflow me stack ka naam do.")
    alert_on_start = os.environ.get("ALERT_ON_START", "").strip().lower() in ("1", "true")

    config = load_config()
    rm_client = oci.resource_manager.ResourceManagerClient(config)

    log(f"Oracle Cloud se connect ho rahe hain ({account_label})...")
    result = run(
        rm_client, config["tenancy"], stack_name,
        account_label=account_label,
        telegram_token=telegram_token,
        telegram_chat_id=telegram_chat_id,
        alert_on_start=alert_on_start,
    )
    # Capacity na milna normal hai; sirf asli error par workflow fail karo.
    return 1 if result == "error" else 0


if __name__ == "__main__":
    sys.exit(main())
