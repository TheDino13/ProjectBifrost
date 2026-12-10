"""Local demo of bifrostctl without any cloud account.

Starts the real operator web interface/API with a made-up status and keeps it running, so you can try the CLI:
    python demo_cli.py failover        # states: healthy | failing | failover | failedover
    # in a second terminal (from this folder):
    python orchestrator/bifrostctl.py --url http://127.0.0.1:8099 system watch
"""
import json, sys, time
from datetime import datetime, timedelta, timezone
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent / "orchestrator"))
import failover as fo, webui

STATE = (sys.argv[1] if len(sys.argv) > 1 else "healthy").lower()
PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 8099
PLAN = fo.parse_plan(json.loads((Path(__file__).parent / "tests/fixtures/plan.json").read_text()))
ADDR = PLAN[0]["address"]

def snap():
    now = datetime.now(timezone.utc)
    up = STATE in ("healthy",)
    fails = {"healthy": 0, "failing": 2, "failover": 3, "failedover": 3}[STATE]
    mode = {"healthy": "normal", "failing": "normal", "failover": "failover_in_progress", "failedover": "failed_over"}[STATE]
    backup_up = STATE == "failedover"
    hist = [{"t": (now - timedelta(seconds=30 * (60 - i))).isoformat(), "ok": up or i < 60 - fails * 2, "ms": 120} for i in range(60)]
    return {
        "time": now.isoformat(), "mode": mode, "phase": "provisioning backup" if STATE == "failover" else "",
        "consecutive_failures": fails, "failure_threshold": 3, "check_interval_sec": 30,
        "first_failure_at": (now - timedelta(seconds=75)).isoformat() if fails else None,
        "primary": {"endpoint": "http://203.0.113.10/health", "ip": "203.0.113.10", "up": up},
        "backup": {"ip": "198.51.100.20" if backup_up else None, "up": backup_up,
                   "stage": {"healthy": "absent", "failing": "absent", "failover": "creating", "failedover": "ready"}[STATE]},
        "dns": {"domain": "failover.example.com", "ttl": 60, "target": "198.51.100.20" if backup_up else "203.0.113.10"},
        "history": hist, "last_failover": None, "events": [], "actions_enabled": False,
        "plan": {"ok": True, "generated_at": now.isoformat(), "resources": PLAN},
        "resources": {ADDR: {"healthy": "absent", "failing": "absent", "failover": "creating", "failedover": "created"}[STATE]},
    }

srv = webui.start_ui("127.0.0.1", PORT, snap, lambda: (True, "ok"), "demo-token")
print(f"demo ({STATE}) on http://127.0.0.1:{srv.server_address[1]}  - Ctrl+C to stop", flush=True)
try:
    while True: time.sleep(3600)
except KeyboardInterrupt:
    pass
