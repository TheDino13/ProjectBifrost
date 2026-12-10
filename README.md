# Project Bifrost
**Automated Multi-Cloud Failover System**

Primary provider: AWS | Backup provider: OVHcloud | DNS: Cloudflare

Project Bifrost monitors a service running on AWS and, after a sustained outage, automatically provisions a backup server on OVHcloud with OpenTofu, waits until it is healthy and redirects traffic to it by updating a Cloudflare DNS record. The whole control node (orchestrator, monitoring and alerting) starts with one `docker compose up -d`. The operator works with one tool, the `bifrostctl` CLI, which sets up the configuration, checks that everything is installed correctly, shows the infrastructure and the blueprint of the backup from `tofu plan`, follows the failover live and returns traffic to AWS. The same information is shown in a web interface for a browser on another computer. Alerts reach the operator through Alertmanager. The system is built only from open-source components.

**Stack:** Python · OpenTofu · cloud-init · Cloudflare API · Docker Compose · VictoriaMetrics · vmagent · vmalert · Alertmanager · blackbox exporter · Grafana · GitHub Actions

---

## 1. Project structure

```
bifrost/
├── orchestrator/
│   ├── failover.py            # orchestrator: detection, failover, failback, events, metrics
│   ├── webui.py               # HTTP server: operator web interface + JSON API (standard library)
│   ├── ui/index.html          # dashboard page: live route, detection, phases, events, failback
│   ├── bifrostctl.py          # operator CLI: config init/check/show, system, infra map/plan, events, failback, guide
│   └── requirements.txt
├── tofu/
│   ├── main.tf                # OVHcloud backup server, output backup_ip
│   └── variables.tf           # project, region, flavor, image, SSH key name
├── cloud-init/
│   └── init.yaml              # initialization of the backup server (nginx, /health)
├── monitoring/
│   ├── scrape.yml             # vmagent scrape configuration
│   ├── blackbox/blackbox.yml  # HTTP probe module
│   ├── vmalert/alerts.yml     # alert rules (PromQL)
│   ├── alertmanager/alertmanager.yml   # routing of alerts to PagerDuty / Opsgenie / webhook
│   └── grafana/               # provisioned data source and dashboard
├── tests/
│   ├── test_failover.py       # unit tests: failover, failback, web interface (pytest)
│   ├── test_cli.py            # tests of bifrostctl against the real HTTP server
│   └── fixtures/              # real `tofu show -json` plan and `tofu apply -json` events
├── data/                      # runtime files: log and failover events (bind-mounted into the container)
├── demo_cli.py                # renders a sample bifrostctl screen without cloud access
├── Dockerfile                 # orchestrator image (Python 3.12 + OpenTofu 1.10.7 + bifrostctl)
├── docker-compose.yml         # the whole control node
├── .github/workflows/ci.yml   # CI: tests, tofu, compose, alert rules, Docker image
├── .env.example               # all configuration variables
└── README.md
```

## 2. Required environment

| Component | Version | Notes |
|---|---|---|
| Docker Engine + Compose v2 | recent | recommended way to run the control node |
| Python | 3.11 or newer | only for running without Docker and for the tests |
| OpenTofu | 1.6 or newer (image uses 1.10.7) | included in the image; on `PATH` as `tofu` when running without Docker |
| AWS | any EC2 instance with a web server | must answer `HTTP 200` on the health path |
| OVHcloud Public Cloud | project + API application key, secret and consumer key (rights on `/cloud/project/<id>` and `/cloud/project/<id>/*`) + SSH public key registered in the project | backup server is created on demand |
| Cloudflare | DNS zone + API token with *Zone → DNS → Edit* | A record with proxy disabled |

The control node must **not** run at the primary provider (AWS) – it has to survive the outage it reacts to. No database is needed; the orchestrator keeps its state in memory and writes events to files (section 6).

## 3. External libraries and dependencies

| Dependency | Used by | License |
|---|---|---|
| requests | orchestrator | Apache 2.0 |
| prometheus-client | orchestrator (metrics endpoint) | Apache 2.0 |
| rich | bifrostctl (terminal rendering) | MIT |
| pytest | tests | MIT |
| python `3.12-slim` image | orchestrator container | PSF / Debian |
| OpenTofu `1.10.7` | provisioning | MPL 2.0 |
| ovh/ovh provider `~> 2.26` (validated with 2.26.0) | provisioning | MPL 2.0 |
| cloud-init | backup server initialization (part of the Ubuntu image) | Apache 2.0 / GPLv3 |
| VictoriaMetrics, vmagent, vmalert `v1.101.0` | metrics storage, collection, alert rules | Apache 2.0 |
| prom/alertmanager `v0.27.0` | alert routing | Apache 2.0 |
| prom/blackbox-exporter `v0.25.0` | HTTP probes | Apache 2.0 |
| Grafana `10.4.0` | dashboard | AGPL 3.0 |
| nginx (on the backup server) | web server | BSD-2-Clause |

## 4. Configuration

All configuration is given by environment variables. Copy `.env.example` to `.env` in the project root and fill it in (Docker Compose reads it automatically):

| Variable | Description | Default |
|---|---|---|
| `PRIMARY_ENDPOINT` | health check URL of the primary (AWS) service | required |
| `CF_API_TOKEN` | Cloudflare API token with DNS edit permission | required |
| `CF_ZONE_ID`, `CF_RECORD_ID` | Cloudflare zone and A record to update | required |
| `CF_DOMAIN` | domain name that is redirected | required |
| `OVH_PROJECT_ID` | ID of the OVHcloud Public Cloud project (passed to OpenTofu as `service_name`) | required |
| `OVH_APPLICATION_KEY`, `OVH_APPLICATION_SECRET`, `OVH_CONSUMER_KEY` | OVHcloud API credentials (read by the OVH provider from the environment) | required |
| `OVH_ENDPOINT` | OVHcloud API endpoint | `ovh-eu` |
| `CHECK_INTERVAL_SEC` | interval between health checks | 30 |
| `FAILURE_THRESHOLD` | consecutive failed checks before failover | 3 |
| `HEALTH_TIMEOUT_SEC` | timeout of one health check | 10 |
| `DNS_TTL` | TTL of the A record set during failover | 60 |
| `BACKUP_READY_TIMEOUT_SEC` | max. time to wait for the backup `/health` | 300 |
| `METRICS_PORT` | port of the orchestrator metrics endpoint | 9108 |
| `PRIMARY_IP` | IP the A record returns to on failback | host of `PRIMARY_ENDPOINT` |
| `FAILBACK_DRAIN_SEC` | wait after DNS points back to AWS before the backup is removed | `DNS_TTL` |
| `UI_HOST`, `UI_PORT` | address of the web interface / API inside the process (in Docker fixed to `0.0.0.0:8080` inside the container) | `127.0.0.1`, 8080 |
| `UI_HOST_PORT` | port on the host (always bound to `127.0.0.1`) where the web interface is published | 8080 |
| `GRAFANA_HOST_PORT` | port on the host (always bound to `127.0.0.1`) where Grafana is published | 3000 |
| `UI_TOKEN` | token required for operator actions (web and CLI); empty = view only | empty |
| `ORCHESTRATOR_METRICS_TARGET` | where vmagent scrapes the orchestrator | `orchestrator:9108` |
| `TOFU_DIR` | path to the OpenTofu module (without Docker) | `../tofu` |

**OpenTofu variables.** Region `GRA11`, flavor `b3-8`, image `Ubuntu 24.04` and the SSH key name can be changed in `tofu/variables.tf` or with `TF_VAR_<name>` in `.env`. Flavors differ between regions; `bifrostctl config check` verifies that the flavor exists in the region. Instances on the OVHcloud public network have no provider-side firewall, so cloud-init enables the host firewall (ufw: only tcp 80, tcp 443 and ping). The module uses `ovh_cloud_project_instance`, which the provider marks as deprecated in favour of `ovh_cloud_instance`; it is kept because it assigns the public IPv4 address directly (`network { public = true }`).

**SSH key at OVHcloud.** The provider requires an SSH key for the instance. Register your SSH public key in the OVHcloud Public Cloud project under the name `bifrost-key` (OVHcloud Control Panel → Public Cloud → SSH keys), or register it under another name and set `TF_VAR_ssh_key_name`.

**Cloudflare record:** create the A record for `CF_DOMAIN` manually, pointing to the AWS server, with TTL 60 and *Proxy status: DNS only*. Its ID can be read with:
```bash
curl -s -H "Authorization: Bearer $CF_API_TOKEN" \
  "https://api.cloudflare.com/client/v4/zones/$CF_ZONE_ID/dns_records?name=$CF_DOMAIN" | python3 -m json.tool
```

**Alerts:** edit `monitoring/alertmanager/alertmanager.yml` – uncomment the PagerDuty, Opsgenie or webhook receiver and set `route.receiver` to it. Without a receiver, alerts are only visible in the Alertmanager UI.

## 5. How to run

### With Docker (recommended)
```bash
cp .env.example .env                                  # fill in the values
docker compose up -d --build                          # orchestrator + monitoring + alerting
docker compose logs -f orchestrator                   # log of the orchestrator
docker compose exec orchestrator bifrostctl config check   # readiness check
docker compose exec orchestrator bifrostctl system watch    # live view in the terminal
```

| Service | Address (on the control node, default ports) |
|---|---|
| Web interface + API | http://127.0.0.1:8080 (`UI_HOST_PORT`) |
| Grafana | http://127.0.0.1:3000 (`GRAFANA_HOST_PORT`; admin / bifrost – change the password for any use beyond a local test) |
| Alertmanager | http://127.0.0.1:9093 |
| VictoriaMetrics | http://127.0.0.1:8428 |

All ports are published on `127.0.0.1` only. From your own computer use an SSH tunnel:
```bash
ssh -L 8080:127.0.0.1:8080 -L 3000:127.0.0.1:3000 -L 9093:127.0.0.1:9093 user@control-node
```

The OpenTofu state (`tofu/terraform.tfstate`) and the event files (`data/`) are bind-mounted from the host, so they survive a rebuild of the container. **Never delete the state while a backup server exists** – OpenTofu would lose track of it.

### Without Docker
```bash
set -a; . ./.env; set +a
ORCHESTRATOR_METRICS_TARGET=host.docker.internal:9108 \
  docker compose up -d victoriametrics blackbox vmagent vmalert alertmanager grafana   # optional monitoring
cd orchestrator
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python failover.py                                    # runs tofu init once at startup
python bifrostctl.py system watch                     # in a second terminal
```

### CLI (`bifrostctl`)
The CLI follows the [cli.style](https://cli.style) conventions: `bifrostctl <noun> <verb> [target]`, data on stdout and messages on stderr, `--json` on every data command, documented exit codes, and no secrets in arguments.

| Command | What it does |
|---|---|
| `config init` | creates `.env` step by step (asks only at a terminal, every question has a flag; finds the DNS record ID itself; generates `UI_TOKEN`) |
| `config check` (alias `doctor`) | readiness check: configuration, Cloudflare token and record, OVHcloud credentials, region and flavor, primary health, orchestrator, OpenTofu plan, Alertmanager receiver, control node not in AWS (`--offline` skips network checks) |
| `config show` | effective configuration and where every value comes from (flag, environment, `.env`, user config, default) |
| `system status` / `system watch` | current state / live dashboard: map, failover steps, blueprint, checks |
| `system wait <mode>` | blocks until a mode is reached, for scripts (`--timeout 15m`) |
| `infra map` | topology with the active route of the traffic |
| `infra plan` | blueprint of the backup from `tofu plan`; during a failover each resource shows ○ planned → ◐ creating → ✓ created (`--refresh` runs the plan again) |
| `events list` | failovers and failbacks (`--limit`, `--plain`, `--json`) |
| `failback start` | return to AWS; `--preview` shows the concrete changes, asks for confirmation at a terminal, `--yes` in scripts |
| `guide [topic]` | built-in guide: install, run, failover, failback, alerts, cloudflare, ovh, primary, outage |
| `version` | version information (`--json`) |

Exit codes: `0` success, `1` runtime failure (`retryable` in JSON errors), `2` invalid usage or missing input without a terminal, `3` wrong or missing operator token, `4` not found, `5` precondition failed (e.g. failback before failover, failed readiness checks), `130`/`143` interrupted. With `--json`, errors are one object on stderr: `{"error": {"code", "exit_code", "message", "run", "retryable"}}`.

Configuration precedence: flags, environment variables, the project `.env` (current or parent folder), `~/.config/bifrost/config.env`, built-in defaults. The operator token comes from `UI_TOKEN`/`BIFROST_TOKEN`, `--token-file` or `--token-stdin`, never from an argument.

```bash
alias bctl='docker compose exec orchestrator bifrostctl'
bctl config check
bctl infra plan
bctl system watch
bctl failback start --preview
```

`python demo_cli.py` renders a sample `bifrostctl` screen with invented data and needs no cloud access.

### Tests
```bash
pip install -r orchestrator/requirements.txt pytest
python -m pytest tests       # 29 tests, no cloud access needed
```

### Cleanup
```bash
cd tofu && TF_VAR_service_name=$OVH_PROJECT_ID tofu destroy -auto-approve
```
(or `bifrostctl failback start`, which also points the record back to AWS).

### Kubernetes
The image can also run in Kubernetes; this is not part of the project, but keep in mind: run exactly **one** replica with `strategy: Recreate` (two orchestrators would both fail over – split-brain), keep `tofu/` state and `/data` on a persistent volume (or move the OpenTofu state to a remote backend), keep the API internal (`kubectl port-forward`), and do not run the cluster at the primary provider.

## 6. Data and output files

| File | Where | Content |
|---|---|---|
| `bifrost.log` | `data/` (Docker) or `orchestrator/` | text log of all checks and failover steps |
| `failover_events.json` | `data/` (Docker) or `orchestrator/` | one JSON line per completed failover (timestamps, phase durations) or failback |
| `terraform.tfstate` | `tofu/` | OpenTofu state of the backup server (do not delete while it exists) |
| `/metrics` | `:9108/metrics` | orchestrator metrics for vmagent |
| `/api/status` | `127.0.0.1:8080/api/status` | current state as JSON (web interface and CLI) |

## 7. Failover sequence

0. At startup the orchestrator runs `tofu init` and `tofu plan`, so the blueprint of the backup is known before any failure.
1. The orchestrator checks `PRIMARY_ENDPOINT` every `CHECK_INTERVAL_SEC` seconds (HTTP 200 = healthy).
2. After `FAILURE_THRESHOLD` consecutive failures the failover starts.
3. OpenTofu creates the OVHcloud server (the firewall is set by cloud-init, see section 4; `tofu apply -json`; the progress of every resource is shown in the CLI and the web interface); cloud-init installs nginx and the `/health` file.
4. The orchestrator waits until `http://<backup-ip>/health` answers 200.
5. The Cloudflare A record is changed to the backup IP (TTL 60 s).
6. The event with all phase durations is written to `failover_events.json`; the primary is no longer checked, only the backup.

**Return to the primary (failback)** is started by the operator – button *Return traffic to primary* in the web interface or `bifrostctl failback start` (requires `UI_TOKEN`):
1. the primary health check must pass;
2. the A record is changed back to `PRIMARY_IP`;
3. the orchestrator waits `FAILBACK_DRAIN_SEC` so that clients with the cached record can still use the backup;
4. the backup is removed with `tofu destroy`, a `FAILBACK_COMPLETED` event is written and monitoring starts again.

## 8. Alerting

vmalert evaluates `monitoring/vmalert/alerts.yml` against VictoriaMetrics and sends firing alerts to Alertmanager, which groups them and pages the configured receiver. Alerts are resolved automatically when the condition ends (e.g. after failback).

| Alert | Condition | Severity |
|---|---|---|
| `OrchestratorDown` | no metrics from the orchestrator for 2 min | critical |
| `PrimaryDown` | blackbox probe of AWS fails for 1 min (muted during failover) | warning |
| `FailoverInProgress` | `bifrost_state == 1` | critical |
| `ServingFromBackup` | `bifrost_state == 2` for 1 min – failback needed | critical |
| `BackupUnhealthy` | on backup and `bifrost_backup_up == 0` for 2 min | critical |
| `DomainDown` | public domain fails for 3 min | critical |

## 9. Operator interfaces

The web interface (`http://127.0.0.1:8080`) shows the current route of the traffic with moving packets (clients → Cloudflare → AWS or OVHcloud), the failover sequence step by step, the backup blueprint with the live status of every OpenTofu resource, the failure detection, the last 60 health checks and the event log. `bifrostctl` shows the same in the terminal. Both are clients of one API served by `webui.py` (`GET /api/status`, `GET /api/health`, `POST /api/failback`, `POST /api/plan`).

- Viewing needs no token. The failback action requires the header `X-Bifrost-Token` equal to `UI_TOKEN`; without `UI_TOKEN` both interfaces are read-only.
- The API has no HTTPS of its own – keep it on localhost and use SSH (or a reverse proxy with TLS).

## 10. Continuous integration

`.github/workflows/ci.yml` runs on every push and pull request: the unit tests, `tofu fmt -check` and `tofu validate`, `docker compose config`, validation of the alert rules (`vmalert -dryRun`) and the Alertmanager configuration (`amtool check-config`), a YAML/JSON syntax check, and a build of the Docker image with a check that `tofu` and `bifrostctl` work inside it.

## 11. Implementation status

| Component | Status |
|---|---|
| Python orchestrator (detection, failover, events, metrics) | Complete |
| OpenTofu OVHcloud module | Complete; validated with provider 2.26.0 and applied in a real OVHcloud project |
| Backup readiness check before DNS change | Complete |
| Cloudflare DNS integration | Complete |
| VictoriaMetrics + vmagent + blackbox + Grafana dashboard | Complete |
| Alerting (vmalert + Alertmanager, 6 rules) | Complete (rules and config validated) |
| cloud-init initialization | Complete |
| Docker image and Compose deployment of the control node | Complete |
| Operator web interface (live route, phases, events, failback) | Complete |
| CLI `bifrostctl` (setup, readiness check, map, blueprint, live view, failback, guide) | Complete |
| Backup blueprint from `tofu plan` and live OpenTofu progress | Complete |
| CI pipeline (GitHub Actions) | Complete |
| Unit tests (failover, failback, web interface, CLI, OpenTofu parsing) | Complete (29 tests) |
| Data replication between providers | Not implemented (out of scope, stateless service) |
| Failback (OVHcloud → AWS) | Operator-initiated (web or CLI), not automatic (by design) |
| Persistent orchestrator state across restarts | Not implemented (state kept in memory) |

## 12. License

MIT License, see LICENSE.
