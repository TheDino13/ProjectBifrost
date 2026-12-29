"""
Project Bifrost — Pluggable DNS providers.

Supported providers (selected via DNS_PROVIDER, default: cloudflare):
  - cloudflare   : Cloudflare API v4 (A record update)
  - route53      : AWS Route 53 ChangeResourceRecordSets (stdlib SigV4 + requests)
  - hetzner      : Hetzner DNS API v1
  - digitalocean : DigitalOcean DNS API v2
  - webhook      : Generic HTTPS/HTTP webhook for any custom DNS provider
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import ipaddress
import logging
import os
from urllib.parse import urlparse
from xml.sax.saxutils import escape as xml_escape

import requests

log = logging.getLogger("bifrost.dns")

SUPPORTED_DNS_PROVIDERS = ("cloudflare", "route53", "hetzner", "digitalocean", "webhook")


def _env(cfg: dict[str, str] | None, key: str, default: str = "") -> str:
    if cfg is not None and key in cfg:
        return str(cfg[key])
    return os.environ.get(key, default)


def active_domain(cfg: dict[str, str] | None = None) -> str:
    return _env(cfg, "DNS_DOMAIN") or _env(cfg, "CF_DOMAIN") or "your-domain.com"


def active_dns_provider(cfg: dict[str, str] | None = None) -> str:
    return (_env(cfg, "DNS_PROVIDER", "cloudflare") or "cloudflare").strip().lower()


def _validate_ipv4(ip: str) -> bool:
    try:
        ipaddress.IPv4Address(ip)
        return True
    except ValueError:
        return False


def _update_cloudflare(new_ip: str, ttl: int, cfg: dict[str, str] | None) -> tuple[bool, str]:
    token = _env(cfg, "CF_API_TOKEN")
    zone_id = _env(cfg, "CF_ZONE_ID")
    record_id = _env(cfg, "CF_RECORD_ID")
    domain = active_domain(cfg)
    if not (token and zone_id and record_id):
        return False, "Missing Cloudflare configuration (CF_API_TOKEN, CF_ZONE_ID, CF_RECORD_ID)"

    url = f"https://api.cloudflare.com/client/v4/zones/{zone_id}/dns_records/{record_id}"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    payload = {"type": "A", "name": domain, "content": new_ip, "ttl": ttl, "proxied": False}

    try:
        response = requests.put(url, headers=headers, json=payload, timeout=15)
        data = response.json()
        if response.ok and data.get("success"):
            return True, f"Cloudflare A record {domain} -> {new_ip} (TTL={ttl}s)"
        return False, f"Cloudflare API error: {data.get('errors') or response.status_code}"
    except (requests.RequestException, ValueError) as exc:
        return False, f"Cloudflare request failed: {exc}"


def _sigv4_headers(
    method: str,
    host: str,
    canonical_uri: str,
    body: bytes,
    access_key: str,
    secret_key: str,
    session_token: str = "",
    region: str = "us-east-1",
    service: str = "route53",
    now: dt.datetime | None = None,
) -> dict[str, str]:
    """Build AWS Signature Version 4 headers using the Python standard library only."""
    now = now or dt.datetime.now(dt.timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(body).hexdigest()

    headers: dict[str, str] = {
        "host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    if session_token:
        headers["x-amz-security-token"] = session_token

    signed_keys = sorted(headers.keys())
    canonical_headers = "".join(f"{k}:{headers[k]}\n" for k in signed_keys)
    signed_headers = ";".join(signed_keys)
    canonical_request = "\n".join(
        [method, canonical_uri, "", canonical_headers, signed_headers, payload_hash]
    )

    credential_scope = f"{date_stamp}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            credential_scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )

    def _sign(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()

    k_date = _sign(f"AWS4{secret_key}".encode("utf-8"), date_stamp)
    k_region = _sign(k_date, region)
    k_service = _sign(k_region, service)
    k_signing = _sign(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    result = {
        "Content-Type": "application/xml",
        "X-Amz-Date": amz_date,
        "X-Amz-Content-Sha256": payload_hash,
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        ),
    }
    if session_token:
        result["X-Amz-Security-Token"] = session_token
    return result


def _update_route53(new_ip: str, ttl: int, cfg: dict[str, str] | None) -> tuple[bool, str]:
    access_key = _env(cfg, "AWS_ACCESS_KEY_ID")
    secret_key = _env(cfg, "AWS_SECRET_ACCESS_KEY")
    session_token = _env(cfg, "AWS_SESSION_TOKEN")
    zone_id = _env(cfg, "ROUTE53_HOSTED_ZONE_ID").removeprefix("/hostedzone/")
    domain = active_domain(cfg).rstrip(".") + "."

    if not (access_key and secret_key and zone_id):
        return False, "Missing Route 53 configuration (AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, ROUTE53_HOSTED_ZONE_ID)"

    host = "route53.amazonaws.com"
    uri = f"/2013-04-01/hostedzone/{zone_id}/rrset/"
    xml_body = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<ChangeResourceRecordSetsRequest xmlns="https://route53.amazonaws.com/doc/2013-04-01/">'
        "<ChangeBatch><Changes><Change><Action>UPSERT</Action><ResourceRecordSet>"
        f"<Name>{xml_escape(domain)}</Name>"
        "<Type>A</Type>"
        f"<TTL>{int(ttl)}</TTL>"
        f"<ResourceRecords><ResourceRecord><Value>{xml_escape(new_ip)}</Value></ResourceRecord></ResourceRecords>"
        "</ResourceRecordSet></Change></Changes></ChangeBatch>"
        "</ChangeResourceRecordSetsRequest>"
    ).encode("utf-8")

    headers = _sigv4_headers("POST", host, uri, xml_body, access_key, secret_key, session_token)
    try:
        response = requests.post(f"https://{host}{uri}", headers=headers, data=xml_body, timeout=15)
        if 200 <= response.status_code < 300:
            return True, f"Route 53 A record {domain} -> {new_ip} (TTL={ttl}s)"
        return False, f"Route 53 API error ({response.status_code}): {response.text[:300]}"
    except requests.RequestException as exc:
        return False, f"Route 53 request failed: {exc}"


def _update_hetzner(new_ip: str, ttl: int, cfg: dict[str, str] | None) -> tuple[bool, str]:
    token = _env(cfg, "HETZNER_DNS_API_TOKEN")
    zone_id = _env(cfg, "HETZNER_DNS_ZONE_ID")
    record_id = _env(cfg, "HETZNER_DNS_RECORD_ID")
    record_name = _env(cfg, "HETZNER_DNS_RECORD_NAME") or active_domain(cfg).split(".")[0]
    if not (token and zone_id and record_id):
        return False, "Missing Hetzner DNS configuration (HETZNER_DNS_API_TOKEN, HETZNER_DNS_ZONE_ID, HETZNER_DNS_RECORD_ID)"

    url = f"https://dns.hetzner.com/api/v1/records/{record_id}"
    headers = {"Auth-API-Token": token, "Content-Type": "application/json"}
    payload = {"value": new_ip, "ttl": ttl, "type": "A", "name": record_name, "zone_id": zone_id}
    try:
        response = requests.put(url, headers=headers, json=payload, timeout=15)
        if response.ok:
            return True, f"Hetzner DNS record {record_name} -> {new_ip} (TTL={ttl}s)"
        return False, f"Hetzner DNS error ({response.status_code}): {response.text[:300]}"
    except requests.RequestException as exc:
        return False, f"Hetzner DNS request failed: {exc}"


def _update_digitalocean(new_ip: str, ttl: int, cfg: dict[str, str] | None) -> tuple[bool, str]:
    token = _env(cfg, "DO_API_TOKEN")
    zone_domain = _env(cfg, "DO_DNS_DOMAIN")
    record_id = _env(cfg, "DO_DNS_RECORD_ID")
    if not (token and zone_domain and record_id):
        return False, "Missing DigitalOcean DNS configuration (DO_API_TOKEN, DO_DNS_DOMAIN, DO_DNS_RECORD_ID)"

    url = f"https://api.digitalocean.com/v2/domains/{zone_domain}/records/{record_id}"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    payload = {"type": "A", "data": new_ip, "ttl": ttl}
    try:
        response = requests.put(url, headers=headers, json=payload, timeout=15)
        if response.ok:
            return True, f"DigitalOcean DNS record {record_id} -> {new_ip} (TTL={ttl}s)"
        return False, f"DigitalOcean DNS error ({response.status_code}): {response.text[:300]}"
    except requests.RequestException as exc:
        return False, f"DigitalOcean DNS request failed: {exc}"


def _update_webhook(new_ip: str, ttl: int, cfg: dict[str, str] | None) -> tuple[bool, str]:
    url = _env(cfg, "DNS_WEBHOOK_URL")
    token = _env(cfg, "DNS_WEBHOOK_TOKEN")
    method = (_env(cfg, "DNS_WEBHOOK_METHOD", "POST") or "POST").upper()
    domain = active_domain(cfg)

    if not url:
        return False, "Missing DNS_WEBHOOK_URL for webhook DNS provider"
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False, f"Invalid DNS_WEBHOOK_URL: {url!r}"
    if method not in ("POST", "PUT", "PATCH"):
        return False, f"Unsupported DNS_WEBHOOK_METHOD: {method!r}"

    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    payload = {"domain": domain, "record_type": "A", "ip": new_ip, "ttl": ttl}
    try:
        response = requests.request(method, url, headers=headers, json=payload, timeout=15)
        if 200 <= response.status_code < 300:
            return True, f"Webhook DNS updated {domain} -> {new_ip}"
        return False, f"Webhook DNS error ({response.status_code}): {response.text[:300]}"
    except requests.RequestException as exc:
        return False, f"Webhook DNS request failed: {exc}"


def update_dns_record(new_ip: str, ttl: int = 60, cfg: dict[str, str] | None = None) -> tuple[bool, str]:
    """Update the configured DNS provider's A record to new_ip. Returns (ok, message)."""
    if not _validate_ipv4(new_ip):
        return False, f"Refusing to update DNS with invalid IPv4 address: {new_ip!r}"

    provider = active_dns_provider(cfg)
    handlers = {
        "cloudflare": _update_cloudflare,
        "route53": _update_route53,
        "hetzner": _update_hetzner,
        "digitalocean": _update_digitalocean,
        "webhook": _update_webhook,
    }
    handler = handlers.get(provider)
    if not handler:
        return False, f"Unsupported DNS_PROVIDER {provider!r} (choose from {', '.join(SUPPORTED_DNS_PROVIDERS)})"
    return handler(new_ip, ttl, cfg)
