# Kubernetes deployment and K3s backup workloads

Project Bifrost supports Kubernetes in two ways:

1. **Control node on Kubernetes**: Deploy the Bifrost orchestrator (and optional hardened MCP server) into an existing cluster using the Helm chart in `deploy/helm/bifrost/`.
2. **K3s backup node on failover**: Provision a single-node K3s cluster on demand during an outage using `cloud-init/k3s.yaml`.

## Prerequisites and placement rule

> [!IMPORTANT]
> Deploy the Bifrost control node in a cluster **outside** the primary cloud provider and region you are protecting. If your control node shares fate with your primary service, it cannot detect the outage or trigger failover.

You need:

- Kubernetes 1.26+ with a `NetworkPolicy`-capable CNI (such as Cilium or Calico) if keeping `networkPolicy.enabled=true`.
- Helm 3.12+.
- Container images built and pushed to your registry (or loaded into your cluster): `bifrost-orchestrator` (`Dockerfile`) and optionally `bifrost-mcp` (`Dockerfile.mcp`).

## Deploy the control node with Helm

1. Create a namespace and an external Kubernetes Secret for your cloud, DNS, and operator tokens (recommended over placing secrets in `values.yaml`):

   ```bash
   kubectl create namespace bifrost

   kubectl -n bifrost create secret generic bifrost-secrets \
     --from-literal=UI_TOKEN="$(openssl rand -hex 24)" \
     --from-literal=CF_API_TOKEN="your-cloudflare-token" \
     --from-literal=CF_ZONE_ID="your-zone-id" \
     --from-literal=CF_RECORD_ID="your-record-id" \
     --from-literal=HCLOUD_TOKEN="your-hetzner-token"
   ```

   If you plan to enable MCP in `propose` mode, add a **separate** `MCP_PROPOSE_TOKEN` key to `bifrost-secrets` and create a dedicated `bifrost-mcp-secret` containing `BIFROST_MCP_HTTP_TOKEN` and `BIFROST_MCP_PROPOSE_TOKEN` (never reuse `bifrost-secrets` for the MCP deployment).

2. Install the chart with your provider configuration:

   ```bash
   helm install bifrost deploy/helm/bifrost \
     --namespace bifrost \
     --set image.repository=ghcr.io/your-org/bifrost-orchestrator \
     --set image.tag=2.0.0 \
     --set providers.primary=AWS \
     --set providers.backup=hetzner \
     --set providers.dns=cloudflare \
     --set config.primaryEndpoint=https://primary.example.com/health \
     --set config.primaryIp=203.0.113.10 \
     --set config.dnsDomain=failover.example.com \
     --set secret.existingSecret=bifrost-secrets
   ```

3. Access the operator Web UI safely through `kubectl port-forward` (the Service is `ClusterIP` by default):

   ```bash
   kubectl -n bifrost port-forward svc/bifrost 8080:8080
   ```

   Open `http://127.0.0.1:8080` in your browser, or run `bifrostctl --url http://127.0.0.1:8080 system watch`.

## Split-brain prevention (`replicas: 1` and `Recreate`)

Running two Bifrost orchestrator replicas against the same target causes split-brain: both replicas observe failures concurrently, race on OpenTofu state, provision duplicate backup servers, and overwrite DNS records out of order.

To prevent this:

- `replicaCount` is intentionally **not exposed** in `deploy/helm/bifrost/values.yaml`.
- `deploy/helm/bifrost/templates/deployment.yaml` hardcodes `replicas: 1` and `strategy.type: Recreate` so Kubernetes terminates the old orchestrator pod before starting the replacement during upgrades.
- The orchestrator persists runtime state atomically to `/data/state.json` (`STATE_FILE`) and proposals to `/data/proposals.json` (`PROPOSALS_FILE`), recovering cleanly if a pod restarts mid-failover or while `FAILED_OVER`.

Never manually scale the orchestrator Deployment above 1 replica, and do not attach a HorizontalPodAutoscaler to it.

## Persistence: PVCs vs remote OpenTofu state

The Helm chart provisions two `ReadWriteOnce` PersistentVolumeClaims by default:

| Mount path | Helm value | Contents |
|---|---|---|
| `/data` | `persistence.data` (`1Gi`) | `state.json`, `proposals.json`, `failover_events.json`, `bifrost.log` |
| `/app/tofu` | `persistence.tofu` (`1Gi`) | Active OpenTofu provider directory and `terraform.tfstate` |

- Keep `persistence.data.enabled=true` so restarts preserve failover state, pending proposals, and event history.
- Keep `persistence.tofu.enabled=true` **unless** you mount a remote `backend.tf` (see `tofu/backend.tf.example` and [docs/providers.md](providers.md#remote-opentofu-state-tofubackendtfexample)). Losing `terraform.tfstate` while a backup server is running orphans that server in your backup cloud.

## NetworkPolicy, ServiceMonitor, and hardened MCP deployment

### NetworkPolicy (`networkPolicy.enabled: true`)

By default, `deploy/helm/bifrost/templates/networkpolicy.yaml` restricts traffic as follows:

- **Orchestrator pod**: Ingress to `config.uiPort` (`8080`) is allowed only from the MCP pod (when enabled) and peers listed in `networkPolicy.allowUiFrom` (`kubectl port-forward` continues to work without extra peers). Ingress to `config.metricsPort` (`9108`) is allowed from `networkPolicy.allowMetricsNamespaceSelector` (or same-namespace pods if unset).
- **MCP pod (when `mcp.enabled: true`)**: Ingress is restricted to port `8081` (`networkPolicy.allowMcpFrom`). Egress is strictly limited to cluster DNS (UDP/TCP `53`) and `orchestrator:8080`—blocking all internet access, cloud provider APIs, and cloud metadata endpoints (`169.254.169.254`).

### Prometheus Operator ServiceMonitor

To scrape `/metrics` with kube-prometheus-stack or VictoriaMetrics Operator, enable `ServiceMonitor`:

```bash
helm upgrade bifrost deploy/helm/bifrost -n bifrost --reuse-values \
  --set serviceMonitor.enabled=true \
  --set serviceMonitor.additionalLabels.release=kube-prometheus-stack
```

### Enabling the sandboxed MCP server in Kubernetes

1. Create a dedicated MCP Secret (never share `bifrost-secrets`):

   ```bash
   kubectl -n bifrost create secret generic bifrost-mcp-secret \
     --from-literal=BIFROST_MCP_HTTP_TOKEN="$(openssl rand -hex 24)"
   ```

   For `propose` mode, also add `--from-literal=BIFROST_MCP_PROPOSE_TOKEN="<same value as MCP_PROPOSE_TOKEN>"`.

2. Enable MCP in Helm (defaults to `mcp.policy=readonly`):

   ```bash
   helm upgrade bifrost deploy/helm/bifrost -n bifrost --reuse-values \
     --set mcp.enabled=true \
     --set mcp.image.repository=ghcr.io/your-org/bifrost-mcp \
     --set mcp.image.tag=2.0.0 \
     --set mcp.secret.existingSecret=bifrost-mcp-secret
   ```

3. Forward port `8081` locally to connect an MCP client over Streamable HTTP:

   ```bash
   kubectl -n bifrost port-forward svc/bifrost-mcp 8081:8081
   ```

The MCP pod enforces `automountServiceAccountToken: false`, `runAsNonRoot: true`, UID/GID `65532`, `readOnlyRootFilesystem: true`, `allowPrivilegeEscalation: false`, `capabilities.drop: [ALL]`, and `seccompProfile.type: RuntimeDefault` directly in `templates/mcp-deployment.yaml` so those guardrails cannot be weakened through `values.yaml`.

## Provisioning a single-node K3s backup on failover

If your application runs as Kubernetes manifests, you can boot a single-node K3s backup cluster on demand during failover using `cloud-init/k3s.yaml`:

1. Customize the embedded manifest at `/var/lib/rancher/k3s/server/manifests/bifrost-workload.yaml` inside a copy of `cloud-init/k3s.yaml`:
   - Replace the demo `nginx:1.27-alpine` container image with your application image.
   - Ensure your `Ingress` serves HTTP `200` on `/health` (port `80`) so Bifrost can verify readiness before switching DNS.
   - Include any required `Secret` or registry pull credentials via your preferred secrets bootstrap mechanism (never commit plain secrets to Git).
2. Configure Bifrost to use your K3s `cloud-init` file and increase the readiness timeout:

   ```dotenv
   TF_VAR_cloud_init_file=/app/cloud-init/k3s.yaml
   BACKUP_READY_TIMEOUT_SEC=420
   ```

3. Validate the OpenTofu plan with `bifrostctl infra plan --refresh` and verify a dry run or non-destructive drill (`bifrostctl drill start`) before relying on it in production.
