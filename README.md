# Project Bifrost

**Automated Multi-Cloud Failover Orchestrator — OpenTofu · Pluggable DNS · Sandboxed MCP · Kubernetes**

[![CI](https://github.com/TheDino13/ProjectBifrost/actions/workflows/ci.yml/badge.svg)](https://github.com/TheDino13/ProjectBifrost/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)
[![OpenTofu 1.10.7](https://img.shields.io/badge/OpenTofu-1.10.7-FFDA18.svg)](Dockerfile)
[![MCP Sandboxed](https://img.shields.io/badge/MCP-Sandboxed%20HITL-10B981.svg)](docs/mcp-sandboxing.md)

Project Bifrost monitors any primary HTTP(S) service and, after a sustained outage, automatically provisions a backup server on another cloud with OpenTofu, waits until the backup passes its `/health` check, and switches your DNS record to the backup IP. When the primary recovers, an operator returns traffic cleanly with a single CLI command or Web UI click, drains TTL, and destroys the temporary backup server.

Version `2.0.0` is provider-agnostic and open-source ready: **nine OpenTofu compute backup providers**, **five pluggable DNS providers**, **atomic state persistence**, **dry-run & DR drills**, **a zero-dependency sandboxed MCP server for AI agents**, **built-in Slack/Discord/Telegram/Webhook notifications**, and a **Kubernetes Helm chart**.

> [!WARNING]
> **Read before using in production:**
> 1. **Customize `cloud-init`**: The default `cloud-init/init.yaml` is a demo `nginx` stub (`Bifrost backup node active` + `/health`). For real workloads, customize it or switch to `cloud-init/docker-compose.yaml`, `cloud-init/caddy-https.yaml`, or `cloud-init/k3s.yaml` via `TF_VAR_cloud_init_file`.
> 2. **Run outside your primary cloud**: Never deploy the Bifrost control node in the same cloud provider or region as the primary service it monitors.
> 3. **Protect OpenTofu state and run a single replica**: Never delete `terraform.tfstate` while a backup instance exists, and never run more than one orchestrator replica (split-brain risk).

---

## Key capabilities

- **Multi-cloud compute (`tofu/providers/`)**: OVHcloud, Hetzner Cloud, DigitalOcean, AWS EC2, Google Cloud, Microsoft Azure, Vultr, Linode (Akamai), Scaleway, plus `_template` for custom clouds.
- **Pluggable DNS (`orchestrator/dns_providers.py`)**: Cloudflare, AWS Route 53 (stdlib SigV4), Hetzner DNS, DigitalOcean DNS, and generic Webhook.
- **Sandboxed AI-agent MCP server (`bifrost_mcp/`)**: Zero third-party dependencies, `readonly` by default, opt-in `propose` mode with human-in-the-loop (HITL) approval (`UI_TOKEN` vs `MCP_PROPOSE_TOKEN`), SSRF blocking, rate limits, secret redaction, JSONL audit logs, and UID `65532` container hardening.
- **Operator Web UI & `bifrostctl` CLI**: Live routing topology, step-by-step failover progress, OpenTofu resource blueprint, Agent Proposals panel, safe DR drills, and 100% offline/air-gapped UI assets.
- **Crash-safe state & observability**: Atomic `state.json` persistence across restarts, passive primary recovery detection while failed over, Prometheus `/metrics`, VictoriaMetrics + vmagent + vmalert + Alertmanager + Grafana stack, and built-in Slack/Discord/Telegram/Webhook notifications.

---

## Quick start

### 1. Try it locally without cloud accounts

Start the demo API and Web UI using simulated data (`DRY_RUN` + sample OpenTofu plan + pending AI proposal):

```bash
pip install -r orchestrator/requirements.txt
python demo_cli.py failedover
# Open http://127.0.0.1:8099 (UI_TOKEN=demo-token) or in a second terminal:
python orchestrator/bifrostctl.py --url http://127.0.0.1:8099 system watch
```

### 2. Run the control node with Docker Compose (recommended)

```bash
cp .env.example .env
# Edit .env: set PRIMARY_ENDPOINT, BACKUP_PROVIDER, DNS_PROVIDER, credentials, UI_TOKEN, and GRAFANA_ADMIN_PASSWORD
docker compose up -d --build
docker compose exec orchestrator bifrostctl config check
docker compose exec orchestrator bifrostctl system watch
```

To also start the hardened sandboxed MCP server (`127.0.0.1:8081/mcp`, `readonly` by default):

```bash
docker compose --profile mcp up -d --build
```

All services bind to `127.0.0.1` only. Access them remotely over an SSH tunnel:

```bash
ssh -L 8080:127.0.0.1:8080 -L 3000:127.0.0.1:3000 -L 9093:127.0.0.1:9093 user@control-node
```

| Service | Default local address | Notes |
|---|---|---|
| Operator Web UI & API | `http://127.0.0.1:8080` (`UI_HOST_PORT`) | Read-only without `UI_TOKEN`; no built-in TLS |
| Sandboxed MCP Server (`--profile mcp`) | `http://127.0.0.1:8081/mcp` (`MCP_HOST_PORT`) | Streamable HTTP with Bearer auth (`BIFROST_MCP_HTTP_TOKEN`) |
| Grafana | `http://127.0.0.1:3000` (`GRAFANA_HOST_PORT`) | Set `GRAFANA_ADMIN_USER` & `GRAFANA_ADMIN_PASSWORD` in `.env` |
| Alertmanager | `http://127.0.0.1:9093` | Configure receivers in `monitoring/alertmanager/alertmanager.yml` |
| VictoriaMetrics | `http://127.0.0.1:8428` | Metrics storage (30-day retention) |

### 3. Run without Docker (local Python + OpenTofu)

```bash
set -a; source .env; set +a
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
python orchestrator/failover.py
# In a second terminal:
bifrostctl system watch
```

---

## Documentation

| Guide | What it covers |
|---|---|
| [Multi-cloud providers & cloud-init](docs/providers.md) | All 9 compute providers, custom `_template` modules, all 5 DNS providers, `cloud-init` templates, and remote OpenTofu state (`tofu/backend.tf.example`). |
| [Sandboxed MCP server](docs/mcp-sandboxing.md) | Threat model, `readonly` vs `propose` policy, HITL approval flow, all 10 MCP tools, Claude Desktop/Cursor/Antigravity `stdio` setup, Docker Streamable HTTP, rate limits, and audit logging. |
| [Kubernetes & K3s](docs/kubernetes.md) | Helm chart deployment (`deploy/helm/bifrost`), split-brain prevention, PVCs vs remote state, `NetworkPolicy`, hardened MCP deployment, and K3s backup nodes (`cloud-init/k3s.yaml`). |
| [Security policy](SECURITY.md) | Private vulnerability reporting, token separation (`UI_TOKEN` vs `MCP_PROPOSE_TOKEN`), sandbox invariants, and state protection. |
| [Contributing](CONTRIBUTING.md) | Dev setup, adding compute/DNS providers, testing, and PR guidelines. |
| [Changelog](CHANGELOG.md) & [Roadmap](ROADMAP.md) | Release history (`2.0.0`, `1.0.0`) and planned milestones. |

---

## Architecture and repository layout

```text
bifrost/
├── orchestrator/
│   ├── failover.py            # Core loop: health checks, OpenTofu failover/failback, state persistence, DR drills, metrics
│   ├── webui.py               # Stdlib HTTP server: Web UI + JSON API + strict token separation + security headers
│   ├── proposals.py           # Atomic HITL proposal store with TTL expiration and deduplication
│   ├── dns_providers.py       # Pluggable DNS: cloudflare, route53 (SigV4), hetzner, digitalocean, webhook
│   ├── notifications.py       # Optional built-in alerts: Slack, Discord, Telegram, Webhook
│   ├── bifrostctl.py          # Operator CLI (v2.0.0) following cli.style conventions
│   └── ui/index.html          # Offline Web UI: topology, steps, blueprint, proposals, DR drill, event log
├── bifrost_mcp/
│   ├── sandbox.py             # Policy guard, route allowlist, SSRF blocker, validator, rate limiter, redactor, audit log
│   ├── server.py              # Zero-dep MCP JSON-RPC 2.0 server (10 tools; stdio + Streamable HTTP)
│   └── __main__.py            # `bifrost-mcp` entrypoint
├── tofu/
│   ├── providers/             # ovh, hetzner, digitalocean, aws, gcp, azure, vultr, linode, scaleway, _template
│   ├── backend.tf.example     # Remote state examples (R2/S3, GCS, HTTP)
│   └── main.tf / variables.tf # Legacy OVHcloud module (backward-compatible)
├── cloud-init/                # init.yaml (demo), docker-compose.yaml, caddy-https.yaml, k3s.yaml
├── deploy/helm/bifrost/       # Kubernetes Helm chart (replicas: 1, Recreate, NetworkPolicy, optional MCP)
├── monitoring/                # VictoriaMetrics scrape config, blackbox, vmalert rules, Alertmanager, Grafana dashboard
├── docs/                      # Deep-dive documentation (providers, MCP sandboxing, Kubernetes)
├── tests/                     # Unit & integration tests (failover, CLI, providers, MCP sandbox)
├── Dockerfile                 # Orchestrator image (Python 3.12 + checksum-verified OpenTofu 1.10.7 + bifrostctl)
├── Dockerfile.mcp             # Hardened non-root (UID 65532) zero-dependency MCP container
├── docker-compose.yml         # Full control node + optional `mcp` profile
└── pyproject.toml             # PEP 621 metadata, entrypoints (`bifrostctl`, `bifrost-mcp`), ruff & pytest config
```

---

## Failover, recovery, failback, and DR drills

1. **Startup**: The orchestrator restores persisted state (`STATE_FILE`), runs `tofu init` and `tofu plan`, and exposes the backup blueprint in the Web UI, CLI, and MCP server.
2. **Automatic failover**: When `PRIMARY_ENDPOINT` fails `FAILURE_THRESHOLD` consecutive checks, the orchestrator provisions the backup VM (`tofu apply -json`), waits for `http://<backup-ip><BACKUP_HEALTH_PATH>` to answer `HTTP 200`, updates the DNS A record, logs `FAILOVER_COMPLETED`, and sends notifications.
3. **Passive primary recovery check**: While `FAILED_OVER`, Bifrost monitors the backup server **and** passively probes the primary (without triggering a second failover). Once the primary answers `HTTP 200` again, Bifrost emits a `PRIMARY_RECOVERED` notification and highlights readiness in the UI and CLI.
4. **Operator-initiated failback**: Started manually via the Web UI, `bifrostctl failback start`, or an approved AI proposal (`UI_TOKEN` required). Bifrost verifies the primary is healthy, switches DNS back to `PRIMARY_IP`, waits `FAILBACK_DRAIN_SEC`, destroys the backup VM (`tofu destroy -json`), logs `FAILBACK_COMPLETED`, and resumes monitoring.
5. **Safe testing (`DRY_RUN` and DR drills)**: Set `DRY_RUN=true` to test the entire failover/failback lifecycle without touching cloud VMs or DNS, or run `bifrostctl drill start` in monitoring mode for a non-destructive `DRILL_COMPLETED` check.

---

## Operator CLI (`bifrostctl`) and HTTP API

`bifrostctl` follows [cli.style](https://cli.style): `bifrostctl <noun> <verb> [target]`, data on stdout, diagnostics on stderr, `--json` on data commands, and no secrets on the command line (pass tokens via `UI_TOKEN`/`BIFROST_TOKEN`, `--token-file`, or `--token-stdin`).

| Command | Description |
|---|---|
| `bifrostctl config init` | Interactive `.env` wizard (every option also has a flag; generates `UI_TOKEN`). |
| `bifrostctl config check` *(alias `doctor`)* | Readiness check across config, DNS provider, backup provider module, primary health, orchestrator, OpenTofu plan, and Alertmanager (`--offline` skips network checks). |
| `bifrostctl config show` | Displays effective configuration, value origins, and masked secrets. |
| `bifrostctl system status` / `system watch` | Current status or live terminal dashboard (topology, phases, blueprint, pending proposals, checks). |
| `bifrostctl system wait <mode>` | Blocks until the orchestrator reaches a target mode (for scripts; `--timeout 15m`). |
| `bifrostctl infra map` | Active traffic route topology across primary, DNS, and backup providers. |
| `bifrostctl infra plan [--refresh]` | Shows the OpenTofu backup blueprint and live resource state (`--refresh` requires `UI_TOKEN`). |
| `bifrostctl events list` | Recent `FAILOVER_COMPLETED`, `FAILBACK_COMPLETED`, and `DRILL_COMPLETED` events. |
| `bifrostctl failback start [--preview] [--yes]` | Returns traffic to primary and removes the backup server (`UI_TOKEN` required). |
| `bifrostctl proposals list [--status ...]` | Lists AI-agent/operator HITL proposals (`--json`, `--plain`). |
| `bifrostctl proposals approve <id> [--note ...]` | Approves and triggers a pending proposal (`UI_TOKEN` required). |
| `bifrostctl proposals reject <id> [--note ...]` | Rejects a pending proposal (`UI_TOKEN` required). |
| `bifrostctl drill start` | Runs a non-destructive DR simulation drill in monitoring mode (`UI_TOKEN` required). |
| `bifrostctl guide [topic]` | Built-in operational guide (`install`, `run`, `failover`, `failback`, `alerts`, `cloudflare`, `ovh`, `primary`, `outage`, `mcp`, `providers`, `kubernetes`). |
| `bifrostctl version` | Version information (`2.0.0`). |

### HTTP API (`orchestrator/webui.py`)

| Method & path | Auth header (`X-Bifrost-Token`) | Purpose |
|---|---|---|
| `GET /`, `GET /api/status`, `GET /api/health`, `GET /api/proposals` | None | Dashboard HTML, live state JSON, liveness probe, and proposal list |
| `POST /api/proposals` | `MCP_PROPOSE_TOKEN` or `UI_TOKEN` | Submit a human-gated proposal (`failback`, `plan_refresh`, `drill`) |
| `POST /api/failback`, `POST /api/plan`, `POST /api/drill` | `UI_TOKEN` only | Trigger failback, OpenTofu plan refresh, or non-destructive DR drill |
| `POST /api/proposals/<id>/approve`, `POST /api/proposals/<id>/reject` | `UI_TOKEN` only | Approve (and execute) or reject a pending proposal (`MCP_PROPOSE_TOKEN` rejected with `401`) |

---

## Alerting and notifications

- **Prometheus / Alertmanager stack**: `vmalert` evaluates six rules in `monitoring/vmalert/alerts.yml` (`OrchestratorDown`, `PrimaryDown`, `FailoverInProgress`, `ServingFromBackup`, `BackupUnhealthy`, `DomainDown`) and routes alerts through `monitoring/alertmanager/alertmanager.yml`.
- **Built-in lightweight notifications**: Configure `NOTIFY_SLACK_WEBHOOK`, `NOTIFY_DISCORD_WEBHOOK`, `NOTIFY_TELEGRAM_BOT_TOKEN` + `NOTIFY_TELEGRAM_CHAT_ID`, or `NOTIFY_WEBHOOK_URL` (+ optional `NOTIFY_WEBHOOK_TOKEN`) in `.env` for instant alerts even when running the orchestrator standalone.

---

## Testing and CI

Run the full local test and lint suite without any cloud accounts:

```bash
pip install -r orchestrator/requirements.txt pytest ruff pyyaml
ruff check orchestrator bifrost_mcp tests demo_cli.py
python -m pytest -v tests
```

GitHub Actions (`.github/workflows/ci.yml`) validates Python 3.11 & 3.12 (`ruff` + `pytest`), `tofu fmt` + `tofu validate` across `tofu/` and all ten `tofu/providers/*` modules, `helm lint` + `helm template`, Docker Compose profiles, `vmalert`, `amtool`, YAML/JSON syntax, and both container images (`Dockerfile` and `Dockerfile.mcp` with non-root UID `65532` verification).

---

## External dependencies and licenses

| Component | Purpose | License |
|---|---|---|
| `requests` | HTTP health checks, DNS APIs, notifications | Apache-2.0 |
| `prometheus-client` | Orchestrator `/metrics` endpoint | Apache-2.0 |
| `rich` | `bifrostctl` terminal rendering | MIT |
| `python:3.12-slim` | Orchestrator and MCP base image | PSF / Debian |
| OpenTofu `1.10.7` | Multi-cloud infrastructure provisioning | MPL-2.0 |
| Cloud OpenTofu providers (`ovh`, `hcloud`, `digitalocean`, `aws`, `google`, `azurerm`, `vultr`, `linode`, `scaleway`) | Backup VM and firewall provisioning | MPL-2.0 |
| `cloud-init` | Backup VM initialization | Apache-2.0 / GPL-3.0 |
| VictoriaMetrics, `vmagent`, `vmalert` `v1.101.0` | Metrics storage, scraping, and alert evaluation | Apache-2.0 |
| `prom/alertmanager` `v0.27.0` | Alert routing | Apache-2.0 |
| `prom/blackbox-exporter` `v0.25.0` | External HTTP probing | Apache-2.0 |
| Grafana `10.4.0` | Provisioned monitoring dashboard | AGPL-3.0 |
| `pytest` / `ruff` / `pyyaml` | Development testing and linting | MIT |

## License

Project Bifrost is licensed under the [MIT License](LICENSE).
