"""
Project Bifrost — Human-in-the-Loop (HITL) Approval Queue for AI Agent Proposals.

An AI agent using bifrost-mcp in `propose` mode can submit a proposal (failback, plan_refresh,
or drill) with a justification. Proposals NEVER execute automatically: a human operator must
explicitly approve or reject them via the Web UI or `bifrostctl proposals approve <id>` using
the human operator token (`UI_TOKEN`).
"""

from __future__ import annotations

import json
import os
import secrets
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

ALLOWED_ACTIONS = ("failback", "plan_refresh", "drill")
MAX_REASON_LEN = 500
MAX_ACTOR_LEN = 100
MAX_STORED_PROPOSALS = 100


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt_obj: datetime) -> str:
    return dt_obj.isoformat(timespec="milliseconds")


def _parse_iso(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None


class ProposalStore:
    """Thread-safe, atomically persisted store for operator-gated action proposals."""

    def __init__(self, path: str | Path | None = None, ttl_sec: int = 900) -> None:
        self.path = Path(path) if path else None
        self.ttl_sec = max(30, int(ttl_sec))
        self._lock = threading.Lock()
        self._items: list[dict] = []
        self._load()

    def _load(self) -> None:
        if not self.path or not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                self._items = [item for item in raw if isinstance(item, dict) and "id" in item][-MAX_STORED_PROPOSALS:]
        except (OSError, ValueError):
            self._items = []

    def _save(self) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".proposals.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self._items[-MAX_STORED_PROPOSALS:], handle, indent=2)
            os.replace(tmp, self.path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def _expire_locked(self) -> bool:
        now = _utc_now()
        changed = False
        for item in self._items:
            if item.get("status") != "pending":
                continue
            exp = _parse_iso(item.get("expires_at", ""))
            if exp and now >= exp:
                item["status"] = "expired"
                item["decided_at"] = _iso(now)
                item["decided_by"] = "system"
                item["decision_note"] = "Proposal expired before operator approval"
                changed = True
        return changed

    def create(self, action: str, reason: str, actor: str = "ai-agent") -> tuple[bool, int, dict]:
        action = str(action or "").strip().lower()
        reason = str(reason or "").strip()
        actor = str(actor or "ai-agent").strip()

        if action not in ALLOWED_ACTIONS:
            return False, 400, {
                "ok": False,
                "message": f"Unsupported action {action!r}. Allowed: {', '.join(ALLOWED_ACTIONS)}",
            }
        if not reason:
            return False, 400, {"ok": False, "message": "A non-empty reason is required for proposals"}
        if len(reason) > MAX_REASON_LEN:
            return False, 400, {"ok": False, "message": f"Reason exceeds {MAX_REASON_LEN} characters"}
        if not actor or len(actor) > MAX_ACTOR_LEN:
            return False, 400, {"ok": False, "message": f"Actor must be 1..{MAX_ACTOR_LEN} characters"}

        with self._lock:
            self._expire_locked()
            existing = next(
                (p for p in self._items if p["status"] == "pending" and p["action"] == action),
                None,
            )
            if existing:
                return False, 409, {
                    "ok": False,
                    "message": f"A pending proposal for '{action}' already exists ({existing['id']})",
                    "proposal": dict(existing),
                }

            now = _utc_now()
            proposal = {
                "id": f"prop-{secrets.token_hex(6)}",
                "action": action,
                "reason": reason,
                "actor": actor,
                "status": "pending",
                "created_at": _iso(now),
                "expires_at": _iso(now + timedelta(seconds=self.ttl_sec)),
                "decided_at": None,
                "decided_by": None,
                "decision_note": "",
                "result_message": "",
            }
            self._items.append(proposal)
            self._items = self._items[-MAX_STORED_PROPOSALS:]
            self._save()
            return True, 201, {"ok": True, "proposal": dict(proposal)}

    def list(self, limit: int = 20, status: str | None = None) -> list[dict]:
        with self._lock:
            if self._expire_locked():
                self._save()
            items = list(reversed(self._items))
            if status:
                items = [p for p in items if p.get("status") == status]
            return [dict(p) for p in items[: max(1, min(limit, MAX_STORED_PROPOSALS))]]

    def pending_count(self) -> int:
        with self._lock:
            if self._expire_locked():
                self._save()
            return sum(1 for p in self._items if p.get("status") == "pending")

    def approve(
        self,
        proposal_id: str,
        executor: Callable[[str], tuple[bool, str]],
        decided_by: str = "operator",
        note: str = "",
    ) -> tuple[bool, int, dict]:
        with self._lock:
            if self._expire_locked():
                self._save()
            proposal = next((p for p in self._items if p["id"] == proposal_id), None)
            if not proposal:
                return False, 404, {"ok": False, "message": f"Proposal {proposal_id!r} not found"}
            if proposal["status"] != "pending":
                return False, 409, {
                    "ok": False,
                    "message": f"Proposal {proposal_id} is already {proposal['status']}",
                    "proposal": dict(proposal),
                }
            action = proposal["action"]

        ok, message = executor(action)

        with self._lock:
            proposal = next((p for p in self._items if p["id"] == proposal_id), None)
            if not proposal:
                return False, 404, {"ok": False, "message": f"Proposal {proposal_id!r} not found"}
            proposal["status"] = "approved" if ok else "failed"
            proposal["decided_at"] = _iso(_utc_now())
            proposal["decided_by"] = decided_by[:MAX_ACTOR_LEN]
            proposal["decision_note"] = str(note or "")[:MAX_REASON_LEN]
            proposal["result_message"] = message
            self._save()
            return ok, (202 if ok else 409), {"ok": ok, "message": message, "proposal": dict(proposal)}

    def reject(self, proposal_id: str, decided_by: str = "operator", note: str = "") -> tuple[bool, int, dict]:
        with self._lock:
            if self._expire_locked():
                self._save()
            proposal = next((p for p in self._items if p["id"] == proposal_id), None)
            if not proposal:
                return False, 404, {"ok": False, "message": f"Proposal {proposal_id!r} not found"}
            if proposal["status"] != "pending":
                return False, 409, {
                    "ok": False,
                    "message": f"Proposal {proposal_id} is already {proposal['status']}",
                    "proposal": dict(proposal),
                }
            proposal["status"] = "rejected"
            proposal["decided_at"] = _iso(_utc_now())
            proposal["decided_by"] = decided_by[:MAX_ACTOR_LEN]
            proposal["decision_note"] = str(note or "")[:MAX_REASON_LEN]
            proposal["result_message"] = "Rejected by operator"
            self._save()
            return True, 200, {"ok": True, "message": "Proposal rejected", "proposal": dict(proposal)}
