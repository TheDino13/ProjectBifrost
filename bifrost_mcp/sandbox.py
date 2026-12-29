"""
Project Bifrost MCP Sandbox — Security Boundaries & Guardrails.

Security invariants enforced here:
  1. Policy fail-closed: only `readonly` (default) or `propose` are accepted. Direct execution
     of failback, OpenTofu apply/destroy, or DNS mutations is physically impossible.
  2. Endpoint allowlist & SSRF guard: the MCP process can ONLY talk to its single configured
     orchestrator base URL and ONLY to explicitly allowlisted read/propose API routes.
     Cloud metadata endpoints and embedded URL credentials are rejected.
  3. Zero shell / filesystem access: no subprocess calls, no .env/tfstate reading.
  4. Strict schema validation: rejects unknown parameters, oversized inputs, and control chars.
  5. Recursive secret redaction: scrubs tokens, keys, passwords, and private keys from every
     response and audit log entry.
  6. Sliding-window rate limiting: separate stricter quota for `propose` tools.
  7. Append-only structured JSONL audit log for every tool invocation.
"""

from __future__ import annotations

import collections
import ipaddress
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

VALID_POLICIES = ("readonly", "propose")

# Strict allowlist of orchestrator routes reachable from the MCP server.
# Notice /api/failback, /api/plan, /api/drill, and /api/proposals/*/approve|reject are NEVER listed.
READONLY_ROUTES = {
    ("GET", "/api/status"),
    ("GET", "/api/health"),
    ("GET", "/api/proposals"),
}
PROPOSE_ROUTES = READONLY_ROUTES | {
    ("POST", "/api/proposals"),
}

BLOCKED_METADATA_HOSTS = {
    "169.254.169.254",
    "169.254.170.2",
    "metadata.google.internal",
    "metadata.goog",
    "fd00:ec2::254",
}

SENSITIVE_KEY_RE = re.compile(
    r"(token|secret|password|passwd|api[_-]?key|consumer[_-]?key|private[_-]?key|authorization|cookie|credential)",
    re.IGNORECASE,
)

SECRET_VALUE_PATTERNS = (
    re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9]{16,}\b"),
    re.compile(r"\$1\$[0-9a-f]{40}\b", re.IGNORECASE),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"([a-z][a-z0-9+.-]*://)([^/\s:@]+):([^/\s@]+)@", re.IGNORECASE),
)

CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class SandboxError(Exception):
    """Raised when a sandbox rule or guardrail blocks an operation."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def validate_policy(policy: str) -> str:
    normalized = (policy or "readonly").strip().lower()
    if normalized not in VALID_POLICIES:
        raise SandboxError(
            "invalid_policy",
            f"Unsupported BIFROST_MCP_POLICY {policy!r}. Allowed: {', '.join(VALID_POLICIES)}",
        )
    return normalized


def validate_base_url(url: str) -> str:
    """Validate orchestrator base URL and block SSRF targets (metadata IPs, bad schemes, creds)."""
    parsed = urlparse((url or "").strip())
    if parsed.scheme not in ("http", "https"):
        raise SandboxError("invalid_url", f"BIFROST_URL must use http or https (got {parsed.scheme!r})")
    if not parsed.hostname:
        raise SandboxError("invalid_url", "BIFROST_URL must include a hostname")
    if parsed.username or parsed.password:
        raise SandboxError("invalid_url", "BIFROST_URL must not contain embedded credentials")
    if parsed.query or parsed.fragment or parsed.path not in ("", "/"):
        raise SandboxError("invalid_url", "BIFROST_URL must be an origin without path, query, or fragment")

    host = parsed.hostname.lower().strip("[]")
    if host in BLOCKED_METADATA_HOSTS:
        raise SandboxError("ssrf_blocked", f"Refusing cloud metadata host {host!r}")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
            raise SandboxError("ssrf_blocked", f"Refusing disallowed IP target {host!r}")
    except ValueError:
        pass  # hostname (e.g. "orchestrator" or "localhost")

    port = f":{parsed.port}" if parsed.port else ""
    host_fmt = f"[{host}]" if ":" in host else host
    return f"{parsed.scheme}://{host_fmt}{port}"


def redact_string(value: str) -> str:
    result = value
    for pat in SECRET_VALUE_PATTERNS:
        if pat.pattern.startswith("(Bearer"):
            result = pat.sub(r"\1[REDACTED]", result)
        elif "://" in pat.pattern:
            result = pat.sub(r"\1[REDACTED]:[REDACTED]@", result)
        else:
            result = pat.sub("[REDACTED]", result)
    return result


def redact(data: Any) -> Any:
    """Recursively redact secret keys and secret patterns from any JSON-like structure."""
    if isinstance(data, dict):
        cleaned = {}
        for k, v in data.items():
            key_str = str(k)
            if SENSITIVE_KEY_RE.search(key_str):
                cleaned[key_str] = "[REDACTED]"
            else:
                cleaned[key_str] = redact(v)
        return cleaned
    if isinstance(data, list):
        return [redact(item) for item in data]
    if isinstance(data, str):
        return redact_string(data)
    return data


def sanitize_text(value: str, field_name: str, min_len: int = 1, max_len: int = 500) -> str:
    if not isinstance(value, str):
        raise SandboxError("invalid_args", f"Field {field_name!r} must be a string")
    if CONTROL_CHARS_RE.search(value):
        raise SandboxError("invalid_args", f"Field {field_name!r} contains disallowed control characters")
    trimmed = value.strip()
    if len(trimmed) < min_len or len(trimmed) > max_len:
        raise SandboxError("invalid_args", f"Field {field_name!r} length must be between {min_len} and {max_len}")
    return trimmed


def validate_tool_args(args: Any, schema: dict[str, Any]) -> dict[str, Any]:
    """Strict JSON-schema subset validator (additionalProperties=False enforced)."""
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise SandboxError("invalid_args", "Tool arguments must be a JSON object")

    props: dict[str, dict[str, Any]] = schema.get("properties") or {}
    required: list[str] = schema.get("required") or []

    extra = set(args.keys()) - set(props.keys())
    if extra:
        raise SandboxError("invalid_args", f"Unexpected argument(s): {', '.join(sorted(extra))}")

    for req in required:
        if req not in args or args[req] is None:
            raise SandboxError("invalid_args", f"Missing required argument: {req!r}")

    cleaned: dict[str, Any] = {}
    for key, val in args.items():
        if val is None:
            continue
        spec = props[key]
        expected = spec.get("type")
        if expected == "string":
            min_len = int(spec.get("minLength", 0))
            max_len = int(spec.get("maxLength", 500))
            text = sanitize_text(val, key, min_len=min_len, max_len=max_len)
            if "enum" in spec and text not in spec["enum"]:
                raise SandboxError("invalid_args", f"Argument {key!r} must be one of: {', '.join(spec['enum'])}")
            cleaned[key] = text
        elif expected == "integer":
            if isinstance(val, bool) or not isinstance(val, int):
                raise SandboxError("invalid_args", f"Argument {key!r} must be an integer")
            if "minimum" in spec and val < spec["minimum"]:
                raise SandboxError("invalid_args", f"Argument {key!r} must be >= {spec['minimum']}")
            if "maximum" in spec and val > spec["maximum"]:
                raise SandboxError("invalid_args", f"Argument {key!r} must be <= {spec['maximum']}")
            cleaned[key] = val
        elif expected == "boolean":
            if not isinstance(val, bool):
                raise SandboxError("invalid_args", f"Argument {key!r} must be a boolean")
            cleaned[key] = val
        else:
            raise SandboxError("invalid_args", f"Unsupported schema type for {key!r}")
    return cleaned


class SlidingWindowRateLimiter:
    """Thread-safe sliding window rate limiter with separate quotas for read vs propose calls."""

    def __init__(self, read_limit: int = 60, propose_limit: int = 5, window_sec: float = 60.0) -> None:
        self.read_limit = max(1, int(read_limit))
        self.propose_limit = max(1, int(propose_limit))
        self.window_sec = max(1.0, float(window_sec))
        self._lock = threading.Lock()
        self._buckets: dict[str, collections.deque[float]] = {
            "read": collections.deque(),
            "propose": collections.deque(),
        }

    def check(self, category: str) -> None:
        bucket_name = "propose" if category == "propose" else "read"
        limit = self.propose_limit if bucket_name == "propose" else self.read_limit
        now = time.monotonic()
        with self._lock:
            q = self._buckets[bucket_name]
            while q and now - q[0] >= self.window_sec:
                q.popleft()
            if len(q) >= limit:
                raise SandboxError(
                    "rate_limited",
                    f"Rate limit exceeded for {bucket_name} tools ({limit} calls per {int(self.window_sec)}s)",
                )
            q.append(now)


class AuditLogger:
    """Append-only structured JSONL audit log with automatic secret redaction."""

    def __init__(self, path: str | Path | None = None, stderr_enabled: bool = False) -> None:
        self.path = Path(path) if path else None
        self.stderr_enabled = stderr_enabled
        self._lock = threading.Lock()

    def record(
        self,
        *,
        policy: str,
        transport: str,
        tool: str,
        arguments: dict[str, Any],
        ok: bool,
        duration_ms: int,
        error_code: str = "",
    ) -> None:
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "policy": policy,
            "transport": transport,
            "tool": tool,
            "arguments": redact(arguments),
            "ok": ok,
            "error_code": error_code,
            "duration_ms": duration_ms,
        }
        line = json.dumps(entry, separators=(",", ":"))
        with self._lock:
            if self.path:
                try:
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    with open(self.path, "a", encoding="utf-8") as handle:
                        handle.write(line + "\n")
                except OSError as exc:
                    sys.stderr.write(f"[bifrost-mcp] audit log write failed: {exc}\n")
            if self.stderr_enabled:
                sys.stderr.write(line + "\n")
                sys.stderr.flush()


class OrchestratorClient:
    """Sandboxed HTTP client that ONLY calls allowlisted orchestrator endpoints."""

    def __init__(
        self,
        base_url: str,
        policy: str = "readonly",
        propose_token: str = "",
        timeout: float = 5.0,
    ) -> None:
        self.policy = validate_policy(policy)
        self.base_url = validate_base_url(base_url)
        self._propose_token = propose_token.strip()
        self.timeout = max(1.0, min(float(timeout), 30.0))
        self._allowed = PROPOSE_ROUTES if self.policy == "propose" else READONLY_ROUTES

    def request(self, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        method_up = method.upper()
        if (method_up, path) not in self._allowed:
            raise SandboxError(
                "route_forbidden",
                f"Route {method_up} {path} is forbidden under MCP policy '{self.policy}'",
            )

        headers: dict[str, str] = {"Accept": "application/json", "User-Agent": "bifrost-mcp/2.0"}
        data_bytes: bytes | None = None
        if body is not None:
            data_bytes = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if method_up == "POST" and self._propose_token:
            headers["X-Bifrost-Token"] = self._propose_token

        req = urllib.request.Request(self.base_url + path, method=method_up, headers=headers, data=data_bytes)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read(262_144)  # 256 KiB cap
                parsed = json.loads(raw.decode("utf-8")) if raw else {}
                return resp.status, redact(parsed if isinstance(parsed, dict) else {"data": parsed})
        except urllib.error.HTTPError as exc:
            raw = exc.read(65_536)
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except ValueError:
                parsed = {"message": raw.decode(errors="replace")[:300]}
            return exc.code, redact(parsed if isinstance(parsed, dict) else {"data": parsed})
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise SandboxError(
                "orchestrator_unreachable",
                f"Cannot reach Bifrost orchestrator at {self.base_url}: {getattr(exc, 'reason', exc)}",
            )


def load_sandbox_config_from_env() -> dict[str, Any]:
    return {
        "base_url": os.environ.get("BIFROST_URL", "http://127.0.0.1:8080"),
        "policy": os.environ.get("BIFROST_MCP_POLICY", "readonly"),
        "propose_token": os.environ.get("BIFROST_MCP_PROPOSE_TOKEN") or os.environ.get("MCP_PROPOSE_TOKEN", ""),
        "read_rate_limit": int(os.environ.get("BIFROST_MCP_READ_RPM", "60")),
        "propose_rate_limit": int(os.environ.get("BIFROST_MCP_PROPOSE_RPM", "5")),
        "audit_log": os.environ.get("BIFROST_MCP_AUDIT_LOG", ""),
        "audit_stderr": os.environ.get("BIFROST_MCP_AUDIT_STDERR", "").strip().lower() in ("1", "true", "yes"),
    }
