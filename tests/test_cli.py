"""Tests of the command-line application bifrostctl (real HTTP server with a fake state, no cloud)."""
import json
import os
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestrator"))
import bifrostctl  # noqa: E402
import failover as fo  # noqa: E402
import webui  # noqa: E402

PLAN = fo.parse_plan(json.loads((Path(__file__).parent / "fixtures" / "plan.json").read_text()))
FAILED_OVER = {
    "time": "2026-11-28T14:30:00+00:00", "mode": "failed_over", "phase": "", "consecutive_failures": 3,
    "failure_threshold": 3, "check_interval_sec": 30, "first_failure_at": "2026-11-28T14:24:00+00:00",
    "primary": {"endpoint": "http://203.0.113.10/health", "ip": "203.0.113.10", "up": False},
    "backup": {"ip": "198.51.100.7", "up": True, "stage": "active"},
    "dns": {"domain": "failover.example.eu", "ttl": 60, "target": "198.51.100.7"},
    "history": [{"t": "2026-11-28T14:25:00+00:00", "ok": False, "ms": 3}],
    "last_failover": {"timestamp": "2026-11-28T14:28:00+00:00", "event": "FAILOVER_COMPLETED",
                      "first_failure_at": "2026-11-28T14:24:00+00:00", "detected_at": "2026-11-28T14:25:00+00:00",
                      "provision_seconds": 41.8, "backup_ready_seconds": 96.4, "dns_update_seconds": 0.7,
                      "sequence_seconds": 138.9, "backup_ip": "198.51.100.7"},
    "events": [], "actions_enabled": True,
    "plan": {"ok": True, "generated_at": "2026-11-28T14:00:00+00:00", "resources": PLAN},
    "resources": {r["address"]: "created" for r in PLAN},
}


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    for k in list(os.environ):
        if k.startswith(("BIFROST_", "CF_", "TF_VAR_")) or k in ("UI_TOKEN", "PRIMARY_ENDPOINT") or k.startswith("OVH_"):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def server():
    calls = []
    srv = webui.start_ui("127.0.0.1", 0, lambda: FAILED_OVER, lambda: (calls.append(1) or True, "Failback started"), "secret")
    yield f"http://127.0.0.1:{srv.server_address[1]}", calls
    srv.shutdown()


def run(*argv):
    return bifrostctl.main(["--no-color", *argv])


def test_map_and_plan_rendering():
    text = "\n".join(bifrostctl.render_map(FAILED_OVER) + bifrostctl.render_plan(FAILED_OVER))
    assert "198.51.100.7" in text and "serving traffic" in text
    assert "bifrost-backup" in text and "b3-8 · Ubuntu 24.04 · GRA11" in text and "OVHcloud" in text
    steps = "\n".join(bifrostctl.failover_steps(FAILED_OVER))
    assert "total 2 min 19 s" in steps and "41.8 s" in steps


def test_status_and_json(server, capsys):
    url, _ = server
    assert run("--url", url, "system", "status") == 0
    assert "Backup is serving traffic" in capsys.readouterr().out
    assert run("system", "status", "--json", "--url", url) == 0
    assert json.loads(capsys.readouterr().out)["mode"] == "failed_over"


def test_failback_token_from_environment(server, monkeypatch):
    url, calls = server
    assert run("--url", url, "failback", "start", "--yes", "--no-wait") == 3            # no token
    monkeypatch.setenv("UI_TOKEN", "secret")
    assert run("--url", url, "failback", "start", "--yes", "--no-wait") == 0
    assert run("--url", url, "failback", "start", "--preview") == 0                     # preview changes nothing
    assert calls == [1]


def test_failback_needs_yes_without_terminal(server):
    url, _ = server
    assert run("--url", url, "failback", "start", "--no-input") == 2


def test_unreachable_gives_structured_error(capsys):
    assert run("--url", "http://127.0.0.1:9", "system", "status", "--json") == 1
    error = json.loads(capsys.readouterr().err)["error"]
    assert error["code"] == "orchestrator_unreachable" and error["retryable"] is True and error["run"]


def test_guide_and_typos(capsys):
    assert run("guide", "failback") == 0
    assert run("guide", "falback") == 4
    assert "bifrostctl guide failback" in capsys.readouterr().err
    with pytest.raises(SystemExit) as e:
        run("statsu")
    assert e.value.code == 2


def test_config_check_reports_missing_values(tmp_path, capsys):
    (tmp_path / ".env").write_text("CF_DOMAIN=failover.example.eu\nUI_TOKEN=x\n")
    assert run("config", "check", "--offline", "--json", "--url", "http://127.0.0.1:9") == 5
    report = json.loads(capsys.readouterr().out)
    required = next(c for c in report["checks"] if c["check"] == "required values")
    assert required["status"] == "error" and "PRIMARY_ENDPOINT" in required["detail"]


def test_config_init_writes_env_atomically(tmp_path, monkeypatch):
    assert run("config", "init", "--no-input", "--offline") == 2                          # missing flag named, no prompt
    monkeypatch.setenv("CF_API_TOKEN", "cf-secret")
    for k in ("OVH_APPLICATION_KEY", "OVH_APPLICATION_SECRET", "OVH_CONSUMER_KEY"):
        monkeypatch.setenv(k, "ovh-secret")
    assert run("config", "init", "--no-input", "--offline", "--primary-endpoint", "http://203.0.113.10/health",
               "--domain", "failover.example.eu", "--zone-id", "zone1", "--record-id", "rec1", "--project-id", "proj1") == 0
    env = bifrostctl.read_env_file(tmp_path / ".env")
    assert env["PRIMARY_IP"] == "203.0.113.10" and env["CF_RECORD_ID"] == "rec1" and len(env["UI_TOKEN"]) == 48
    assert stat.S_IMODE((tmp_path / ".env").stat().st_mode) == 0o600
    assert run("config", "init", "--no-input", "--offline") == 5                          # exists, needs --overwrite


def test_config_show_origin(tmp_path, monkeypatch, capsys):
    (tmp_path / ".env").write_text("CF_DOMAIN=from-file.eu\nUI_TOKEN=abcdefgh\n")
    monkeypatch.setenv("CF_DOMAIN", "from-env.eu")
    assert run("config", "show", "--json") == 0
    rows = {r["key"]: r for r in json.loads(capsys.readouterr().out)}
    assert rows["CF_DOMAIN"]["value"] == "from-env.eu" and rows["CF_DOMAIN"]["origin"] == "environment"
    assert "abcdefgh" not in rows["UI_TOKEN"]["value"]                                      # secrets are masked


def test_ovh_signed_request(monkeypatch):
    """Header names and the SHA-1 signature follow the OVHcloud API scheme; no real network is used."""
    import hashlib, io
    seen = []

    class Answer(io.BytesIO):
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(req, timeout=None):
        url = req if isinstance(req, str) else req.full_url
        seen.append(req)
        return Answer(b"1700000000" if url.endswith("/auth/time") else b'{"status": "ok", "description": "bifrost"}')

    monkeypatch.setattr(bifrostctl.urllib.request, "urlopen", fake_urlopen)
    cfg = type("C", (), {"get": lambda self, k: {"OVH_ENDPOINT": "ovh-eu", "OVH_APPLICATION_KEY": "ak",
                                                 "OVH_APPLICATION_SECRET": "as", "OVH_CONSUMER_KEY": "ck"}.get(k)})()
    code, data = bifrostctl.ovh_get(cfg, "/cloud/project/p1")
    req = seen[-1]
    url = "https://eu.api.ovh.com/1.0/cloud/project/p1"
    expected = "$1$" + hashlib.sha1(f"as+ck+GET+{url}++1700000000".encode()).hexdigest()
    headers = {k.lower(): v for k, v in req.header_items()}
    assert code == 200 and data["status"] == "ok"
    assert headers["x-ovh-application"] == "ak" and headers["x-ovh-consumer"] == "ck"
    assert headers["x-ovh-timestamp"] == "1700000000" and headers["x-ovh-signature"] == expected
