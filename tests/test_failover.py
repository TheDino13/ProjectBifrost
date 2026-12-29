"""Unit tests of the failover logic, persistence, dry-run, drills, proposals, and operator web interface."""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestrator"))
import failover as fo  # noqa: E402
import proposals as prop_mod  # noqa: E402
import webui  # noqa: E402

BACKUP_IP, PRIMARY_IP = "198.51.100.7", "203.0.113.10"
FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Replace all external calls with fakes and isolate all persisted files into tmp_path."""
    calls = {"provision": 0, "dns": [], "destroy": 0, "notifications": []}
    health: list[bool] = []  # queue of primary health results

    monkeypatch.setattr(fo, "EVENTS_FILE", str(tmp_path / "events.json"))
    monkeypatch.setattr(fo, "STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setattr(fo, "PROPOSALS", prop_mod.ProposalStore(tmp_path / "proposals.json", ttl_sec=900))
    monkeypatch.setattr(fo, "STATE", fo.State())
    monkeypatch.setattr(fo, "PRIMARY_IP", PRIMARY_IP)
    monkeypatch.setattr(fo, "FAILBACK_DRAIN_SEC", 0)
    monkeypatch.setattr(fo, "DRY_RUN", False)
    monkeypatch.setattr(fo, "check_primary_health", lambda: health.pop(0))
    monkeypatch.setattr(fo, "wait_for_backup", lambda ip: True)
    monkeypatch.setattr(fo, "check_health", lambda url, timeout=10: True)
    monkeypatch.setattr(
        fo.notifications,
        "notify",
        lambda event_type, title, details=None, timeout=5.0: (
            calls["notifications"].append((event_type, title, details or {})) or []
        ),
    )

    def provision():
        calls["provision"] += 1
        return BACKUP_IP

    def dns(ip):
        calls["dns"].append(ip)
        return True

    def destroy():
        calls["destroy"] += 1
        return True

    monkeypatch.setattr(fo, "provision_backup", provision)
    monkeypatch.setattr(fo, "update_dns", dns)
    monkeypatch.setattr(fo, "destroy_backup", destroy)
    return calls, health, tmp_path


def run_cycles(n, state=None):
    state = state or fo.State()
    for _ in range(n):
        state = fo.cycle(state)
    return state


# ── failover ──────────────────────────────────────────────────────────────────


def test_counter_resets_after_success(env):
    calls, health, _ = env
    health += [False, False, True]
    state = run_cycles(3)
    assert state.consecutive_failures == 0
    assert calls["provision"] == 0


def test_failover_after_threshold(env):
    calls, health, tmp = env
    health += [False, False, False]
    state = run_cycles(3)
    assert state.mode == fo.FAILED_OVER
    assert calls["provision"] == 1 and calls["dns"] == [BACKUP_IP]
    assert state.dns_target == BACKUP_IP
    event = json.loads((tmp / "events.json").read_text(encoding="utf-8").splitlines()[0])
    assert event["event"] == "FAILOVER_COMPLETED" and event["backup_ip"] == BACKUP_IP
    for key in ("detected_at", "first_failure_at", "provision_seconds", "backup_ready_seconds", "dns_update_seconds"):
        assert key in event


def test_short_outage_does_not_trigger_failover(env):
    calls, health, _ = env
    health += [False, False, True, False, False, True]  # two short outages of 2 checks each
    state = run_cycles(6)
    assert calls["provision"] == 0
    assert state.mode == fo.MONITORING


def test_provisioning_failure_resets_counter(env, monkeypatch):
    calls, health, _ = env
    monkeypatch.setattr(fo, "provision_backup", lambda: None)
    health += [False, False, False]
    state = run_cycles(3)
    assert state.mode == fo.MONITORING
    assert state.consecutive_failures == 0


def test_dns_failure_is_retried_next_cycle(env, monkeypatch):
    calls, health, _ = env
    results = iter([False, True])
    monkeypatch.setattr(fo, "update_dns", lambda ip: next(results))
    health += [False, False, False, False]
    state = run_cycles(4)
    assert state.mode == fo.FAILED_OVER


def test_backup_not_ready_keeps_dns_unchanged(env, monkeypatch):
    calls, health, _ = env
    monkeypatch.setattr(fo, "wait_for_backup", lambda ip: False)
    health += [False, False, False]
    state = run_cycles(3)
    assert calls["dns"] == []
    assert state.mode == fo.MONITORING


def test_primary_checked_passively_after_failover(monkeypatch, tmp_path):
    """In FAILED_OVER, primary IS passively checked (updating history/primary.up and notifying recovery once)
    without ever triggering another failover."""
    primary_results = iter([False, False, False, False, False, True, True, False, True])

    def fake_check_health(url, timeout=fo.HEALTH_TIMEOUT_SEC):
        if url == fo.PRIMARY_ENDPOINT:
            return next(primary_results)
        return True  # backup health check

    monkeypatch.setattr(fo, "EVENTS_FILE", str(tmp_path / "events.json"))
    monkeypatch.setattr(fo, "STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setattr(fo, "PROPOSALS", prop_mod.ProposalStore(tmp_path / "proposals.json", ttl_sec=900))
    monkeypatch.setattr(fo, "STATE", fo.State())
    monkeypatch.setattr(fo, "PRIMARY_IP", PRIMARY_IP)
    monkeypatch.setattr(fo, "DRY_RUN", False)
    monkeypatch.setattr(fo, "wait_for_backup", lambda ip: True)
    monkeypatch.setattr(fo, "check_health", fake_check_health)
    notifs: list[tuple[str, str, dict]] = []
    monkeypatch.setattr(
        fo.notifications,
        "notify",
        lambda event_type, title, details=None, timeout=5.0: notifs.append((event_type, title, details or {})) or [],
    )
    prov_count = 0

    def provision():
        nonlocal prov_count
        prov_count += 1
        return BACKUP_IP

    monkeypatch.setattr(fo, "provision_backup", provision)
    monkeypatch.setattr(fo, "update_dns", lambda ip: True)

    state = fo.STATE
    # 3 failed checks -> triggers failover
    run_cycles(3, state)
    assert state.mode == fo.FAILED_OVER
    assert prov_count == 1
    assert len(state.history) == 3

    # 2 more failed checks while FAILED_OVER -> passively recorded, NEVER triggers another failover
    run_cycles(2, state)
    assert state.mode == fo.FAILED_OVER
    assert prov_count == 1
    assert len(state.history) == 5
    assert fo.snapshot()["primary"]["up"] is False
    assert [n[0] for n in notifs].count("PRIMARY_RECOVERED") == 0

    # Primary recovers (2 healthy checks) -> history/snapshot reflect True, recovery notification emitted ONCE
    run_cycles(2, state)
    assert state.mode == fo.FAILED_OVER
    assert prov_count == 1
    assert len(state.history) == 7
    assert fo.snapshot()["primary"]["up"] is True
    assert state.primary_recovered_notified is True
    assert [n[0] for n in notifs].count("PRIMARY_RECOVERED") == 1

    # Primary dips down then recovers again -> notification re-arms and fires a second time
    run_cycles(1, state)
    assert state.primary_recovered_notified is False
    assert fo.snapshot()["primary"]["up"] is False
    run_cycles(1, state)
    assert state.primary_recovered_notified is True
    assert fo.snapshot()["primary"]["up"] is True
    assert [n[0] for n in notifs].count("PRIMARY_RECOVERED") == 2
    assert prov_count == 1


# ── failback ──────────────────────────────────────────────────────────────────


def test_failback_returns_traffic_and_removes_backup(env):
    calls, health, tmp = env
    health += [False, False, False]
    state = run_cycles(3)
    assert fo.run_failback(state) is True
    assert calls["dns"] == [BACKUP_IP, PRIMARY_IP]
    assert calls["destroy"] == 1
    assert state.mode == fo.MONITORING and state.backup_ip is None and state.dns_target == PRIMARY_IP
    events = [json.loads(line) for line in (tmp / "events.json").read_text(encoding="utf-8").splitlines()]
    assert events[-1]["event"] == "FAILBACK_COMPLETED" and events[-1]["backup_destroyed"] is True


def test_failback_refused_when_primary_still_down(env, monkeypatch):
    calls, health, _ = env
    health += [False, False, False]
    state = run_cycles(3)
    monkeypatch.setattr(fo, "check_health", lambda url, timeout=10: False)
    assert fo.run_failback(state) is False
    assert state.mode == fo.FAILED_OVER
    assert calls["destroy"] == 0 and calls["dns"] == [BACKUP_IP]


def test_failback_refused_without_failover(env):
    state = fo.State()
    assert fo.run_failback(state) is False
    assert state.mode == fo.MONITORING


def test_cycle_does_nothing_during_failback(env):
    state = fo.State(mode=fo.FAILBACK_IN_PROGRESS)
    run_cycles(3, state)  # health queue is empty: any check would raise
    assert state.mode == fo.FAILBACK_IN_PROGRESS


# ── state persistence & crash recovery ────────────────────────────────────────


def test_state_persistence_round_trip(tmp_path):
    state_file = str(tmp_path / "state.json")
    original = fo.State(
        mode=fo.FAILED_OVER,
        consecutive_failures=3,
        first_failure_at="2026-12-01T10:00:00.000+00:00",
        backup_ip=BACKUP_IP,
        phase="",
        dns_target=BACKUP_IP,
        backup_stage="active",
        resources={"hcloud_server.bifrost_backup": "created"},
    )
    fo.save_state(original, state_file)

    restored = fo.State()
    assert fo.load_state(restored, state_file) is True
    assert restored.mode == fo.FAILED_OVER
    assert restored.backup_ip == BACKUP_IP
    assert restored.dns_target == BACKUP_IP
    assert restored.backup_stage == "active"
    assert restored.consecutive_failures == 3
    assert restored.first_failure_at == "2026-12-01T10:00:00.000+00:00"
    assert restored.resources == {"hcloud_server.bifrost_backup": "created"}


def test_load_state_missing_and_corrupt(tmp_path):
    state = fo.State()
    assert fo.load_state(state, str(tmp_path / "does_not_exist.json")) is False

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{invalid json", encoding="utf-8")
    assert fo.load_state(state, str(corrupt)) is False


def test_load_state_crash_recovery_from_failover_in_progress(tmp_path):
    # Crash AFTER DNS already switched to backup -> recover to FAILED_OVER
    f1 = str(tmp_path / "state_switched.json")
    fo.save_state(
        fo.State(mode=fo.FAILOVER_IN_PROGRESS, backup_ip=BACKUP_IP, dns_target=BACKUP_IP, backup_stage="switching"),
        f1,
    )
    s1 = fo.State()
    assert fo.load_state(s1, f1) is True
    assert s1.mode == fo.FAILED_OVER
    assert s1.phase == ""

    # Crash BEFORE DNS switched -> recover to MONITORING
    f2 = str(tmp_path / "state_early.json")
    fo.save_state(
        fo.State(mode=fo.FAILOVER_IN_PROGRESS, backup_ip=None, dns_target=PRIMARY_IP, backup_stage="creating"),
        f2,
    )
    s2 = fo.State()
    assert fo.load_state(s2, f2) is True
    assert s2.mode == fo.MONITORING
    assert "interrupted failover" in s2.phase


def test_load_state_crash_recovery_from_failback_in_progress(tmp_path):
    # Crash while backup still exists -> recover to FAILED_OVER
    f1 = str(tmp_path / "state_fb_backup.json")
    fo.save_state(
        fo.State(mode=fo.FAILBACK_IN_PROGRESS, backup_ip=BACKUP_IP, dns_target=PRIMARY_IP, backup_stage="draining"),
        f1,
    )
    s1 = fo.State()
    assert fo.load_state(s1, f1) is True
    assert s1.mode == fo.FAILED_OVER
    assert "interrupted failback" in s1.phase

    # Crash after backup already cleared -> recover to MONITORING
    f2 = str(tmp_path / "state_fb_done.json")
    fo.save_state(fo.State(mode=fo.FAILBACK_IN_PROGRESS, backup_ip=None, dns_target=PRIMARY_IP), f2)
    s2 = fo.State()
    assert fo.load_state(s2, f2) is True
    assert s2.mode == fo.MONITORING


# ── dry-run full lifecycle ────────────────────────────────────────────────────


def test_dry_run_full_failover_and_failback_cycle(monkeypatch, tmp_path):
    """DRY_RUN=True completes failover -> failback without calling tofu subprocess or DNS provider."""
    monkeypatch.setattr(fo, "EVENTS_FILE", str(tmp_path / "events.json"))
    monkeypatch.setattr(fo, "STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setattr(fo, "PROPOSALS", prop_mod.ProposalStore(tmp_path / "proposals.json", ttl_sec=900))
    monkeypatch.setattr(fo, "STATE", fo.State(resources={"hcloud_server.bifrost_backup": "planned"}))
    monkeypatch.setattr(fo, "PRIMARY_IP", PRIMARY_IP)
    monkeypatch.setattr(fo, "DRY_RUN", True)
    monkeypatch.setattr(fo, "FAILBACK_DRAIN_SEC", 60)  # must be skipped (0s) in DRY_RUN
    monkeypatch.setattr(fo.notifications, "notify", lambda *a, **kw: [])

    def forbid(*args, **kwargs):
        raise AssertionError(f"External call forbidden in DRY_RUN: {args} {kwargs}")

    monkeypatch.setattr(fo.subprocess, "run", forbid)
    monkeypatch.setattr(fo.subprocess, "Popen", forbid)
    monkeypatch.setattr(fo.dns_providers, "update_dns_record", forbid)
    monkeypatch.setattr(fo.requests, "get", forbid)
    monkeypatch.setattr(fo.requests, "put", forbid)
    monkeypatch.setattr(fo.requests, "post", forbid)

    health = [False, False, False]
    monkeypatch.setattr(fo, "check_primary_health", lambda: health.pop(0))

    state = run_cycles(3, fo.STATE)
    assert state.mode == fo.FAILED_OVER
    assert state.backup_ip == "198.51.100.250"
    assert state.dns_target == "198.51.100.250"
    assert state.backup_stage == "active"
    assert state.resources == {"hcloud_server.bifrost_backup": "created"}

    assert fo.run_failback(state) is True
    assert state.mode == fo.MONITORING
    assert state.backup_ip is None
    assert state.dns_target == PRIMARY_IP
    assert state.backup_stage == "none"
    assert state.resources == {"hcloud_server.bifrost_backup": "planned"}

    events = [json.loads(line) for line in (tmp_path / "events.json").read_text(encoding="utf-8").splitlines()]
    assert [e["event"] for e in events] == ["FAILOVER_COMPLETED", "FAILBACK_COMPLETED"]
    assert all(e["dry_run"] is True for e in events)


# ── safe DR drill ─────────────────────────────────────────────────────────────


def test_run_drill_monitoring_and_refused_outside_monitoring(env):
    calls, _, tmp = env
    state = fo.State(
        mode=fo.MONITORING,
        plan={"ok": True, "resources": [{"address": "hcloud_server.bifrost_backup"}]},
    )
    assert fo.run_drill(state) is True
    events = [json.loads(line) for line in (tmp / "events.json").read_text(encoding="utf-8").splitlines()]
    assert len(events) == 1
    assert events[0]["event"] == "DRILL_COMPLETED"
    assert events[0]["plan_ok"] is True
    assert events[0]["planned_resources"] == 1
    assert events[0]["primary_ip"] == PRIMARY_IP
    assert any(n[0] == "DRILL_COMPLETED" for n in calls["notifications"])

    # Refused outside monitoring mode
    failed_state = fo.State(mode=fo.FAILED_OVER)
    assert fo.run_drill(failed_state) is False
    events_after = [json.loads(line) for line in (tmp / "events.json").read_text(encoding="utf-8").splitlines()]
    assert len(events_after) == 1


# ── web interface ─────────────────────────────────────────────────────────────


@pytest.fixture
def ui():
    started = []

    def start(
        token,
        failback=lambda: (True, "Failback started"),
        refresh_plan=None,
        request_drill=None,
        proposal_handlers=None,
        propose_token="",
    ):
        server = webui.start_ui(
            "127.0.0.1",
            0,
            lambda: {"mode": "failed_over", "ok": True},
            failback,
            token,
            refresh_plan=refresh_plan,
            request_drill=request_drill,
            proposal_handlers=proposal_handlers,
            propose_token=propose_token,
        )
        started.append(server)
        return f"http://127.0.0.1:{server.server_address[1]}"

    yield start
    for s in started:
        s.shutdown()


def post(url, token=None, body=None):
    headers = {}
    if token is not None:
        headers["X-Bifrost-Token"] = token
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, method="POST", headers=headers, data=data)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def get(url):
    with urllib.request.urlopen(url, timeout=5) as r:
        return r.status, json.loads(r.read())


def test_ui_serves_status_and_page(ui):
    base = ui("secret")
    with urllib.request.urlopen(base + "/api/status", timeout=5) as r:
        assert json.loads(r.read())["mode"] == "failed_over"
    with urllib.request.urlopen(base + "/", timeout=5) as r:
        assert b"Bifrost" in r.read()


def test_ui_failback_requires_correct_token(ui):
    base = ui("secret")
    assert post(base + "/api/failback")[0] == 401
    assert post(base + "/api/failback", "wrong")[0] == 401
    code, body = post(base + "/api/failback", "secret")
    assert code == 202 and body["ok"] is True


def test_ui_actions_disabled_without_token(ui):
    base = ui("")
    assert post(base + "/api/failback", "anything")[0] == 403


def test_ui_plan_requires_token_and_handles_lock(ui, monkeypatch):
    # Disabled when UI_TOKEN is empty
    base_disabled = ui("", refresh_plan=lambda: (True, "Plan refresh started"))
    assert post(base_disabled + "/api/plan", "anything")[0] == 403

    # Auth check + lock conflict using real refresh_plan_async
    started_event = threading.Event()
    monkeypatch.setattr(fo, "refresh_plan", lambda: started_event.set() or {"ok": True})
    base = ui("secret", refresh_plan=fo.refresh_plan_async)

    assert post(base + "/api/plan")[0] == 401
    assert post(base + "/api/plan", "wrong")[0] == 401

    # Acquire lock to simulate an in-progress plan refresh -> 409
    assert fo._plan_lock.acquire(blocking=False)
    try:
        code, body = post(base + "/api/plan", "secret")
        assert code == 409 and body["ok"] is False
    finally:
        fo._plan_lock.release()

    # Unlocked -> 202
    code, body = post(base + "/api/plan", "secret")
    assert code == 202 and body["ok"] is True
    assert started_event.wait(timeout=3)


def test_ui_drill_requires_token_and_monitoring_mode(ui, env):
    _, _, tmp = env
    fo.STATE.set_mode(fo.MONITORING)
    base = ui("secret", request_drill=fo.request_drill)

    assert post(base + "/api/drill")[0] == 401
    assert post(base + "/api/drill", "wrong")[0] == 401

    base_disabled = ui("", request_drill=fo.request_drill)
    assert post(base_disabled + "/api/drill", "secret")[0] == 403

    # Valid drill in monitoring mode -> 202 and logs DRILL_COMPLETED
    code, body = post(base + "/api/drill", "secret")
    assert code == 202 and body["ok"] is True
    deadline = time.monotonic() + 3.0
    events_path = tmp / "events.json"
    while time.monotonic() < deadline and not events_path.is_file():
        time.sleep(0.02)
    assert events_path.is_file()
    events = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()]
    assert any(e["event"] == "DRILL_COMPLETED" for e in events)

    # Refused outside monitoring mode -> 409
    fo.STATE.set_mode(fo.FAILED_OVER)
    code, body = post(base + "/api/drill", "secret")
    assert code == 409 and body["ok"] is False


# ── ProposalStore & HTTP proposal endpoints ───────────────────────────────────


def test_proposal_store_lifecycle_and_expiry(tmp_path, monkeypatch):
    path = tmp_path / "proposals.json"
    base_now = prop_mod._utc_now()
    monkeypatch.setattr(prop_mod, "_utc_now", lambda: base_now)

    store = prop_mod.ProposalStore(path, ttl_sec=60)

    # Reject invalid action & empty reason & oversized reason
    ok, code, _ = store.create("destroy_world", "valid reason")
    assert not ok and code == 400
    ok, code, _ = store.create("failback", "   ")
    assert not ok and code == 400
    ok, code, _ = store.create("failback", "x" * 501)
    assert not ok and code == 400

    # Valid creation
    ok, code, created = store.create("failback", "Primary recovered for 5 minutes", actor="claude")
    assert ok and code == 201
    pid = created["proposal"]["id"]
    assert pid.startswith("prop-")
    assert store.pending_count() == 1

    # Duplicate pending action rejected with 409
    ok, code, dup = store.create("failback", "Another failback request", actor="cursor")
    assert not ok and code == 409 and dup["proposal"]["id"] == pid

    # Persisted across reload
    reloaded = prop_mod.ProposalStore(path, ttl_sec=60)
    assert reloaded.pending_count() == 1
    assert reloaded.list()[0]["id"] == pid

    # Advance clock past TTL -> expires automatically
    monkeypatch.setattr(prop_mod, "_utc_now", lambda: base_now + timedelta(seconds=61))
    assert reloaded.pending_count() == 0
    items = reloaded.list()
    assert items[0]["status"] == "expired"

    # Cannot approve expired proposal (409)
    ok, code, _ = reloaded.approve(pid, lambda action: (True, "ok"))
    assert not ok and code == 409

    # New proposal for same action is now allowed after expiry
    ok, code, created2 = reloaded.create("failback", "Fresh proposal after expiry", actor="claude")
    assert ok and code == 201
    pid2 = created2["proposal"]["id"]
    assert pid2 != pid

    # Reject works once, second reject -> 409
    ok, code, rej = reloaded.reject(pid2, decided_by="operator", note="Wait for DB sync")
    assert ok and code == 200 and rej["proposal"]["status"] == "rejected"
    ok, code, _ = reloaded.reject(pid2)
    assert not ok and code == 409

    # Unknown ID -> 404
    ok, code, _ = reloaded.approve("prop-000000000000", lambda a: (True, "ok"))
    assert not ok and code == 404


def test_http_proposal_endpoints_enforce_token_separation(ui, tmp_path):
    store = prop_mod.ProposalStore(tmp_path / "proposals.json", ttl_sec=300)
    executed: list[str] = []

    def executor(action: str) -> tuple[bool, str]:
        executed.append(action)
        return True, f"Executed {action}"

    base = ui(
        "human-ui-token",
        propose_token="mcp-propose-token",
        proposal_handlers={
            "list": lambda: store.list(limit=50),
            "create": store.create,
            "approve": lambda pid, note="": store.approve(pid, executor, "operator", note),
            "reject": lambda pid, note="": store.reject(pid, "operator", note),
        },
    )

    # POST /api/proposals requires propose or UI token
    assert post(base + "/api/proposals", body={"action": "failback", "reason": "No token"})[0] == 401
    assert post(base + "/api/proposals", "wrong", body={"action": "failback", "reason": "Wrong token"})[0] == 401

    # Validation errors via HTTP
    code, _ = post(base + "/api/proposals", "mcp-propose-token", body={"action": "invalid", "reason": "nope"})
    assert code == 400
    code, _ = post(base + "/api/proposals", "mcp-propose-token", body={"action": "failback", "reason": ""})
    assert code == 400

    # MCP_PROPOSE_TOKEN can create a proposal
    code, created = post(
        base + "/api/proposals",
        "mcp-propose-token",
        body={"action": "failback", "reason": "Primary is healthy again", "actor": "mcp-agent"},
    )
    assert code == 201 and created["ok"] is True
    pid = created["proposal"]["id"]
    assert executed == []

    # Duplicate pending proposal -> 409
    code, _ = post(
        base + "/api/proposals",
        "mcp-propose-token",
        body={"action": "failback", "reason": "Duplicate request", "actor": "mcp-agent"},
    )
    assert code == 409

    # GET /api/proposals lists it
    code, listed = get(base + "/api/proposals")
    assert code == 200 and len(listed["proposals"]) == 1 and listed["proposals"][0]["id"] == pid

    # CRITICAL SECURITY INVARIANT: MCP_PROPOSE_TOKEN MUST NEVER approve or reject (401!)
    code, _ = post(base + f"/api/proposals/{pid}/approve", "mcp-propose-token", body={"note": "self-approve"})
    assert code == 401
    assert executed == []

    code, _ = post(base + f"/api/proposals/{pid}/reject", "mcp-propose-token", body={"note": "self-reject"})
    assert code == 401

    # Human UI_TOKEN approves and executes the action
    code, approved = post(base + f"/api/proposals/{pid}/approve", "human-ui-token", body={"note": "Verified"})
    assert code == 202 and approved["ok"] is True
    assert approved["proposal"]["status"] == "approved"
    assert executed == ["failback"]

    # Create a drill proposal and reject it with UI_TOKEN (verify MCP token rejected first)
    code, created2 = post(
        base + "/api/proposals",
        "mcp-propose-token",
        body={"action": "drill", "reason": "Monthly DR readiness check", "actor": "mcp-agent"},
    )
    assert code == 201
    pid2 = created2["proposal"]["id"]
    assert post(base + f"/api/proposals/{pid2}/reject", "mcp-propose-token")[0] == 401
    code, rejected = post(base + f"/api/proposals/{pid2}/reject", "human-ui-token", body={"note": "Busy window"})
    assert code == 200 and rejected["proposal"]["status"] == "rejected"
    assert executed == ["failback"]


def test_snapshot_contains_dashboard_fields(env):
    snap = fo.snapshot()
    for key in (
        "mode",
        "dry_run",
        "providers",
        "consecutive_failures",
        "primary",
        "backup",
        "dns",
        "history",
        "events",
        "actions_enabled",
        "proposals",
        "proposals_pending",
    ):
        assert key in snap
    json.dumps(snap)  # must be serializable for the API


# ── OpenTofu blueprint and live progress ──────────────────────────────────────


def _install_fake_tofu(monkeypatch, tmp_path, python_body: str) -> None:
    """Install a cross-platform fake `tofu` subprocess (works identically on Windows and POSIX)."""
    script = tmp_path / "fake_tofu.py"
    script.write_text(python_body, encoding="utf-8")
    real_popen = fo.subprocess.Popen

    def fake_popen(cmd, *args, **kwargs):
        if isinstance(cmd, list) and cmd and cmd[0] == "tofu":
            cmd = [sys.executable, str(script), *cmd[1:]]
        return real_popen(cmd, *args, **kwargs)

    monkeypatch.setattr(fo.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(fo, "TOFU_DIR", str(tmp_path))


def test_parse_plan_from_plan_json():
    """plan.json has the shape of `tofu show -json <plan>` for the OVH module (built from the provider schema)."""
    resources = fo.parse_plan(json.loads((FIXTURES / "plan.json").read_text(encoding="utf-8")))
    assert [r["type"] for r in resources] == ["ovh_cloud_project_instance"]
    server = resources[0]
    assert server["action"] == "create" and server["name"] == "bifrost-backup"
    assert server["details"] == "b3-8 · Ubuntu 24.04 · GRA11 · cloud-init"


def test_apply_events_update_resource_status(tmp_path, monkeypatch):
    fixture_path = repr(str(FIXTURES / "apply_success.jsonl"))
    _install_fake_tofu(
        monkeypatch,
        tmp_path,
        f"import pathlib, sys\nsys.stdout.write(pathlib.Path({fixture_path}).read_text(encoding='utf-8'))\n",
    )
    fo.STATE.resources = {}
    fo._tofu_stream("apply", "-auto-approve")
    assert fo.STATE.resources == {"ovh_cloud_project_instance.bifrost_backup": "created"}
    events = [json.loads(line) for line in (FIXTURES / "destroy_success.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [fo.apply_event_status(e)[1] for e in events] == ["destroying", "destroyed"]


def test_failed_tofu_raises_with_message(tmp_path, monkeypatch):
    _install_fake_tofu(
        monkeypatch,
        tmp_path,
        'import sys\nprint(\'{"@level":"error","@message":"Error: token invalid"}\')\nsys.exit(1)\n',
    )
    with pytest.raises(fo.subprocess.CalledProcessError) as exc_info:
        fo._tofu_stream("apply")
    assert "token invalid" in exc_info.value.stderr


def test_backup_stage_follows_failover(env):
    calls, health, _ = env
    health += [False, False, False]
    state = run_cycles(3)
    assert state.backup_stage == "active"
