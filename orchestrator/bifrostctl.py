#!/usr/bin/env python3
"""
bifrostctl — the operator's command-line application for Project Bifrost.

One tool for the whole life cycle: set up the configuration, check that everything is
installed correctly, see the infrastructure and the backup blueprint, follow a failover live
and return the traffic to the primary. It talks to the orchestrator over the same HTTP API
as the web interface, so it works on the server without any UI.

Grammar follows https://cli.style:  bifrostctl <noun> <verb> [target] [--flags]
"""

import argparse
import difflib
import getpass
import hashlib
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from rich.console import Console, Group
from rich.live import Live
from rich.markup import escape
from rich.text import Text

VERSION = "2.0.0"
API_VERSION = "1"
DOCS = "README.md (section 5) and `bifrostctl guide`"
MODES = ("monitoring", "failover_in_progress", "failed_over", "failback_in_progress")
PROPOSAL_STATUSES = ("all", "pending", "approved", "rejected", "expired", "failed")
REQUIRED = ("PRIMARY_ENDPOINT", "CF_API_TOKEN", "CF_ZONE_ID", "CF_RECORD_ID", "CF_DOMAIN",
            "OVH_PROJECT_ID", "OVH_APPLICATION_KEY", "OVH_APPLICATION_SECRET", "OVH_CONSUMER_KEY")
SECRETS = (
    "CF_API_TOKEN", "OVH_APPLICATION_SECRET", "OVH_CONSUMER_KEY", "UI_TOKEN", "BIFROST_TOKEN",
    "MCP_PROPOSE_TOKEN", "NOTIFY_TELEGRAM_BOT_TOKEN", "NOTIFY_WEBHOOK_TOKEN",
    "HCLOUD_TOKEN", "DIGITALOCEAN_TOKEN", "VULTR_API_KEY", "LINODE_TOKEN",
    "AWS_SECRET_ACCESS_KEY", "SCW_SECRET_KEY", "HETZNER_DNS_API_TOKEN", "DO_API_TOKEN", "DNS_WEBHOOK_TOKEN",
)
DEFAULTS = {
    "UI_PORT": "8080", "DNS_TTL": "60", "ALERTMANAGER_URL": "http://127.0.0.1:9093",
    "OVH_ENDPOINT": "ovh-eu", "TF_VAR_region": "GRA11", "TF_VAR_flavor_name": "b3-8",
    "PRIMARY_PROVIDER": "AWS", "BACKUP_PROVIDER": "ovh", "DNS_PROVIDER": "cloudflare",
    "DRY_RUN": "false", "STATE_FILE": "state.json", "PROPOSALS_FILE": "proposals.json",
}
DNS_LABELS = {
    "cloudflare": "Cloudflare", "route53": "Route 53", "hetzner": "Hetzner DNS",
    "digitalocean": "DigitalOcean DNS", "webhook": "Webhook DNS",
}
INSTANCE_RESOURCE_TYPES = {
    "ovh_cloud_project_instance", "hcloud_server", "digitalocean_droplet", "aws_instance",
    "google_compute_instance", "azurerm_linux_virtual_machine", "vultr_instance",
    "linode_instance", "scaleway_instance_server",
}

out = Console(highlight=False, soft_wrap=True)                 # stdout: requested data only
err = Console(stderr=True, highlight=False, soft_wrap=True)    # stderr: everything else


class CliError(Exception):
    """An error with a stable machine code, a documented exit code and a recovery command."""

    def __init__(self, message: str, code: str = "error", exit_code: int = 1, run: str = "", retryable: bool = False):
        super().__init__(message)
        self.message, self.code, self.exit_code, self.run, self.retryable = message, code, exit_code, run, retryable


# ── Configuration (flags > environment > project .env > user config > defaults) ──

def read_env_file(path: Path) -> dict:
    values = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.split(" #")[0].strip().strip('"').strip("'")
    return values


def find_env_file(explicit: str | None) -> Path | None:
    if explicit:
        return Path(explicit)
    for folder in [Path.cwd(), *Path.cwd().parents]:
        if (folder / ".env").is_file():
            return folder / ".env"
        if (folder / "docker-compose.yml").is_file():
            break
    return None


class Config:
    """Resolved configuration; remembers where every value came from (config show)."""

    def __init__(self, args):
        self.values: dict[str, tuple[str, str]] = {k: (v, "default") for k, v in DEFAULTS.items()}
        user = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "bifrost" / "config.env"
        if user.is_file():
            self._merge(read_env_file(user), f"user config ({user})")
        self.env_file = find_env_file(getattr(args, "env_file", None))
        if self.env_file and self.env_file.is_file():
            self._merge(read_env_file(self.env_file), f"project ({self.env_file})")
        self._merge({k: v for k, v in os.environ.items() if k in self.known() or k.startswith(("BIFROST_", "CF_", "TF_VAR_"))}, "environment")
        if getattr(args, "url", None):
            self.values["BIFROST_URL"] = (args.url, "flag --url")
        if "BIFROST_URL" not in self.values:
            self.values["BIFROST_URL"] = (f"http://127.0.0.1:{self.get('UI_PORT')}", "default")

    @staticmethod
    def known():
        return set(REQUIRED) | set(DEFAULTS) | set(SECRETS) | {
            "PRIMARY_IP", "UI_TOKEN", "UI_HOST", "TOFU_DIR", "CHECK_INTERVAL_SEC",
            "FAILURE_THRESHOLD", "FAILBACK_DRAIN_SEC", "ORCHESTRATOR_METRICS_TARGET",
            "PRIMARY_PROVIDER", "BACKUP_PROVIDER", "DNS_PROVIDER", "DNS_DOMAIN", "DRY_RUN",
            "MCP_PROPOSE_TOKEN", "PROPOSAL_TTL_SEC", "STATE_FILE", "PROPOSALS_FILE",
            "EVENTS_FILE", "LOG_FILE", "HEALTH_TIMEOUT_SEC", "BACKUP_HEALTH_PATH",
            "BACKUP_READY_TIMEOUT_SEC", "BACKUP_READY_POLL_SEC", "METRICS_PORT",
            "NOTIFY_SLACK_WEBHOOK", "NOTIFY_DISCORD_WEBHOOK", "NOTIFY_TELEGRAM_BOT_TOKEN",
            "NOTIFY_TELEGRAM_CHAT_ID", "NOTIFY_WEBHOOK_URL", "NOTIFY_WEBHOOK_TOKEN",
            "AWS_ACCESS_KEY_ID", "AWS_SESSION_TOKEN", "ROUTE53_HOSTED_ZONE_ID",
            "HETZNER_DNS_ZONE_ID", "HETZNER_DNS_RECORD_ID", "HETZNER_DNS_RECORD_NAME",
            "DO_DNS_DOMAIN", "DO_DNS_RECORD_ID", "DNS_WEBHOOK_URL", "DNS_WEBHOOK_METHOD",
            "SCW_ACCESS_KEY",
        }

    def _merge(self, data: dict, origin: str):
        for k, v in data.items():
            if v != "":
                self.values[k] = (v, origin)

    def get(self, key: str, default: str = "") -> str:
        return self.values.get(key, (default, ""))[0]

    @property
    def url(self) -> str:
        return self.get("BIFROST_URL")


def mask(key: str, value: str) -> str:
    if key in SECRETS and value:
        return value[:4] + "…" + f"({len(value)} chars)"
    return value


def operator_token(args, cfg: Config) -> str:
    """Secrets never come from argv: environment, --token-file or --token-stdin."""
    if getattr(args, "token_stdin", False):
        return sys.stdin.readline().strip()
    if getattr(args, "token_file", None):
        return Path(args.token_file).read_text().strip()
    return cfg.get("BIFROST_TOKEN") or cfg.get("UI_TOKEN")


# ── HTTP ───────────────────────────────────────────────────────────────────────

def http_json(method: str, url: str, headers: dict | None = None, timeout: float = 5, body: bytes | None = None):
    """Returns (status, parsed JSON or {}). Raises OSError/URLError when the host is unreachable."""
    req = urllib.request.Request(url, method=method, headers=headers or {}, data=body)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw[:1] in (b"{", b"[") else {})
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"message": raw.decode(errors="replace")[:200]}


OVH_API = {"ovh-eu": "https://eu.api.ovh.com/1.0", "ovh-ca": "https://ca.api.ovh.com/1.0"}


def ovh_get(cfg: Config, path: str, timeout: float = 10):
    """Signed GET to the OVHcloud API (X-Ovh-* headers, SHA-1 signature as in the API documentation)."""
    base = OVH_API.get(cfg.get("OVH_ENDPOINT") or "ovh-eu")
    if not base:
        raise ValueError(f"unsupported OVH_ENDPOINT {cfg.get('OVH_ENDPOINT')!r} (use ovh-eu or ovh-ca)")
    with urllib.request.urlopen(base + "/auth/time", timeout=timeout) as r:   # the signature needs the server time
        ts = r.read().decode().strip()
    url = base + path
    sign = "+".join([cfg.get("OVH_APPLICATION_SECRET"), cfg.get("OVH_CONSUMER_KEY"), "GET", url, "", ts])
    headers = {"X-Ovh-Application": cfg.get("OVH_APPLICATION_KEY"), "X-Ovh-Consumer": cfg.get("OVH_CONSUMER_KEY"),
               "X-Ovh-Timestamp": ts, "X-Ovh-Signature": "$1$" + hashlib.sha1(sign.encode()).hexdigest()}
    return http_json("GET", url, headers, timeout)


def api(cfg: Config, path: str, method: str = "GET", token: str = "", body: dict | None = None) -> tuple[int, dict]:
    headers = {}
    if token:
        headers["X-Bifrost-Token"] = token
    raw_body = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        raw_body = json.dumps(body).encode("utf-8")
    try:
        return http_json(method, cfg.url.rstrip("/") + path, headers, body=raw_body)
    except (urllib.error.URLError, OSError) as e:
        raise CliError(f"orchestrator is not reachable at {cfg.url} ({getattr(e, 'reason', e)})",
                       "orchestrator_unreachable", 1, "docker compose up -d   (then: bifrostctl config check)", True)


def get_status(cfg: Config) -> dict:
    code, data = api(cfg, "/api/status")
    if code != 200:
        raise CliError(f"unexpected answer {code} from /api/status", "bad_response", 1, "bifrostctl config check", True)
    return data


# ── Formatting helpers ─────────────────────────────────────────────────────────

def fmt_time(iso: str | None) -> str:
    if not iso:
        return "–"
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone().strftime("%H:%M:%S")
    except ValueError:
        return iso


def fmt_sec(s) -> str:
    if s is None:
        return "–"
    s = float(s)
    return f"{s:.1f} s" if s < 60 else f"{int(s // 60)} min {round(s % 60)} s"


def since(iso: str | None) -> float | None:
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(iso.replace("Z", "+00:00"))).total_seconds()
    except (AttributeError, ValueError):
        return None


ICON = {"ok": "[green]✓[/]", "warn": "[yellow]![/]", "error": "[red]✗[/]", "skip": "[dim]–[/]",
        "planned": "[dim]○[/]", "creating": "[yellow]◐[/]", "created": "[green]✓[/]", "destroying": "[yellow]◐[/]",
        "destroyed": "[dim]✗[/]", "failed": "[red]✗[/]", "running": "[yellow]◐[/]", "pending": "[dim]○[/]"}
MODE_STYLE = {"monitoring": ("green", "MONITORING", "Primary is serving traffic"),
              "failover_in_progress": ("yellow", "FAILOVER IN PROGRESS", "Moving traffic to the backup"),
              "failed_over": ("red", "FAILED OVER", "Backup is serving traffic"),
              "failback_in_progress": ("yellow", "FAILBACK IN PROGRESS", "Returning traffic to the primary")}
STAGE_TEXT = {"none": ("planned", "not created"), "creating": ("creating", "creating (OpenTofu)"),
              "booting": ("creating", "booting (cloud-init)"), "ready": ("created", "ready"),
              "switching": ("created", "ready · DNS switching"), "active": ("created", "serving traffic"),
              "draining": ("created", "draining clients"), "removing": ("destroying", "removing (OpenTofu)")}


def is_instance_resource(rtype: str) -> bool:
    return rtype in INSTANCE_RESOURCE_TYPES or rtype.endswith(("_instance", "_server", "_droplet", "_virtual_machine"))


def short_resource_kind(rtype: str) -> str:
    for prefix in (
        "ovh_cloud_project_", "google_compute_", "azurerm_linux_", "scaleway_instance_",
        "digitalocean_", "hcloud_", "linode_", "vultr_", "aws_",
    ):
        if rtype.startswith(prefix):
            return rtype[len(prefix):]
    return rtype


def providers_of(s: dict) -> tuple[str, str, str, str]:
    """Returns (primary_label, backup_label, dns_label, dns_title)."""
    p = s.get("providers") or {}
    primary = p.get("primary") or "AWS"
    backup = p.get("backup_label") or p.get("backup") or "OVHcloud"
    dns_raw = p.get("dns") or (s.get("dns") or {}).get("provider") or "cloudflare"
    dns_label = DNS_LABELS.get(str(dns_raw).lower(), str(dns_raw) or "Cloudflare")
    dns_title = dns_label if dns_label.lower().endswith("dns") else f"{dns_label} DNS"
    return primary, backup, dns_label, dns_title


def header(s: dict) -> list[str]:
    mode = s.get("mode", "monitoring")
    color, label, title = MODE_STYLE.get(mode, ("white", mode.upper(), ""))
    if mode == "monitoring" and s.get("consecutive_failures"):
        color, title = "yellow", "Primary health check is failing"
    dry = "  [bold yellow]\\[DRY RUN][/]" if s.get("dry_run") else ""
    lines = [f"[bold]Bifrost[/]  {escape(s.get('dns', {}).get('domain', '–'))}{dry}   [dim]{fmt_time(s.get('time'))}[/]",
             f"[{color}]● {label}[/]  {title}"]
    if s.get("phase"):
        lines.append(f"  [yellow]◐[/] current step: {escape(s['phase'])}")
    pending_proposals = int(s.get("proposals_pending") or 0)
    if pending_proposals:
        noun_str = "proposal" if pending_proposals == 1 else "proposals"
        lines.append(f"  [yellow]![/] {pending_proposals} pending {noun_str}  [dim](bifrostctl proposals list)[/]")
    return lines


def render_map(s: dict) -> list[str]:
    """Topology of the system with the active route of the traffic."""
    primary, backup, dns = s.get("primary", {}), s.get("backup", {}), s.get("dns", {})
    primary_label, backup_label, _, dns_title = providers_of(s)
    stage = backup.get("stage") or ("active" if s.get("mode") == "failed_over" else "none")
    to_backup = bool(backup.get("ip")) and dns.get("target") == backup.get("ip")
    switching = stage == "switching"
    left = "[blue]║[/]" if not to_backup else "[dim]┆[/]"
    right = "[blue]║[/]" if to_backup else ("[yellow]┆[/]" if switching else "[dim]┆[/]")
    p_up = primary.get("up")
    p_state = {True: "[green]● healthy[/]", False: "[red]● failing[/]"}.get(p_up, "[dim]● unknown[/]")
    b_icon, b_text = STAGE_TEXT.get(stage, ("planned", stage))
    b_color = {"created": "green", "creating": "yellow", "destroying": "yellow"}.get(b_icon, "dim")
    plan_server = next((r for r in s.get("plan", {}).get("resources", []) if is_instance_resource(r.get("type", ""))), None)
    b_detail = escape(backup.get("ip") or (plan_server or {}).get("details", "").split(" · cloud-init")[0] or "–")
    pad = lambda markup, width: markup + " " * max(0, width - len(Text.from_markup(markup).plain))
    return [
        "                       clients",
        "                          │",
        f"            {escape(dns_title)} · TTL {dns.get('ttl', '–')} s",
        f"            → {escape(dns.get('target') or '–')}",
        "            ┌─────────────┴─────────────┐",
        f"            {left}                           {right}" + ("   [yellow]switching…[/]" if switching else ""),
        pad(f"     {escape(primary_label)} · primary", 31) + f"{escape(backup_label)} · backup",
        pad(f"     {escape(primary.get('ip') or '–')}", 31) + b_detail,
        pad(f"     {p_state}", 31) + f"[{b_color}]● {b_text}[/]",
    ]


def render_plan(s: dict) -> list[str]:
    """Blueprint of the backup infrastructure from `tofu plan`, with live status of each resource."""
    plan, res = s.get("plan") or {}, s.get("resources") or {}
    _, backup_label, _, _ = providers_of(s)
    backup_slug = str((s.get("providers") or {}).get("backup") or "ovh").lower()
    if not plan.get("ok"):
        guide_topic = "ovh" if backup_slug == "ovh" else "providers"
        return [f"[red]✗[/] no blueprint: {escape(plan.get('error', 'tofu plan has not run'))}",
                f"  fix: bifrostctl config check   ·   bifrostctl guide {guide_topic}"]
    items = plan.get("resources", [])
    creates = sum(r["action"] == "create" for r in items)
    lines = [f"Backup blueprint  [dim]tofu plan {fmt_time(plan.get('generated_at'))} · "
             f"{creates} to create · {len(items) - creates} existing[/]", escape(backup_label)]
    for i, r in enumerate(items):
        last = i == len(items) - 1
        status = res.get(r["address"], "created" if r["action"] == "exists" else "planned")
        rtype = r.get("type", "")
        kind = short_resource_kind(rtype)
        lines.append(f"{'└──' if last else '├──'} {ICON.get(status, '○')} {escape(kind):<9} {escape(r['name']):<20} [dim]{escape(r['details'])}[/]")
        if is_instance_resource(rtype):
            stage = (s.get("backup") or {}).get("stage", "none")
            hc = {"booting": "running", "ready": "created", "switching": "created", "active": "created",
                  "draining": "created"}.get(stage, "pending")
            lines.append(f"{'    ' if last else '│   '}└── {ICON[hc]} health    /health → ready for traffic")
    return lines


def failover_steps(s: dict) -> list[str]:
    mode, stage = s.get("mode"), (s.get("backup") or {}).get("stage", "none")
    primary_label, _, dns_label, _ = providers_of(s)
    n, t = s.get("consecutive_failures", 0), s.get("failure_threshold", 3)
    f = s.get("last_failover") or {}
    if mode == "failback_in_progress":
        phase = s.get("phase", "")
        order = ["checking primary", "updating DNS", "draining", "removing backup"]
        cur = next((i for i, p in enumerate(order) if phase.startswith(p)), 0)
        names = ["check primary", f"DNS back to {primary_label}", "drain clients", "remove backup"]
        return ["Failback"] + [f"  {ICON['created' if i < cur else 'running' if i == cur else 'pending']} {escape(names[i])}" for i in range(4)]
    if mode == "failover_in_progress" or (mode == "failed_over" and f):
        idx = {"creating": 1, "booting": 2, "ready": 3, "switching": 3, "active": 4}.get(stage, 1 if mode != "failed_over" else 4)
        detect = None
        if f.get("first_failure_at") and f.get("detected_at"):
            detect = (datetime.fromisoformat(f["detected_at"]) - datetime.fromisoformat(f["first_failure_at"])).total_seconds()
        done = mode == "failed_over"
        rows = [("detection", f"{n}/{t} failed checks", fmt_sec(detect) if done else ""),
                ("provisioning", "OpenTofu apply", fmt_sec(f.get("provision_seconds")) if done else ""),
                ("backup ready", "waiting for /health", fmt_sec(f.get("backup_ready_seconds")) if done else ""),
                ("DNS switch", f"{dns_label} A record", fmt_sec(f.get("dns_update_seconds")) if done else "")]
        title = f"Failover  [dim]total {fmt_sec(f.get('sequence_seconds'))}[/]" if done else "Failover"
        return [title] + [f"  {ICON['created' if i < idx else 'running' if i == idx else 'pending']} {a:<13} [dim]{escape(b):<22}[/] {c}"
                          for i, (a, b, c) in enumerate(rows)]
    blocks = "".join("[red]■[/]" if i < n else "[dim]□[/]" for i in range(min(t, 20)))
    return [f"Detection {blocks} {n}/{t} failed checks" + (f", first at {fmt_time(s.get('first_failure_at'))}" if s.get("first_failure_at") else "")]


def checks_bar(s: dict) -> str:
    hist = s.get("history", [])[-60:]
    return "Checks    [dim]" + "▮" * (60 - len(hist)) + "[/]" + "".join("[green]▮[/]" if c.get("ok") else "[red]▮[/]" for c in hist)


def dashboard(s: dict) -> list[str]:
    primary_label, _, _, _ = providers_of(s)
    lines = header(s) + [""] + render_map(s) + [""] + failover_steps(s) + [""] + render_plan(s) + ["", checks_bar(s)]
    if s.get("mode") == "failed_over":
        lines += ["", f"[yellow]When {escape(primary_label)} works again: bifrostctl failback start[/]"]
    return lines


def emit(lines: list[str]) -> None:
    for line in lines:
        out.print(line)


def emit_json(data) -> None:
    sys.stdout.write(json.dumps(data, indent=2, default=str) + "\n")


# ── system ─────────────────────────────────────────────────────────────────────

def cmd_system_status(args, cfg):
    s = get_status(cfg)
    if args.json:
        return emit_json(s)
    emit(header(s) + [""] + render_map(s) + [""] + failover_steps(s))


def cmd_system_watch(args, cfg):
    if not out.is_terminal:                     # no redraws when piped: one line per state change
        last = None
        while True:
            s = get_status(cfg)
            key = (s.get("mode"), s.get("phase"), (s.get("backup") or {}).get("stage"))
            if key != last:
                print(json.dumps({"time": s.get("time"), "mode": key[0], "phase": key[1], "backup_stage": key[2]}) if args.json
                      else f"{s.get('time')}\t{key[0]}\t{key[2]}\t{key[1]}", flush=True)
                last = key
            time.sleep(args.interval)
    with Live(console=out, refresh_per_second=4, screen=False, transient=False) as live:
        while True:
            try:
                view = dashboard(get_status(cfg))
            except CliError as e:
                view = [f"[red]✗ {escape(e.message)}[/]", f"  run: {escape(e.run)}"]
            live.update(Group(*[Text.from_markup(v) for v in view + ["", "[dim]Ctrl+C to exit[/]"]]))
            time.sleep(args.interval)


def parse_duration(text: str) -> int:
    m = re.fullmatch(r"(\d+)(s|m|h)?", text.strip())
    if not m:
        raise CliError(f"invalid duration {text!r}", "invalid_usage", 2, "use e.g. --timeout 15m")
    return int(m.group(1)) * {"s": 1, "m": 60, "h": 3600, None: 1}[m.group(2)]


def cmd_system_wait(args, cfg):
    deadline = time.monotonic() + parse_duration(args.timeout)
    last = None
    while time.monotonic() < deadline:
        try:
            s = get_status(cfg)
            if s.get("mode") == args.mode:
                return
            if err.is_terminal and s.get("phase") != last:
                err.print(f"[dim]waiting for {args.mode} · now {s.get('mode')} {escape(s.get('phase') or '')}[/]")
                last = s.get("phase")
        except CliError:
            pass
        time.sleep(2)
    raise CliError(f"mode {args.mode} was not reached within {args.timeout}", "timeout", 1, "bifrostctl system status", True)


# ── infra ──────────────────────────────────────────────────────────────────────

def cmd_infra_map(args, cfg):
    s = get_status(cfg)
    if args.json:
        return emit_json({"primary": s.get("primary"), "backup": s.get("backup"), "dns": s.get("dns"), "mode": s.get("mode")})
    emit(render_map(s))


def cmd_infra_plan(args, cfg):
    if args.refresh:
        token = operator_token(args, cfg)
        before = get_status(cfg).get("plan", {}).get("generated_at")
        code, data = api(cfg, "/api/plan", "POST", token)
        if code in (401, 403):
            raise CliError(data.get("message", "unauthorized"), "unauthorized", 3,
                           "export UI_TOKEN=<token from .env>   (or --token-file <path>)")
        if code not in (200, 202):
            raise CliError(data.get("message", f"HTTP {code}"), "precondition_failed", 5,
                           "bifrostctl infra plan", True)
        err.print("[dim]running tofu plan …[/]") if err.is_terminal else None
        for _ in range(60):
            if get_status(cfg).get("plan", {}).get("generated_at") != before:
                break
            time.sleep(1)
    s = get_status(cfg)
    if args.json:
        return emit_json({"plan": s.get("plan"), "resources": s.get("resources")})
    emit(render_plan(s))
    if not s.get("plan", {}).get("ok"):
        raise CliError("tofu plan failed", "plan_failed", 1, "bifrostctl config check", True)


# ── events ─────────────────────────────────────────────────────────────────────

def event_record(e: dict) -> dict:
    if e.get("event") == "FAILOVER_COMPLETED":
        return {"time": e.get("timestamp"), "event": "failover", "target": e.get("backup_ip"), "seconds": e.get("sequence_seconds")}
    if e.get("event") == "FAILBACK_COMPLETED":
        return {"time": e.get("timestamp"), "event": "failback", "target": e.get("primary_ip"), "seconds": e.get("failback_seconds"),
                "backup_destroyed": e.get("backup_destroyed")}
    if e.get("event") == "DRILL_COMPLETED":
        return {"time": e.get("timestamp"), "event": "drill", "target": e.get("dns_domain") or e.get("primary_ip") or "",
                "seconds": e.get("drill_seconds"), "plan_ok": e.get("plan_ok"), "planned_resources": e.get("planned_resources")}
    return {"time": e.get("timestamp"), "event": str(e.get("event", "")).lower()}


def cmd_events_list(args, cfg):
    records = [event_record(e) for e in reversed(get_status(cfg).get("events", [])[-args.limit:])]
    if args.json:
        return emit_json(records)
    if not records:
        if out.is_terminal:
            err.print("No events yet. A failover, failback or DR drill will be listed here.")
        return
    for r in records:
        if args.plain:
            print(f"{r['time']}\t{r['event']}\t{r.get('target', '')}\t{r.get('seconds', '')}")
        elif r["event"] == "drill":
            plan_info = f"plan ok ({r.get('planned_resources', 0)} resources)" if r.get("plan_ok") else "plan not ready"
            out.print(f"{fmt_time(r['time'])}  {'drill':<9} → {escape(str(r.get('target') or '–'))}  in {fmt_sec(r.get('seconds'))}, {plan_info}")
        else:
            extra = "" if r["event"] != "failback" else (", backup removed" if r.get("backup_destroyed") else ", [red]backup NOT removed[/]")
            out.print(f"{fmt_time(r['time'])}  {r['event']:<9} → {escape(str(r.get('target')))}  in {fmt_sec(r.get('seconds'))}{extra}")


# ── proposals ──────────────────────────────────────────────────────────────────

PROPOSAL_STYLE = {
    "pending": "[yellow]○ pending[/]",
    "approved": "[green]✓ approved[/]",
    "rejected": "[dim]✗ rejected[/]",
    "expired": "[dim]– expired[/]",
    "failed": "[red]✗ failed[/]",
}


def cmd_proposals_list(args, cfg):
    code, data = api(cfg, "/api/proposals")
    if code != 200:
        raise CliError(data.get("message", f"unexpected answer {code} from /api/proposals"), "bad_response", 1,
                       "bifrostctl system status", True)
    items = data.get("proposals") if isinstance(data, dict) else []
    if not isinstance(items, list):
        items = []
    if args.status and args.status != "all":
        items = [p for p in items if p.get("status") == args.status]
    items = items[: max(1, args.limit)]
    if args.json:
        return emit_json(items)
    if not items:
        if out.is_terminal:
            err.print("No proposals found.")
        return
    for p in items:
        if args.plain:
            print("\t".join(str(p.get(k) or "") for k in ("id", "status", "action", "actor", "expires_at", "reason")))
        else:
            st = PROPOSAL_STYLE.get(p.get("status", ""), escape(str(p.get("status", ""))))
            ts = fmt_time(p.get("expires_at") if p.get("status") == "pending" else p.get("decided_at") or p.get("created_at"))
            ts_label = "expires" if p.get("status") == "pending" else "at"
            out.print(f"{escape(str(p.get('id', '')))}  {st}  [bold]{escape(str(p.get('action', '')))}[/]  "
                      f"by {escape(str(p.get('actor', '')))}  [dim]{ts_label} {ts}[/]")
            if p.get("reason"):
                out.print(f"  reason: {escape(str(p['reason']))}")
            if p.get("result_message"):
                out.print(f"  [dim]result: {escape(str(p['result_message']))}[/]")


def cmd_proposals_approve(args, cfg):
    if not args.yes:
        if not can_prompt(args):
            raise CliError("confirmation required in non-interactive mode", "confirmation_required", 2,
                           f"bifrostctl proposals approve {args.proposal_id} --yes")
        if input(f"Approve and execute proposal {args.proposal_id}? [y/N] ").strip().lower() != "y":
            err.print("Cancelled, proposal left pending.")
            return
    token = operator_token(args, cfg)
    code, data = api(cfg, f"/api/proposals/{args.proposal_id}/approve", "POST", token, {"note": args.note or ""})
    if code in (401, 403):
        raise CliError(data.get("message", "unauthorized"), "unauthorized", 3,
                       "export UI_TOKEN=<token from .env>   (or --token-file <path>)")
    if code == 404:
        raise CliError(data.get("message", f"proposal {args.proposal_id} not found"), "not_found", 4,
                       "bifrostctl proposals list")
    if code == 409:
        raise CliError(data.get("message", f"HTTP {code}"), "precondition_failed", 5, "bifrostctl proposals list")
    if code not in (200, 202):
        raise CliError(data.get("message", f"HTTP {code}"), "error", 1, "bifrostctl proposals list")
    if args.json:
        return emit_json(data)
    out.print(f"[green]✓[/] approved {escape(args.proposal_id)}: {escape(data.get('message', 'started'))}")


def cmd_proposals_reject(args, cfg):
    token = operator_token(args, cfg)
    code, data = api(cfg, f"/api/proposals/{args.proposal_id}/reject", "POST", token, {"note": args.note or ""})
    if code in (401, 403):
        raise CliError(data.get("message", "unauthorized"), "unauthorized", 3,
                       "export UI_TOKEN=<token from .env>   (or --token-file <path>)")
    if code == 404:
        raise CliError(data.get("message", f"proposal {args.proposal_id} not found"), "not_found", 4,
                       "bifrostctl proposals list")
    if code == 409:
        raise CliError(data.get("message", f"HTTP {code}"), "precondition_failed", 5, "bifrostctl proposals list")
    if code != 200:
        raise CliError(data.get("message", f"HTTP {code}"), "error", 1, "bifrostctl proposals list")
    if args.json:
        return emit_json(data)
    out.print(f"[green]✓[/] rejected {escape(args.proposal_id)}: {escape(data.get('message', 'rejected'))}")


# ── drill ──────────────────────────────────────────────────────────────────────

def cmd_drill_start(args, cfg):
    token = operator_token(args, cfg)
    code, data = api(cfg, "/api/drill", "POST", token)
    if code in (401, 403):
        raise CliError(data.get("message", "unauthorized"), "unauthorized", 3,
                       "export UI_TOKEN=<token from .env>   (or --token-file <path>)")
    if code == 409:
        raise CliError(data.get("message", f"HTTP {code}"), "precondition_failed", 5, "bifrostctl system status")
    if code not in (200, 202):
        raise CliError(data.get("message", f"HTTP {code}"), "error", 1, "bifrostctl system status")
    if args.json:
        return emit_json(data)
    out.print(f"[green]✓[/] {escape(data.get('message', 'DR drill started'))}")


# ── failback ───────────────────────────────────────────────────────────────────

def can_prompt(args) -> bool:
    return sys.stdin.isatty() and sys.stderr.isatty() and not args.no_input and os.environ.get("CI") != "true"


def cmd_failback_start(args, cfg):
    s = get_status(cfg)
    if s.get("mode") != "failed_over":
        raise CliError(f"failback is possible only after a failover (current mode: {s.get('mode')})",
                       "precondition_failed", 5, "bifrostctl system status")
    backup, dns = s.get("backup", {}), s.get("dns", {})
    _, backup_label, _, _ = providers_of(s)
    plan_server = next((r for r in (s.get("plan") or {}).get("resources", []) if is_instance_resource(r.get("type", ""))), None)
    backup_target = (plan_server or {}).get("address") or f"{backup_label} backup"
    primary_ip = s.get("primary", {}).get("ip")
    change = [f"check   {s.get('primary', {}).get('endpoint')} must answer 200",
              f"dns     {dns.get('domain')} A {backup.get('ip')} → {primary_ip}",
              f"wait    FAILBACK_DRAIN_SEC (default = TTL {dns.get('ttl')} s) for clients with the old record",
              f"destroy {backup_target} ({backup.get('ip')})"]
    if args.preview:
        if args.json:
            return emit_json({"preview": True, "changes": change})
        return emit(change)
    if not args.yes:
        if not can_prompt(args):
            raise CliError("confirmation required in non-interactive mode", "confirmation_required", 2,
                           "bifrostctl failback start --yes")
        err.print("\n".join(change))
        if input("Return the traffic to the primary? [y/N] ").strip().lower() != "y":
            err.print("Cancelled, nothing changed.")
            return
    token = operator_token(args, cfg)
    code, data = api(cfg, "/api/failback", "POST", token)
    if code in (401, 403):
        raise CliError(data.get("message", "unauthorized"), "unauthorized", 3,
                       "export UI_TOKEN=<token from .env>   (or --token-file <path>)")
    if code != 202:
        raise CliError(data.get("message", f"HTTP {code}"), "precondition_failed", 5, "bifrostctl system status")
    err.print("Failback started.")
    if args.no_wait:
        return
    last = None
    while True:
        time.sleep(1)
        s = get_status(cfg)
        if s.get("phase") and s["phase"] != last:
            err.print(f"  … {escape(s['phase'])}")
            last = s["phase"]
        if s.get("mode") == "monitoring":
            out.print("[green]✓[/] traffic is back on the primary")
            return
        if s.get("mode") == "failed_over":
            raise CliError("failback was aborted, the backup still serves traffic", "failback_aborted", 1,
                           "docker compose logs orchestrator", True)


# ── config ─────────────────────────────────────────────────────────────────────

INIT_FIELDS = [  # key, flag, prompt, secret
    ("PRIMARY_ENDPOINT", "primary_endpoint", "Health check URL of the primary (e.g. http://203.0.113.10/health)", False),
    ("CF_DOMAIN", "domain", "Domain that is redirected (e.g. failover.example.com)", False),
    ("CF_ZONE_ID", "zone_id", "Cloudflare zone ID", False),
    ("CF_API_TOKEN", None, "Cloudflare API token (Zone → DNS → Edit)", True),
    ("CF_RECORD_ID", "record_id", "Cloudflare A record ID", False),
    ("OVH_PROJECT_ID", "project_id", "OVHcloud Public Cloud project ID", False),
    ("OVH_APPLICATION_KEY", None, "OVHcloud application key", False),
    ("OVH_APPLICATION_SECRET", None, "OVHcloud application secret", True),
    ("OVH_CONSUMER_KEY", None, "OVHcloud consumer key", True),
]


def lookup_record_id(zone: str, domain: str, token: str) -> str:
    try:
        code, data = http_json("GET", f"https://api.cloudflare.com/client/v4/zones/{zone}/dns_records?type=A&name={domain}",
                               {"Authorization": f"Bearer {token}"}, 10)
    except (urllib.error.URLError, OSError):
        return ""
    result = data.get("result") or []
    return result[0]["id"] if code == 200 and result else ""


def atomic_write(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".env.")
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def cmd_config_init(args, cfg):
    target = Path(args.file) if args.file != "-" else None
    if target and target.exists() and not args.overwrite and not args.preview:
        raise CliError(f"{target} already exists", "conflict", 5, "bifrostctl config init --overwrite   (or: bifrostctl config check)")
    values, interactive = {}, can_prompt(args)
    for key, flag, prompt, secret in INIT_FIELDS:
        value = (getattr(args, flag) if flag else None) or os.environ.get(key, "")
        if not value and key == "CF_RECORD_ID" and values.get("CF_API_TOKEN") and not args.offline:
            value = lookup_record_id(values["CF_ZONE_ID"], values["CF_DOMAIN"], values["CF_API_TOKEN"])
            if value:
                err.print(f"[green]✓[/] found A record {escape(values['CF_DOMAIN'])} → id {value}")
        if not value:
            if not interactive:
                hint = f"--{flag.replace('_', '-')}" if flag else f"the environment variable {key}"
                raise CliError(f"missing {key}", "missing_input", 2, f"provide {hint}")
            value = (getpass.getpass if secret else input)(f"{prompt}: ").strip()
            if not value:
                raise CliError(f"{key} is required", "missing_input", 2, "bifrostctl guide install")
        values[key] = value
    host = urlparse(values["PRIMARY_ENDPOINT"]).hostname or ""
    values["PRIMARY_IP"] = args.primary_ip or (host if re.fullmatch(r"[\d.]+", host) else "")
    values["UI_TOKEN"] = os.environ.get("UI_TOKEN") or secrets.token_hex(24)
    template = (Path(__file__).resolve().parent.parent / ".env.example")
    text = template.read_text() if template.is_file() else "\n".join(f"{k}=" for k in values) + "\n"
    for k, v in values.items():
        text, n = re.subn(rf"^{k}=.*$", f"{k}={v}", text, flags=re.M)
        if not n:
            text += f"{k}={v}\n"
    if args.preview or target is None:
        shown = text if target is None else re.sub(rf"^({'|'.join(SECRETS)})=(.+)$", lambda m: f"{m[1]}={mask(m[1], m[2])}", text, flags=re.M)
        sys.stdout.write(shown)
        return
    atomic_write(target, text)
    err.print(f"[green]✓[/] wrote {target} (mode 600)")
    flags = " ".join(f"--{f.replace('_', '-')} {values[k]}" for k, f, _, s in INIT_FIELDS if f)
    err.print(f"[dim]reusable: bifrostctl config init {flags}   (secrets from CF_API_TOKEN / OVH_APPLICATION_SECRET / OVH_CONSUMER_KEY)[/]")
    err.print("next: bifrostctl config check")


def tf_default(cfg: Config, var: str) -> str:
    if cfg.get(f"TF_VAR_{var}") and cfg.values[f"TF_VAR_{var}"][1] != "default":
        return cfg.get(f"TF_VAR_{var}")
    base = cfg.env_file.parent if cfg.env_file else Path.cwd()
    tf = Path(cfg.get("TOFU_DIR") or base / "tofu")
    tf = tf if tf.is_absolute() else base / tf
    try:
        m = re.search(rf'variable\s+"{var}"\s*{{[^}}]*?default\s*=\s*"([^"]+)"', (tf / "variables.tf").read_text(), re.S)
        return m.group(1) if m else cfg.get(f"TF_VAR_{var}")
    except OSError:
        return cfg.get(f"TF_VAR_{var}")


BACKUP_REQUIRED = {
    "ovh": ("OVH_PROJECT_ID", "OVH_APPLICATION_KEY", "OVH_APPLICATION_SECRET", "OVH_CONSUMER_KEY"),
    "hetzner": ("HCLOUD_TOKEN",),
    "digitalocean": ("DIGITALOCEAN_TOKEN",),
    "aws": ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"),
    "vultr": ("VULTR_API_KEY",),
    "linode": ("LINODE_TOKEN",),
    "scaleway": ("SCW_ACCESS_KEY", "SCW_SECRET_KEY"),
}

DNS_REQUIRED = {
    "cloudflare": ("CF_API_TOKEN", "CF_ZONE_ID", "CF_RECORD_ID"),
    "route53": ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "ROUTE53_HOSTED_ZONE_ID"),
    "hetzner": ("HETZNER_DNS_API_TOKEN", "HETZNER_DNS_ZONE_ID", "HETZNER_DNS_RECORD_ID"),
    "digitalocean": ("DO_API_TOKEN", "DO_DNS_DOMAIN", "DO_DNS_RECORD_ID"),
    "webhook": ("DNS_WEBHOOK_URL",),
}


def required_for_providers(cfg: Config) -> tuple[list[str], str, str]:
    backup_provider = (cfg.get("BACKUP_PROVIDER") or "ovh").strip().lower()
    dns_provider = (cfg.get("DNS_PROVIDER") or "cloudflare").strip().lower()
    req = ["PRIMARY_ENDPOINT"]
    for k in DNS_REQUIRED.get(dns_provider, ()):
        if k not in req:
            req.append(k)
    if dns_provider in ("cloudflare", "route53") and not (cfg.get("DNS_DOMAIN") or cfg.get("CF_DOMAIN")):
        req.append("CF_DOMAIN" if dns_provider == "cloudflare" else "DNS_DOMAIN")
    for k in BACKUP_REQUIRED.get(backup_provider, ()):
        if k not in req:
            req.append(k)
    return req, backup_provider, dns_provider


def find_provider_module(cfg: Config, backup_provider: str) -> Path | None:
    if cfg.get("TOFU_DIR"):
        base = cfg.env_file.parent if cfg.env_file else Path.cwd()
        explicit = Path(cfg.get("TOFU_DIR"))
        explicit = explicit if explicit.is_absolute() else base / explicit
        if explicit.is_dir():
            return explicit
    repo_root = Path(__file__).resolve().parent.parent
    candidates = [repo_root / "tofu" / "providers" / backup_provider]
    if cfg.env_file:
        candidates.insert(0, cfg.env_file.parent / "tofu" / "providers" / backup_provider)
    candidates.append(Path.cwd() / "tofu" / "providers" / backup_provider)
    for c in candidates:
        if c.is_dir():
            return c
    return None


def run_checks(cfg: Config, offline: bool = False) -> list[dict]:
    """All readiness checks. Read-only: nothing is created or changed anywhere."""
    results = []

    def add(group, name, status, detail, fix=""):
        results.append({"group": group, "check": name, "status": status, "detail": detail, "fix": fix})

    req_keys, backup_provider, dns_provider = required_for_providers(cfg)
    domain_val = cfg.get("DNS_DOMAIN") or cfg.get("CF_DOMAIN")

    # configuration
    if cfg.env_file and cfg.env_file.is_file():
        add("configuration", "env file", "ok", f"{cfg.env_file}")
    elif all(cfg.get(k) for k in req_keys):
        add("configuration", "env file", "ok", "values from the environment")
    else:
        add("configuration", "env file", "error", "no .env found", "bifrostctl config init")
    missing = [k for k in req_keys if not cfg.get(k)]
    add("configuration", "required values", "error" if missing else "ok",
        f"missing ({backup_provider}/{dns_provider}): {', '.join(missing)}" if missing else f"all set ({backup_provider} + {dns_provider})",
        "bifrostctl config init --overwrite" if missing else "")
    add("configuration", "operator token", "ok" if cfg.get("UI_TOKEN") else "warn",
        "set, operator actions enabled" if cfg.get("UI_TOKEN") else "UI_TOKEN empty, interfaces are read-only",
        "" if cfg.get("UI_TOKEN") else "set UI_TOKEN in .env, then: docker compose up -d")
    if backup_provider != "ovh":
        mod = find_provider_module(cfg, backup_provider)
        add("configuration", "provider module", "ok" if mod else "error",
            f"found {mod}" if mod else f"tofu/providers/{backup_provider} not found",
            "" if mod else "bifrostctl guide providers")

    def net(group, name, fn):
        if offline:
            return add(group, name, "skip", "skipped (--offline)")
        try:
            fn()
        except (urllib.error.URLError, OSError, ValueError, KeyError) as e:
            add(group, name, "error", f"request failed: {getattr(e, 'reason', e)}", "check the internet connection of the control node")

    cf_auth = {"Authorization": f"Bearer {cfg.get('CF_API_TOKEN')}"}

    def cloudflare_token():
        code, data = http_json("GET", "https://api.cloudflare.com/client/v4/user/tokens/verify", cf_auth, 10)
        ok = code == 200 and data.get("result", {}).get("status") == "active"
        add("cloud access", "Cloudflare token", "ok" if ok else "error", "valid and active" if ok else f"rejected (HTTP {code})",
            "" if ok else "bifrostctl guide cloudflare")

    def cloudflare_record():
        code, data = http_json("GET", f"https://api.cloudflare.com/client/v4/zones/{cfg.get('CF_ZONE_ID')}/dns_records/{cfg.get('CF_RECORD_ID')}",
                               cf_auth, 10)
        r = data.get("result") or {}
        if code != 200 or not r:
            return add("cloud access", "DNS record", "error", f"record not found (HTTP {code})", "bifrostctl guide cloudflare")
        problems = []
        if r.get("name") != domain_val:
            problems.append(f"name is {r.get('name')}, expected {domain_val}")
        if r.get("type") != "A":
            problems.append(f"type {r.get('type')}, expected A")
        if r.get("proxied"):
            problems.append("proxy is ON, must be DNS only")
        if str(r.get("ttl")) != cfg.get("DNS_TTL"):
            problems.append(f"TTL {r.get('ttl')}, expected {cfg.get('DNS_TTL')}")
        detail = f"{r.get('name')} → {r.get('content')} (TTL {r.get('ttl')}, proxy {'on' if r.get('proxied') else 'off'})"
        add("cloud access", "DNS record", "warn" if problems else "ok", "; ".join(problems) or detail,
            "fix the record in the Cloudflare dashboard" if problems else "")

    def ovh():
        project, region, flavor = cfg.get("OVH_PROJECT_ID"), tf_default(cfg, "region"), tf_default(cfg, "flavor_name")
        code, data = ovh_get(cfg, f"/cloud/project/{project}")
        if code in (401, 403):
            return add("cloud access", "OVHcloud API", "error", f"credentials rejected (HTTP {code})", "bifrostctl guide ovh")
        if code == 404:
            return add("cloud access", "OVHcloud API", "error", f"project {project} not found", "bifrostctl guide ovh")
        if code != 200:
            return add("cloud access", "OVHcloud API", "error", f"unexpected answer (HTTP {code})", "bifrostctl guide ovh")
        add("cloud access", "OVHcloud API", "ok", f"project {data.get('description') or project}, status {data.get('status', '?')}")
        code, regions = ovh_get(cfg, f"/cloud/project/{project}/region")
        if code == 200 and isinstance(regions, list) and region not in regions:
            return add("cloud access", "region / flavor", "error", f"region {region} is not available in this project",
                       f"set TF_VAR_region in .env, one of: {', '.join(sorted(regions)[:8])}")
        code, flavors = ovh_get(cfg, f"/cloud/project/{project}/flavor?region={region}")
        names = {f.get("name") for f in flavors if f.get("available", True)} if code == 200 and isinstance(flavors, list) else set()
        add("cloud access", "region / flavor", "ok" if flavor in names else "error",
            f"{flavor} available in {region}" if flavor in names else f"{flavor} is not available in {region}",
            "" if flavor in names else "set TF_VAR_flavor_name (and TF_VAR_region) in .env")

    def primary():
        t0 = time.monotonic()
        code, _ = http_json("GET", cfg.get("PRIMARY_ENDPOINT"), {}, 10)
        ms = round((time.monotonic() - t0) * 1000)
        add("cloud access", "primary health", "ok" if code == 200 else "error",
            f"{cfg.get('PRIMARY_ENDPOINT')} → {code} in {ms} ms", "" if code == 200 else "bifrostctl guide primary")

    if not missing:
        if dns_provider == "cloudflare":
            net("cloud access", "Cloudflare token", cloudflare_token)
            net("cloud access", "DNS record", cloudflare_record)
        if backup_provider == "ovh":
            net("cloud access", "OVHcloud API", ovh)
        net("cloud access", "primary health", primary)

    # control node
    snap = None
    try:
        code, snap = http_json("GET", cfg.url.rstrip("/") + "/api/status", {}, 3)
        add("control node", "orchestrator", "ok", f"running at {cfg.url}, mode {snap.get('mode')}")
    except (urllib.error.URLError, OSError):
        add("control node", "orchestrator", "error", f"not reachable at {cfg.url}", "docker compose up -d")
    try:
        version = subprocess.run(["tofu", "version"], capture_output=True, text=True, timeout=10).stdout.splitlines()[0]
        add("control node", "OpenTofu", "ok", version)
    except (OSError, IndexError, subprocess.SubprocessError):
        add("control node", "OpenTofu", "ok" if snap else "warn", "inside the orchestrator image" if snap else "not on PATH",
            "" if snap else "run checks inside the container: docker compose exec orchestrator bifrostctl config check")
    if snap:
        plan = snap.get("plan") or {}
        creates = sum(r.get("action") == "create" for r in plan.get("resources", []))
        add("control node", "backup blueprint", "ok" if plan.get("ok") else "error",
            f"tofu plan: {creates} to create, {len(plan.get('resources', [])) - creates} existing" if plan.get("ok") else plan.get("error", "no plan"),
            "" if plan.get("ok") else "bifrostctl infra plan --refresh   ·   bifrostctl guide ovh")
    am = cfg.get("ALERTMANAGER_URL").rstrip("/")
    try:
        code, st = http_json("GET", am + "/api/v2/status", {}, 3)
        m = re.search(r"route:\s*\n(?:\s+.*\n)*?\s+receiver:\s*(\S+)", (st.get("config") or {}).get("original", ""))
        receiver = m.group(1) if m else "?"
        add("control node", "alerting", "warn" if receiver == "ui-only" else "ok",
            "alerts only in the Alertmanager UI, nobody is paged" if receiver == "ui-only" else f"Alertmanager receiver: {receiver}",
            "bifrostctl guide alerts" if receiver == "ui-only" else "")
    except (urllib.error.URLError, OSError):
        add("control node", "alerting", "warn", f"Alertmanager not reachable at {am}", "docker compose up -d alertmanager vmalert")

    def not_in_aws():
        try:
            http_json("PUT", "http://169.254.169.254/latest/api/token", {"X-aws-ec2-metadata-token-ttl-seconds": "60"}, 0.5)
            add("control node", "independence", "error", "the control node runs in AWS and would fail together with the primary",
                "move the control node outside AWS (bifrostctl guide install)")
        except (urllib.error.URLError, OSError):
            add("control node", "independence", "ok", "not running in AWS")
    if not offline:
        not_in_aws()
    return results


def cmd_config_check(args, cfg):
    results = run_checks(cfg, args.offline)
    counts = {k: sum(r["status"] == k for r in results) for k in ("ok", "warn", "error", "skip")}
    if args.json:
        emit_json({"checks": results, "summary": counts})
    else:
        group = None
        for r in results:
            if r["group"] != group:
                group = r["group"]
                out.print(f"[bold]{group.capitalize()}[/]")
            out.print(f"  {ICON[r['status']]} {r['check']:<17} {escape(r['detail'])}")
        out.print(f"\n{counts['ok']} ok · {counts['warn']} warning · {counts['error']} error" + (f" · {counts['skip']} skipped" if counts["skip"] else ""))
        for r in results:
            if r["fix"] and r["status"] in ("error", "warn"):
                out.print(f"  [dim]→ {r['check']}: {escape(r['fix'])}[/]")
    if counts["error"]:
        raise CliError(f"{counts['error']} check(s) failed", "checks_failed", 5, "fix the items above and run: bifrostctl config check")


def cmd_config_show(args, cfg):
    rows = [{"key": k, "value": mask(k, v), "origin": o} for k, (v, o) in sorted(cfg.values.items())]
    if args.json:
        return emit_json(rows)
    for r in rows:
        print(f"{r['key']}\t{r['value']}\t{r['origin']}" if args.plain else f"{r['key']:<28} {r['value']:<34} {r['origin']}")


# ── guide, version ─────────────────────────────────────────────────────────────

GUIDE = {
    "install": ("Set up the control node", [
        "1. Use a machine that is NOT in AWS (own computer, VPS at another provider).",
        "2. Install Docker Engine with the Compose plugin.",
        "3. Unpack the project and enter it:   cd bifrost",
        "4. Create the configuration:          bifrostctl config init   (or cp .env.example .env)",
        "5. Start everything:                  docker compose up -d --build",
        "6. Check the installation:            bctl config check",
        "Tip: alias bctl='docker compose exec orchestrator bifrostctl'"]),
    "run": ("Daily operation", [
        "bctl system status     current state, map and detection",
        "bctl system watch      live dashboard (Ctrl+C to exit)",
        "bctl infra plan        what OpenTofu will create on failover",
        "bctl events list       failovers and failbacks so far",
        "Web interface: ssh -L 8080:127.0.0.1:8080 <control-node>, then http://localhost:8080"]),
    "failover": ("What happens on a failover", [
        "1. 3 failed health checks in a row (30 s apart) start the sequence.",
        "2. OpenTofu creates the server on OVHcloud; cloud-init sets the firewall (see bctl infra plan).",
        "3. The orchestrator waits until http://<backup>/health answers 200 (cloud-init).",
        "4. The Cloudflare A record is switched to the backup IP (TTL 60 s).",
        "Follow it live: bctl system watch   ·   wait for it in scripts: bctl system wait failed_over"]),
    "failback": ("Return the traffic to AWS", [
        "1. Make sure the primary works:      curl <PRIMARY_ENDPOINT>",
        "2. See what will change:             bctl failback start --preview",
        "3. Start it:                         bctl failback start",
        "The DNS record goes back to AWS, the orchestrator waits one TTL and removes the backup."]),
    "alerts": ("Get paged", [
        "Alerts come from vmalert + Alertmanager (monitoring/alertmanager/alertmanager.yml).",
        "1. Uncomment the pagerduty, opsgenie or webhook receiver and fill in the key/URL.",
        "2. Set route.receiver to its name.",
        "3. docker compose restart alertmanager   ·   check: bctl config check"]),
    "cloudflare": ("Cloudflare token and record", [
        "Token: My Profile → API Tokens → Create → template 'Edit zone DNS', zone = your domain.",
        "Record: DNS → Add record → type A, name = CF_DOMAIN, IPv4 = AWS IP, TTL 1 min, Proxy OFF.",
        "The record ID is found automatically by: bifrostctl config init"]),
    "ovh": ("OVHcloud project, API keys and flavor", [
        "Project: Public Cloud → create a project; its ID is shown in the project settings (OVH_PROJECT_ID).",
        "Keys: open https://eu.api.ovh.com/createToken/ → rights GET/POST/PUT/DELETE on /cloud/project/<project id>/*",
        "→ copy application key, application secret and consumer key into .env (OVH_APPLICATION_KEY, ...).",
        "If the default flavor b3-8 or region GRA11 is not available, set TF_VAR_flavor_name / TF_VAR_region in .env",
        "(regions: GRA11, SBG5, WAW1, DE1 ...), then: docker compose up -d && bctl infra plan --refresh"]),
    "primary": ("Primary health check fails", [
        "The orchestrator needs HTTP 200 from PRIMARY_ENDPOINT.",
        "Check from the control node: curl -v <PRIMARY_ENDPOINT>",
        "Common causes: security group closed for port 80, nginx stopped, wrong IP in .env."]),
    "outage": ("Simulate an outage of the primary", [
        "Simulate an outage of the primary (for example stop the instance) and follow it with bifrostctl system watch.",
        "For a zero-impact simulation: bifrostctl drill start   (or set DRY_RUN=true in .env).",
        "Per run: bctl config check → stop the primary instance → bctl system wait failed_over → bctl failback start"]),
    "mcp": ("Sandboxed MCP server & AI agent proposals", [
        "Bifrost includes a sandboxed MCP server (bifrost_mcp) so AI agents can inspect status and suggest actions safely.",
        "1. Read-only by default: BIFROST_MCP_MODE=readonly exposes only status, blueprint, events, and proposals.",
        "2. Proposal mode: set MCP_PROPOSE_TOKEN in .env and BIFROST_MCP_MODE=propose on the MCP server.",
        "   AI agents can propose failback, plan_refresh, or drill — they can NEVER approve or execute mutations.",
        "3. Human approval: review proposals in the Web UI or via: bifrostctl proposals list",
        "   Approve with UI_TOKEN: bifrostctl proposals approve <proposal_id>   (or reject: bifrostctl proposals reject <id>)"]),
    "providers": ("Multi-cloud backup & pluggable DNS providers", [
        "Backup providers (BACKUP_PROVIDER): ovh, hetzner, digitalocean, aws, gcp, azure, vultr, linode, scaleway.",
        "Each provider has an OpenTofu module under tofu/providers/<provider> (or override with TOFU_DIR).",
        "DNS providers (DNS_PROVIDER): cloudflare, route53, hetzner, digitalocean, webhook.",
        "Set PRIMARY_PROVIDER for dashboard labels (e.g. AWS, Hetzner, On-Prem) and DNS_DOMAIN for the failover hostname.",
        "Validate any provider combination before deploying: bifrostctl config check"]),
    "kubernetes": ("Running Bifrost with Kubernetes", [
        "1. Host the Bifrost control plane outside the primary cluster/cloud so it survives a primary outage.",
        "2. Point PRIMARY_ENDPOINT at the primary Ingress / LoadBalancer health endpoint and set PRIMARY_IP.",
        "3. Mount a PersistentVolume for STATE_FILE, EVENTS_FILE and PROPOSALS_FILE to prevent split-brain on pod restarts.",
        "4. Configure liveness/readiness probes on GET /api/health (:8080) and scrape Prometheus metrics on :9108/metrics.",
        "5. Store UI_TOKEN, MCP_PROPOSE_TOKEN, DNS tokens and cloud keys in Kubernetes Secrets (never in ConfigMaps)."]),
}


def cmd_guide(args, cfg):
    if not args.topic:
        if args.json:
            return emit_json({k: v[0] for k, v in GUIDE.items()})
        out.print("[bold]Topics[/]  (bifrostctl guide <topic>)")
        for k, (title, _) in GUIDE.items():
            out.print(f"  {k:<12} {title}")
        return
    if args.topic not in GUIDE:
        close = difflib.get_close_matches(args.topic, GUIDE, n=1)
        raise CliError(f"unknown topic {args.topic!r}", "not_found", 4,
                       f"bifrostctl guide {close[0]}" if close else "bifrostctl guide")
    title, lines = GUIDE[args.topic]
    if args.json:
        return emit_json({"topic": args.topic, "title": title, "steps": lines})
    out.print(f"[bold]{title}[/]")
    for line in lines:
        out.print(f"  {escape(line)}")


def cmd_version(args, cfg):
    info = {"version": VERSION, "api": API_VERSION, "python": sys.version.split()[0]}
    emit_json(info) if args.json else print(f"bifrostctl {VERSION} (api {API_VERSION}, python {info['python']})")


# ── Argument parsing ───────────────────────────────────────────────────────────

class Parser(argparse.ArgumentParser):
    def error(self, message):
        m = re.search(r"invalid choice: '([^']+)' \(choose from (.+)\)", message)
        hint = ""
        if m:
            choices = re.findall(r"'?([\w-]+)'?", m.group(2))
            close = difflib.get_close_matches(m.group(1), choices, n=1)
            hint = f"\n  did you mean: {self.prog} {close[0]}" if close else ""
        sys.stderr.write(f"error: {message}{hint}\n  run: {self.prog} --help\n")
        raise SystemExit(2)


def examples(*lines) -> str:
    return "examples:\n" + "\n".join(f"  {l}" for l in lines) + f"\n\ndocs: {DOCS}"


def global_flags(sub: bool) -> argparse.ArgumentParser:
    """The same global flags at every depth; below the top level they must not reset values given earlier."""
    g = argparse.ArgumentParser(add_help=False)
    d = {"default": argparse.SUPPRESS} if sub else {}
    g.add_argument("--json", action="store_true", help="machine-readable output on stdout", **d)
    g.add_argument("--plain", action="store_true", help="tab-separated output without colors", **d)
    g.add_argument("--no-color", action="store_true", help="disable colors (also NO_COLOR, TERM=dumb)", **d)
    g.add_argument("--no-input", action="store_true", help="never prompt; fail with exit code 2 instead", **d)
    g.add_argument("--url", help="orchestrator API (default http://127.0.0.1:$UI_PORT, env BIFROST_URL)", **d)
    g.add_argument("--env-file", help="project configuration (default: .env in this or a parent folder)", **d)
    g.add_argument("--debug", action="store_true", help="show tracebacks", **d)
    return g


def build_parser() -> Parser:
    top, common = global_flags(False), global_flags(True)

    p = Parser(prog="bifrostctl", description="Operator tool of Project Bifrost: set up, check, observe and control the failover.",
               formatter_class=argparse.RawDescriptionHelpFormatter, parents=[top],
               epilog=examples("bifrostctl config check", "bifrostctl system watch", "bifrostctl failback start --preview"))
    p.add_argument("--version", action="store_true", help="print the version")
    nouns = p.add_subparsers(dest="noun", metavar="<command>", parser_class=Parser)

    def noun(name, help_text):
        sp = nouns.add_parser(name, help=help_text, parents=[common])
        return sp.add_subparsers(dest="verb", metavar="<verb>", required=True, parser_class=Parser)

    def verb(group, name, func, help_text, ex):
        v = group.add_parser(name, help=help_text, parents=[common], formatter_class=argparse.RawDescriptionHelpFormatter,
                             epilog=examples(*ex))
        v.set_defaults(func=func)
        return v

    system = noun("system", "state of the orchestrator")
    verb(system, "status", cmd_system_status, "current state, map and detection", ["bifrostctl system status", "bifrostctl system status --json | jq .mode"])
    v = verb(system, "watch", cmd_system_watch, "live dashboard", ["bifrostctl system watch", "bifrostctl system watch --interval 1"])
    v.add_argument("--interval", type=float, default=2, help="refresh interval in seconds (default 2)")
    v = verb(system, "wait", cmd_system_wait, "block until a mode is reached (for scripts)",
             ["bifrostctl system wait failed_over", "bifrostctl system wait monitoring --timeout 10m"])
    v.add_argument("mode", choices=MODES)
    v.add_argument("--timeout", default="15m", help="give up after this time, e.g. 90s, 15m (default 15m)")

    infra = noun("infra", "infrastructure view")
    verb(infra, "map", cmd_infra_map, "topology and the active route of the traffic", ["bifrostctl infra map", "bifrostctl infra map --json"])
    v = verb(infra, "plan", cmd_infra_plan, "blueprint of the backup from tofu plan",
             ["bifrostctl infra plan", "bifrostctl infra plan --refresh", "bifrostctl infra plan --json | jq '.plan.resources[].details'"])
    v.add_argument("--refresh", action="store_true", help="run tofu plan again (after changing tofu/ or TF_VAR_*)")
    v.add_argument("--token-file", help="read the operator token from this file (used with --refresh)")
    v.add_argument("--token-stdin", action="store_true", help="read the operator token from stdin (used with --refresh)")

    events = noun("events", "recorded failovers, failbacks and drills")
    v = verb(events, "list", cmd_events_list, "list events, newest first", ["bifrostctl events list", "bifrostctl events list --limit 3 --plain"])
    v.add_argument("--limit", type=int, default=10, help="maximum number of events (default 10)")

    proposals = noun("proposals", "human-in-the-loop AI agent proposals")
    v = verb(proposals, "list", cmd_proposals_list, "list pending and decided proposals",
             ["bifrostctl proposals list", "bifrostctl proposals list --status pending --json"])
    v.add_argument("--status", choices=PROPOSAL_STATUSES, default="all", help="filter by status (default all)")
    v.add_argument("--limit", type=int, default=20, help="maximum number of proposals (default 20)")
    v = verb(proposals, "approve", cmd_proposals_approve, "approve and execute a pending proposal (requires UI_TOKEN)",
             ["bifrostctl proposals approve prop-0123456789ab", "UI_TOKEN=… bifrostctl proposals approve prop-0123456789ab --yes"])
    v.add_argument("proposal_id", help="proposal identifier (e.g. prop-0123456789ab)")
    v.add_argument("--note", default="", help="optional operator decision note")
    v.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    v.add_argument("--token-file", help="read the operator token from this file")
    v.add_argument("--token-stdin", action="store_true", help="read the operator token from stdin")
    v = verb(proposals, "reject", cmd_proposals_reject, "reject a pending proposal (requires UI_TOKEN)",
             ["bifrostctl proposals reject prop-0123456789ab --note 'maintenance window'"])
    v.add_argument("proposal_id", help="proposal identifier (e.g. prop-0123456789ab)")
    v.add_argument("--note", default="", help="optional operator rejection note")
    v.add_argument("--token-file", help="read the operator token from this file")
    v.add_argument("--token-stdin", action="store_true", help="read the operator token from stdin")

    drill = noun("drill", "non-destructive disaster recovery drills")
    v = verb(drill, "start", cmd_drill_start, "start a safe DR drill (no cloud or DNS mutations)",
             ["UI_TOKEN=… bifrostctl drill start", "bifrostctl drill start --token-file ~/.bifrost-token"])
    v.add_argument("--token-file", help="read the operator token from this file")
    v.add_argument("--token-stdin", action="store_true", help="read the operator token from stdin")

    failback = noun("failback", "return the traffic to the primary")
    v = verb(failback, "start", cmd_failback_start, "start the failback (asks for confirmation)",
             ["bifrostctl failback start --preview", "bifrostctl failback start", "UI_TOKEN=… bifrostctl failback start --yes --no-wait"])
    v.add_argument("-n", "--preview", action="store_true", help="show the concrete changes without doing them")
    v.add_argument("-y", "--yes", action="store_true", help="do not ask (required without a terminal)")
    v.add_argument("--no-wait", action="store_true", help="return right after the failback started")
    v.add_argument("--token-file", help="read the operator token from this file")
    v.add_argument("--token-stdin", action="store_true", help="read the operator token from stdin")

    config = noun("config", "configuration and readiness checks")
    v = verb(config, "init", cmd_config_init, "create .env step by step (finds the DNS record ID itself)",
             ["bifrostctl config init", "bifrostctl config init --preview",
              "CF_API_TOKEN=… OVH_APPLICATION_SECRET=… OVH_CONSUMER_KEY=… OVH_APPLICATION_KEY=… bifrostctl config init --no-input --primary-endpoint http://203.0.113.10/health --domain failover.example.com --zone-id abc --project-id 0123456789abcdef"])
    v.add_argument("--primary-endpoint"); v.add_argument("--primary-ip"); v.add_argument("--domain")
    v.add_argument("--zone-id"); v.add_argument("--record-id"); v.add_argument("--project-id")
    v.add_argument("-f", "--file", default=".env", help="where to write ('-' = stdout, default .env)")
    v.add_argument("--overwrite", action="store_true", help="replace an existing file")
    v.add_argument("-n", "--preview", action="store_true", help="print the result with masked secrets, write nothing")
    v.add_argument("--offline", action="store_true", help="do not look up the record ID in Cloudflare")
    v = verb(config, "check", cmd_config_check, "check that everything is installed and configured correctly",
             ["bifrostctl config check", "bifrostctl config check --offline", "bifrostctl config check --json | jq '.summary'"])
    v.add_argument("--offline", action="store_true", help="skip checks that need the internet")
    verb(config, "show", cmd_config_show, "effective configuration and where each value comes from",
         ["bifrostctl config show", "bifrostctl config show --plain | grep TF_VAR"])

    g = nouns.add_parser("guide", help="built-in guide (install, run, failover, failback, alerts, …)", parents=[common],
                         formatter_class=argparse.RawDescriptionHelpFormatter, epilog=examples("bifrostctl guide", "bifrostctl guide install"))
    g.add_argument("topic", nargs="?")
    g.set_defaults(func=cmd_guide)
    nouns.add_parser("version", help="version information", parents=[common]).set_defaults(func=cmd_version)

    # short aliases (kept stable, see cli.style #49)
    for alias, target, extra in (("status", cmd_system_status, None), ("watch", cmd_system_watch, "interval"),
                                 ("doctor", cmd_config_check, "offline")):
        a = nouns.add_parser(alias, help=argparse.SUPPRESS, parents=[common])
        a.set_defaults(func=target, interval=2, offline=False)
        if extra == "offline":
            a.add_argument("--offline", action="store_true")
    w = nouns.add_parser("wait", help=argparse.SUPPRESS, parents=[common])
    w.add_argument("mode", choices=MODES)
    w.add_argument("--timeout", default="15m")
    w.set_defaults(func=cmd_system_wait)
    return p


def main(argv=None) -> int:
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(SystemExit(143)))
    parser = build_parser()
    args = parser.parse_args(argv)
    global out, err
    if args.no_color or args.plain or os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb":
        out = Console(highlight=False, soft_wrap=True, no_color=True)
        err = Console(stderr=True, highlight=False, soft_wrap=True, no_color=True)
    if args.version:
        args.json = getattr(args, "json", False)
        cmd_version(args, None)
        return 0
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    try:
        args.func(args, Config(args))
        return 0
    except CliError as e:
        if getattr(args, "json", False):
            sys.stderr.write(json.dumps({"error": {"code": e.code, "exit_code": e.exit_code, "message": e.message,
                                                   "run": e.run, "retryable": e.retryable}}) + "\n")
        else:
            err.print(f"[red]error:[/] {escape(e.message)}" + (f"\n  run: {escape(e.run)}" if e.run else ""))
        return e.exit_code
    except KeyboardInterrupt:
        err.print()
        return 130
    except Exception as e:  # noqa: BLE001 - no raw tracebacks unless --debug
        if args.debug:
            raise
        err.print(f"[red]error:[/] {escape(str(e))}\n  run: the same command with --debug for details")
        return 1


if __name__ == "__main__":
    sys.exit(main())
