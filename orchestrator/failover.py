"""
Project Bifrost — Automated Multi-Cloud Failover Orchestrator
Primary: AWS | Backup: OVHcloud | DNS: Cloudflare
"""

import json
import logging
import os
import re
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import urlparse

import requests
from prometheus_client import Counter, Gauge, start_http_server

# ── Configuration ──────────────────────────────────────────────────────────────

PRIMARY_ENDPOINT     = os.environ.get("PRIMARY_ENDPOINT", "http://your-aws-endpoint/health")
PRIMARY_IP           = os.environ.get("PRIMARY_IP", "")                  # used for failback; taken from the endpoint if empty
CHECK_INTERVAL_SEC   = int(os.environ.get("CHECK_INTERVAL_SEC", "30"))
FAILURE_THRESHOLD    = int(os.environ.get("FAILURE_THRESHOLD", "3"))    # consecutive failures before failover
HEALTH_TIMEOUT_SEC   = int(os.environ.get("HEALTH_TIMEOUT_SEC", "10"))
DNS_TTL              = int(os.environ.get("DNS_TTL", "60"))
BACKUP_HEALTH_PATH   = os.environ.get("BACKUP_HEALTH_PATH", "/health")
BACKUP_READY_TIMEOUT = int(os.environ.get("BACKUP_READY_TIMEOUT_SEC", "300"))
BACKUP_READY_POLL    = int(os.environ.get("BACKUP_READY_POLL_SEC", "5"))
FAILBACK_DRAIN_SEC   = int(os.environ.get("FAILBACK_DRAIN_SEC", str(DNS_TTL)))  # wait before removing the backup
METRICS_PORT         = int(os.environ.get("METRICS_PORT", "9108"))

# Operator web interface
UI_HOST   = os.environ.get("UI_HOST", "127.0.0.1")
UI_PORT   = int(os.environ.get("UI_PORT", "8080"))
UI_TOKEN  = os.environ.get("UI_TOKEN", "")                               # empty = operator actions disabled


# Cloudflare
CF_API_TOKEN  = os.environ.get("CF_API_TOKEN")
CF_ZONE_ID    = os.environ.get("CF_ZONE_ID")
CF_RECORD_ID  = os.environ.get("CF_RECORD_ID")
CF_DOMAIN     = os.environ.get("CF_DOMAIN", "your-domain.com")

# OpenTofu / OVHcloud (API credentials OVH_ENDPOINT, OVH_APPLICATION_KEY, OVH_APPLICATION_SECRET and
# OVH_CONSUMER_KEY are read by the OVH provider straight from the environment)
TOFU_DIR        = os.environ.get("TOFU_DIR", "../tofu")
OVH_PROJECT_ID  = os.environ.get("OVH_PROJECT_ID")                       # Public Cloud project, passed to OpenTofu

EVENTS_FILE   = os.environ.get("EVENTS_FILE", "failover_events.json")
LOG_FILE      = os.environ.get("LOG_FILE", "bifrost.log")

log = logging.getLogger("bifrost")

# ── Metrics (scraped by vmagent, shown in Grafana) ─────────────────────────────

M_PRIMARY_UP   = Gauge("bifrost_primary_up", "1 if the last health check of the primary succeeded")
M_CHECK_TIME   = Gauge("bifrost_primary_check_duration_seconds", "Duration of the last primary health check")
M_FAILURES     = Gauge("bifrost_consecutive_failures", "Current number of consecutive failed checks")
M_STATE        = Gauge("bifrost_state", "0 = monitoring, 1 = failover in progress, 2 = failed over, 3 = failback in progress")
M_BACKUP_UP    = Gauge("bifrost_backup_up", "1 if the backup server answers its health check")
M_FAILOVERS    = Counter("bifrost_failovers", "Completed failovers")
M_PHASE        = Gauge("bifrost_last_failover_phase_seconds", "Duration of phases of the last failover", ["phase"])

MONITORING, FAILOVER_IN_PROGRESS, FAILED_OVER, FAILBACK_IN_PROGRESS = 0, 1, 2, 3
MODE_NAMES = {0: "monitoring", 1: "failover_in_progress", 2: "failed_over", 3: "failback_in_progress"}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


@dataclass
class State:
    mode: int = MONITORING
    consecutive_failures: int = 0
    first_failure_at: str | None = None
    backup_ip: str | None = None
    phase: str = ""                                  # current step, shown in the web interface
    dns_target: str | None = None                    # last IP written to the A record by Bifrost
    backup_up: bool | None = None                    # result of the last backup health check
    history: deque = field(default_factory=lambda: deque(maxlen=60))   # recent primary checks
    backup_stage: str = "none"                       # none, creating, booting, ready, switching, active, draining, removing
    plan: dict = field(default_factory=lambda: {"ok": False, "error": "not planned yet", "resources": []})
    resources: dict = field(default_factory=dict)    # OpenTofu address -> planned/creating/created/destroying/destroyed/failed

    def set_mode(self, mode: int, phase: str = "") -> None:
        self.mode, self.phase = mode, phase
        M_STATE.set(mode)


STATE = State()                 # the single runtime state, shared with the web interface
_failback_lock = threading.Lock()
_tofu_ready = False

# ── Health Check ───────────────────────────────────────────────────────────────

def check_health(url: str, timeout: int = HEALTH_TIMEOUT_SEC) -> bool:
    """Returns True if the endpoint answers with HTTP 200 within the timeout."""
    try:
        response = requests.get(url, timeout=timeout)
        if response.status_code == 200:
            return True
        log.warning(f"{url} returned status {response.status_code}")
        return False
    except requests.RequestException as e:
        log.warning(f"Health check of {url} failed: {e}")
        return False


def check_primary_health() -> bool:
    """Returns True if primary endpoint is reachable and healthy."""
    start = time.monotonic()
    healthy = check_health(PRIMARY_ENDPOINT)
    duration = time.monotonic() - start
    M_CHECK_TIME.set(duration)
    M_PRIMARY_UP.set(1 if healthy else 0)
    STATE.history.append({"t": utc_now(), "ok": healthy, "ms": round(duration * 1000)})
    return healthy


def primary_ip() -> str | None:
    """IP of the primary for failback: PRIMARY_IP, or the host of PRIMARY_ENDPOINT if it is an IPv4 address."""
    if PRIMARY_IP:
        return PRIMARY_IP
    host = urlparse(PRIMARY_ENDPOINT).hostname or ""
    return host if re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", host) else None

# ── OpenTofu Provisioning ──────────────────────────────────────────────────────

def _tofu_env() -> dict:
    env = os.environ.copy()
    if OVH_PROJECT_ID:
        env["TF_VAR_service_name"] = OVH_PROJECT_ID
    return env


def _tofu(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["tofu", *args], cwd=TOFU_DIR, env=_tofu_env(), check=True, capture_output=True, text=True)

# ── OpenTofu plan and live progress (blueprint for the operator) ───────────────

def describe_resource(rtype: str, after: dict, variables: dict | None = None) -> str:
    """Short human description of a planned resource (flavor and image names come from the plan variables)."""
    if rtype == "ovh_cloud_project_instance":
        var = lambda name: ((variables or {}).get(name) or {}).get("value")
        parts = [var("flavor_name"), var("image_name"), var("region") or after.get("region")]
        if after.get("user_data"):
            parts.append("cloud-init")
        return " · ".join(str(p) for p in parts if p)
    return ""


def parse_plan(plan: dict) -> list[dict]:
    """Turns `tofu show -json <plan>` into the list of resources shown to the operator."""
    resources, variables = [], plan.get("variables") or {}
    for rc in plan.get("resource_changes", []):
        if rc.get("mode") != "managed":
            continue
        actions = rc["change"]["actions"]
        action = {("create",): "create", ("no-op",): "exists", ("update",): "update", ("delete",): "delete"}.get(
            tuple(actions), "replace" if set(actions) == {"create", "delete"} else "/".join(actions))
        after = rc["change"].get("after") or rc["change"].get("before") or {}
        resources.append({"address": rc["address"], "type": rc["type"], "name": after.get("name", rc["name"]),
                          "action": action, "details": describe_resource(rc["type"], after, variables)})
    return resources


def apply_event_status(event: dict) -> tuple[str, str] | None:
    """Maps one line of `tofu apply -json` / `tofu destroy -json` to (address, new status)."""
    hook = event.get("hook") or {}
    addr = (hook.get("resource") or {}).get("addr")
    if not addr:
        return None
    deleting = hook.get("action") == "delete"
    status = {"apply_start": "destroying" if deleting else "creating",
              "apply_complete": "destroyed" if deleting else "created",
              "apply_errored": "failed"}.get(event.get("type"))
    return (addr, status) if status else None


def _tofu_stream(*args: str) -> None:
    """Runs tofu with -json and updates STATE.resources from its events while it runs."""
    proc = subprocess.Popen(["tofu", *args, "-json"], cwd=TOFU_DIR, env=_tofu_env(),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    errors = []
    for line in proc.stdout:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        change = apply_event_status(event)
        if change:
            STATE.resources[change[0]] = change[1]
        if event.get("@level") == "error":
            errors.append(event.get("@message", ""))
    stderr = proc.stderr.read()
    if proc.wait() != 0:
        raise subprocess.CalledProcessError(proc.returncode, ["tofu", *args], stderr="; ".join(errors) or stderr)


def refresh_plan() -> dict:
    """Runs tofu plan and stores what would be created (the blueprint). Never raises."""
    try:
        _tofu("plan", "-input=false", "-out=bifrost.tfplan")
        shown = _tofu("show", "-json", "bifrost.tfplan")
        resources = parse_plan(json.loads(shown.stdout))
        STATE.plan = {"ok": True, "generated_at": utc_now(), "resources": resources}
        if not any(st in ("creating", "destroying") for st in STATE.resources.values()):
            STATE.resources = {r["address"]: "created" if r["action"] == "exists" else "planned" for r in resources}
        log.info(f"OpenTofu plan: {sum(r['action'] == 'create' for r in resources)} to create")
    except (subprocess.CalledProcessError, FileNotFoundError, json.JSONDecodeError, KeyError) as e:
        err = (getattr(e, "stderr", "") or str(e)).strip().splitlines()
        STATE.plan = {"ok": False, "generated_at": utc_now(), "error": err[-1] if err else "tofu plan failed", "resources": []}
        log.warning(f"OpenTofu plan failed: {STATE.plan['error']}")
    return STATE.plan


def refresh_plan_async() -> tuple[bool, str]:
    threading.Thread(target=refresh_plan, daemon=True).start()
    return True, "Plan refresh started"


def prepare_tofu() -> bool:
    """Runs tofu init once at startup, so that init is not part of the failover time."""
    global _tofu_ready
    try:
        _tofu("init", "-input=false")
        _tofu_ready = True
        log.info("OpenTofu initialized (provider ready)")
    except (subprocess.CalledProcessError, FileNotFoundError) as e:
        log.warning(f"OpenTofu init at startup failed, will retry during failover: {getattr(e, 'stderr', e)}")
        _tofu_ready = False
    return _tofu_ready


def provision_backup() -> str | None:
    """
    Runs OpenTofu to provision the OVHcloud backup server.
    Returns the backup IP address on success, None on failure.
    Safe to call repeatedly: an existing server is reused (idempotent apply).
    """
    log.info("Invoking OpenTofu to provision OVHcloud backup infrastructure...")
    try:
        if not _tofu_ready:
            _tofu("init", "-input=false")
            log.info("OpenTofu init complete")
        _tofu_stream("apply", "-auto-approve", "-input=false")
        log.info("OpenTofu apply complete")
        output = _tofu("output", "-json")
        backup_ip = json.loads(output.stdout)["backup_ip"]["value"]
        log.info(f"OVHcloud backup server provisioned at {backup_ip}")
        return backup_ip
    except subprocess.CalledProcessError as e:
        log.error(f"OpenTofu failed: {e.stderr}")
        return None
    except (KeyError, json.JSONDecodeError) as e:
        log.error(f"Could not read backup_ip from OpenTofu output: {e}")
        return None


def destroy_backup() -> bool:
    """Removes the backup server (used by failback)."""
    log.info("Destroying OVHcloud backup infrastructure...")
    try:
        _tofu_stream("destroy", "-auto-approve", "-input=false")
        log.info("Backup infrastructure destroyed")
        return True
    except subprocess.CalledProcessError as e:
        log.error(f"OpenTofu destroy failed: {e.stderr}")
        return False

# ── Backup Readiness ───────────────────────────────────────────────────────────

def wait_for_backup(backup_ip: str) -> bool:
    """Waits until the backup server answers its health check (cloud-init finished)."""
    url = f"http://{backup_ip}{BACKUP_HEALTH_PATH}"
    log.info(f"Waiting for backup to become healthy: {url} (timeout {BACKUP_READY_TIMEOUT}s)")
    deadline = time.monotonic() + BACKUP_READY_TIMEOUT
    while time.monotonic() < deadline:
        if check_health(url, timeout=BACKUP_READY_POLL):
            log.info("Backup server is healthy")
            M_BACKUP_UP.set(1)
            STATE.backup_up = True
            return True
        time.sleep(BACKUP_READY_POLL)
    log.error("Backup server did not become healthy in time")
    return False

# ── Cloudflare DNS Update ──────────────────────────────────────────────────────

def update_dns(new_ip: str) -> bool:
    """Updates Cloudflare DNS A record to point to the given IP."""
    log.info(f"Updating Cloudflare DNS: {CF_DOMAIN} -> {new_ip}")

    url = f"https://api.cloudflare.com/client/v4/zones/{CF_ZONE_ID}/dns_records/{CF_RECORD_ID}"
    headers = {"Authorization": f"Bearer {CF_API_TOKEN}", "Content-Type": "application/json"}
    payload = {"type": "A", "name": CF_DOMAIN, "content": new_ip, "ttl": DNS_TTL, "proxied": False}

    try:
        response = requests.put(url, headers=headers, json=payload, timeout=15)
        data = response.json()
        if data.get("success"):
            log.info(f"DNS updated successfully. TTL={DNS_TTL}s - propagation within {DNS_TTL} seconds.")
            return True
        log.error(f"Cloudflare API error: {data.get('errors')}")
        return False
    except (requests.RequestException, ValueError) as e:
        log.error(f"Cloudflare request failed: {e}")
        return False

# ── Event Log ──────────────────────────────────────────────────────────────────

def write_event(event: dict) -> None:
    with open(EVENTS_FILE, "a") as f:
        f.write(json.dumps(event) + "\n")
    log.info(f"Event logged: {event}")


def log_failover_event(state: State, timings: dict) -> None:
    write_event({
        "timestamp": utc_now(),
        "event": "FAILOVER_COMPLETED",
        "trigger": f"{state.consecutive_failures} consecutive health check failures",
        "first_failure_at": state.first_failure_at,
        **timings,
        "primary_endpoint": PRIMARY_ENDPOINT,
        "backup_provider": "OVHcloud",
        "backup_ip": state.backup_ip,
        "dns_domain": CF_DOMAIN,
        "dns_ttl": DNS_TTL,
    })


def read_events(limit: int = 20) -> list[dict]:
    try:
        with open(EVENTS_FILE) as f:
            lines = [l for l in f if l.strip()]
    except FileNotFoundError:
        return []
    events = []
    for line in lines[-limit:]:
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events

# ── Failover Sequence ──────────────────────────────────────────────────────────

def run_failover(state: State) -> State:
    """Provision -> wait for backup -> update DNS. Records the duration of each phase."""
    state.set_mode(FAILOVER_IN_PROGRESS, "provisioning backup")
    state.backup_stage = "creating"
    timings = {"detected_at": utc_now()}

    t0 = time.monotonic()
    backup_ip = provision_backup()
    timings["provision_seconds"] = round(time.monotonic() - t0, 2)
    if not backup_ip:
        log.error("Provisioning failed. Counter reset, will retry when the threshold is reached again.")
        state.consecutive_failures, state.first_failure_at = 0, None
        state.backup_stage = "none"
        state.set_mode(MONITORING)
        return state
    state.backup_ip = backup_ip
    timings["backup_ip_at"] = utc_now()

    state.phase = "waiting for backup"
    state.backup_stage = "booting"
    t1 = time.monotonic()
    ready = wait_for_backup(backup_ip)
    timings["backup_ready_seconds"] = round(time.monotonic() - t1, 2)
    if not ready:
        log.error("Backup not ready. DNS not changed; the sequence will be repeated next cycle.")
        state.consecutive_failures, state.first_failure_at = 0, None
        state.backup_stage = "ready" if state.backup_up else "booting"
        state.set_mode(MONITORING)
        return state

    state.phase = "updating DNS"
    state.backup_stage = "switching"
    t2 = time.monotonic()
    dns_ok = update_dns(backup_ip)
    timings["dns_update_seconds"] = round(time.monotonic() - t2, 2)
    timings["dns_updated_at"] = utc_now()
    if not dns_ok:
        log.error("DNS update failed. Backup is running but traffic is not redirected; retrying next cycle.")
        state.backup_stage = "ready"
        state.set_mode(MONITORING)        # counter is kept, so the next failed check retries at once
        return state

    state.dns_target = backup_ip
    state.backup_stage = "active"
    timings["sequence_seconds"] = round(time.monotonic() - t0, 2)
    for phase in ("provision", "backup_ready", "dns_update", "sequence"):
        M_PHASE.labels(phase=phase).set(timings[f"{phase}_seconds"])
    log_failover_event(state, timings)
    M_FAILOVERS.inc()
    state.set_mode(FAILED_OVER)
    log.info("Failover complete. Traffic redirected to OVHcloud backup.")
    return state

# ── Failback (started by the operator in the web interface) ───────────────────

def run_failback(state: State) -> bool:
    """
    Returns traffic to the primary: check primary -> DNS back -> wait TTL -> destroy backup.
    Only allowed in the mode FAILED_OVER. Returns True on success.
    """
    if not _failback_lock.acquire(blocking=False):
        return False
    try:
        if state.mode != FAILED_OVER:
            log.warning("Failback refused: system is not in the failed-over mode")
            return False
        target = primary_ip()
        if not target:
            log.error("Failback refused: PRIMARY_IP is not set and cannot be taken from PRIMARY_ENDPOINT")
            return False

        state.set_mode(FAILBACK_IN_PROGRESS, "checking primary")
        t0 = time.monotonic()
        if not check_health(PRIMARY_ENDPOINT):
            log.error("Failback aborted: primary is still not healthy")
            state.set_mode(FAILED_OVER)
            return False

        state.phase = "updating DNS"
        if not update_dns(target):
            state.set_mode(FAILED_OVER)
            return False
        state.dns_target = target
        dns_at = utc_now()

        state.phase = f"draining ({FAILBACK_DRAIN_SEC} s)"
        state.backup_stage = "draining"
        time.sleep(FAILBACK_DRAIN_SEC)             # clients with the old record can still reach the backup

        state.phase = "removing backup"
        state.backup_stage = "removing"
        destroyed = destroy_backup()
        write_event({
            "timestamp": utc_now(), "event": "FAILBACK_COMPLETED", "dns_updated_at": dns_at,
            "primary_ip": target, "former_backup_ip": state.backup_ip, "backup_destroyed": destroyed,
            "failback_seconds": round(time.monotonic() - t0, 2),
        })
        state.backup_ip, state.consecutive_failures, state.first_failure_at = None, 0, None
        state.backup_up = None
        state.backup_stage = "none" if destroyed else "active"
        if destroyed:                                  # blueprint is "planned" again for the next failover
            STATE.resources = {addr: "planned" for addr in STATE.resources}
        M_BACKUP_UP.set(0)
        state.set_mode(MONITORING)
        return True
    finally:
        _failback_lock.release()


def request_failback() -> tuple[bool, str]:
    """Called by the web interface. Starts the failback in a background thread."""
    if STATE.mode != FAILED_OVER:
        return False, f"Failback is possible only after a failover (current mode: {MODE_NAMES[STATE.mode]})"
    if not primary_ip():
        return False, "PRIMARY_IP is not configured"
    threading.Thread(target=run_failback, args=(STATE,), daemon=True).start()
    return True, "Failback started"


def snapshot() -> dict:
    """Current state for the web interface (read-only)."""
    events = read_events(20)
    last_failover = next((e for e in reversed(events) if e.get("event") == "FAILOVER_COMPLETED"), None)
    return {
        "time": utc_now(),
        "mode": MODE_NAMES[STATE.mode],
        "phase": STATE.phase,
        "consecutive_failures": STATE.consecutive_failures,
        "failure_threshold": FAILURE_THRESHOLD,
        "check_interval_sec": CHECK_INTERVAL_SEC,
        "first_failure_at": STATE.first_failure_at,
        "primary": {"endpoint": PRIMARY_ENDPOINT, "ip": primary_ip(),
                    "up": STATE.history[-1]["ok"] if STATE.history else None},
        "backup": {"ip": STATE.backup_ip, "up": STATE.backup_up, "stage": STATE.backup_stage},
        "dns": {"domain": CF_DOMAIN, "ttl": DNS_TTL, "target": STATE.dns_target},
        "history": list(STATE.history),
        "last_failover": last_failover,
        "events": events,
        "actions_enabled": bool(UI_TOKEN),
        "plan": STATE.plan,
        "resources": dict(STATE.resources),
    }

# ── Main Loop ──────────────────────────────────────────────────────────────────

def cycle(state: State) -> State:
    """One monitoring cycle. Separated from main() so it can be tested."""
    if state.mode == FAILBACK_IN_PROGRESS:
        return state                                  # the operator's failback is running

    if state.mode == FAILED_OVER:
        # The primary is no longer monitored; only the backup is watched for the dashboard.
        backup_ok = check_health(f"http://{state.backup_ip}{BACKUP_HEALTH_PATH}")
        M_BACKUP_UP.set(1 if backup_ok else 0)
        state.backup_up = backup_ok
        return state

    if check_primary_health():
        if state.consecutive_failures > 0:
            log.info(f"Primary recovered after {state.consecutive_failures} failure(s). Resetting counter.")
        state.consecutive_failures, state.first_failure_at = 0, None
    else:
        state.consecutive_failures += 1
        if state.consecutive_failures == 1:
            state.first_failure_at = utc_now()
        log.warning(f"Failure {state.consecutive_failures}/{FAILURE_THRESHOLD}")
        if state.consecutive_failures >= FAILURE_THRESHOLD:
            log.critical("Failure threshold reached - initiating failover sequence.")
            state = run_failover(state)

    M_FAILURES.set(state.consecutive_failures)
    return state


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[logging.StreamHandler(), logging.FileHandler(LOG_FILE)],
    )
    start_http_server(METRICS_PORT)
    log.info("Project Bifrost orchestrator starting...")
    log.info(f"Monitoring: {PRIMARY_ENDPOINT} every {CHECK_INTERVAL_SEC}s")
    log.info(f"Failover threshold: {FAILURE_THRESHOLD} consecutive failures")
    log.info(f"Metrics exposed on :{METRICS_PORT}/metrics")

    from webui import start_ui                       # local module, imported here to keep tests independent
    start_ui(UI_HOST, UI_PORT, snapshot, request_failback, UI_TOKEN, refresh_plan_async)
    log.info(f"Web interface on http://{UI_HOST}:{UI_PORT} (operator actions {'enabled' if UI_TOKEN else 'disabled'})")

    if prepare_tofu():
        refresh_plan()                              # blueprint of the backup, shown before any failure
    STATE.dns_target = primary_ip()
    STATE.set_mode(MONITORING)
    M_BACKUP_UP.set(0)
    while True:
        cycle(STATE)
        time.sleep(CHECK_INTERVAL_SEC)


if __name__ == "__main__":
    main()
