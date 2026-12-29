# Changelog

All notable changes to Project Bifrost are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [2.0.0] - 2026-12-29

### Added

- **Multi-cloud OpenTofu backup providers (`tofu/providers/`)**: Added ready-to-use OpenTofu modules for OVHcloud (`ovh`), Hetzner Cloud (`hetzner`), DigitalOcean (`digitalocean`), AWS EC2 (`aws`), Google Cloud (`gcp`), Azure (`azure`), Vultr (`vultr`), Linode / Akamai (`linode`), and Scaleway (`scaleway`), plus a reusable `_template` module for custom providers.
- **Pluggable DNS providers (`orchestrator/dns_providers.py`)**: Added support for `cloudflare`, `route53` (stdlib AWS SigV4), `hetzner`, `digitalocean`, and generic `webhook` DNS updates with strict IPv4 validation.
- **Sandboxed MCP server (`bifrost_mcp/`, `Dockerfile.mcp`)**: Added a zero-dependency Model Context Protocol server for AI agents supporting `stdio` and Streamable HTTP transports, fail-closed `readonly` (default) and `propose` policies, 10 tools (7 read-only + 3 human-gated propose), SSRF and cloud metadata blocking, endpoint allowlisting, sliding-window rate limits, recursive secret redaction, JSONL audit logging, DNS-rebinding protection, and a non-root (`UID 65532`) hardened container.
- **Human-in-the-loop (HITL) proposal queue (`orchestrator/proposals.py`)**: Added `/api/proposals`, `/api/proposals/<id>/approve`, and `/api/proposals/<id>/reject` with strict `MCP_PROPOSE_TOKEN` vs `UI_TOKEN` privilege separation, CLI commands (`bifrostctl proposals list|approve|reject`), and a Web UI Agent Proposals panel.
- **Persistent orchestrator state**: Added atomic state persistence (`STATE_FILE`, `save_state()`, `load_state()`) with crash recovery across container restarts.
- **Dry-run mode and non-destructive DR drills**: Added `DRY_RUN=true` simulation mode and `POST /api/drill` / `bifrostctl drill start` / Web UI DR Drill control logging `DRILL_COMPLETED` events.
- **Built-in notifications (`orchestrator/notifications.py`)**: Added optional Slack, Discord, Telegram, and generic Webhook notifications for failover, failback, primary recovery, drills, and AI proposals.
- **Production `cloud-init` templates and remote state**: Added `cloud-init/docker-compose.yaml`, `cloud-init/caddy-https.yaml`, `cloud-init/k3s.yaml`, and `tofu/backend.tf.example` (Cloudflare R2 / S3, GCS, HTTP).
- **Kubernetes Helm chart (`deploy/helm/bifrost/`)**: Added a Helm v2 chart enforcing single-replica `Recreate` deployment, optional PVCs, `NetworkPolicy`, `ServiceMonitor`, and an optional hardened MCP deployment.
- **Open-source packaging and documentation**: Added `pyproject.toml`, `SECURITY.md`, `CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`, `ROADMAP.md`, `docs/mcp-sandboxing.md`, `docs/providers.md`, `docs/kubernetes.md`, GitHub issue/PR templates, and Dependabot configuration.

### Changed

- Updated `bifrostctl` (`2.0.0`) and the Web UI (`orchestrator/ui/index.html`) to render dynamic provider names, dry-run badges, pending proposals, and compute resources across all nine backup providers.
- Hardened `Dockerfile` with OpenTofu `SHA256SUMS` verification and multi-provider module bundling.
- Parameterized Grafana admin credentials (`GRAFANA_ADMIN_USER`, `GRAFANA_ADMIN_PASSWORD`) and added the optional hardened `mcp` Compose profile in `docker-compose.yml`.
- Expanded `.github/workflows/ci.yml` to test Python 3.11 and 3.12, `ruff`, all OpenTofu provider modules, Helm lint/template, Compose profiles, and both Docker images.

### Fixed

- Continued passive primary health checks while in `FAILED_OVER` mode so operators and recovery notifications detect when the primary returns without triggering another failover.
- Resolved Web UI failback deadlock where the failback button could remain permanently disabled when `primary.up` was unknown or false during `failed_over` mode.
- Required operator authentication (`X-Bifrost-Token: UI_TOKEN`) on `POST /api/plan` to prevent unauthenticated OpenTofu plan refreshes.
- Removed external Google Fonts links from `orchestrator/ui/index.html` for full offline/air-gapped operation and added strict HTTP security headers (`Content-Security-Policy`, `X-Frame-Options`, `X-Content-Type-Options`, `Referrer-Policy`).
- Fixed Windows compatibility in unit tests for subprocess shims and file permission checks.

## [1.0.0] - 2026-03-01

### Added

- Automated failover orchestrator (`orchestrator/failover.py`) monitoring an AWS primary endpoint, provisioning an OVHcloud backup server with OpenTofu, verifying `/health`, and switching a Cloudflare DNS A record.
- Operator-initiated failback with primary health verification, TTL drain window, and automatic backup teardown.
- Operator Web UI (`orchestrator/webui.py`, `orchestrator/ui/index.html`) and `bifrostctl` CLI with live topology, OpenTofu resource blueprint, event log, and readiness checks (`config check`).
- Docker Compose control node bundling VictoriaMetrics, vmagent, vmalert, Alertmanager, blackbox exporter, and Grafana with a provisioned dashboard and six PromQL alert rules.
- GitHub Actions CI pipeline and unit test suite (`tests/test_failover.py`, `tests/test_cli.py`).
