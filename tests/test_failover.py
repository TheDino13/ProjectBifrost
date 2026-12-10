"""Unit tests of the failover logic and the operator web interface (no cloud access needed)."""
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestrator"))
import failover as fo  # noqa: E402
import webui  # noqa: E402

BACKUP_IP, PRIMARY_IP = "198.51.100.7", "203.0.113.10"


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Replace all external calls with fakes and record what was called."""
    calls = {"provision": 0, "dns": [], "destroy": 0}
    health = []                                   # queue of primary health results
    monkeypatch.setattr(fo, "EVENTS_FILE", str(tmp_path / "events.json"))
    monkeypatch.setattr(fo, "PRIMARY_IP", PRIMARY_IP)
    monkeypatch.setattr(fo, "FAILBACK_DRAIN_SEC", 0)
    monkeypatch.setattr(fo, "check_primary_health", lambda: health.pop(0))
    monkeypatch.setattr(fo, "wait_for_backup", lambda ip: True)
    monkeypatch.setattr(fo, "check_health", lambda url, timeout=10: True)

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
    event = json.loads((tmp / "events.json").read_text().splitlines()[0])
    assert event["event"] == "FAILOVER_COMPLETED" and event["backup_ip"] == BACKUP_IP
    for key in ("detected_at", "first_failure_at", "provision_seconds", "backup_ready_seconds", "dns_update_seconds"):
        assert key in event


def test_short_outage_does_not_trigger_failover(env):
    calls, health, _ = env
    health += [False, False, True, False, False, True]   # two short outages of 2 checks each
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


def test_primary_not_checked_after_failover(env):
    calls, health, _ = env
    health += [False, False, False]                     # no more values: a 4th primary check would fail
    state = run_cycles(5)
    assert state.mode == fo.FAILED_OVER


# ── failback ──────────────────────────────────────────────────────────────────

def test_failback_returns_traffic_and_removes_backup(env):
    calls, health, tmp = env
    health += [False, False, False]
    state = run_cycles(3)
    assert fo.run_failback(state) is True
    assert calls["dns"] == [BACKUP_IP, PRIMARY_IP]
    assert calls["destroy"] == 1
    assert state.mode == fo.MONITORING and state.backup_ip is None and state.dns_target == PRIMARY_IP
    events = [json.loads(l) for l in (tmp / "events.json").read_text().splitlines()]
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
    calls, health, _ = env
    state = fo.State(mode=fo.FAILBACK_IN_PROGRESS)
    run_cycles(3, state)                                # health queue is empty: any check would raise
    assert state.mode == fo.FAILBACK_IN_PROGRESS


# ── web interface ─────────────────────────────────────────────────────────────

@pytest.fixture
def ui():
    started = []

    def start(token, failback=lambda: (True, "Failback started")):
        server = webui.start_ui("127.0.0.1", 0, lambda: {"mode": "failed_over", "ok": True}, failback, token)
        started.append(server)
        return f"http://127.0.0.1:{server.server_address[1]}"
    yield start
    for s in started:
        s.shutdown()


def post(url, token=None):
    req = urllib.request.Request(url, method="POST", headers={"X-Bifrost-Token": token} if token else {})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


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


def test_snapshot_contains_dashboard_fields(env):
    snap = fo.snapshot()
    for key in ("mode", "consecutive_failures", "primary", "backup", "dns", "history", "events", "actions_enabled"):
        assert key in snap
    json.dumps(snap)                                    # must be serializable for the API


# ── OpenTofu blueprint and live progress ──────────────────────────────────────

FIXTURES = Path(__file__).parent / "fixtures"


def test_parse_plan_from_plan_json():
    """plan.json has the shape of `tofu show -json <plan>` for the OVH module (built from the provider schema).
    Replace it with a captured plan after the first real run: tofu show -json bifrost.tfplan > tests/fixtures/plan.json"""
    resources = fo.parse_plan(json.loads((FIXTURES / "plan.json").read_text()))
    assert [r["type"] for r in resources] == ["ovh_cloud_project_instance"]
    server = resources[0]
    assert server["action"] == "create" and server["name"] == "bifrost-backup"
    assert server["details"] == "b3-8 · Ubuntu 24.04 · GRA11 · cloud-init"


def test_apply_events_update_resource_status(tmp_path, monkeypatch):
    fake = tmp_path / "tofu"
    fake.write_text(f"#!/bin/sh\ncat {FIXTURES / 'apply_success.jsonl'}\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setattr(fo, "TOFU_DIR", str(tmp_path))
    fo.STATE.resources = {}
    fo._tofu_stream("apply", "-auto-approve")
    assert fo.STATE.resources == {"ovh_cloud_project_instance.bifrost_backup": "created"}
    events = [json.loads(l) for l in (FIXTURES / "destroy_success.jsonl").read_text().splitlines()]
    assert [fo.apply_event_status(e)[1] for e in events] == ["destroying", "destroyed"]


def test_failed_tofu_raises_with_message(tmp_path, monkeypatch):
    fake = tmp_path / "tofu"
    fake.write_text('#!/bin/sh\necho \'{"@level":"error","@message":"Error: token invalid"}\'\nexit 1\n')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setattr(fo, "TOFU_DIR", str(tmp_path))
    with pytest.raises(fo.subprocess.CalledProcessError) as e:
        fo._tofu_stream("apply")
    assert "token invalid" in e.value.stderr


def test_backup_stage_follows_failover(env):
    calls, health, _ = env
    health += [False, False, False]
    state = run_cycles(3)
    assert state.backup_stage == "active"
