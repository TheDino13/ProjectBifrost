#!/usr/bin/env python3
"""CLI entrypoint for `bifrost-mcp` (stdio or Streamable HTTP sandboxed MCP server)."""

from __future__ import annotations

import argparse
import os
import sys

from bifrost_mcp import __version__
from bifrost_mcp.sandbox import (
    AuditLogger,
    OrchestratorClient,
    SandboxError,
    SlidingWindowRateLimiter,
    load_sandbox_config_from_env,
)
from bifrost_mcp.server import BifrostMCPServer, serve_http, serve_stdio


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="bifrost-mcp",
        description="Sandboxed MCP server for Project Bifrost (readonly by default; opt-in human-approved propose mode).",
    )
    p.add_argument("--version", action="version", version=f"bifrost-mcp {__version__}")
    p.add_argument("--transport", choices=("stdio", "http"), default=os.environ.get("BIFROST_MCP_TRANSPORT", "stdio"))
    p.add_argument("--host", default=os.environ.get("BIFROST_MCP_HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(os.environ.get("BIFROST_MCP_PORT", "8081")))
    p.add_argument("--url", help="Bifrost orchestrator API base URL (env: BIFROST_URL)")
    p.add_argument("--policy", choices=("readonly", "propose"), help="Sandbox policy (default: readonly)")
    p.add_argument("--audit-log", help="Optional JSONL audit log path (env: BIFROST_MCP_AUDIT_LOG)")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    env_cfg = load_sandbox_config_from_env()
    policy = args.policy or env_cfg["policy"]
    base_url = args.url or env_cfg["base_url"]
    audit_path = args.audit_log if args.audit_log is not None else env_cfg["audit_log"]

    try:
        client = OrchestratorClient(
            base_url=base_url,
            policy=policy,
            propose_token=env_cfg["propose_token"],
        )
        server = BifrostMCPServer(
            client=client,
            policy=policy,
            limiter=SlidingWindowRateLimiter(
                read_limit=env_cfg["read_rate_limit"],
                propose_limit=env_cfg["propose_rate_limit"],
            ),
            audit=AuditLogger(path=audit_path or None, stderr_enabled=env_cfg["audit_stderr"]),
            transport=args.transport,
        )
    except SandboxError as exc:
        sys.stderr.write(f"[bifrost-mcp] sandbox configuration error ({exc.code}): {exc.message}\n")
        return 2

    if args.transport == "stdio":
        serve_stdio(server)
        return 0

    http_token = os.environ.get("BIFROST_MCP_HTTP_TOKEN", "").strip()
    if args.host not in ("127.0.0.1", "localhost", "::1") and not http_token:
        sys.stderr.write(
            "[bifrost-mcp] refusing to bind non-loopback HTTP address without BIFROST_MCP_HTTP_TOKEN\n"
        )
        return 2

    httpd = serve_http(server, host=args.host, port=args.port, auth_token=http_token)
    sys.stderr.write(
        f"[bifrost-mcp] listening on http://{args.host}:{args.port}/mcp (policy={policy}, target={base_url})\n"
    )
    sys.stderr.flush()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
