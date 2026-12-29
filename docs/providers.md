# Multi-cloud compute, DNS, cloud-init, and remote state

Project Bifrost v2.0 decouples failover from any single cloud vendor. You can monitor any HTTP(S) primary service (`PRIMARY_PROVIDER`), provision a backup server on any of nine OpenTofu compute providers (`BACKUP_PROVIDER`), and update DNS through any of five pluggable DNS providers (`DNS_PROVIDER`).

## Compute backup providers (`BACKUP_PROVIDER`)

The orchestrator resolves the OpenTofu module directory in this order (`orchestrator/failover.py:resolve_tofu_dir`):

1. Explicit `TOFU_DIR` environment variable, if set.
2. `tofu/providers/<BACKUP_PROVIDER>/` (default `BACKUP_PROVIDER=ovh`).
3. Legacy `tofu/` directory fallback.

Each provider module reads credentials from standard environment variables, restricts inbound traffic to TCP `80` and `443`, runs `cloud-init`, and exports `output "backup_ip"`.

| `BACKUP_PROVIDER` | Provider & version | Required auth env vars | Required `TF_VAR_*` | Default location & size | Firewall |
|---|---|---|---|---|---|
| `ovh` | `ovh/ovh` `~> 2.26` | `OVH_ENDPOINT`, `OVH_APPLICATION_KEY`, `OVH_APPLICATION_SECRET`, `OVH_CONSUMER_KEY`, `OVH_PROJECT_ID` | `service_name` (mapped automatically from `OVH_PROJECT_ID`); SSH key `bifrost-key` in project (`TF_VAR_ssh_key_name`) | `GRA11`, `b3-8`, `Ubuntu 24.04` | `ufw` via `cloud-init` |
| `hetzner` | `hetznercloud/hcloud` `~> 1.49` | `HCLOUD_TOKEN` | *(none)* | `fsn1`, `cx22`, `ubuntu-24.04` | `hcloud_firewall` + `ufw` |
| `digitalocean` | `digitalocean/digitalocean` `~> 2.40` | `DIGITALOCEAN_TOKEN` | *(none)* | `fra1`, `s-1vcpu-2gb`, `ubuntu-24-04-x64` | `digitalocean_firewall` + `ufw` |
| `aws` | `hashicorp/aws` `~> 5.70` | `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | *(none)* | `eu-central-1`, `t3.small`, Ubuntu 24.04 AMI | `aws_security_group` + `ufw` |
| `gcp` | `hashicorp/google` `~> 6.0` | `GOOGLE_APPLICATION_CREDENTIALS` (or ADC) | `TF_VAR_project_id` | `europe-west3` / `europe-west3-a`, `e2-small` | `google_compute_firewall` + `ufw` |
| `azure` | `hashicorp/azurerm` `~> 4.0` | `ARM_CLIENT_ID`, `ARM_CLIENT_SECRET`, `ARM_SUBSCRIPTION_ID`, `ARM_TENANT_ID` | `TF_VAR_ssh_public_key` | `westeurope`, `Standard_B2s` | Azure NSG + `ufw` |
| `vultr` | `vultr/vultr` `~> 2.23` | `VULTR_API_KEY` | *(none)* | `fra`, `vc2-1c-2gb`, OS `2284` (Ubuntu 24.04) | `vultr_firewall_group` + `ufw` |
| `linode` | `linode/linode` `~> 2.29` | `LINODE_TOKEN` | *(none)* | `eu-central`, `g6-nanode-1`, `linode/ubuntu24.04` | `linode_firewall` + `ufw` |
| `scaleway` | `scaleway/scaleway` `~> 2.48` | `SCW_ACCESS_KEY`, `SCW_SECRET_KEY`, `SCW_DEFAULT_PROJECT_ID` | *(none)* | `fr-par-1`, `DEV1-S`, `ubuntu_noble` | `scaleway_instance_security_group` + `ufw` |

> [!IMPORTANT]
> Never choose the same cloud provider and region for `BACKUP_PROVIDER` as your primary service, and never host the Bifrost control node inside your primary cloud.

Every provider module also accepts `TF_VAR_cloud_init_file` to select a custom `cloud-init` template (see [Cloud-init templates](#cloud-init-templates)).

### Example: switching to Hetzner Cloud

Set these values in `.env`:

```dotenv
PRIMARY_PROVIDER=AWS
BACKUP_PROVIDER=hetzner
HCLOUD_TOKEN=your-hetzner-cloud-api-token
TF_VAR_location=fsn1
TF_VAR_server_type=cx22
```

Then validate readiness with `bifrostctl config check` and inspect the planned resources with `bifrostctl infra plan`.

## Adding a custom compute provider (`_template`)

To integrate another OpenTofu provider (such as Exoscale, Oracle Cloud, or Proxmox), start from `tofu/providers/_template/`:

1. Copy the template directory:

   ```bash
   cp -r tofu/providers/_template tofu/providers/mycloud
   ```

2. Edit `tofu/providers/mycloud/main.tf` and `variables.tf` to fulfill the four-point Bifrost contract:
   - Read credentials only from environment variables (never hardcode secrets).
   - Boot a VM using `var.cloud_init_file != "" ? var.cloud_init_file : "${path.module}/../../../cloud-init/init.yaml"`.
   - Restrict inbound traffic to TCP `80` and `443`.
   - Export `output "backup_ip"` as a string containing the public IPv4 address.
3. Validate the module locally:

   ```bash
   cd tofu/providers/mycloud
   tofu fmt -check -diff
   tofu init -backend=false -input=false
   tofu validate
   ```

4. Set `BACKUP_PROVIDER=mycloud` in `.env` and run `bifrostctl infra plan --refresh` to verify the blueprint.

See [CONTRIBUTING.md](../CONTRIBUTING.md) if you want to submit your provider module upstream.

## Pluggable DNS providers (`DNS_PROVIDER`)

DNS updates are implemented in `orchestrator/dns_providers.py` using only `requests` and the Python standard library (including AWS Signature Version 4 signing for Route 53). Every provider validates that the target IP is a valid IPv4 address before issuing an API call.

Set the domain name with `DNS_DOMAIN` (takes precedence) or `CF_DOMAIN` (v1 backward-compatible fallback).

| `DNS_PROVIDER` | Required env vars | Optional env vars | Notes |
|---|---|---|---|
| `cloudflare` *(default)* | `CF_API_TOKEN`, `CF_ZONE_ID`, `CF_RECORD_ID`, `CF_DOMAIN` (or `DNS_DOMAIN`) | `DNS_TTL` | Updates the existing A record with `proxied: false` (DNS only). |
| `route53` | `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `ROUTE53_HOSTED_ZONE_ID`, `DNS_DOMAIN` (or `CF_DOMAIN`) | `AWS_SESSION_TOKEN`, `DNS_TTL` | Uses `ChangeResourceRecordSets` (`UPSERT` A record) with built-in SigV4. Do not host your DNS on AWS if your primary is also AWS without considering regional/account blast radius. |
| `hetzner` | `HETZNER_DNS_API_TOKEN`, `HETZNER_DNS_ZONE_ID`, `HETZNER_DNS_RECORD_ID` | `HETZNER_DNS_RECORD_NAME` (defaults to leftmost label of domain), `DNS_TTL` | Updates Hetzner DNS API v1 (`https://dns.hetzner.com/api/v1/records/<id>`). |
| `digitalocean` | `DO_API_TOKEN`, `DO_DNS_DOMAIN` (apex zone, e.g. `example.com`), `DO_DNS_RECORD_ID` | `DNS_TTL` | Updates DigitalOcean DNS API v2 record `type: A`. |
| `webhook` | `DNS_WEBHOOK_URL` | `DNS_WEBHOOK_TOKEN` (`Authorization: Bearer <token>`), `DNS_WEBHOOK_METHOD` (`POST`, `PUT`, or `PATCH`, default `POST`) | Sends JSON `{"domain": "...", "record_type": "A", "ip": "...", "ttl": 60}` to any custom DNS automation endpoint. |

## Cloud-init templates

Set `TF_VAR_cloud_init_file` in `.env` (for example, `/app/cloud-init/docker-compose.yaml` in Docker, or an absolute/relative host path when running without Docker) to control what boots on the backup VM.

> [!WARNING]
> The default template (`cloud-init/init.yaml`) is a minimal demo `nginx` stub serving static text (`Bifrost backup node active`) and `/health`. Replace or customize a template with your actual application before deploying to production.

| Template | Purpose | Readiness notes |
|---|---|---|
| `cloud-init/init.yaml` *(default)* | Demo `nginx` server with `/health` and `ufw` (`80`, `443`). | Fast boot (~30–60 s). Customize for production workloads. |
| `cloud-init/docker-compose.yaml` | Installs `docker.io` + `docker-compose-v2` and launches `/opt/bifrost-app/docker-compose.yml`. | Replace the sample `nginx:1.27-alpine` image with your app container exposing HTTP port `80` and `/health` (`HTTP 200`). |
| `cloud-init/caddy-https.yaml` | Installs Caddy with automatic Let's Encrypt TLS on ports `80`/`443`. | Serves `:80 /health` by raw IP so Bifrost verifies readiness before DNS switches; update `failover.example.com` and add `reverse_proxy` to your backend. |
| `cloud-init/k3s.yaml` | Installs single-node K3s and auto-applies `/var/lib/rancher/k3s/server/manifests/bifrost-workload.yaml` (`Deployment`, `Service`, `Ingress`). | Set `BACKUP_READY_TIMEOUT_SEC=420` (or higher) to allow time for K3s and Traefik ingress startup. |

## Remote OpenTofu state (`tofu/backend.tf.example`)

By default, OpenTofu writes state locally to `terraform.tfstate` inside the active provider directory (persisted on the host via `./tofu:/app/tofu` in Docker Compose, or a PVC in Kubernetes).

For production or multi-host recovery, configure a remote state backend:

1. Copy `tofu/backend.tf.example` into your active provider directory as `backend.tf`:

   ```bash
   cp tofu/backend.tf.example tofu/providers/hetzner/backend.tf
   ```

2. Uncomment one backend block in `backend.tf`:
   - **S3-compatible object storage** (Cloudflare R2, MinIO, Backblaze B2, Scaleway Object Storage)
   - **Google Cloud Storage (`gcs`)**
   - **HTTP state backend** (GitLab Terraform/OpenTofu state or self-hosted state server)
3. Export the backend credentials in `.env` (or your Kubernetes Secret) and run `tofu init -migrate-state`.

Never store OpenTofu state inside the primary cloud you are protecting—if that cloud goes down, the orchestrator will not be able to lock or read state during failover.
