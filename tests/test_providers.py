"""Unit tests for pluggable DNS providers, built-in notifications, and multi-cloud OpenTofu resource helpers."""

from __future__ import annotations

import datetime as dt
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestrator"))
import dns_providers  # noqa: E402
import failover as fo  # noqa: E402
import notifications  # noqa: E402


def _resp(status_code: int = 200, json_data=None, text: str = ""):
    ok = 200 <= status_code < 300

    def _json():
        if isinstance(json_data, Exception):
            raise json_data
        return json_data

    return SimpleNamespace(status_code=status_code, ok=ok, text=text, json=_json)


# ── DNS providers ─────────────────────────────────────────────────────────────


def test_dns_cloudflare_success_and_errors(monkeypatch):
    captured = {}

    def fake_put(url, headers=None, json=None, timeout=None):
        captured.update({"url": url, "headers": headers, "json": json, "timeout": timeout})
        return _resp(200, {"success": True})

    monkeypatch.setattr(dns_providers.requests, "put", fake_put)
    cfg = {
        "DNS_PROVIDER": "cloudflare",
        "DNS_DOMAIN": "app.example.com",
        "CF_API_TOKEN": "cf-tok",
        "CF_ZONE_ID": "zone-1",
        "CF_RECORD_ID": "rec-1",
    }
    ok, msg = dns_providers.update_dns_record("198.51.100.42", ttl=60, cfg=cfg)
    assert ok is True and "198.51.100.42" in msg
    assert captured["url"] == "https://api.cloudflare.com/client/v4/zones/zone-1/dns_records/rec-1"
    assert captured["headers"]["Authorization"] == "Bearer cf-tok"
    assert captured["json"] == {
        "type": "A",
        "name": "app.example.com",
        "content": "198.51.100.42",
        "ttl": 60,
        "proxied": False,
    }

    # Missing config -> fails without calling network
    ok, msg = dns_providers.update_dns_record("198.51.100.42", cfg={"DNS_PROVIDER": "cloudflare", "CF_API_TOKEN": ""})
    assert ok is False and "Missing Cloudflare configuration" in msg

    # Cloudflare API error
    monkeypatch.setattr(
        dns_providers.requests, "put", lambda *a, **kw: _resp(400, {"success": False, "errors": [{"code": 1001}]})
    )
    ok, msg = dns_providers.update_dns_record("198.51.100.42", cfg=cfg)
    assert ok is False and "Cloudflare API error" in msg

    # Network timeout
    def boom(*a, **kw):
        raise requests.Timeout("timed out")

    monkeypatch.setattr(dns_providers.requests, "put", boom)
    ok, msg = dns_providers.update_dns_record("198.51.100.42", cfg=cfg)
    assert ok is False and "failed" in msg


def test_dns_route53_sigv4_and_xml_payload(monkeypatch):
    captured = {}

    def fake_post(url, headers=None, data=None, timeout=None):
        captured.update({"url": url, "headers": headers, "data": data, "timeout": timeout})
        return _resp(200, text="<ChangeResourceRecordSetsResponse/>")

    monkeypatch.setattr(dns_providers.requests, "post", fake_post)
    cfg = {
        "DNS_PROVIDER": "route53",
        "DNS_DOMAIN": "app.example.com",
        "AWS_ACCESS_KEY_ID": "AKIAIOSFODNN7EXAMPLE",
        "AWS_SECRET_ACCESS_KEY": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        "AWS_SESSION_TOKEN": "session-tok-123",
        "ROUTE53_HOSTED_ZONE_ID": "/hostedzone/Z1234567890",
    }
    ok, msg = dns_providers.update_dns_record("203.0.113.55", ttl=30, cfg=cfg)
    assert ok is True and "Route 53" in msg
    assert captured["url"] == "https://route53.amazonaws.com/2013-04-01/hostedzone/Z1234567890/rrset/"

    headers = captured["headers"]
    assert headers["Content-Type"] == "application/xml"
    assert headers["X-Amz-Security-Token"] == "session-tok-123"
    assert headers["Authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKIAIOSFODNN7EXAMPLE/")
    assert "/us-east-1/route53/aws4_request" in headers["Authorization"]
    assert "SignedHeaders=host;x-amz-content-sha256;x-amz-date;x-amz-security-token" in headers["Authorization"]
    assert ", Signature=" in headers["Authorization"]

    # Parse XML payload strictly
    root = ElementTree.fromstring(captured["data"])
    ns = {"r53": "https://route53.amazonaws.com/doc/2013-04-01/"}
    assert root.findtext(".//r53:Action", namespaces=ns) == "UPSERT"
    assert root.findtext(".//r53:Name", namespaces=ns) == "app.example.com."
    assert root.findtext(".//r53:Type", namespaces=ns) == "A"
    assert root.findtext(".//r53:TTL", namespaces=ns) == "30"
    assert root.findtext(".//r53:Value", namespaces=ns) == "203.0.113.55"

    # Deterministic SigV4 test with fixed timestamp
    fixed_now = dt.datetime(2026, 12, 1, 12, 0, 0, tzinfo=dt.timezone.utc)
    h1 = dns_providers._sigv4_headers(
        "POST",
        "route53.amazonaws.com",
        "/2013-04-01/hostedzone/Z1/rrset/",
        b"<xml/>",
        "AKIAEXAMPLE",
        "secret",
        now=fixed_now,
    )
    h2 = dns_providers._sigv4_headers(
        "POST",
        "route53.amazonaws.com",
        "/2013-04-01/hostedzone/Z1/rrset/",
        b"<xml/>",
        "AKIAEXAMPLE",
        "secret",
        now=fixed_now,
    )
    assert h1 == h2
    assert h1["X-Amz-Date"] == "20261201T120000Z"
    assert "X-Amz-Security-Token" not in h1

    # Missing Route 53 config
    ok, msg = dns_providers.update_dns_record(
        "203.0.113.55",
        cfg={"DNS_PROVIDER": "route53", "AWS_ACCESS_KEY_ID": "", "AWS_SECRET_ACCESS_KEY": "", "ROUTE53_HOSTED_ZONE_ID": ""},
    )
    assert ok is False and "Missing Route 53 configuration" in msg

    # HTTP error
    monkeypatch.setattr(dns_providers.requests, "post", lambda *a, **kw: _resp(403, text="AccessDenied"))
    ok, msg = dns_providers.update_dns_record("203.0.113.55", cfg=cfg)
    assert ok is False and "403" in msg


def test_dns_hetzner_success_and_errors(monkeypatch):
    captured = {}

    def fake_put(url, headers=None, json=None, timeout=None):
        captured.update({"url": url, "headers": headers, "json": json})
        return _resp(200)

    monkeypatch.setattr(dns_providers.requests, "put", fake_put)
    cfg = {
        "DNS_PROVIDER": "hetzner",
        "DNS_DOMAIN": "api.example.de",
        "HETZNER_DNS_API_TOKEN": "hetzner-tok",
        "HETZNER_DNS_ZONE_ID": "hz-zone",
        "HETZNER_DNS_RECORD_ID": "hz-rec",
    }
    ok, msg = dns_providers.update_dns_record("198.51.100.88", ttl=60, cfg=cfg)
    assert ok is True and "Hetzner DNS" in msg
    assert captured["url"] == "https://dns.hetzner.com/api/v1/records/hz-rec"
    assert captured["headers"]["Auth-API-Token"] == "hetzner-tok"
    assert captured["json"] == {
        "value": "198.51.100.88",
        "ttl": 60,
        "type": "A",
        "name": "api",
        "zone_id": "hz-zone",
    }

    ok, msg = dns_providers.update_dns_record("198.51.100.88", cfg={"DNS_PROVIDER": "hetzner", "HETZNER_DNS_API_TOKEN": ""})
    assert ok is False and "Missing Hetzner DNS configuration" in msg

    monkeypatch.setattr(dns_providers.requests, "put", lambda *a, **kw: _resp(401, text="Unauthorized"))
    ok, msg = dns_providers.update_dns_record("198.51.100.88", cfg=cfg)
    assert ok is False and "401" in msg


def test_dns_digitalocean_success_and_errors(monkeypatch):
    captured = {}

    def fake_put(url, headers=None, json=None, timeout=None):
        captured.update({"url": url, "headers": headers, "json": json})
        return _resp(200)

    monkeypatch.setattr(dns_providers.requests, "put", fake_put)
    cfg = {
        "DNS_PROVIDER": "digitalocean",
        "DO_API_TOKEN": "do-tok",
        "DO_DNS_DOMAIN": "example.com",
        "DO_DNS_RECORD_ID": "98765",
    }
    ok, msg = dns_providers.update_dns_record("198.51.100.99", ttl=45, cfg=cfg)
    assert ok is True and "DigitalOcean DNS" in msg
    assert captured["url"] == "https://api.digitalocean.com/v2/domains/example.com/records/98765"
    assert captured["headers"]["Authorization"] == "Bearer do-tok"
    assert captured["json"] == {"type": "A", "data": "198.51.100.99", "ttl": 45}

    ok, msg = dns_providers.update_dns_record("198.51.100.99", cfg={"DNS_PROVIDER": "digitalocean", "DO_API_TOKEN": ""})
    assert ok is False and "Missing DigitalOcean DNS configuration" in msg

    monkeypatch.setattr(dns_providers.requests, "put", lambda *a, **kw: _resp(500, text="server error"))
    ok, msg = dns_providers.update_dns_record("198.51.100.99", cfg=cfg)
    assert ok is False and "500" in msg


def test_dns_webhook_success_and_validation(monkeypatch):
    captured = {}

    def fake_request(method, url, headers=None, json=None, timeout=None):
        captured.update({"method": method, "url": url, "headers": headers, "json": json})
        return _resp(204)

    monkeypatch.setattr(dns_providers.requests, "request", fake_request)
    cfg = {
        "DNS_PROVIDER": "webhook",
        "DNS_DOMAIN": "app.example.org",
        "DNS_WEBHOOK_URL": "https://dns.internal.example/update",
        "DNS_WEBHOOK_TOKEN": "wh-secret",
        "DNS_WEBHOOK_METHOD": "PATCH",
    }
    ok, msg = dns_providers.update_dns_record("198.51.100.77", ttl=60, cfg=cfg)
    assert ok is True and "Webhook DNS" in msg
    assert captured["method"] == "PATCH"
    assert captured["url"] == "https://dns.internal.example/update"
    assert captured["headers"]["Authorization"] == "Bearer wh-secret"
    assert captured["json"] == {"domain": "app.example.org", "record_type": "A", "ip": "198.51.100.77", "ttl": 60}

    # Missing URL, bad scheme, unsupported method
    ok, msg = dns_providers.update_dns_record("198.51.100.77", cfg={"DNS_PROVIDER": "webhook", "DNS_WEBHOOK_URL": ""})
    assert ok is False and "Missing DNS_WEBHOOK_URL" in msg

    ok, msg = dns_providers.update_dns_record(
        "198.51.100.77", cfg={"DNS_PROVIDER": "webhook", "DNS_WEBHOOK_URL": "file:///etc/hosts"}
    )
    assert ok is False and "Invalid DNS_WEBHOOK_URL" in msg

    ok, msg = dns_providers.update_dns_record(
        "198.51.100.77",
        cfg={"DNS_PROVIDER": "webhook", "DNS_WEBHOOK_URL": "https://dns.example/up", "DNS_WEBHOOK_METHOD": "DELETE"},
    )
    assert ok is False and "Unsupported DNS_WEBHOOK_METHOD" in msg


@pytest.mark.parametrize("bad_ip", ["", "not-an-ip", "999.1.1.1", "2001:db8::1", "1.2.3.4; rm -rf /"])
def test_dns_rejects_invalid_ipv4(bad_ip, monkeypatch):
    def forbid(*a, **kw):
        raise AssertionError("Should not make HTTP request for invalid IPv4")

    monkeypatch.setattr(dns_providers.requests, "put", forbid)
    monkeypatch.setattr(dns_providers.requests, "post", forbid)
    monkeypatch.setattr(dns_providers.requests, "request", forbid)
    ok, msg = dns_providers.update_dns_record(bad_ip, cfg={"DNS_PROVIDER": "cloudflare"})
    assert ok is False and "invalid IPv4" in msg


def test_dns_unknown_provider_error():
    ok, msg = dns_providers.update_dns_record("198.51.100.1", cfg={"DNS_PROVIDER": "nonexistent"})
    assert ok is False
    assert "Unsupported DNS_PROVIDER" in msg
    for prov in dns_providers.SUPPORTED_DNS_PROVIDERS:
        assert prov in msg


# ── Built-in notifications ────────────────────────────────────────────────────


@pytest.fixture
def clean_notify_env(monkeypatch):
    for key in list(os.environ):
        if key.startswith("NOTIFY_"):
            monkeypatch.delenv(key, raising=False)


def test_notifications_all_channels(clean_notify_env, monkeypatch):
    sent: list[tuple[str, dict, dict | None]] = []

    def fake_post(url, json=None, headers=None, timeout=None):
        sent.append((url, json, headers))
        return _resp(200)

    monkeypatch.setattr(notifications.requests, "post", fake_post)
    monkeypatch.setenv("NOTIFY_SLACK_WEBHOOK", "https://hooks.slack.com/services/T0/B0/XYZ")
    monkeypatch.setenv("NOTIFY_DISCORD_WEBHOOK", "https://discord.com/api/webhooks/1/abc")
    monkeypatch.setenv("NOTIFY_TELEGRAM_BOT_TOKEN", "12345:tg-token")
    monkeypatch.setenv("NOTIFY_TELEGRAM_CHAT_ID", "-100999")
    monkeypatch.setenv("NOTIFY_WEBHOOK_URL", "https://alerts.example.com/hook")
    monkeypatch.setenv("NOTIFY_WEBHOOK_TOKEN", "hook-secret")

    delivered = notifications.notify("FAILOVER_COMPLETED", "Traffic moved", {"domain": "app.example.com", "ip": "1.2.3.4"})
    assert delivered == ["slack", "discord", "telegram", "webhook"]
    assert len(sent) == 4

    # Slack payload
    assert sent[0][0].startswith("https://hooks.slack.com/")
    assert "[Bifrost] Traffic moved (FAILOVER_COMPLETED)" in sent[0][1]["text"]
    assert "- domain: app.example.com" in sent[0][1]["text"]

    # Discord payload
    assert sent[1][0].startswith("https://discord.com/")
    assert "[Bifrost] Traffic moved (FAILOVER_COMPLETED)" in sent[1][1]["content"]

    # Telegram payload
    assert sent[2][0] == "https://api.telegram.org/bot12345:tg-token/sendMessage"
    assert sent[2][1]["chat_id"] == "-100999"
    assert "FAILOVER_COMPLETED" in sent[2][1]["text"]

    # Generic webhook payload & token header
    assert sent[3][0] == "https://alerts.example.com/hook"
    assert sent[3][2]["X-Bifrost-Webhook-Token"] == "hook-secret"
    assert sent[3][1] == {
        "event": "FAILOVER_COMPLETED",
        "title": "Traffic moved",
        "details": {"domain": "app.example.com", "ip": "1.2.3.4"},
    }


def test_notifications_graceful_http_errors_and_timeouts(clean_notify_env, monkeypatch):
    def fake_post(url, json=None, headers=None, timeout=None):
        if "slack" in url:
            return _resp(500)
        if "discord" in url:
            raise requests.Timeout("connect timeout")
        if "telegram" in url:
            raise requests.ConnectionError("dns failed")
        return _resp(200)

    monkeypatch.setattr(notifications.requests, "post", fake_post)
    monkeypatch.setenv("NOTIFY_SLACK_WEBHOOK", "https://hooks.slack.com/services/T0/B0/XYZ")
    monkeypatch.setenv("NOTIFY_DISCORD_WEBHOOK", "https://discord.com/api/webhooks/1/abc")
    monkeypatch.setenv("NOTIFY_TELEGRAM_BOT_TOKEN", "123:tok")
    monkeypatch.setenv("NOTIFY_TELEGRAM_CHAT_ID", "456")
    monkeypatch.setenv("NOTIFY_WEBHOOK_URL", "https://alerts.example.com/hook")

    # Never raises; only healthy channel reported in delivered list
    delivered = notifications.notify("DRILL_COMPLETED", "DR drill ok")
    assert delivered == ["webhook"]


def test_notifications_ignores_invalid_urls(clean_notify_env, monkeypatch):
    monkeypatch.setattr(notifications.requests, "post", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("called")))
    monkeypatch.setenv("NOTIFY_SLACK_WEBHOOK", "ftp://bad-scheme.example/hook")
    monkeypatch.setenv("NOTIFY_DISCORD_WEBHOOK", "not-a-url")
    monkeypatch.setenv("NOTIFY_WEBHOOK_URL", "file:///tmp/x")
    assert notifications.notify("TEST", "Should skip invalid URLs") == []


# ── Compute providers: describe_resource(), is_instance_resource(), resolve_tofu_dir() ─


@pytest.mark.parametrize(
    "rtype,after,variables,expected_parts",
    [
        (
            "ovh_cloud_project_instance",
            {"region": "GRA11", "user_data": "#cloud-config"},
            {"flavor_name": {"value": "b3-8"}, "image_name": {"value": "Ubuntu 24.04"}},
            ["b3-8", "Ubuntu 24.04", "GRA11", "cloud-init"],
        ),
        (
            "hcloud_server",
            {"server_type": "cx22", "image": "ubuntu-24.04", "location": "fsn1", "user_data": "#cloud-config"},
            {},
            ["cx22", "ubuntu-24.04", "fsn1", "cloud-init"],
        ),
        (
            "digitalocean_droplet",
            {"size": "s-1vcpu-2gb", "image": "ubuntu-24-04-x64", "region": "fra1", "user_data": "#cloud-config"},
            {},
            ["s-1vcpu-2gb", "ubuntu-24-04-x64", "fra1", "cloud-init"],
        ),
        (
            "aws_instance",
            {"instance_type": "t3.small", "user_data": "#cloud-config"},
            {"region": {"value": "eu-west-1"}},
            ["t3.small", "eu-west-1", "cloud-init"],
        ),
        (
            "google_compute_instance",
            {"machine_type": "e2-small", "zone": "europe-west1-b", "metadata": {"user-data": "#cloud-config"}},
            {},
            ["e2-small", "europe-west1-b", "cloud-init"],
        ),
        (
            "azurerm_linux_virtual_machine",
            {"size": "Standard_B2s", "location": "westeurope", "custom_data": "base64data"},
            {},
            ["Standard_B2s", "westeurope", "cloud-init"],
        ),
        (
            "vultr_instance",
            {"plan": "vc2-1c-2gb", "region": "fra", "user_data": "#cloud-config"},
            {},
            ["vc2-1c-2gb", "fra", "cloud-init"],
        ),
        (
            "linode_instance",
            {"type": "g6-standard-1", "region": "eu-central", "user_data": "#cloud-config"},
            {},
            ["g6-standard-1", "eu-central", "cloud-init"],
        ),
        (
            "scaleway_instance_server",
            {"type": "DEV1-S", "zone": "fr-par-1", "cloud_init": "#cloud-config"},
            {},
            ["DEV1-S", "fr-par-1", "cloud-init"],
        ),
    ],
)
def test_describe_resource_all_9_compute_providers(rtype, after, variables, expected_parts):
    desc = fo.describe_resource(rtype, after, variables)
    assert desc == " · ".join(expected_parts)
    assert fo.is_instance_resource(rtype) is True


def test_describe_resource_generic_fallback_and_instance_check():
    assert fo.describe_resource("aws_security_group", {"region": "eu-west-1"}) == "eu-west-1"
    assert fo.describe_resource("custom_firewall", {}) == ""
    assert fo.is_instance_resource("aws_security_group") is False
    assert fo.is_instance_resource("custom_cloud_instance") is True


def test_resolve_tofu_dir_all_providers_and_fallbacks():
    repo_root = Path(__file__).resolve().parents[1]

    # Explicit path always wins
    assert fo.resolve_tofu_dir("/custom/tofu", "hetzner") == "/custom/tofu"

    # All 9 providers exist under tofu/providers/<provider>
    for provider in ("ovh", "hetzner", "digitalocean", "aws", "gcp", "azure", "vultr", "linode", "scaleway"):
        resolved = Path(fo.resolve_tofu_dir(None, provider))
        assert resolved == repo_root / "tofu" / "providers" / provider
        assert resolved.is_dir()

    # Unknown provider falls back to legacy tofu/
    assert Path(fo.resolve_tofu_dir(None, "nonexistent-cloud")) == repo_root / "tofu"
