"""
GitHub Actions se Oracle stack par Apply karwane wala poller.

Ye direct naya server NAHI banata. Ye sirf pehle se bane hue Resource
Manager stack (jisme SSH key, shape, subnet sab pehle se set hai) par
baar-baar Apply job chalata hai, jab tak capacity milkar server na ban
jaye.

- Dono account (Mumbai + Hyderabad) ek hi job me alag thread par chalte
  hain, isliye GitHub minutes bhi aadhe lagte hain aur Telegram command
  ek hi jagah se dono ko control karta hai.
- Har Apply job khatm hone ke baad 5 minute gap, phir agli try.
  Rate limit (429) aaye to sirf usi account ka gap 5 → 6 → 7 minute
  badhta hai (max 15), aur Apply job safal bante hi wapas base gap
  (5 minute) ho jata hai.
- Telegram se timing badal sakte ho (bot ko message bhejo):
    /gap 7        dono account ka gap 7 minute
    /mumbai 7     sirf Mumbai ka gap 7 minute
    /hyderabad 8  sirf Hyderabad ka gap 8 minute
    /badhao       dono ka gap +1 minute
    /kam          dono ka gap -1 minute
    /status       abhi ka gap aur attempt number
    /help         saare command
  Command sirf tumhari chat ID se chalega, kisi aur ka nahi.
- Saare alert Telegram par: start, capacity fail, rate limit,
  server ready, error, run khatm.
- Ek time par ek hi Apply job per account: pehle se koi job chal raha
  hai to usi ka wait karta hai, dusra nahi banata.
- Log/alert me koi OCID, key ya bot token nahi chhapta.
"""

import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

import oci

RETRY_GAP_SECONDS = 300  # 5 minute base gap har Apply try ke beech
MAX_GAP_SECONDS = 900    # rate limit par gap max 15 minute
JOB_POLL_SECONDS = 30
MAX_DURATION_SECONDS = int(5.5 * 3600)  # ek GitHub Actions run

RUNNING_STATES = {"ACCEPTED", "IN_PROGRESS", "CANCELING"}
FAILED_STATES = {"FAILED", "CANCELED"}

HELP_TEXT = (
    "🤖 Timing control command:\n"
    "/gap 7 — dono account ka gap 7 minute\n"
    "/mumbai 7 — sirf Mumbai ka gap 7 minute\n"
    "/hyderabad 8 — sirf Hyderabad ka gap 8 minute\n"
    "/badhao — dono ka gap +1 minute\n"
    "/kam — dono ka gap -1 minute\n"
    "/status — abhi ka gap aur attempt\n"
    "/help — ye list"
)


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


class GapState:
    """Ek account ka gap. Telegram command aur rate limit dono ise badalte hain."""

    def __init__(self, base_minutes=5):
        self._lock = threading.Lock()
        self.base_seconds = self._clamp(base_minutes * 60)
        self.current_seconds = self.base_seconds
        self.version = 0       # har badlav par badhta hai, wait turant adjust hota hai
        self.attempt = 0
        self.status = "start ho raha hai"

    @staticmethod
    def _clamp(seconds):
        return max(60, min(int(seconds), 1800))  # 1 se 30 minute ke beech

    @property
    def base_minutes(self):
        return self.base_seconds // 60

    @property
    def current_minutes(self):
        return self.current_seconds // 60

    def set_base(self, minutes):
        with self._lock:
            self.base_seconds = self._clamp(minutes * 60)
            self.current_seconds = self.base_seconds
            self.version += 1
            return self.base_minutes

    def adjust_base(self, delta_minutes):
        return self.set_base(self.base_minutes + delta_minutes)

    def rate_limit(self):
        """Rate limit par sirf is account ka gap +1 minute (max 15)."""
        with self._lock:
            self.current_seconds = min(self.current_seconds + 60, MAX_GAP_SECONDS)
            self.version += 1
            return self.current_minutes

    def reset(self):
        """Apply job safal ban gaya: gap wapas base par."""
        with self._lock:
            if self.current_seconds != self.base_seconds:
                self.current_seconds = self.base_seconds
                self.version += 1


def wait_gap(state, sleep_fn=time.sleep, now_fn=time.time):
    """Gap ka wait. Beech me Telegram se timing badli to wait turant adjust."""
    if sleep_fn is not time.sleep:
        sleep_fn(state.current_seconds)
        return
    start = now_fn()
    target = state.current_seconds
    version = state.version
    while now_fn() - start < target:
        sleep_fn(min(2, target - (now_fn() - start)))
        if state.version != version:
            version = state.version
            target = state.current_seconds
            log(f"Timing badal gayi, ab is try ka total wait {target // 60} minute.")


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


def parse_command(text):
    """Telegram message ko command me badlo. Samajh na aaye to None."""
    cleaned = re.sub(r"@\w+", "", str(text).strip().lower())
    cleaned = re.sub(r"\s+", " ", cleaned)
    if cleaned in ("/help", "help", "/start", "start"):
        return ("help", None, None)
    if cleaned in ("/status", "status"):
        return ("status", None, None)
    match = re.fullmatch(r"/?(mumbai|hyderabad|hyd) (\d{1,2})( min| minute| minutes)?", cleaned)
    if match:
        account = "Hyderabad" if match.group(1) in ("hyderabad", "hyd") else "Mumbai"
        return ("set", account, int(match.group(2)))
    match = re.fullmatch(r"/?gap (\d{1,2})( min| minute| minutes)?", cleaned)
    if match:
        return ("set", None, int(match.group(1)))
    match = re.fullmatch(r"(\d{1,2}) ?(min|minute|minutes)", cleaned)
    if match:
        return ("set", None, int(match.group(1)))
    if cleaned in ("/badhao", "badhao", "+1", "/plus", "plus"):
        return ("adjust", None, 1)
    if cleaned in ("/kam", "kam", "-1", "/minus", "minus"):
        return ("adjust", None, -1)
    match = re.fullmatch(r"/?(mumbai|hyderabad|hyd) (badhao|kam)", cleaned)
    if match:
        account = "Hyderabad" if match.group(1) in ("hyderabad", "hyd") else "Mumbai"
        return ("adjust", account, 1 if match.group(2) == "badhao" else -1)
    return None


def apply_command(text, states, notify):
    """Command chalao aur Telegram par jawab bhejo. states: label -> GapState."""
    parsed = parse_command(text)
    if parsed is None:
        return False
    action, account, value = parsed
    if action == "help":
        notify(HELP_TEXT)
        return True
    if action == "status":
        lines = ["📊 Abhi ki timing:"]
        for label, state in states.items():
            lines.append(
                f"{label}: gap {state.current_minutes} minute "
                f"(base {state.base_minutes}), attempt #{state.attempt}, {state.status}"
            )
        lines.append(f"Time: {now_ist()}")
        notify("\n".join(lines))
        return True
    targets = {account: states[account]} if account in states else dict(states)
    if action == "set":
        for state in targets.values():
            state.set_base(value)
    elif action == "adjust":
        for state in targets.values():
            state.adjust_base(value)
    names = " + ".join(targets.keys())
    gaps = ", ".join(f"{label} {state.base_minutes} minute"
                     for label, state in targets.items())
    log(f"Telegram command: {names} ka gap ab {gaps}")
    notify(f"✅ Timing set ho gayi\n{gaps}\nAgli try se yahi gap lagega.\nTime: {now_ist()}")
    return True


def telegram_listener(token, chat_id, states, stop_event,
                      opener=urllib.request.urlopen):
    """Bot ko aaye message suno. Sirf tumhari chat ID ke command chalenge."""
    def notify(text):
        send_telegram(token, chat_id, text, opener=opener)

    def get_updates(offset, timeout):
        query = urllib.parse.urlencode({
            "offset": offset, "timeout": timeout,
            "allowed_updates": json.dumps(["message"]),
        })
        request = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/getUpdates?{query}")
        with opener(request, timeout=timeout + 10) as response:
            return json.loads(response.read().decode("utf-8")).get("result", [])

    offset = 0
    try:
        # Purane pade message chhod do, sirf naye command lo.
        backlog = get_updates(-1, 0)
        if backlog:
            offset = backlog[-1]["update_id"] + 1
    except Exception:
        log("Telegram command listener: purane message skip nahi hue, aage badh raha hu.")
    log("Telegram command listener chalu hai. /help bhej kar command dekho.")
    while not stop_event.is_set():
        try:
            updates = get_updates(offset, 25)
        except Exception:
            # Token wala URL kabhi log mat karo.
            log("Telegram command check fail hua, 10 second baad phir try.")
            stop_event.wait(10)
            continue
        for update in updates:
            offset = update["update_id"] + 1
            message = update.get("message") or {}
            sender_chat = str((message.get("chat") or {}).get("id", ""))
            if sender_chat != str(chat_id):
                continue  # kisi aur ka command kabhi nahi chalega
            text = message.get("text") or ""
            if text:
                apply_command(text, states, notify)


def load_config(directory="~/.oci"):
    directory = os.path.expanduser(directory)
    config_path = os.path.join(directory, "config")
    key_path = os.path.join(directory, "key.pem")
    if not os.path.isfile(config_path) or not os.path.isfile(key_path):
        raise SystemExit(f"{directory}/config ya key.pem nahi mila. Secrets check karo.")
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


def is_rate_limit_error(error):
    """429 kabhi ServiceError, kabhi CircuitBreakerError ban kar aata hai."""
    text = f"{type(error).__name__} {error}".lower()
    return (
        getattr(error, "status", None) == 429
        or "toomanyrequests" in text
        or "too many requests" in text
        or "circuitbreaker" in text
    )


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
        gap_state=None):
    state = gap_state or GapState(gap // 60)

    def notify(text):
        send_telegram(telegram_token, telegram_chat_id, text)

    stack = find_stack(rm_client, tenancy_id, stack_name)
    log(f"Stack mila: {stack.display_name} ({account_label})")
    state.status = "Apply try chal rahi hai"

    notify(
        f"▶️ Stack Apply poller start ho gaya\n"
        f"Account: {account_label}\n"
        f"Stack: {stack_name}\n"
        f"Har {state.base_minutes} minute gap par Apply try hoga\n"
        f"Rate limit aaya to sirf is account ka gap badhega: "
        f"{state.base_minutes} → {state.base_minutes + 1} → {state.base_minutes + 2} minute...\n"
        f"Timing badalni ho to bot ko /gap 7 jaisa message bhejo, /help se saare command\n"
        f"Time: {now_ist()}"
    )

    start = now_fn()
    attempt = 0

    def handle_rate_limit():
        minutes = state.rate_limit()
        state.status = f"rate limit, {minutes} minute wait"
        log(f"Rate limit (429) {account_label}. Gap ab {minutes} minute, wait...")
        notify(
            f"⏳ Rate limit aa gaya (429)\n"
            f"Account: {account_label}\n"
            f"Gap apne aap {minutes} minute kar diya hai\n"
            f"Agli Apply try {minutes} minute baad\n"
            f"Time: {now_ist()}"
        )
        wait_gap(state, sleep_fn, now_fn)

    while now_fn() - start < max_duration:
        try:
            latest = latest_apply_job(rm_client, tenancy_id, stack.id)
        except Exception as error:
            if is_rate_limit_error(error):
                handle_rate_limit()
                continue
            state.status = "error, phir try karega"
            log(f"Latest job check fail ({account_label}): {sanitize(str(error))[:300]}")
            notify(
                f"⚠️ Apply check me error aaya, band nahi ho raha\n"
                f"Account: {account_label}\n"
                f"Error: {sanitize(str(error))[:300]}\n"
                f"{state.current_minutes} minute baad phir try karega\n"
                f"Time: {now_ist()}"
            )
            wait_gap(state, sleep_fn, now_fn)
            continue

        if latest is not None and latest.lifecycle_state == "SUCCEEDED":
            state.status = "server ban gaya"
            log(f"Apply pehle hi SUCCEEDED hai ({account_label}). Server ban chuka hoga.")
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
            state.status = "Apply job chal raha hai"
            log(f"Apply job pehle se chal raha hai ({account_label}, "
                f"{latest.lifecycle_state}), wait...")
            sleep_fn(JOB_POLL_SECONDS)
            continue

        attempt += 1
        state.attempt = attempt
        state.status = f"attempt #{attempt} chal raha hai"
        log(f"Apply attempt #{attempt} ({account_label})...")
        try:
            job = create_apply_job(rm_client, stack.id)
            state.reset()  # Apply job ban gaya, gap wapas base par
        except Exception as error:
            if is_rate_limit_error(error):
                handle_rate_limit()
                continue
            if getattr(error, "status", None) == 409:
                log(f"Ek job pehle se chal raha hai ({account_label}, 409). Wait...")
                notify(
                    f"ℹ️ Ek Apply job pehle se chal raha hai\n"
                    f"Account: {account_label}\n"
                    f"{state.current_minutes} minute baad phir check karunga\n"
                    f"Time: {now_ist()}"
                )
                wait_gap(state, sleep_fn, now_fn)
                continue
            state.status = "error, phir try karega"
            log(f"Apply create fail ({account_label}): {sanitize(str(error))[:300]}")
            notify(
                f"⚠️ Apply try me error aaya, band nahi ho raha\n"
                f"Account: {account_label}\n"
                f"Error: {sanitize(str(error))[:300]}\n"
                f"{state.current_minutes} minute baad phir try karega\n"
                f"Time: {now_ist()}"
            )
            wait_gap(state, sleep_fn, now_fn)
            continue

        while now_fn() - start < max_duration:
            sleep_fn(JOB_POLL_SECONDS)
            try:
                job = rm_client.get_job(job.id).data
            except Exception as error:
                log(f"Job status check fail ({account_label}): "
                    f"{sanitize(str(error))[:200]}")
                continue
            log(f"Job status ({account_label}): {job.lifecycle_state}")
            if job.lifecycle_state == "SUCCEEDED":
                state.status = "server ban gaya"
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
                log(f"Apply fail ({account_label}): "
                    f"{reason or failure or job.lifecycle_state}")
                if failure and not is_retryable_failure(failure + " " + reason):
                    state.status = "error par ruk gaya"
                    notify(
                        f"⚠️ Stack Apply fail ho gaya, retry nahi kar raha\n"
                        f"Account: {account_label}\n"
                        f"Stack: {stack_name}\n"
                        f"Error: {reason or failure}\n"
                        f"Time: {now_ist()}"
                    )
                    return "error"
                state.status = f"capacity fail, {state.current_minutes} minute wait"
                title = ("❌ Capacity nahi mili, Apply fail"
                         if "capacity" in (failure + reason).lower()
                         else "❌ Apply fail (Terraform error, capacity ho sakti hai)")
                notify(
                    f"{title}\n"
                    f"Account: {account_label}\n"
                    f"Attempt: #{attempt}\n"
                    + (f"Wajah: {reason}\n" if reason else "")
                    + f"Agli try {state.current_minutes} minute baad\n"
                    f"Time: {now_ist()}"
                )
                break

        log(f"{state.current_minutes} minute wait ({account_label}), phir agli try...")
        wait_gap(state, sleep_fn, now_fn)

    state.status = "run ka time khatm"
    log(f"Is run ka time khatm ({account_label}). Agla scheduled run phir try karega.")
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
    base_minutes = int(os.environ.get("BASE_GAP_MINUTES", "5") or 5)

    if os.environ.get("BOTH_ACCOUNTS", "").strip().lower() in ("1", "true"):
        accounts = [
            ("Mumbai", "~/.oci/mumbai",
             os.environ.get("MUMBAI_STACK_NAME", "instance-20261217-2204")),
            ("Hyderabad", "~/.oci/hyderabad",
             os.environ.get("HYDERABAD_STACK_NAME", "instance-20261218-1321")),
        ]
    else:
        accounts = [(
            os.environ.get("ACCOUNT_LABEL", "Oracle").strip() or "Oracle",
            "~/.oci",
            os.environ.get("STACK_NAME", "").strip(),
        )]
        if not accounts[0][2]:
            raise SystemExit("STACK_NAME set nahi hai. Workflow me stack ka naam do.")

    states = {label: GapState(base_minutes) for label, _, _ in accounts}
    stop_event = threading.Event()
    if telegram_token:
        listener = threading.Thread(
            target=telegram_listener,
            args=(telegram_token, telegram_chat_id, states, stop_event),
            daemon=True,
        )
        listener.start()

    results = {}

    def worker(label, directory, stack_name):
        try:
            config = load_config(directory)
            rm_client = oci.resource_manager.ResourceManagerClient(config)
            log(f"Oracle Cloud se connect ho rahe hain ({label})...")
            results[label] = run(
                rm_client, config["tenancy"], stack_name,
                account_label=label,
                telegram_token=telegram_token,
                telegram_chat_id=telegram_chat_id,
                gap_state=states[label],
            )
        except BaseException as error:
            results[label] = "error"
            log(f"{label} ruk gaya: {sanitize(str(error))[:300]}")
            send_telegram(telegram_token, telegram_chat_id,
                          f"⚠️ {label} poller ruk gaya\n"
                          f"Error: {sanitize(str(error))[:300]}\n"
                          f"Time: {now_ist()}")

    threads = [threading.Thread(target=worker, args=account)
               for account in accounts]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    stop_event.set()
    return 1 if "error" in results.values() else 0


if __name__ == "__main__":
    sys.exit(main())
