# Sandboxed MCP server for AI agents

Project Bifrost includes a zero-dependency [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) server (`bifrost_mcp/`) that lets AI assistants inspect failover health, diagnose incidents, and optionally submit **human-gated** action proposals—without ever gaining access to cloud credentials, OpenTofu, DNS keys, or direct execution privileges.

## Security architecture and threat model

AI agents connected to operations tooling face prompt injection, confused-deputy actions, credential leaks, and denial-of-service risks. `bifrost_mcp` enforces defense in depth across process, protocol, and container boundaries:

| Threat | Mitigation in `bifrost_mcp` |
|---|---|
| **Unauthorized failover, failback, or VM teardown** | Direct mutation routes (`/api/failback`, `/api/plan`, `/api/drill`, `/api/proposals/*/approve`, `/api/proposals/*/reject`) are absent from the client route allowlist and unreachable in code. |
| **Privilege escalation via proposal approval** | Separate tokens: the MCP server can hold only `MCP_PROPOSE_TOKEN` (valid only for `POST /api/proposals`). Approving or rejecting proposals strictly requires `UI_TOKEN`; `MCP_PROPOSE_TOKEN` returns HTTP `401`. |
| **Cloud credential or state exfiltration** | Zero-secret container boundary: `Dockerfile.mcp` and the Compose `mcp` service never receive `.env`, cloud keys, `UI_TOKEN`, `./tofu`, or `./data`. No `subprocess` or shell calls exist in `bifrost_mcp/`. |
| **SSRF and cloud metadata theft** | `validate_base_url()` enforces `http`/`https` origins without path/query/credentials and blocks `169.254.169.254`, `169.254.170.2`, `metadata.google.internal`, `metadata.goog`, `fd00:ec2::254`, link-local, multicast, and unspecified IPs. |
| **Secret leakage in responses or logs** | Recursive secret redaction (`redact()`) scrubs sensitive JSON keys and token/key value patterns from every tool response and every JSONL audit log entry. |
| **Prompt-injected parameter abuse** | Strict JSON Schema validation (`additionalProperties: false`) rejects unknown fields, control characters (`[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]`), out-of-range integers, and oversized strings. |
| **Tool or proposal flooding** | Thread-safe sliding-window rate limiter enforces separate per-minute budgets for read calls (`60/min`) and propose calls (`5/min`). The orchestrator also deduplicates pending proposals per action (`409`). |
| **DNS rebinding against local HTTP server** | Streamable HTTP validates the `Origin` header (allowing only `localhost` and `127.0.0.1` when present), caps request bodies at `65,536` bytes (`413`), and refuses non-loopback binds without `BIFROST_MCP_HTTP_TOKEN`. |
| **Supply-chain / container breakout** | `bifrost_mcp/` uses Python standard library only (zero pip packages) and runs as non-root UID/GID `65532` with `read_only: true`, `cap_drop: [ALL]`, and `no-new-privileges: true`. |

## Sandbox policies: `readonly` vs `propose`

The policy is controlled by `BIFROST_MCP_POLICY` (or `--policy`). Unknown values fail closed with `SandboxError("invalid_policy")`.

| Capability | `readonly` (default) | `propose` (opt-in) |
|---|---|---|
| Exposed MCP tools | 7 read-only tools | 7 read-only + 3 propose tools (10 total) |
| Allowlisted orchestrator routes | `GET /api/status`, `GET /api/health`, `GET /api/proposals` | Read-only routes + `POST /api/proposals` |
| Token shared with MCP process | None required | `MCP_PROPOSE_TOKEN` only (never `UI_TOKEN`) |
| Can execute failback, plan refresh, or drill? | **No** | **No** (creates pending proposals only; `executed: false`) |
| Can approve or reject proposals? | **No** | **No** (human operator with `UI_TOKEN` required) |

## Human-in-the-loop (HITL) approval flow

When `BIFROST_MCP_POLICY=propose` is enabled:

1. An AI agent calls one of the three propose tools (for example, `bifrost_propose_failback`) with an evidence-based `reason` (10–500 characters) and optional `actor` name.
2. `bifrost_mcp` sends `POST /api/proposals` to the orchestrator using `X-Bifrost-Token: <MCP_PROPOSE_TOKEN>`.
3. The orchestrator validates the request, checks that no pending proposal for the same action already exists, writes the proposal atomically to `PROPOSALS_FILE` (`proposals.json`), and emits a `PROPOSAL_CREATED` notification (if Slack/Discord/Telegram/Webhook notifications are configured).
4. `bifrost_mcp` returns `{"status": "pending_human_approval", "executed": false, "proposal": {...}}` to the agent. Nothing in your cloud or DNS changes.
5. A human operator inspects the pending proposal in the Web UI (**Agent Proposals** panel) or via CLI:

   ```bash
   bifrostctl proposals list --status pending
   ```

6. The human operator approves or rejects it using `UI_TOKEN`:

   ```bash
   # Approve and trigger the action:
   bifrostctl proposals approve prop-a1b2c3d4e5f6 --note "Verified primary metrics in Grafana"

   # Or reject:
   bifrostctl proposals reject prop-a1b2c3d4e5f6 --note "Primary error rate still elevated"
   ```

Proposals that are not reviewed within `PROPOSAL_TTL_SEC` (default `900` seconds / 15 minutes) expire automatically.

## MCP tool reference

The server implements MCP JSON-RPC 2.0 protocol versions `2025-03-26` and `2024-11-05` (`initialize`, `ping`, `notifications/initialized`, `tools/list`, `tools/call`).

### Read-only tools (always available)

All seven read-only tools are marked `readOnlyHint: true`, `destructiveHint: false`, `idempotentHint: true`, `openWorldHint: false`.

| Tool | Arguments | Description |
|---|---|---|
| `bifrost_get_status` | *(none)* | Returns orchestrator `mode`, `phase`, `dry_run`, active `providers`, `primary`/`backup` health, `dns` target, failure counters, `proposals_pending`, and `actions_enabled`. |
| `bifrost_get_topology` | *(none)* | Returns active traffic route (`primary` or `backup`), provider labels, DNS target, and primary/backup health. |
| `bifrost_get_plan` | *(none)* | Reads the cached OpenTofu backup blueprint and per-resource status. Does not invoke `tofu`. |
| `bifrost_list_events` | `limit` (int, `1..50`, default `10`) | Lists recent `FAILOVER_COMPLETED`, `FAILBACK_COMPLETED`, and `DRILL_COMPLETED` events, newest first. |
| `bifrost_list_proposals` | `status` (`all`\|`pending`\|`approved`\|`rejected`\|`expired`\|`failed`), `limit` (`1..50`, default `20`) | Lists human-in-the-loop proposals submitted for operator review. |
| `bifrost_get_guide` | `topic` (`overview`\|`failover`\|`failback`\|`providers`\|`mcp`\|`kubernetes`\|`alerts`) | Returns built-in operational documentation for the chosen topic. |
| `bifrost_diagnose` | *(none)* | Runs deterministic read-only checks on orchestrator state (plan health, recovery readiness, backup health, pending proposals) and returns structured findings plus recommended `bifrostctl` commands. |

### Propose tools (available only when `BIFROST_MCP_POLICY=propose`)

All three propose tools are marked `readOnlyHint: false`, `destructiveHint: false`, `openWorldHint: false`. Each requires `reason` (string, `10..500` chars) and accepts optional `actor` (string, `2..80` chars, default `mcp-agent`).

| Tool | Proposed action | Description |
|---|---|---|
| `bifrost_propose_failback` | `failback` | Requests human approval to switch DNS back to the primary and destroy the backup server. Does not execute failback. |
| `bifrost_propose_plan_refresh` | `plan_refresh` | Requests human approval to re-run `tofu plan` and refresh the backup blueprint. Does not invoke OpenTofu. |
| `bifrost_propose_drill` | `drill` | Requests human approval to run a non-destructive disaster recovery simulation drill. |

## Client setup (`stdio` transport)

Use `stdio` when running an MCP client locally alongside an SSH tunnel or local Bifrost control node. `bifrost_mcp` requires Python 3.11+ and no third-party packages.

### Claude Desktop, Cursor, or Antigravity

Add an entry to your client's MCP configuration file (`claude_desktop_config.json`, `.cursor/mcp.json`, or Antigravity MCP settings):

```json
{
  "mcpServers": {
    "bifrost": {
      "command": "python",
      "args": [
        "-m",
        "bifrost_mcp",
        "--transport",
        "stdio",
        "--url",
        "http://127.0.0.1:8080",
        "--policy",
        "readonly"
      ],
      "env": {
        "PYTHONPATH": "/path/to/ProjectBifrost/bifrost",
        "BIFROST_MCP_AUDIT_LOG": "/path/to/mcp_audit.jsonl"
      }
    }
  }
}
```

If you installed Project Bifrost into a virtual environment (`pip install -e .`), you can set `"command": "bifrost-mcp"` and omit `PYTHONPATH` and `"-m", "bifrost_mcp"`.

To enable human-gated proposals in `stdio` mode, change `--policy` to `"propose"` and set `"BIFROST_MCP_PROPOSE_TOKEN"` in `env` to match `MCP_PROPOSE_TOKEN` on the orchestrator. Never pass `UI_TOKEN`.

## Hardened Docker deployment (`streamable-http`)

Docker Compose includes an optional `mcp` profile built from `Dockerfile.mcp`:

1. Set a strong Bearer token in `.env` (and optionally `BIFROST_MCP_POLICY=propose` plus a distinct `MCP_PROPOSE_TOKEN`):

   ```dotenv
   BIFROST_MCP_POLICY=readonly
   BIFROST_MCP_HTTP_TOKEN=replace-with-a-random-32-byte-secret
   MCP_HOST_PORT=8081
   # Only needed for propose mode (must differ from UI_TOKEN):
   # MCP_PROPOSE_TOKEN=replace-with-a-separate-propose-secret
   ```

2. Start the control node with the `mcp` profile enabled:

   ```bash
   docker compose --profile mcp up -d --build
   ```

3. Verify the container runs isolated and answers health and JSON-RPC checks:

   ```bash
   # Health check (no auth required):
   curl -s http://127.0.0.1:8081/health

   # List tools via Streamable HTTP:
   curl -s -X POST http://127.0.0.1:8081/mcp \
     -H "Authorization: Bearer $BIFROST_MCP_HTTP_TOKEN" \
     -H "Content-Type: application/json" \
     -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
   ```

The Compose `mcp` service enforces:

- `USER 65532:65532` (non-root)
- `read_only: true` root filesystem with a `16 MiB` `noexec,nosuid` `/tmp` tmpfs
- `cap_drop: [ALL]` and `security_opt: ["no-new-privileges:true"]`
- Port binding restricted to `127.0.0.1:8081`
- Zero volume mounts and zero `env_file: .env` attachment

## Rate limits, audit logging, and secret redaction

### Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `BIFROST_URL` | `http://127.0.0.1:8080` | Orchestrator API base origin (no path, query, or embedded credentials). |
| `BIFROST_MCP_POLICY` | `readonly` | `readonly` or `propose`. Fails closed on any other value. |
| `BIFROST_MCP_TRANSPORT` | `stdio` (`http` in Docker) | `stdio` or `http` (Streamable HTTP). |
| `BIFROST_MCP_HOST` | `127.0.0.1` (`0.0.0.0` in Docker) | HTTP bind address. Non-loopback binds fail unless `BIFROST_MCP_HTTP_TOKEN` is set. |
| `BIFROST_MCP_PORT` | `8081` | Streamable HTTP listening port. |
| `BIFROST_MCP_HTTP_TOKEN` | *(empty)* | Bearer token required on `POST /mcp` when using Streamable HTTP. |
| `BIFROST_MCP_PROPOSE_TOKEN` | *(falls back to `MCP_PROPOSE_TOKEN`)* | Scoped token sent to `POST /api/proposals` in `propose` mode. |
| `BIFROST_MCP_READ_RPM` | `60` | Maximum read tool calls per 60-second sliding window. |
| `BIFROST_MCP_PROPOSE_RPM` | `5` | Maximum propose tool calls per 60-second sliding window. |
| `BIFROST_MCP_AUDIT_LOG` | *(empty)* | File path for append-only JSONL audit records. |
| `BIFROST_MCP_AUDIT_STDERR` | `false` (`1` in Docker) | Mirror JSONL audit records to `stderr` for container log collectors. |

### JSONL audit log format

Every tool invocation (whether allowed or blocked by the sandbox) emits one JSON line:

```json
{"timestamp":"2026-12-29T15:10:02.114+00:00","policy":"propose","transport":"streamable-http","tool":"bifrost_propose_failback","arguments":{"reason":"Primary has passed 5 consecutive health checks."},"ok":true,"error_code":"","duration_ms":14}
```

### Recursive secret redaction

Before returning tool results or writing audit log lines, `bifrost_mcp.sandbox.redact()` recursively replaces:

- Values of any object key matching `token`, `secret`, `password`, `passwd`, `api_key`, `consumer_key`, `private_key`, `authorization`, `cookie`, or `credential` (case-insensitive) with `"[REDACTED]"`.
- String patterns matching `Bearer <token>`, AWS access keys (`AKIA...`), GitHub tokens (`gh[pousr]_...`), `sk-...` keys, OVH SHA-1 signatures (`$1$...`), PEM private key blocks, and URLs containing embedded `user:pass@` credentials.
