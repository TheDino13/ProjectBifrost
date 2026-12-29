"""
Project Bifrost — Automated Multi-Cloud Failover Orchestrator
Provider-agnostic core: any primary -> OpenTofu backup provider -> pluggable DNS.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import requests
from prometheus_client import Counter, Gauge, start_http_server

import dns_providers
import notifications
from proposals import ProposalStore

# ── Configuration ──────────────────────────────────────────────────────────────

PRIMARY_PROVIDER     = os.environ.get("PRIMARY_PROVIDER", "AWS")
BACKUP_PROVIDER      = os.environ.get("BACKUP_PROVIDER", "ovh").strip().lower() or "ovh"
DNS_PROVIDER         = os.environ.get("DNS_PROVIDER", "cloudflare").strip().lower() or "cloudflare"

PRIMARY_ENDPOINT     = os.environ.get("PRIMARY_ENDPOINT", "http://your-aws-endpoint/health")
PRIMARY_IP           = os.environ.get("PRIMARY_IP", "")                  # used for failback; taken from the endpoint if empty
CHECK_INTERVAL_SEC   = int(os.environ.get("CHECK_INTERVAL_SEC", "30"))
FAILURE_THRESHOLD    = int(os.environ.get("FAILURE_THRESHOLD", "3"))     # consecutive failures before failover
HEALTH_TIMEOUT_SEC   = int(os.environ.get("HEALTH_TIMEOUT_SEC", "10"))
DNS_TTL              = int(os.environ.get("DNS_TTL", "60"))
BACKUP_HEALTH_PATH   = os.environ.get("BACKUP_HEALTH_PATH", "/health")
BACKUP_READY_TIMEOUT = int(os.environ.get("BACKUP_READY_TIMEOUT_SEC", "300"))
BACKUP_READY_POLL    = int(os.environ.get("BACKUP_READY_POLL_SEC", "5"))
FAILBACK_DRAIN_SEC   = int(os.environ.get("FAILBACK_DRAIN_SEC", str(DNS_TTL)))  # wait before removing the backup
METRICS_PORT         = int(os.environ.get("METRICS_PORT", "9108"))
DRY_RUN              = os.environ.get("DRY_RUN", "").strip().lower() in ("1", "true", "yes", "on")

# Operator web interface & AI agent proposals
UI_HOST           = os.environ.get("UI_HOST", "127.0.0.1")
UI_PORT           = int(os.environ.get("UI_PORT", "8080"))
UI_TOKEN          = os.environ.get("UI_TOKEN", "")                        # empty = operator actions disabled
MCP_PROPOSE_TOKEN = os.environ.get("MCP_PROPOSE_TOKEN", "")               # scoped token: can ONLY propose, never approve/execute
PROPOSAL_TTL_SEC  = int(os.environ.get("PROPOSAL_TTL_SEC", "900"))

# Cloudflare / DNS defaults (backward compatible with v1 .env)
CF_API_TOKEN  = os.environ.get("CF_API_TOKEN")
CF_ZONE_ID    = os.environ.get("CF_ZONE_ID")
CF_RECORD_ID  = os.environ.get("CF_RECORD_ID")
CF_DOMAIN     = os.environ.get("DNS_DOMAIN") or os.environ.get("CF_DOMAIN", "your-domain.com")


def resolve_tofu_dir(explicit: str | None = None, provider: str | None = None) -> str:
    """Resolve OpenTofu module directory: explicit TOFU_DIR > tofu/providers/<provider> > legacy ../tofu."""
    if explicit:
        return explicit
    prov = (provider or BACKUP_PROVIDER or "ovh").strip().lower()
    repo_root = Path(__file__).resolve().parent.parent
    candidate = repo_root / "tofu" / "providers" / prov
    if candidate.is_dir():
        return str(candidate)
    return str(repo_root / "tofu")


TOFU_DIR       = resolve_tofu_dir(os.environ.get("TOFU_DIR"), BACKUP_PROVIDER)
OVH_PROJECT_ID = os.environ.get("OVH_PROJECT_ID")                         # Public Cloud project, passed to OpenTofu

EVENTS_FILE    = os.environ.get("EVENTS_FILE", "failover_events.json")
STATE_FILE     = os.environ.get("STATE_FILE", "state.json")
PROPOSALS_FILE = os.environ.get("PROPOSALS_FILE", "proposals.json")
LOG_FILE       = os.environ.get("LOG_FILE", "bifrost.log")

PROVIDER_LABELS = {
    "ovh": "OVHcloud",
    "hetzner": "Hetzner Cloud",
    "digitalocean": "DigitalOcean",
    "aws": "AWS EC2",
    "gcp": "Google Cloud",
    "azure": "Azure",
    "vultr": "Vultr",
    "linode": "Linode (Akamai)",
    "scaleway": "Scaleway",
}

INSTANCE_RESOURCE_TYPES = {
    "ovh_cloud_project_instance",
    "hcloud_server",
    "digitalocean_droplet",
    "aws_instance",
    "google_compute_instance",
    "azurerm_linux_virtual_machine",
    "vultr_instance",
    "linode_instance",
    "scaleway_instance_server",
}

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


def backup_provider_label() -> str:
    return PROVIDER_LABELS.get(BACKUP_PROVIDER, BACKUP_PROVIDER.upper())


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
    primary_recovered_notified: bool = False         # avoid duplicate recovery notifications while failed over

    def set_mode(self, mode: int, phase: str = "") -> None:
        self.mode, self.phase = mode, phase
        M_STATE.set(mode)


STATE = State()                 # the single runtime state, shared with the web interface
PROPOSALS = ProposalStore(PROPOSALS_FILE, ttl_sec=PROPOSAL_TTL_SEC)
_failback_lock = threading.Lock()
_plan_lock = threading.Lock()
_drill_lock = threading.Lock()
_state_lock = threading.Lock()
_tofu_ready = False

# ── State Persistence ──────────────────────────────────────────────────────────

def save_state(state: State, path: str | None = None) -> None:
    """Atomically persist critical failover state so container restarts don't cause split-brain."""
    target = Path(path if path is not None else STATE_FILE)
    if not str(target):
        return
    payload = {
        "saved_at": utc_now(),
        "mode": state.mode,
        "consecutive_failures": state.consecutive_failures,
        "first_failure_at": state.first_failure_at,
        "backup_ip": state.backup_ip,
        "phase": state.phase,
        "dns_target": state.dns_target,
        "backup_stage": state.backup_stage,
        "resources": dict(state.resources),
    }
    with _state_lock:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".state.")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle, indent=2)
                os.replace(tmp, target)
            except OSError:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except OSError as exc:
            log.warning("Could not persist state to %s: %s", target, exc)


def load_state(state: State, path: str | None = None) -> bool:
    """Restore persisted state on startup. Returns True if a valid state file was loaded."""
    target = Path(path if path is not None else STATE_FILE)
    if not str(target) or not target.is_file():
        return False
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return False
    except (OSError, ValueError) as exc:
        log.warning("Could not read persisted state from %s: %s", target, exc)
        return False

    saved_mode = data.get("mode", MONITORING)
    if saved_mode not in MODE_NAMES:
        saved_mode = MONITORING
    state.backup_ip = data.get("backup_ip")
    state.dns_target = data.get("dns_target")
    state.first_failure_at = data.get("first_failure_at")
    state.consecutive_failures = int(data.get("consecutive_failures") or 0)
    state.backup_stage = str(data.get("backup_stage") or "none")
    state.resources = dict(data.get("resources") or {})

    # Recover safely if the orchestrator crashed mid-transition.
    if saved_mode == FAILOVER_IN_PROGRESS:
        if state.backup_ip and state.dns_target == state.backup_ip:
            state.set_mode(FAILED_OVER, "")
        else:
            state.set_mode(MONITORING, "recovered after interrupted failover")
    elif saved_mode == FAILBACK_IN_PROGRESS:
        if state.backup_ip:
            state.set_mode(FAILED_OVER, "recovered after interrupted failback")
        else:
            state.set_mode(MONITORING, "")
    else:
        state.set_mode(saved_mode, str(data.get("phase") or ""))

    log.info(
        "Restored persisted state: mode=%s backup_ip=%s dns_target=%s",
        MODE_NAMES[state.mode],
        state.backup_ip,
        state.dns_target,
    )
    return True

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
    """Short human description of a planned resource across all supported cloud providers."""
    var = lambda name: ((variables or {}).get(name) or {}).get("value")  # noqa: E731
    if rtype == "ovh_cloud_project_instance":
        parts = [var("flavor_name"), var("image_name"), var("region") or after.get("region")]
        if after.get("user_data"):
            parts.append("cloud-init")
        return " · ".join(str(p) for p in parts if p)
    if rtype == "hcloud_server":
        parts = [after.get("server_type") or var("server_type"), after.get("image") or var("image"),
                 after.get("location") or var("location")]
        if after.get("user_data"):
            parts.append("cloud-init")
        return " · ".join(str(p) for p in parts if p)
    if rtype == "digitalocean_droplet":
        parts = [after.get("size") or var("size"), after.get("image") or var("image"),
                 after.get("region") or var("region")]
        if after.get("user_data"):
            parts.append("cloud-init")
        return " · ".join(str(p) for p in parts if p)
    if rtype == "aws_instance":
        parts = [after.get("instance_type") or var("instance_type"), var("region")]
        if after.get("user_data"):
            parts.append("cloud-init")
        return " · ".join(str(p) for p in parts if p)
    if rtype == "google_compute_instance":
        parts = [after.get("machine_type") or var("machine_type"), after.get("zone") or var("zone")]
        if (after.get("metadata") or {}).get("user-data"):
            parts.append("cloud-init")
        return " · ".join(str(p) for p in parts if p)
    if rtype == "azurerm_linux_virtual_machine":
        parts = [after.get("size") or var("vm_size"), after.get("location") or var("location")]
        if after.get("custom_data"):
            parts.append("cloud-init")
        return " · ".join(str(p) for p in parts if p)
    if rtype in ("vultr_instance", "linode_instance", "scaleway_instance_server"):
        parts = [
            after.get("plan") or after.get("type") or var("plan") or var("instance_type"),
            after.get("region") or after.get("zone") or var("region") or var("zone"),
        ]
        if after.get("user_data") or after.get("cloud_init"):
            parts.append("cloud-init")
        return " · ".join(str(p) for p in parts if p)
    # Generic fallback for firewall / security group / custom provider resources
    region = after.get("region") or after.get("location") or after.get("zone") or var("region")
    return str(region) if region else ""


def is_instance_resource(rtype: str) -> bool:
    return rtype in INSTANCE_RESOURCE_TYPES or rtype.endswith(("_instance", "_server", "_droplet", "_virtual_machine"))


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
    assert proc.stdout is not None and proc.stderr is not None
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
    """Runs tofu plan and stores what would be created (the blueprint). Serialized and never raises."""
    with _plan_lock:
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
    if _plan_lock.locked():
        return False, "Plan refresh is already in progress"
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
    Runs OpenTofu to provision the backup server.
    Returns the backup IP address on success, None on failure.
    Safe to call repeatedly: an existing server is reused (idempotent apply).
    """
    if DRY_RUN:
        log.info("[DRY_RUN] Simulating OpenTofu backup provisioning on %s", backup_provider_label())
        for addr in list(STATE.resources):
            STATE.resources[addr] = "created"
        return "198.51.100.250"

    log.info("Invoking OpenTofu to provision %s backup infrastructure...", backup_provider_label())
    try:
        if not _tofu_ready:
            _tofu("init", "-input=false")
            log.info("OpenTofu init complete")
        _tofu_stream("apply", "-auto-approve", "-input=false")
        log.info("OpenTofu apply complete")
        output = _tofu("output", "-json")
        backup_ip = json.loads(output.stdout)["backup_ip"]["value"]
        log.info(f"{backup_provider_label()} backup server provisioned at {backup_ip}")
        return backup_ip
    except subprocess.CalledProcessError as e:
        log.error(f"OpenTofu failed: {e.stderr}")
        return None
    except (KeyError, json.JSONDecodeError) as e:
        log.error(f"Could not read backup_ip from OpenTofu output: {e}")
        return None


def destroy_backup() -> bool:
    """Removes the backup server (used by failback)."""
    if DRY_RUN:
        log.info("[DRY_RUN] Simulating OpenTofu destroy on %s", backup_provider_label())
        for addr in list(STATE.resources):
            STATE.resources[addr] = "destroyed"
        return True

    log.info("Destroying %s backup infrastructure...", backup_provider_label())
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
    if DRY_RUN:
        log.info("[DRY_RUN] Simulating backup readiness check for %s", backup_ip)
        M_BACKUP_UP.set(1)
        STATE.backup_up = True
        return True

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

# ── Pluggable DNS Update ───────────────────────────────────────────────────────

def update_dns(new_ip: str) -> bool:
    """Updates the configured DNS provider's A record to point to the given IP."""
    if DRY_RUN:
        log.info("[DRY_RUN] Simulating %s DNS update: %s -> %s (TTL=%ss)", DNS_PROVIDER, CF_DOMAIN, new_ip, DNS_TTL)
        return True

    log.info(f"Updating {DNS_PROVIDER} DNS: {CF_DOMAIN} -> {new_ip}")
    cfg = {
        "DNS_PROVIDER": DNS_PROVIDER,
        "DNS_DOMAIN": CF_DOMAIN,
        "CF_DOMAIN": CF_DOMAIN,
        "CF_API_TOKEN": CF_API_TOKEN or os.environ.get("CF_API_TOKEN", ""),
        "CF_ZONE_ID": CF_ZONE_ID or os.environ.get("CF_ZONE_ID", ""),
        "CF_RECORD_ID": CF_RECORD_ID or os.environ.get("CF_RECORD_ID", ""),
    }
    ok, msg = dns_providers.update_dns_record(new_ip, ttl=DNS_TTL, cfg=cfg)
    if ok:
        log.info("%s — propagation within %s seconds.", msg, DNS_TTL)
    else:
        log.error("DNS update failed: %s", msg)
    return ok

# ── Event Log ──────────────────────────────────────────────────────────────────

def write_event(event: dict) -> None:
    target = Path(EVENTS_FILE)
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "a", encoding="utf-8") as f:
        f.write(json.dumps(event) + "\n")
    log.info(f"Event logged: {event}")


def log_failover_event(state: State, timings: dict) -> None:
    write_event({
        "timestamp": utc_now(),
        "event": "FAILOVER_COMPLETED",
        "trigger": f"{state.consecutive_failures} consecutive health check failures",
        "first_failure_at": state.first_failure_at,
        **timings,
        "primary_provider": PRIMARY_PROVIDER,
        "primary_endpoint": PRIMARY_ENDPOINT,
        "backup_provider": backup_provider_label(),
        "backup_ip": state.backup_ip,
        "dns_provider": DNS_PROVIDER,
        "dns_domain": CF_DOMAIN,
        "dns_ttl": DNS_TTL,
        "dry_run": DRY_RUN,
    })


def read_events(limit: int = 20) -> list[dict]:
    try:
        with open(EVENTS_FILE, encoding="utf-8") as f:
            lines = [line for line in f if line.strip()]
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
    state.primary_recovered_notified = False
    save_state(state)
    timings = {"detected_at": utc_now()}

    t0 = time.monotonic()
    backup_ip = provision_backup()
    timings["provision_seconds"] = round(time.monotonic() - t0, 2)
    if not backup_ip:
        log.error("Provisioning failed. Counter reset, will retry when the threshold is reached again.")
        state.consecutive_failures, state.first_failure_at = 0, None
        state.backup_stage = "none"
        state.set_mode(MONITORING)
        save_state(state)
        return state
    state.backup_ip = backup_ip
    timings["backup_ip_at"] = utc_now()
    save_state(state)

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
        save_state(state)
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
        save_state(state)
        return state

    state.dns_target = backup_ip
    state.backup_stage = "active"
    timings["sequence_seconds"] = round(time.monotonic() - t0, 2)
    for phase in ("provision", "backup_ready", "dns_update", "sequence"):
        M_PHASE.labels(phase=phase).set(timings[f"{phase}_seconds"])
    log_failover_event(state, timings)
    M_FAILOVERS.inc()
    state.set_mode(FAILED_OVER)
    save_state(state)
    notifications.notify(
        "FAILOVER_COMPLETED",
        f"Traffic moved from {PRIMARY_PROVIDER} to {backup_provider_label()}",
        {"domain": CF_DOMAIN, "backup_ip": backup_ip, "seconds": timings["sequence_seconds"], "dry_run": DRY_RUN},
    )
    log.info("Failover complete. Traffic redirected to %s backup.", backup_provider_label())
    return state

# ── Failback (started by the operator in the web interface / CLI) ──────────────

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
        save_state(state)
        t0 = time.monotonic()
        if not DRY_RUN and not check_health(PRIMARY_ENDPOINT):
            log.error("Failback aborted: primary is still not healthy")
            state.set_mode(FAILED_OVER)
            save_state(state)
            return False

        state.phase = "updating DNS"
        if not update_dns(target):
            state.set_mode(FAILED_OVER)
            save_state(state)
            return False
        state.dns_target = target
        dns_at = utc_now()
        save_state(state)

        drain_sec = 0 if DRY_RUN else FAILBACK_DRAIN_SEC
        state.phase = f"draining ({drain_sec} s)"
        state.backup_stage = "draining"
        time.sleep(drain_sec)             # clients with the old record can still reach the backup

        state.phase = "removing backup"
        state.backup_stage = "removing"
        destroyed = destroy_backup()
        former_backup = state.backup_ip
        failback_sec = round(time.monotonic() - t0, 2)
        write_event({
            "timestamp": utc_now(), "event": "FAILBACK_COMPLETED", "dns_updated_at": dns_at,
            "primary_ip": target, "former_backup_ip": former_backup, "backup_destroyed": destroyed,
            "failback_seconds": failback_sec, "dry_run": DRY_RUN,
        })
        state.backup_ip, state.consecutive_failures, state.first_failure_at = None, 0, None
        state.backup_up = None
        state.primary_recovered_notified = False
        state.backup_stage = "none" if destroyed else "active"
        if destroyed:                                  # blueprint is "planned" again for the next failover
            state.resources = {addr: "planned" for addr in state.resources}
        M_BACKUP_UP.set(0)
        state.set_mode(MONITORING)
        save_state(state)
        notifications.notify(
            "FAILBACK_COMPLETED",
            f"Traffic returned to {PRIMARY_PROVIDER}",
            {"domain": CF_DOMAIN, "primary_ip": target, "backup_destroyed": destroyed, "seconds": failback_sec, "dry_run": DRY_RUN},
        )
        return True
    finally:
        _failback_lock.release()


def request_failback() -> tuple[bool, str]:
    """Called by the web interface / CLI / approved proposal. Starts failback in a background thread."""
    if STATE.mode != FAILED_OVER:
        return False, f"Failback is possible only after a failover (current mode: {MODE_NAMES[STATE.mode]})"
    if not primary_ip():
        return False, "PRIMARY_IP is not configured"
    threading.Thread(target=run_failback, args=(STATE,), daemon=True).start()
    return True, "Failback started"

# ── Safe DR Drill (Dry-Run Simulation) ─────────────────────────────────────────

def run_drill(state: State) -> bool:
    """Runs a non-destructive failover/failback drill without touching cloud VMs or DNS."""
    if not _drill_lock.acquire(blocking=False):
        return False
    try:
        if state.mode != MONITORING:
            log.warning("Drill refused: system must be in monitoring mode (current: %s)", MODE_NAMES[state.mode])
            return False
        t0 = time.monotonic()
        log.info("Starting DR drill (non-destructive simulation; no cloud or DNS mutations)")
        write_event({
            "timestamp": utc_now(),
            "event": "DRILL_COMPLETED",
            "primary_provider": PRIMARY_PROVIDER,
            "backup_provider": backup_provider_label(),
            "dns_provider": DNS_PROVIDER,
            "dns_domain": CF_DOMAIN,
            "plan_ok": bool(state.plan.get("ok")),
            "planned_resources": len(state.plan.get("resources") or []),
            "primary_ip": primary_ip(),
            "drill_seconds": round(time.monotonic() - t0, 3),
        })
        notifications.notify(
            "DRILL_COMPLETED",
            "Disaster recovery drill completed (no cloud/DNS changes)",
            {"domain": CF_DOMAIN, "plan_ok": bool(state.plan.get("ok"))},
        )
        return True
    finally:
        _drill_lock.release()


def request_drill() -> tuple[bool, str]:
    if STATE.mode != MONITORING:
        return False, f"Drill is only allowed in monitoring mode (current mode: {MODE_NAMES[STATE.mode]})"
    if _drill_lock.locked():
        return False, "A drill is already running"
    threading.Thread(target=run_drill, args=(STATE,), daemon=True).start()
    return True, "DR drill started (simulation only, no cloud or DNS changes)"


# ── Human-in-the-Loop Proposal Helpers ─────────────────────────────────────────

def execute_approved_action(action: str) -> tuple[bool, str]:
    """Executes an operator-approved proposal action."""
    if action == "failback":
        return request_failback()
    if action == "plan_refresh":
        return refresh_plan_async()
    if action == "drill":
        return request_drill()
    return False, f"Unknown proposal action: {action}"


def create_proposal(action: str, reason: str, actor: str = "ai-agent") -> tuple[bool, int, dict]:
    ok, code, payload = PROPOSALS.create(action=action, reason=reason, actor=actor)
    if ok:
        notifications.notify(
            "PROPOSAL_CREATED",
            f"AI agent proposed '{action}' — operator approval required",
            {"proposal_id": payload["proposal"]["id"], "actor": actor, "reason": reason},
        )
    return ok, code, payload


def snapshot() -> dict:
    """Current state for the web interface, CLI, and sandboxed MCP server (read-only)."""
    events = read_events(20)
    last_failover = next((e for e in reversed(events) if e.get("event") == "FAILOVER_COMPLETED"), None)
    proposals = PROPOSALS.list(limit=20)
    return {
        "time": utc_now(),
        "mode": MODE_NAMES[STATE.mode],
        "phase": STATE.phase,
        "dry_run": DRY_RUN,
        "providers": {
            "primary": PRIMARY_PROVIDER,
            "backup": BACKUP_PROVIDER,
            "backup_label": backup_provider_label(),
            "dns": DNS_PROVIDER,
        },
        "consecutive_failures": STATE.consecutive_failures,
        "failure_threshold": FAILURE_THRESHOLD,
        "check_interval_sec": CHECK_INTERVAL_SEC,
        "first_failure_at": STATE.first_failure_at,
        "primary": {"endpoint": PRIMARY_ENDPOINT, "ip": primary_ip(),
                    "up": STATE.history[-1]["ok"] if STATE.history else None},
        "backup": {"ip": STATE.backup_ip, "up": STATE.backup_up, "stage": STATE.backup_stage},
        "dns": {"domain": CF_DOMAIN, "ttl": DNS_TTL, "target": STATE.dns_target, "provider": DNS_PROVIDER},
        "history": list(STATE.history),
        "last_failover": last_failover,
        "events": events,
        "actions_enabled": bool(UI_TOKEN),
        "plan": STATE.plan,
        "resources": dict(STATE.resources),
        "proposals": proposals,
        "proposals_pending": sum(1 for p in proposals if p.get("status") == "pending"),
    }

# ── Main Loop ──────────────────────────────────────────────────────────────────

def cycle(state: State) -> State:
    """One monitoring cycle. Separated from main() so it can be tested."""
    if state.mode == FAILBACK_IN_PROGRESS:
        return state                                  # the operator's failback is running

    if state.mode == FAILED_OVER:
        # Watch backup health AND passively probe primary so the operator sees when recovery happens.
        backup_ok = True if DRY_RUN else check_health(f"http://{state.backup_ip}{BACKUP_HEALTH_PATH}")
        M_BACKUP_UP.set(1 if backup_ok else 0)
        state.backup_up = backup_ok

        primary_ok = check_primary_health()
        if primary_ok and not state.primary_recovered_notified:
            state.primary_recovered_notified = True
            log.info("Primary (%s) appears healthy again while serving from backup — ready for operator failback.", PRIMARY_PROVIDER)
            notifications.notify(
                "PRIMARY_RECOVERED",
                f"Primary ({PRIMARY_PROVIDER}) health check is passing — ready for operator failback",
                {"domain": CF_DOMAIN, "primary_endpoint": PRIMARY_ENDPOINT},
            )
        elif not primary_ok:
            state.primary_recovered_notified = False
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
    log.info(
        "Providers: primary=%s backup=%s (%s) dns=%s dry_run=%s",
        PRIMARY_PROVIDER,
        BACKUP_PROVIDER,
        TOFU_DIR,
        DNS_PROVIDER,
        DRY_RUN,
    )
    log.info(f"Monitoring: {PRIMARY_ENDPOINT} every {CHECK_INTERVAL_SEC}s")
    log.info(f"Failover threshold: {FAILURE_THRESHOLD} consecutive failures")
    log.info(f"Metrics exposed on :{METRICS_PORT}/metrics")

    from webui import start_ui                       # local module, imported here to keep tests independent
    start_ui(
        UI_HOST,
        UI_PORT,
        snapshot,
        request_failback,
        UI_TOKEN,
        refresh_plan=refresh_plan_async,
        request_drill=request_drill,
        proposal_handlers={
            "list": lambda: PROPOSALS.list(limit=50),
            "create": create_proposal,
            "approve": lambda pid, note="": PROPOSALS.approve(pid, execute_approved_action, "operator", note),
            "reject": lambda pid, note="": PROPOSALS.reject(pid, "operator", note),
        },
        propose_token=MCP_PROPOSE_TOKEN,
    )
    log.info(
        "Web interface on http://%s:%s (operator actions %s, MCP proposals %s)",
        UI_HOST,
        UI_PORT,
        "enabled" if UI_TOKEN else "disabled",
        "enabled" if (MCP_PROPOSE_TOKEN or UI_TOKEN) else "disabled",
    )

    restored = load_state(STATE)
    if prepare_tofu():
        refresh_plan()                              # blueprint of the backup, shown before any failure
    if not restored:
        STATE.dns_target = primary_ip()
        STATE.set_mode(MONITORING)
        M_BACKUP_UP.set(0)
        save_state(STATE)
    while True:
        cycle(STATE)
        time.sleep(CHECK_INTERVAL_SEC)


if __name__ == "__main__":
    main()
