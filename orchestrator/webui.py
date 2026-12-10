"""
Project Bifrost — operator web interface.
A small HTTP server (standard library only) that runs next to the orchestrator:
  GET  /               the dashboard page (ui/index.html)
  GET  /api/status     current state as JSON
  GET  /api/health     liveness of the orchestrator itself
  POST /api/failback   start the return to the primary (header X-Bifrost-Token required)
  POST /api/plan       run tofu plan again and refresh the blueprint (read-only for the infrastructure)
"""

import hmac
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

UI_FILE = Path(__file__).resolve().parent / "ui" / "index.html"


def make_handler(get_snapshot, request_failback, token: str, refresh_plan=None):
    class Handler(BaseHTTPRequestHandler):
        server_version = "Bifrost"

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, data: dict) -> None:
            self._send(code, json.dumps(data).encode(), "application/json")

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                self._send(200, UI_FILE.read_bytes(), "text/html; charset=utf-8")
            elif self.path == "/api/status":
                self._json(200, get_snapshot())
            elif self.path == "/api/health":
                self._json(200, {"ok": True})
            else:
                self._json(404, {"error": "not found"})

        def do_POST(self):
            if self.path == "/api/plan":
                if refresh_plan is None:
                    return self._json(404, {"error": "not found"})
                ok, message = refresh_plan()
                return self._json(202 if ok else 409, {"ok": ok, "message": message})
            if self.path != "/api/failback":
                return self._json(404, {"error": "not found"})
            given = self.headers.get("X-Bifrost-Token", "")
            if not token:
                return self._json(403, {"ok": False, "message": "Operator actions are disabled (UI_TOKEN is not set)"})
            if not hmac.compare_digest(given, token):
                return self._json(401, {"ok": False, "message": "Wrong operator token"})
            ok, message = request_failback()
            self._json(202 if ok else 409, {"ok": ok, "message": message})

        def log_message(self, fmt, *args):      # keep the orchestrator log clean
            pass

    return Handler


def start_ui(host: str, port: int, get_snapshot, request_failback, token: str, refresh_plan=None) -> ThreadingHTTPServer:
    """Starts the web interface in a daemon thread and returns the server."""
    server = ThreadingHTTPServer((host, port), make_handler(get_snapshot, request_failback, token, refresh_plan))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
