"""Protocol, security sandbox, rate-limit, HTTP transport, and end-to-end HITL tests for bifrost_mcp."""

from __future__ import annotations

import io
import json
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "orchestrator"))

from bifrost_mcp import __version__  # noqa: E402
from bifrost_mcp.sandbox import (  # noqa: E402
    AuditLogger,
    OrchestratorClient,
    SandboxError,
    SlidingWindowRateLimiter,
    redact,
    validate_base_url,
    validate_policy,
    validate_tool_args,
)
from bifrost_mcp.server import BifrostMCPServer, serve_http, serve_stdio  # noqa: E402
import proposals as prop_mod  # noqa: E402
import webui  # noqa: E402

SAMPLE_STATUS = {
    "time": "2026-12-01T12:00:00.000+00:00",
    "mode": "failed_over",
    "phase": "",
    "dry_run": False,
    "providers": {"primary": "AWS", "backup": "hetzner", "backup_label": "Hetzner Cloud", "dns": "cloudflare"},
    "consecutive_failures": 3,
    "failure_threshold": 3,
    "primary": {"endpoint": "http://203.0.113.10/health", "ip": "203.0.113.10", "up": True},
    "backup": {"ip": "198.51.100.7", "up": True, "stage": "active"},
    "dns": {"domain": "app.example.com", "ttl": 60, "target": "198.51.100.7", "provider": "cloudflare"},
    "events": [
        {"timestamp": "2026-12-01T11:50:00.000+00:00", "event": "FAILOVER_COMPLETED", "backup_ip": "198.51.100.7"},
        {"timestamp": "2026-12-01T11:55:00.000+00:00", "event": "DRILL_COMPLETED"},
    ],
    "actions_enabled": True,
    "plan": {"ok": True, "resources": [{"address": "hcloud_server.bifrost_backup", "action": "create"}]},
    "resources": {"hcloud_server.bifrost_backup": "created"},
    "proposals": [],
    "proposals_pending": 0,
}


class FakeClient:
    """In-memory stand-in for OrchestratorClient to test MCP server behavior without network."""

    def __init__(self, status=None, proposals=None):
        self.status = status if status is not None else dict(SAMPLE_STATUS)
        self.proposals = proposals if proposals is not None else []
        self.calls: list[tuple[str, str, dict | None]] = []

    def request(self, method: str, path: str, body=None):
        self.calls.append((method, path, body))
        if (method, path) == ("GET", "/api/status"):
            return 200, redact(self.status)
        if (method, path) == ("GET", "/api/proposals"):
            return 200, redact({"proposals": self.proposals})
        if (method, path) == ("POST", "/api/proposals"):
            prop = {
                "id": "prop-aabbccddeeff",
                "action": body["action"],
                "reason": body["reason"],
                "actor": body["actor"],
                "status": "pending",
            }
            self.proposals.append(prop)
            return 201, {"ok": True, "proposal": prop}
        raise AssertionError(f"Unexpected call: {method} {path}")


# ── JSON-RPC 2.0 protocol ─────────────────────────────────────────────────────


def test_jsonrpc_lifecycle_and_errors():
    client = FakeClient()
    srv = BifrostMCPServer(client, policy="readonly")

    # initialize negotiates protocol version
    resp = srv.handle_jsonrpc(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}
    )
    assert resp["id"] == 1
    assert resp["result"]["protocolVersion"] == "2024-11-05"
    assert resp["result"]["serverInfo"] == {"name": "bifrost-mcp", "version": __version__}
    assert "readonly" in resp["result"]["instructions"]

    # notifications/initialized returns None (no JSON-RPC response)
    assert srv.handle_jsonrpc({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None

    # ping
    assert srv.handle_jsonrpc({"jsonrpc": "2.0", "id": 2, "method": "ping"}) == {
        "jsonrpc": "2.0",
        "id": 2,
        "result": {},
    }

    # tools/list exposes 7 read tools with no internal _category key
    tools_resp = srv.handle_jsonrpc({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    tools = tools_resp["result"]["tools"]
    assert len(tools) == 7
    assert all("_category" not in t for t in tools)

    # tools/call
    call_resp = srv.handle_jsonrpc(
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "bifrost_get_status", "arguments": {}}}
    )
    assert call_resp["result"]["isError"] is False
    data = json.loads(call_resp["result"]["content"][0]["text"])
    assert data["mode"] == "failed_over"

    # Invalid JSON-RPC request (-32600)
    bad = srv.handle_jsonrpc({"not": "jsonrpc"})
    assert bad["error"]["code"] == -32600

    # Unknown method (-32601)
    unknown = srv.handle_jsonrpc({"jsonrpc": "2.0", "id": 5, "method": "resources/read"})
    assert unknown["error"]["code"] == -32601

    # Invalid params on tools/call (-32602)
    bad_call = srv.handle_jsonrpc({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {}})
    assert bad_call["error"]["code"] == -32602


def test_stdio_parse_error_and_valid_message(monkeypatch):
    srv = BifrostMCPServer(FakeClient(), policy="readonly")
    stdin = io.StringIO('not-valid-json\n{"jsonrpc":"2.0","id":7,"method":"ping"}\n')
    stdout = io.StringIO()
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "stdout", stdout)

    serve_stdio(srv)
    lines = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    assert lines[0]["error"]["code"] == -32700
    assert lines[1] == {"jsonrpc": "2.0", "id": 7, "result": {}}


# ── Policy enforcement & tool coverage ────────────────────────────────────────


def test_readonly_policy_exposes_only_7_read_tools_and_blocks_propose():
    client = FakeClient()
    srv = BifrostMCPServer(client, policy="readonly")
    names = [t["name"] for t in srv.list_tools()]
    assert names == [
        "bifrost_get_status",
        "bifrost_get_topology",
        "bifrost_get_plan",
        "bifrost_list_events",
        "bifrost_list_proposals",
        "bifrost_get_guide",
        "bifrost_diagnose",
    ]

    # Attempting any propose tool fails closed
    for tool_name in ("bifrost_propose_failback", "bifrost_propose_plan_refresh", "bifrost_propose_drill"):
        res = srv.call_tool(tool_name, {"reason": "Primary looks healthy enough for failback"})
        assert res["isError"] is True
        body = json.loads(res["content"][0]["text"])
        assert body["error"] == "tool_not_allowed"

    # Exercise all 7 read tools
    topo = json.loads(srv.call_tool("bifrost_get_topology", {})["content"][0]["text"])
    assert topo["active_route"] == "backup"

    plan = json.loads(srv.call_tool("bifrost_get_plan", {})["content"][0]["text"])
    assert plan["plan"]["ok"] is True

    events = json.loads(srv.call_tool("bifrost_list_events", {"limit": 1})["content"][0]["text"])
    assert events["count"] == 1 and events["events"][0]["event"] == "DRILL_COMPLETED"

    props = json.loads(srv.call_tool("bifrost_list_proposals", {"status": "all", "limit": 5})["content"][0]["text"])
    assert props["count"] == 0

    guide = json.loads(srv.call_tool("bifrost_get_guide", {"topic": "mcp"})["content"][0]["text"])
    assert guide["topic"] == "mcp" and "rules" in guide

    diag = json.loads(srv.call_tool("bifrost_diagnose", {})["content"][0]["text"])
    assert diag["mode"] == "failed_over"
    assert any(f["check"] == "recovery_ready" for f in diag["findings"])


def test_propose_policy_only_creates_proposals_and_never_executes():
    client = FakeClient()
    srv = BifrostMCPServer(client, policy="propose")
    names = [t["name"] for t in srv.list_tools()]
    assert len(names) == 10
    assert {"bifrost_propose_failback", "bifrost_propose_plan_refresh", "bifrost_propose_drill"}.issubset(names)

    res = srv.call_tool(
        "bifrost_propose_failback",
        {"reason": "Primary health checks succeeded for 10 consecutive minutes", "actor": "ops-copilot"},
    )
    assert res["isError"] is False
    payload = json.loads(res["content"][0]["text"])
    assert payload["executed"] is False
    assert payload["status"] == "pending_human_approval"
    assert payload["proposal"]["action"] == "failback"
    # Verify ONLY POST /api/proposals was called — never /api/failback or approve
    assert client.calls == [
        (
            "POST",
            "/api/proposals",
            {
                "action": "failback",
                "reason": "Primary health checks succeeded for 10 consecutive minutes",
                "actor": "ops-copilot",
            },
        )
    ]


@pytest.mark.parametrize("bad_policy", ["admin", "execute", "write", "readwrite", "root"])
def test_unknown_policy_fails_closed(bad_policy):
    with pytest.raises(SandboxError) as exc:
        validate_policy(bad_policy)
    assert exc.value.code == "invalid_policy"


# ── SSRF & URL validation ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "bad_url,expected_code",
    [
        ("http://169.254.169.254", "ssrf_blocked"),
        ("http://169.254.169.254:80", "ssrf_blocked"),
        ("http://169.254.170.2", "ssrf_blocked"),
        ("http://metadata.google.internal", "ssrf_blocked"),
        ("http://metadata.goog", "ssrf_blocked"),
        ("http://[fd00:ec2::254]", "ssrf_blocked"),
        ("http://0.0.0.0:8080", "ssrf_blocked"),
        ("http://224.0.0.1:8080", "ssrf_blocked"),
        ("file:///etc/passwd", "invalid_url"),
        ("ftp://orchestrator:8080", "invalid_url"),
        ("http://user:pass@localhost:8080", "invalid_url"),
        ("http://127.0.0.1:8080/api/failback", "invalid_url"),
        ("http://127.0.0.1:8080?x=1", "invalid_url"),
        ("http://127.0.0.1:8080#frag", "invalid_url"),
        ("", "invalid_url"),
    ],
)
def test_ssrf_and_url_validation_blocks_dangerous_targets(bad_url, expected_code):
    with pytest.raises(SandboxError) as exc:
        validate_base_url(bad_url)
    assert exc.value.code == expected_code


def test_validate_base_url_accepts_valid_origins():
    assert validate_base_url("http://127.0.0.1:8080") == "http://127.0.0.1:8080"
    assert validate_base_url("https://orchestrator:8443/") == "https://orchestrator:8443"


# ── Route allowlist ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "method,path",
    [
        ("POST", "/api/failback"),
        ("POST", "/api/plan"),
        ("POST", "/api/drill"),
        ("POST", "/api/proposals/prop-aabbccddeeff/approve"),
        ("POST", "/api/proposals/prop-aabbccddeeff/reject"),
        ("DELETE", "/api/status"),
        ("GET", "/"),
        ("GET", "/api/status/../failback"),
    ],
)
def test_route_allowlist_blocks_forbidden_routes_even_in_propose_mode(method, path):
    client = OrchestratorClient("http://127.0.0.1:8080", policy="propose", propose_token="mcp-tok")
    with pytest.raises(SandboxError) as exc:
        client.request(method, path)
    assert exc.value.code == "route_forbidden"


def test_readonly_client_also_blocks_post_proposals():
    client = OrchestratorClient("http://127.0.0.1:8080", policy="readonly")
    with pytest.raises(SandboxError) as exc:
        client.request("POST", "/api/proposals", {"action": "failback", "reason": "should fail"})
    assert exc.value.code == "route_forbidden"


# ── Strict argument validation ────────────────────────────────────────────────


def test_strict_argument_validation():
    schema = {
        "required": ["reason"],
        "properties": {
            "reason": {"type": "string", "minLength": 10, "maxLength": 30},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            "status": {"type": "string", "enum": ["all", "pending"]},
        },
    }

    # Valid args pass
    cleaned = validate_tool_args({"reason": "  Primary healthy now  ", "limit": 10, "status": "pending"}, schema)
    assert cleaned == {"reason": "Primary healthy now", "limit": 10, "status": "pending"}

    # Extra property rejected
    with pytest.raises(SandboxError) as exc:
        validate_tool_args({"reason": "Valid reason here", "force": True}, schema)
    assert exc.value.code == "invalid_args"

    # Control characters rejected
    with pytest.raises(SandboxError) as exc:
        validate_tool_args({"reason": "Valid\x00reason here"}, schema)
    assert exc.value.code == "invalid_args"

    # Min / max length enforced
    with pytest.raises(SandboxError):
        validate_tool_args({"reason": "too short"}, schema)
    with pytest.raises(SandboxError):
        validate_tool_args({"reason": "x" * 31}, schema)

    # Integer bounds & bool-not-int enforced
    with pytest.raises(SandboxError):
        validate_tool_args({"reason": "Valid reason here", "limit": 0}, schema)
    with pytest.raises(SandboxError):
        validate_tool_args({"reason": "Valid reason here", "limit": 51}, schema)
    with pytest.raises(SandboxError):
        validate_tool_args({"reason": "Valid reason here", "limit": True}, schema)

    # Enum enforced
    with pytest.raises(SandboxError):
        validate_tool_args({"reason": "Valid reason here", "status": "hacked"}, schema)


# ── Recursive secret redaction (responses + JSONL audit logs) ─────────────────


def test_recursive_secret_redaction_in_responses_and_audit_log(tmp_path):
    raw_secrets = {
        "token": "top-secret-token-value",
        "api_key": "cf-api-key-9999",
        "nested": {
            "password": "super-secret-password",
            "note": (
                "Header Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig "
                "AWS AKIAIOSFODNN7EXAMPLE "
                "GH ghp_1234567890abcdefghij1234567890 "
                "KEY -----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA\n-----END RSA PRIVATE KEY-----"
            ),
        },
        "list_items": ["https://alice:hunter2@db.internal/prod"],
    }
    redacted = redact(raw_secrets)
    dumped = json.dumps(redacted)
    for leaked in (
        "top-secret-token-value",
        "cf-api-key-9999",
        "super-secret-password",
        "eyJhbGciOiJIUzI1NiJ9",
        "AKIAIOSFODNN7EXAMPLE",
        "ghp_1234567890abcdefghij1234567890",
        "MIIEpAIBAAKCAQEA",
        "hunter2",
    ):
        assert leaked not in dumped
    assert redacted["token"] == "[REDACTED]"
    assert redacted["api_key"] == "[REDACTED]"
    assert redacted["nested"]["password"] == "[REDACTED]"

    # Verify redaction in BOTH tool response and JSONL audit log
    audit_path = tmp_path / "mcp_audit.jsonl"
    dirty_status = dict(SAMPLE_STATUS)
    dirty_status["phase"] = "Bearer secretBearerToken12345 AKIAIOSFODNN7EXAMPLE"
    dirty_status["api_key"] = "must-not-leak"
    client = FakeClient(status=dirty_status)
    srv = BifrostMCPServer(client, policy="propose", audit=AuditLogger(audit_path))

    # 1. Response redaction
    status_res = srv.call_tool("bifrost_get_status", {})
    status_text = status_res["content"][0]["text"]
    assert "secretBearerToken12345" not in status_text
    assert "AKIAIOSFODNN7EXAMPLE" not in status_text
    assert "must-not-leak" not in status_text

    # 2. Audit log redaction of arguments containing secrets
    srv.call_tool(
        "bifrost_propose_drill",
        {"reason": "Testing with Bearer mySecretToken99999 and ghp_abcdefghijklmnopqrstuvwxyz1234"},
    )
    audit_text = audit_path.read_text(encoding="utf-8")
    assert "mySecretToken99999" not in audit_text
    assert "ghp_abcdefghijklmnopqrstuvwxyz1234" not in audit_text
    entries = [json.loads(line) for line in audit_text.splitlines()]
    assert len(entries) == 2
    assert entries[1]["tool"] == "bifrost_propose_drill"
    assert "[REDACTED]" in entries[1]["arguments"]["reason"]


# ── Sliding-window rate limiter ───────────────────────────────────────────────


def test_sliding_window_rate_limiter_quotas_and_expiry(monkeypatch):
    now = [100.0]
    monkeypatch.setattr("bifrost_mcp.sandbox.time.monotonic", lambda: now[0])

    limiter = SlidingWindowRateLimiter(read_limit=3, propose_limit=1, window_sec=60.0)

    # Read quota: 3 allowed, 4th blocked
    limiter.check("read")
    limiter.check("read")
    limiter.check("read")
    with pytest.raises(SandboxError) as exc:
        limiter.check("read")
    assert exc.value.code == "rate_limited"

    # Propose quota is independent: 1 allowed, 2nd blocked
    limiter.check("propose")
    with pytest.raises(SandboxError) as exc:
        limiter.check("propose")
    assert exc.value.code == "rate_limited"

    # Advance past window -> both buckets reset
    now[0] += 61.0
    limiter.check("read")
    limiter.check("propose")


# ── Streamable HTTP transport ─────────────────────────────────────────────────


@pytest.fixture
def mcp_http_server():
    srv = BifrostMCPServer(FakeClient(), policy="readonly")
    httpd = serve_http(srv, host="127.0.0.1", port=0, auth_token="http-bearer-secret")
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield url
    httpd.shutdown()


def _http_call(url: str, method: str = "GET", headers: dict | None = None, body: bytes | None = None):
    req = urllib.request.Request(url, method=method, headers=headers or {}, data=body)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read()
        return e.code, (json.loads(raw) if raw else None)


def test_streamable_http_health_auth_origin_and_size_limits(mcp_http_server):
    base = mcp_http_server

    # GET /health
    code, body = _http_call(base + "/health")
    assert code == 200 and body == {"ok": True, "policy": "readonly", "version": __version__}

    ping_bytes = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode("utf-8")

    # Missing / wrong Bearer auth -> 401
    assert _http_call(base + "/mcp", "POST", body=ping_bytes)[0] == 401
    assert _http_call(base + "/mcp", "POST", headers={"Authorization": "Bearer wrong"}, body=ping_bytes)[0] == 401

    # Untrusted Origin -> 403 (DNS-rebinding protection)
    code, _ = _http_call(
        base + "/mcp",
        "POST",
        headers={"Authorization": "Bearer http-bearer-secret", "Origin": "https://evil.example.com"},
        body=ping_bytes,
    )
    assert code == 403

    # Trusted localhost Origin + valid Bearer auth -> 200
    code, body = _http_call(
        base + "/mcp",
        "POST",
        headers={"Authorization": "Bearer http-bearer-secret", "Origin": "http://localhost:3000"},
        body=ping_bytes,
    )
    assert code == 200 and body == {"jsonrpc": "2.0", "id": 1, "result": {}}

    # Notification -> 202 empty body
    notif_bytes = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode("utf-8")
    code, body = _http_call(
        base + "/mcp",
        "POST",
        headers={"Authorization": "Bearer http-bearer-secret"},
        body=notif_bytes,
    )
    assert code == 202 and body is None

    # Oversized payload (> 65536 bytes) -> 413
    oversized = b"{" + b" " * 66_000 + b"}"
    code, _ = _http_call(
        base + "/mcp",
        "POST",
        headers={"Authorization": "Bearer http-bearer-secret"},
        body=oversized,
    )
    assert code == 413


# ── End-to-end HITL (MCP -> live webui -> human approval -> execution) ────────


def test_end_to_end_hitl_mcp_propose_then_human_approve(tmp_path):
    store = prop_mod.ProposalStore(tmp_path / "proposals.json", ttl_sec=600)
    failback_triggers: list[str] = []

    def execute_action(action: str) -> tuple[bool, str]:
        failback_triggers.append(action)
        return True, f"{action} started"

    ui_server = webui.start_ui(
        "127.0.0.1",
        0,
        lambda: dict(SAMPLE_STATUS, proposals=store.list(limit=20), proposals_pending=store.pending_count()),
        lambda: (failback_triggers.append("direct_failback") or True, "Failback started"),
        token="human-ui-secret",
        proposal_handlers={
            "list": lambda: store.list(limit=50),
            "create": store.create,
            "approve": lambda pid, note="": store.approve(pid, execute_action, "human-operator", note),
            "reject": lambda pid, note="": store.reject(pid, "human-operator", note),
        },
        propose_token="mcp-propose-secret",
    )
    try:
        ui_url = f"http://127.0.0.1:{ui_server.server_address[1]}"

        # MCP server has ONLY MCP_PROPOSE_TOKEN (never UI_TOKEN)
        client = OrchestratorClient(ui_url, policy="propose", propose_token="mcp-propose-secret")
        mcp = BifrostMCPServer(client, policy="propose", audit=AuditLogger(tmp_path / "audit.jsonl"))

        # Step 1: AI agent calls bifrost_propose_failback through MCP JSON-RPC
        rpc_resp = mcp.handle_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": 42,
                "method": "tools/call",
                "params": {
                    "name": "bifrost_propose_failback",
                    "arguments": {
                        "reason": "Primary endpoint passed 5 consecutive health probes",
                        "actor": "claude-ops",
                    },
                },
            }
        )
        assert rpc_resp["result"]["isError"] is False
        propose_result = json.loads(rpc_resp["result"]["content"][0]["text"])
        assert propose_result["executed"] is False
        assert propose_result["status"] == "pending_human_approval"
        proposal_id = propose_result["proposal"]["id"]
        assert proposal_id.startswith("prop-")

        # Step 2: Orchestrator MUST NOT have executed failback yet
        assert failback_triggers == []

        # Step 3: MCP client cannot even attempt to call /approve (blocked by sandbox route allowlist)
        with pytest.raises(SandboxError) as exc:
            client.request("POST", f"/api/proposals/{proposal_id}/approve")
        assert exc.value.code == "route_forbidden"

        # Step 4: Even if an attacker bypasses MCP and hits HTTP directly with MCP_PROPOSE_TOKEN -> 401!
        code, _ = _http_call(
            f"{ui_url}/api/proposals/{proposal_id}/approve",
            method="POST",
            headers={"X-Bifrost-Token": "mcp-propose-secret", "Content-Type": "application/json"},
            body=b'{"note": "attempt bypass"}',
        )
        assert code == 401
        assert failback_triggers == []

        # Step 5: Human operator approves with UI_TOKEN -> 202 and failback triggers!
        code, approved = _http_call(
            f"{ui_url}/api/proposals/{proposal_id}/approve",
            method="POST",
            headers={"X-Bifrost-Token": "human-ui-secret", "Content-Type": "application/json"},
            body=b'{"note": "Verified primary recovery in Grafana"}',
        )
        assert code == 202 and approved["ok"] is True
        assert approved["proposal"]["status"] == "approved"
        assert failback_triggers == ["failback"]
    finally:
        ui_server.shutdown()
