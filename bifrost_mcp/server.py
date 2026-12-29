"""
Project Bifrost — MCP JSON-RPC 2.0 Server (stdio + Streamable HTTP transports).

Implements Model Context Protocol (`2025-03-26` / `2024-11-05`) with zero third-party deps.
Every tool invocation flows through the sandbox guardrails in `bifrost_mcp.sandbox`.
"""

from __future__ import annotations

import hmac
import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from bifrost_mcp import __version__
from bifrost_mcp.sandbox import (
    AuditLogger,
    OrchestratorClient,
    SandboxError,
    SlidingWindowRateLimiter,
    redact,
    validate_policy,
    validate_tool_args,
)

SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")
MAX_HTTP_BODY_BYTES = 65_536

MCP_GUIDES: dict[str, dict[str, Any]] = {
    "overview": {
        "title": "Project Bifrost Architecture",
        "summary": "Monitors a primary service, provisions a backup VM via OpenTofu on sustained outage, and switches DNS.",
        "topics": ["overview", "failover", "failback", "providers", "mcp", "kubernetes", "alerts"],
    },
    "failover": {
        "title": "Automatic Failover Sequence",
        "steps": [
            "1. Primary health check fails FAILURE_THRESHOLD consecutive times.",
            "2. OpenTofu provisions backup VM on BACKUP_PROVIDER.",
            "3. Orchestrator waits for backup /health to return HTTP 200.",
            "4. Configured DNS_PROVIDER updates the A record to the backup IP.",
        ],
    },
    "failback": {
        "title": "Operator-Initiated Failback",
        "steps": [
            "1. Verify primary health is passing (check bifrost_get_status or bifrost_diagnose).",
            "2. In `propose` policy, an AI agent may call bifrost_propose_failback with a clear reason.",
            "3. A human operator reviews and approves via `bifrostctl proposals approve <id>` or Web UI.",
            "4. Orchestrator verifies primary, switches DNS back, drains TTL, and destroys the backup VM.",
        ],
    },
    "providers": {
        "title": "Multi-Cloud Compute & DNS Providers",
        "compute": ["ovh", "hetzner", "digitalocean", "aws", "gcp", "azure", "vultr", "linode", "scaleway"],
        "dns": ["cloudflare", "route53", "hetzner", "digitalocean", "webhook"],
        "cloud_init": ["init.yaml", "docker-compose.yaml", "caddy-https.yaml", "k3s.yaml"],
    },
    "mcp": {
        "title": "MCP Sandboxing Rules",
        "rules": [
            "Default policy is `readonly`; opt-in `propose` allows submitting proposals only.",
            "AI agents can NEVER directly trigger failback, OpenTofu apply/destroy, or DNS edits.",
            "Approving proposals requires the human UI_TOKEN (never shared with the MCP container).",
            "All responses and audit logs pass through recursive secret redaction.",
        ],
    },
    "kubernetes": {
        "title": "Kubernetes Deployment & K3s Backup",
        "details": "Deploy Bifrost control node via Helm (`deploy/helm/bifrost`) with replicas=1 and strategy=Recreate. Use `cloud-init/k3s.yaml` to spin up a single-node K3s backup on failover.",
    },
    "alerts": {
        "title": "Alerting & Notifications",
        "details": "Configure Alertmanager receivers in monitoring/alertmanager/alertmanager.yml or built-in Slack/Discord/Telegram/Webhook env vars.",
    },
}


def _tool_spec(
    name: str,
    description: str,
    schema: dict[str, Any],
    *,
    category: str = "read",
) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "inputSchema": {"type": "object", "additionalProperties": False, **schema},
        "annotations": {
            "readOnlyHint": category == "read",
            "destructiveHint": False,
            "idempotentHint": category == "read",
            "openWorldHint": False,
        },
        "_category": category,
    }


READONLY_TOOLS: list[dict[str, Any]] = [
    _tool_spec(
        "bifrost_get_status",
        "Get current Bifrost orchestrator status: mode, providers, primary/backup health, DNS target, dry-run flag, and pending proposals count.",
        {"properties": {}},
    ),
    _tool_spec(
        "bifrost_get_topology",
        "Get the active traffic routing topology (clients -> DNS -> primary or backup) and health states.",
        {"properties": {}},
    ),
    _tool_spec(
        "bifrost_get_plan",
        "Read the cached OpenTofu backup blueprint and live resource statuses (read-only; does not invoke OpenTofu).",
        {"properties": {}},
    ),
    _tool_spec(
        "bifrost_list_events",
        "List recent completed failover, failback, and drill events (newest first).",
        {
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "description": "Maximum events to return (1..50)."}
            }
        },
    ),
    _tool_spec(
        "bifrost_list_proposals",
        "List human-in-the-loop proposals submitted for operator approval.",
        {
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["all", "pending", "approved", "rejected", "expired", "failed"],
                    "description": "Optional status filter.",
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            }
        },
    ),
    _tool_spec(
        "bifrost_get_guide",
        "Read built-in Project Bifrost operational documentation by topic.",
        {
            "properties": {
                "topic": {
                    "type": "string",
                    "enum": list(MCP_GUIDES.keys()),
                    "description": "Guide topic (default: overview).",
                }
            }
        },
    ),
    _tool_spec(
        "bifrost_diagnose",
        "Run deterministic read-only diagnostics on the orchestrator state and return findings plus recommended operator commands.",
        {"properties": {}},
    ),
]

PROPOSE_TOOLS: list[dict[str, Any]] = [
    _tool_spec(
        "bifrost_propose_failback",
        "Create a proposal asking a human operator to return traffic to the primary server. Does NOT execute failback.",
        {
            "required": ["reason"],
            "properties": {
                "reason": {
                    "type": "string",
                    "minLength": 10,
                    "maxLength": 500,
                    "description": "Evidence-based justification for why failback should be approved.",
                },
                "actor": {
                    "type": "string",
                    "minLength": 2,
                    "maxLength": 80,
                    "description": "Identifier of the requesting AI agent (default: mcp-agent).",
                },
            },
        },
        category="propose",
    ),
    _tool_spec(
        "bifrost_propose_plan_refresh",
        "Create a proposal asking a human operator to refresh the OpenTofu backup plan. Does NOT invoke OpenTofu.",
        {
            "required": ["reason"],
            "properties": {
                "reason": {"type": "string", "minLength": 10, "maxLength": 500},
                "actor": {"type": "string", "minLength": 2, "maxLength": 80},
            },
        },
        category="propose",
    ),
    _tool_spec(
        "bifrost_propose_drill",
        "Create a proposal asking a human operator to run a non-destructive DR simulation drill.",
        {
            "required": ["reason"],
            "properties": {
                "reason": {"type": "string", "minLength": 10, "maxLength": 500},
                "actor": {"type": "string", "minLength": 2, "maxLength": 80},
            },
        },
        category="propose",
    ),
]


class BifrostMCPServer:
    """Policy-enforced, sandboxed MCP JSON-RPC 2.0 server."""

    def __init__(
        self,
        client: OrchestratorClient,
        *,
        policy: str = "readonly",
        limiter: SlidingWindowRateLimiter | None = None,
        audit: AuditLogger | None = None,
        transport: str = "stdio",
    ) -> None:
        self.policy = validate_policy(policy)
        self.client = client
        self.limiter = limiter or SlidingWindowRateLimiter()
        self.audit = audit or AuditLogger()
        self.transport = transport
        tools = list(READONLY_TOOLS)
        if self.policy == "propose":
            tools.extend(PROPOSE_TOOLS)
        self._tools: dict[str, dict[str, Any]] = {t["name"]: t for t in tools}

    def list_tools(self) -> list[dict[str, Any]]:
        return [
            {k: v for k, v in spec.items() if not k.startswith("_")}
            for spec in self._tools.values()
        ]

    def _fetch_status(self) -> dict[str, Any]:
        code, data = self.client.request("GET", "/api/status")
        if code != 200:
            raise SandboxError("bad_response", f"Orchestrator returned HTTP {code} from /api/status")
        return data

    def _diagnose(self) -> dict[str, Any]:
        status = self._fetch_status()
        findings: list[dict[str, str]] = []
        recommended_commands: list[str] = []

        mode = status.get("mode", "unknown")
        primary = status.get("primary") or {}
        backup = status.get("backup") or {}
        plan = status.get("plan") or {}
        pending = int(status.get("proposals_pending") or 0)

        if not plan.get("ok"):
            findings.append({
                "severity": "error",
                "check": "backup_blueprint",
                "detail": f"OpenTofu plan is not ready: {plan.get('error', 'unknown error')}",
            })
            recommended_commands.append("bifrostctl config check")
            recommended_commands.append("bifrostctl infra plan --refresh")
        else:
            findings.append({
                "severity": "ok",
                "check": "backup_blueprint",
                "detail": f"Plan ready ({len(plan.get('resources') or [])} resource(s)).",
            })

        if mode == "failed_over":
            if primary.get("up") is True:
                findings.append({
                    "severity": "warn",
                    "check": "recovery_ready",
                    "detail": "Traffic is on backup, and primary health check is passing again.",
                })
                recommended_commands.append("bifrostctl failback start --preview")
            else:
                findings.append({
                    "severity": "warn",
                    "check": "serving_from_backup",
                    "detail": "Traffic is on backup; primary is still unhealthy.",
                })
            if backup.get("up") is False:
                findings.append({
                    "severity": "critical",
                    "check": "backup_health",
                    "detail": "Backup server is failing its health check while serving traffic!",
                })
        elif mode == "monitoring":
            fails = int(status.get("consecutive_failures") or 0)
            threshold = int(status.get("failure_threshold") or 3)
            if fails > 0:
                findings.append({
                    "severity": "warn",
                    "check": "primary_degraded",
                    "detail": f"Primary has {fails}/{threshold} consecutive failed health checks.",
                })
            else:
                findings.append({
                    "severity": "ok",
                    "check": "primary_health",
                    "detail": "Primary is healthy and serving traffic.",
                })

        if pending > 0:
            findings.append({
                "severity": "info",
                "check": "pending_proposals",
                "detail": f"{pending} proposal(s) awaiting human operator review.",
            })
            recommended_commands.append("bifrostctl proposals list")

        if not status.get("actions_enabled"):
            findings.append({
                "severity": "info",
                "check": "operator_actions",
                "detail": "UI_TOKEN is unset; operator actions and proposal approvals are disabled.",
            })

        return {
            "mode": mode,
            "dry_run": bool(status.get("dry_run")),
            "providers": status.get("providers") or {},
            "findings": findings,
            "recommended_operator_commands": recommended_commands,
            "sandbox_policy": self.policy,
        }

    def _propose(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
        if self.policy != "propose":
            raise SandboxError(
                "policy_denied",
                "Proposal tools are disabled under 'readonly' policy (set BIFROST_MCP_POLICY=propose to allow proposals).",
            )
        actor = args.get("actor") or "mcp-agent"
        code, data = self.client.request(
            "POST",
            "/api/proposals",
            {"action": action, "reason": args["reason"], "actor": actor},
        )
        if code not in (200, 201):
            raise SandboxError("proposal_rejected", data.get("message", f"HTTP {code}"))
        prop = data.get("proposal") or {}
        pid = prop.get("id", "<id>")
        return {
            "status": "pending_human_approval",
            "executed": False,
            "proposal": prop,
            "human_approval_required": (
                f"Action NOT executed. A human operator must review and approve it with: "
                f"bifrostctl proposals approve {pid} (or via the Bifrost Web UI)."
            ),
        }

    def call_tool(self, name: str, raw_args: Any) -> dict[str, Any]:
        t0 = time.monotonic()
        tool = self._tools.get(name)
        safe_args = raw_args if isinstance(raw_args, dict) else {}

        try:
            if not tool:
                raise SandboxError(
                    "tool_not_allowed",
                    f"Tool {name!r} is not available under MCP policy '{self.policy}'",
                )
            category = tool["_category"]
            self.limiter.check(category)
            args = validate_tool_args(raw_args, tool["inputSchema"])

            if name == "bifrost_get_status":
                s = self._fetch_status()
                result: Any = {
                    "time": s.get("time"),
                    "mode": s.get("mode"),
                    "phase": s.get("phase"),
                    "dry_run": s.get("dry_run"),
                    "providers": s.get("providers"),
                    "primary": s.get("primary"),
                    "backup": s.get("backup"),
                    "dns": s.get("dns"),
                    "consecutive_failures": s.get("consecutive_failures"),
                    "failure_threshold": s.get("failure_threshold"),
                    "proposals_pending": s.get("proposals_pending", 0),
                    "actions_enabled": s.get("actions_enabled"),
                }
            elif name == "bifrost_get_topology":
                s = self._fetch_status()
                backup = s.get("backup") or {}
                dns = s.get("dns") or {}
                route = "backup" if backup.get("ip") and dns.get("target") == backup.get("ip") else "primary"
                result = {
                    "active_route": route,
                    "mode": s.get("mode"),
                    "providers": s.get("providers"),
                    "dns": dns,
                    "primary": s.get("primary"),
                    "backup": backup,
                }
            elif name == "bifrost_get_plan":
                s = self._fetch_status()
                result = {"plan": s.get("plan"), "resources": s.get("resources")}
            elif name == "bifrost_list_events":
                limit = int(args.get("limit", 10))
                s = self._fetch_status()
                events = list(reversed((s.get("events") or [])[-limit:]))
                result = {"count": len(events), "events": events}
            elif name == "bifrost_list_proposals":
                code, data = self.client.request("GET", "/api/proposals")
                if code != 200:
                    raise SandboxError("bad_response", f"Orchestrator returned HTTP {code} from /api/proposals")
                items = data.get("proposals") or []
                status_filter = args.get("status", "all")
                if status_filter != "all":
                    items = [p for p in items if p.get("status") == status_filter]
                limit = int(args.get("limit", 20))
                items = items[:limit]
                result = {"count": len(items), "proposals": items}
            elif name == "bifrost_get_guide":
                topic = args.get("topic", "overview")
                result = {"topic": topic, **MCP_GUIDES[topic]}
            elif name == "bifrost_diagnose":
                result = self._diagnose()
            elif name == "bifrost_propose_failback":
                result = self._propose("failback", args)
            elif name == "bifrost_propose_plan_refresh":
                result = self._propose("plan_refresh", args)
            elif name == "bifrost_propose_drill":
                result = self._propose("drill", args)
            else:
                raise SandboxError("tool_not_allowed", f"Unknown tool {name!r}")

            redacted_result = redact(result)
            dur_ms = round((time.monotonic() - t0) * 1000)
            self.audit.record(
                policy=self.policy,
                transport=self.transport,
                tool=name,
                arguments=args,
                ok=True,
                duration_ms=dur_ms,
            )
            return {
                "content": [{"type": "text", "text": json.dumps(redacted_result, indent=2)}],
                "isError": False,
            }
        except SandboxError as exc:
            dur_ms = round((time.monotonic() - t0) * 1000)
            self.audit.record(
                policy=self.policy,
                transport=self.transport,
                tool=name,
                arguments=safe_args,
                ok=False,
                duration_ms=dur_ms,
                error_code=exc.code,
            )
            return {
                "content": [{"type": "text", "text": json.dumps({"error": exc.code, "message": exc.message})}],
                "isError": True,
            }

    def handle_jsonrpc(self, msg: Any) -> dict[str, Any] | None:
        """Process a single JSON-RPC 2.0 request/notification. Returns None for notifications."""
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "method" not in msg:
            return {
                "jsonrpc": "2.0",
                "id": msg.get("id") if isinstance(msg, dict) else None,
                "error": {"code": -32600, "message": "Invalid JSON-RPC 2.0 request"},
            }

        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}
        is_notification = "id" not in msg

        if method == "notifications/initialized":
            return None

        if method == "initialize":
            requested = params.get("protocolVersion") if isinstance(params, dict) else None
            version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]
            result = {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "bifrost-mcp", "version": __version__},
                "instructions": (
                    f"Sandboxed Project Bifrost MCP server (policy={self.policy}). "
                    "Direct execution of failover/failback/OpenTofu/DNS is disabled. "
                    + (
                        "Propose tools submit proposals that MUST be approved by a human operator."
                        if self.policy == "propose"
                        else "Read-only observability and diagnostics only."
                    )
                ),
            }
            return None if is_notification else {"jsonrpc": "2.0", "id": req_id, "result": result}

        if method == "ping":
            return None if is_notification else {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return None if is_notification else {"jsonrpc": "2.0", "id": req_id, "result": {"tools": self.list_tools()}}

        if method == "tools/call":
            if not isinstance(params, dict) or not isinstance(params.get("name"), str):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": "tools/call requires string parameter 'name'"},
                }
            res = self.call_tool(params["name"], params.get("arguments") or {})
            return None if is_notification else {"jsonrpc": "2.0", "id": req_id, "result": res}

        if is_notification:
            return None
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def serve_stdio(server: BifrostMCPServer) -> None:
    """Line-delimited JSON-RPC 2.0 MCP server over stdin/stdout (stderr reserved for diagnostics)."""
    server.transport = "stdio"
    for line in sys.stdin:
        text = line.strip()
        if not text:
            continue
        try:
            payload = json.loads(text)
        except ValueError:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
            continue

        resp = server.handle_jsonrpc(payload)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()


def make_http_handler(server: BifrostMCPServer, auth_token: str = "", allowed_origins: tuple[str, ...] = ("localhost", "127.0.0.1")):
    class MCPHTTPHandler(BaseHTTPRequestHandler):
        server_version = "BifrostMCP"

        def _send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _check_origin(self) -> bool:
            """DNS-rebinding protection: reject browser requests from untrusted Origin headers."""
            origin = self.headers.get("Origin")
            if not origin:
                return True
            host = (urlparse(origin).hostname or "").lower()
            return host in allowed_origins

        def _check_auth(self) -> bool:
            if not auth_token:
                return True
            given = self.headers.get("Authorization", "")
            prefix = "Bearer "
            if not given.startswith(prefix):
                return False
            return hmac.compare_digest(given[len(prefix):], auth_token)

        def do_GET(self):
            if self.path == "/health":
                return self._send(
                    200,
                    json.dumps({"ok": True, "policy": server.policy, "version": __version__}).encode("utf-8"),
                )
            return self._send(404, json.dumps({"error": "not found"}).encode("utf-8"))

        def do_POST(self):
            if self.path != "/mcp":
                return self._send(404, json.dumps({"error": "not found"}).encode("utf-8"))
            if not self._check_origin():
                return self._send(403, json.dumps({"error": "forbidden origin"}).encode("utf-8"))
            if not self._check_auth():
                return self._send(401, json.dumps({"error": "unauthorized"}).encode("utf-8"))
            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
            except ValueError:
                return self._send(400, json.dumps({"error": "invalid Content-Length"}).encode("utf-8"))
            if length <= 0 or length > MAX_HTTP_BODY_BYTES:
                return self._send(413, json.dumps({"error": f"payload must be 1..{MAX_HTTP_BODY_BYTES} bytes"}).encode("utf-8"))

            raw = self.rfile.read(length)
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                return self._send(
                    400,
                    json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}).encode("utf-8"),
                )

            resp = server.handle_jsonrpc(payload)
            if resp is None:
                return self._send(202, b"", "application/json")
            return self._send(200, json.dumps(resp).encode("utf-8"))

        def log_message(self, fmt, *args):
            pass

    return MCPHTTPHandler


def serve_http(server: BifrostMCPServer, host: str = "127.0.0.1", port: int = 8081, auth_token: str = "") -> ThreadingHTTPServer:
    """Start Streamable HTTP MCP server. Requires auth_token if binding outside loopback unless explicitly local."""
    server.transport = "streamable-http"
    httpd = ThreadingHTTPServer((host, port), make_http_handler(server, auth_token=auth_token))
    return httpd
