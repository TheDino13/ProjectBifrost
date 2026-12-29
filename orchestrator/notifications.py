"""
Project Bifrost — Lightweight built-in notifications (Slack, Discord, Telegram, Webhook).

Optional complement to Alertmanager: works out of the box even when running the orchestrator
standalone without the full VictoriaMetrics/Alertmanager monitoring stack.
Never raises — notification failures are logged as warnings and never block failover/failback.
"""

from __future__ import annotations

import logging
import os
from typing import Any
from urllib.parse import urlparse

import requests

log = logging.getLogger("bifrost.notify")


def _valid_http_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _format_text(event_type: str, title: str, details: dict[str, Any]) -> str:
    lines = [f"[Bifrost] {title} ({event_type})"]
    for key, val in details.items():
        if val is not None and val != "":
            lines.append(f"- {key}: {val}")
    return "\n".join(lines)


def notify(event_type: str, title: str, details: dict[str, Any] | None = None, timeout: float = 5.0) -> list[str]:
    """Send notifications to all configured channels. Returns list of channels that succeeded."""
    details = details or {}
    text = _format_text(event_type, title, details)
    delivered: list[str] = []

    slack_url = os.environ.get("NOTIFY_SLACK_WEBHOOK", "").strip()
    if slack_url and _valid_http_url(slack_url):
        try:
            r = requests.post(slack_url, json={"text": text}, timeout=timeout)
            if r.ok:
                delivered.append("slack")
            else:
                log.warning("Slack notification failed: HTTP %s", r.status_code)
        except requests.RequestException as exc:
            log.warning("Slack notification failed: %s", exc)

    discord_url = os.environ.get("NOTIFY_DISCORD_WEBHOOK", "").strip()
    if discord_url and _valid_http_url(discord_url):
        try:
            r = requests.post(discord_url, json={"content": text[:2000]}, timeout=timeout)
            if r.ok:
                delivered.append("discord")
            else:
                log.warning("Discord notification failed: HTTP %s", r.status_code)
        except requests.RequestException as exc:
            log.warning("Discord notification failed: %s", exc)

    tg_token = os.environ.get("NOTIFY_TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat = os.environ.get("NOTIFY_TELEGRAM_CHAT_ID", "").strip()
    if tg_token and tg_chat:
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{tg_token}/sendMessage",
                json={"chat_id": tg_chat, "text": text[:4096]},
                timeout=timeout,
            )
            if r.ok:
                delivered.append("telegram")
            else:
                log.warning("Telegram notification failed: HTTP %s", r.status_code)
        except requests.RequestException as exc:
            log.warning("Telegram notification failed: %s", exc)

    webhook_url = os.environ.get("NOTIFY_WEBHOOK_URL", "").strip()
    if webhook_url and _valid_http_url(webhook_url):
        headers = {"Content-Type": "application/json"}
        webhook_token = os.environ.get("NOTIFY_WEBHOOK_TOKEN", "").strip()
        if webhook_token:
            headers["X-Bifrost-Webhook-Token"] = webhook_token
        try:
            r = requests.post(
                webhook_url,
                headers=headers,
                json={"event": event_type, "title": title, "details": details},
                timeout=timeout,
            )
            if r.ok:
                delivered.append("webhook")
            else:
                log.warning("Webhook notification failed: HTTP %s", r.status_code)
        except requests.RequestException as exc:
            log.warning("Webhook notification failed: %s", exc)

    return delivered
