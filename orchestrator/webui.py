"""
Project Bifrost — operator web interface & HTTP API.
A small HTTP server (standard library only) that runs next to the orchestrator:
  GET  /                            the dashboard page (ui/index.html)
  GET  /api/status                  current state as JSON
  GET  /api/health                  liveness of the orchestrator itself
  GET  /api/proposals               list AI-agent / operator proposals (read-only)
  POST /api/failback                start return to primary (X-Bifrost-Token == UI_TOKEN required)
  POST /api/plan                    refresh tofu plan (X-Bifrost-Token == UI_TOKEN required)
  POST /api/drill                   run non-destructive DR drill (X-Bifrost-Token == UI_TOKEN required)
  POST /api/proposals               submit a proposal (X-Bifrost-Token == MCP_PROPOSE_TOKEN or UI_TOKEN)
  POST /api/proposals/<id>/approve  approve & execute proposal (UI_TOKEN ONLY; MCP token rejected)
  POST /api/proposals/<id>/reject   reject proposal (UI_TOKEN ONLY; MCP token rejected)
"""

from __future__ import annotations

import hmac
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

UI_FILE = Path(__file__).resolve().parent / "ui" / "index.html"
MAX_BODY_BYTES = 8192
PROPOSAL_ACTION_RE = re.compile(r"^/api/proposals/(prop-[0-9a-f]{12})/(approve|reject)$")


def make_handler(
    get_snapshot,
    request_failback,
    token: str,
    refresh_plan=None,
    request_drill=None,
    proposal_handlers: dict | None = None,
    propose_token: str = "",
):
    class Handler(BaseHTTPRequestHandler):
        server_version = "Bifrost"

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src 'self' data:; connect-src 'self'",
            )
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, data: dict) -> None:
            self._send(code, json.dumps(data).encode("utf-8"), "application/json")

        def _read_json_body(self) -> tuple[bool, dict]:
            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
            except ValueError:
                return False, {"ok": False, "message": "Invalid Content-Length header"}
            if length < 0 or length > MAX_BODY_BYTES:
                return False, {"ok": False, "message": f"Request body too large (max {MAX_BODY_BYTES} bytes)"}
            if length == 0:
                return True, {}
            raw = self.rfile.read(length)
            try:
                parsed = json.loads(raw.decode("utf-8"))
                if not isinstance(parsed, dict):
                    return False, {"ok": False, "message": "JSON body must be an object"}
                return True, parsed
            except (UnicodeDecodeError, ValueError):
                return False, {"ok": False, "message": "Invalid JSON body"}

        def _require_operator_token(self) -> bool:
            """Strict human operator authentication (UI_TOKEN only; never accepts MCP_PROPOSE_TOKEN)."""
            given = self.headers.get("X-Bifrost-Token", "")
            if not token:
                self._json(403, {"ok": False, "message": "Operator actions are disabled (UI_TOKEN is not set)"})
                return False
            if not hmac.compare_digest(given, token):
                self._json(401, {"ok": False, "message": "Wrong operator token"})
                return False
            return True

        def _require_propose_token(self) -> bool:
            """Scoped authentication for submitting proposals (MCP_PROPOSE_TOKEN or UI_TOKEN)."""
            given = self.headers.get("X-Bifrost-Token", "")
            allowed = [t for t in (propose_token, token) if t]
            if not allowed:
                self._json(403, {"ok": False, "message": "Proposals are disabled (neither MCP_PROPOSE_TOKEN nor UI_TOKEN is set)"})
                return False
            if not any(hmac.compare_digest(given, expected) for expected in allowed):
                self._json(401, {"ok": False, "message": "Wrong proposal token"})
                return False
            return True

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                self._send(200, UI_FILE.read_bytes(), "text/html; charset=utf-8")
            elif path == "/api/status":
                self._json(200, get_snapshot())
            elif path == "/api/health":
                self._json(200, {"ok": True})
            elif path == "/api/proposals":
                if not proposal_handlers or "list" not in proposal_handlers:
                    return self._json(200, {"proposals": []})
                self._json(200, {"proposals": proposal_handlers["list"]()})
            else:
                self._json(404, {"error": "not found"})

        def do_POST(self):
            path = self.path.split("?", 1)[0]

            if path == "/api/plan":
                if refresh_plan is None:
                    return self._json(404, {"error": "not found"})
                if not self._require_operator_token():
                    return
                ok, message = refresh_plan()
                return self._json(202 if ok else 409, {"ok": ok, "message": message})

            if path == "/api/drill":
                if request_drill is None:
                    return self._json(404, {"error": "not found"})
                if not self._require_operator_token():
                    return
                ok, message = request_drill()
                return self._json(202 if ok else 409, {"ok": ok, "message": message})

            if path == "/api/failback":
                if not self._require_operator_token():
                    return
                ok, message = request_failback()
                return self._json(202 if ok else 409, {"ok": ok, "message": message})

            if path == "/api/proposals":
                if not proposal_handlers or "create" not in proposal_handlers:
                    return self._json(404, {"error": "not found"})
                if not self._require_propose_token():
                    return
                ok_body, body = self._read_json_body()
                if not ok_body:
                    return self._json(400, body)
                _, code, payload = proposal_handlers["create"](
                    body.get("action", ""),
                    body.get("reason", ""),
                    body.get("actor", "ai-agent"),
                )
                return self._json(code, payload)

            match = PROPOSAL_ACTION_RE.match(path)
            if match:
                if not proposal_handlers:
                    return self._json(404, {"error": "not found"})
                # CRITICAL: Approving or rejecting proposals strictly requires human UI_TOKEN.
                if not self._require_operator_token():
                    return
                ok_body, body = self._read_json_body()
                if not ok_body:
                    return self._json(400, body)
                prop_id, verb = match.group(1), match.group(2)
                fn = proposal_handlers.get(verb)
                if not fn:
                    return self._json(404, {"error": "not found"})
                _, code, payload = fn(prop_id, body.get("note", ""))
                return self._json(code, payload)

            return self._json(404, {"error": "not found"})

        def log_message(self, fmt, *args):      # keep the orchestrator log clean
            pass

    return Handler


def start_ui(
    host: str,
    port: int,
    get_snapshot,
    request_failback,
    token: str,
    refresh_plan=None,
    request_drill=None,
    proposal_handlers: dict | None = None,
    propose_token: str = "",
) -> ThreadingHTTPServer:
    """Starts the web interface in a daemon thread and returns the server."""
    server = ThreadingHTTPServer(
        (host, port),
        make_handler(
            get_snapshot,
            request_failback,
            token,
            refresh_plan=refresh_plan,
            request_drill=request_drill,
            proposal_handlers=proposal_handlers,
            propose_token=propose_token,
        ),
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
