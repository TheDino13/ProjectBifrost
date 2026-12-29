# Security policy

## Supported versions

Security fixes are released for the latest minor version of Project Bifrost.

| Version | Supported |
|---|---|
| `2.0.x` | Yes |
| `1.0.x` | No (upgrade to `2.0.x`) |

## Reporting a vulnerability

Do **not** report security vulnerabilities in public GitHub issues, pull requests, or discussions.

To report a vulnerability privately, open a [GitHub Security Advisory](https://github.com/TheDino13/ProjectBifrost/security/advisories/new) on this repository. Include:

- A description of the issue and its potential impact.
- Exact steps or a minimal proof of concept to reproduce the finding.
- Affected components, versions, or configuration options (for example, `orchestrator/webui.py`, `bifrost_mcp/sandbox.py`, or a specific provider module).
- Any suggested fix or mitigation, if you have one.

Maintainers aim to acknowledge reports within 72 hours and provide status updates as fixes are developed. Coordinated disclosure happens after a patched release is available.

## Security model summary

Project Bifrost automates infrastructure provisioning and DNS changes during outages. Its security design focuses on limiting network exposure, separating human and AI privileges, and protecting cloud credentials.

### Network isolation and localhost bindings

- Every exposed port in `docker-compose.yml` binds to `127.0.0.1` (`8080` Web UI/API, `3000` Grafana, `9093` Alertmanager, `8428` VictoriaMetrics, and optional `8081` MCP HTTP).
- The orchestrator HTTP server does not terminate TLS. Reach it remotely through an SSH tunnel, `kubectl port-forward`, or a TLS-terminating reverse proxy with authentication.
- Web UI responses include `Content-Security-Policy`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, and `Cache-Control: no-store`. The dashboard uses only local assets with no external CDN or font requests.

### Token separation (`UI_TOKEN` vs `MCP_PROPOSE_TOKEN`)

Project Bifrost separates human operator credentials from AI-agent proposal credentials:

| Token | Allowed endpoints | Rejected endpoints |
|---|---|---|
| `UI_TOKEN` | `POST /api/failback`, `POST /api/plan`, `POST /api/drill`, `POST /api/proposals`, `POST /api/proposals/<id>/approve`, `POST /api/proposals/<id>/reject` | None (full operator control) |
| `MCP_PROPOSE_TOKEN` | `POST /api/proposals` (only when `BIFROST_MCP_POLICY=propose`) | `POST /api/failback`, `POST /api/plan`, `POST /api/drill`, `POST /api/proposals/<id>/approve`, `POST /api/proposals/<id>/reject` (strictly rejected with HTTP `401`) |

All token comparisons use constant-time `hmac.compare_digest`. Leaving `UI_TOKEN` empty puts both the Web UI and CLI into read-only mode.

### Zero-secret MCP sandbox

The optional AI-agent server (`bifrost_mcp/`) enforces defense in depth:

- **Zero third-party Python dependencies** (standard library only) and no `subprocess`, shell, or OpenTofu access.
- **Fail-closed policy**: defaults to `readonly`; opt-in `propose` mode creates human-gated proposals only and cannot approve or execute mutations.
- **Endpoint allowlist and SSRF protection**: only allowlisted orchestrator routes are reachable; cloud metadata hosts (`169.254.169.254`, `169.254.170.2`, `metadata.google.internal`, `metadata.goog`, `fd00:ec2::254`), link-local IPs, non-HTTP(S) schemes, and embedded URL credentials are blocked.
- **Input, output, and rate guardrails**: strict JSON Schema validation (`additionalProperties: false`, control-character rejection), separate sliding-window rate limits for read and propose calls, recursive secret redaction across responses and JSONL audit logs, and `Origin` header validation (DNS-rebinding protection) on Streamable HTTP.
- **Container isolation (`Dockerfile.mcp`)**: runs as non-root UID/GID `65532` with `read_only: true`, `cap_drop: [ALL]`, and `no-new-privileges: true`. Never mount `.env`, `tofu/`, or `data/`, and never pass `UI_TOKEN` or cloud credentials into the MCP container.

See [docs/mcp-sandboxing.md](docs/mcp-sandboxing.md) for the full threat model and deployment hardening checklist.

### OpenTofu state and secret storage

- `.env` holds cloud API keys, DNS tokens, and `UI_TOKEN`. Keep permissions restrictive (`chmod 600 .env`) and never commit `.env` to Git.
- `terraform.tfstate` records resource IDs, IP addresses, and provider metadata. Never commit state files, never delete state while a backup instance exists, and use an encrypted remote backend (`tofu/backend.tf.example`) outside your primary cloud for production deployments.
- `Dockerfile` verifies the downloaded OpenTofu release archive against the upstream `SHA256SUMS` file at image build time.
- Change the default Grafana password (`GRAFANA_ADMIN_PASSWORD`) before using the monitoring stack outside local evaluation.
