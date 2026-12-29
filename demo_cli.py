"""Local demo of bifrostctl without any cloud account.

Starts the real operator web interface/API with a made-up status and keeps it running, so you can try the CLI:
    python demo_cli.py failover        # states: healthy | failing | failover | failedover
    # in a second terminal (from this folder):
    python orchestrator/bifrostctl.py --url http://127.0.0.1:8099 system watch
"""
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "orchestrator"))
import failover as fo
import webui
from proposals import ProposalStore

STATE = (sys.argv[1] if len(sys.argv) > 1 else "healthy").lower()
if STATE not in ("healthy", "failing", "failover", "failedover"):
    sys.exit("Usage: python demo_cli.py [healthy|failing|failover|failedover] [port]")
PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 8099
PLAN = fo.parse_plan(json.loads((Path(__file__).parent / "tests/fixtures/plan.json").read_text(encoding="utf-8")))
ADDR = PLAN[0]["address"]
PROPOSALS = ProposalStore(path=None)
if STATE == "failedover":
    PROPOSALS.create("failback", "Primary endpoint has answered HTTP 200 for 5 consecutive checks.", "demo-mcp-agent")


def snap():
    now = datetime.now(timezone.utc)
    up = STATE in ("healthy",)
    fails = {"healthy": 0, "failing": 2, "failover": 3, "failedover": 3}[STATE]
    mode = {
        "healthy": "monitoring",
        "failing": "monitoring",
        "failover": "failover_in_progress",
        "failedover": "failed_over",
    }[STATE]
    backup_up = STATE == "failedover"
    hist = [
        {"t": (now - timedelta(seconds=30 * (60 - i))).isoformat(), "ok": up or i < 60 - fails * 2, "ms": 120}
        for i in range(60)
    ]
    proposals = PROPOSALS.list(limit=20)
    return {
        "time": now.isoformat(),
        "mode": mode,
        "phase": "provisioning backup" if STATE == "failover" else "",
        "dry_run": True,
        "providers": {"primary": "AWS", "backup": "ovh", "backup_label": "OVHcloud", "dns": "cloudflare"},
        "consecutive_failures": fails,
        "failure_threshold": 3,
        "check_interval_sec": 30,
        "first_failure_at": (now - timedelta(seconds=75)).isoformat() if fails else None,
        "primary": {"endpoint": "http://203.0.113.10/health", "ip": "203.0.113.10", "up": up},
        "backup": {
            "ip": "198.51.100.20" if backup_up else None,
            "up": backup_up,
            "stage": {"healthy": "none", "failing": "none", "failover": "creating", "failedover": "active"}[STATE],
        },
        "dns": {
            "domain": "failover.example.com",
            "ttl": 60,
            "target": "198.51.100.20" if backup_up else "203.0.113.10",
            "provider": "cloudflare",
        },
        "history": hist,
        "last_failover": None,
        "events": [],
        "actions_enabled": True,
        "plan": {"ok": True, "generated_at": now.isoformat(), "resources": PLAN},
        "resources": {ADDR: {"healthy": "planned", "failing": "planned", "failover": "creating", "failedover": "created"}[STATE]},
        "proposals": proposals,
        "proposals_pending": sum(1 for p in proposals if p["status"] == "pending"),
    }


srv = webui.start_ui(
    "127.0.0.1",
    PORT,
    snap,
    lambda: (True, "Demo failback started"),
    "demo-token",
    refresh_plan=lambda: (True, "Demo plan refresh started"),
    request_drill=lambda: (True, "Demo drill started"),
    proposal_handlers={
        "list": lambda: PROPOSALS.list(limit=20),
        "create": PROPOSALS.create,
        "approve": lambda pid, note="": PROPOSALS.approve(pid, lambda act: (True, f"Demo {act} started"), "demo-operator", note),
        "reject": lambda pid, note="": PROPOSALS.reject(pid, "demo-operator", note),
    },
    propose_token="demo-mcp-token",
)
print(f"demo ({STATE}) on http://127.0.0.1:{srv.server_address[1]} (UI_TOKEN=demo-token) - Ctrl+C to stop", flush=True)
try:
    while True:
        time.sleep(3600)
except KeyboardInterrupt:
    pass
