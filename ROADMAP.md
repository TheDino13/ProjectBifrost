# Roadmap

This document outlines planned directions for Project Bifrost after `2.0.0`. Priorities adapt to community feedback and real-world operator needs—open a [feature request](.github/ISSUE_TEMPLATE/feature_request.yml) or pull request to help shape what lands next.

## Near term (v2.1)

- **Multi-target monitoring**: Monitor and fail over multiple independent primary services and DNS records from a single control node, with isolated OpenTofu state workspaces per target.
- **Multi-vantage health quorum**: Require agreement from two or more probe locations (for example, external blackbox exporters) before declaring a primary outage, reducing false failovers caused by local network blips at the control node.
- **IPv6 (`AAAA`) failover**: Support provisioning dual-stack backup nodes and updating both `A` and `AAAA` DNS records across all pluggable DNS providers.
- **Pre- and post-failover hooks**: Configurable webhook or script hooks around provisioning, readiness, DNS switch, and teardown for database promotion, cache warming, or incident ticket creation.

## Medium term (v2.2)

- **Warm-standby and active-active modes**: Optional pre-provisioned standby instances or weighted DNS routing for workloads requiring sub-minute recovery time objectives (RTO).
- **OIDC / SSO authentication for Web UI and API**: Optional OpenID Connect login with role-based access control (`viewer` vs `operator`) alongside `UI_TOKEN` for team environments.
- **Encrypted state snapshot exports**: Scheduled backup hooks for local OpenTofu state and audit logs when a remote backend is not available.
- **Expanded MCP capabilities**: Read-only MCP resources for structured incident timelines and runbook verification prompts, keeping the zero-secret, human-gated sandbox invariant intact.

## Longer term (v3.0)

- **Signed external provider plugins**: Discoverable, checksum- and signature-verified community compute and DNS provider packs distributed outside the core repository.
- **High-availability control plane**: Leader-elected multi-replica control nodes (using distributed leases in etcd, Kubernetes Lease objects, or S3 conditional locks) so the control plane itself survives host loss without split-brain risk.
- **Stateful failover recipes**: Curated reference architectures and documentation for pairing Project Bifrost with asynchronous replication (PostgreSQL streaming replication, Litestream, S3/R2 object sync).
