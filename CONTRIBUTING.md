# Contributing to Project Bifrost

Thank you for your interest in contributing to Project Bifrost. This guide explains how to set up a local development environment, add compute or DNS providers, and submit clean pull requests.

## Development setup

Project Bifrost requires Python 3.11 or newer. You do not need cloud accounts to run the test suite or the local demo.

1. Clone the repository and create a virtual environment:

   ```bash
   git clone https://github.com/TheDino13/ProjectBifrost.git
   cd ProjectBifrost/bifrost
   python -m venv .venv
   ```

2. Activate the virtual environment:

   - **Linux / macOS:** `source .venv/bin/activate`
   - **Windows PowerShell:** `.\.venv\Scripts\Activate.ps1`

3. Install runtime and development dependencies:

   ```bash
   pip install -e ".[dev]"
   ```

   Or install directly from `orchestrator/requirements.txt`:

   ```bash
   pip install -r orchestrator/requirements.txt pytest ruff pyyaml
   ```

4. Run the unit tests and linter:

   ```bash
   python -m pytest -v tests
   ruff check orchestrator bifrost_mcp tests demo_cli.py
   ```

5. **Optional:** Preview the Web UI and `bifrostctl` locally without cloud credentials:

   ```bash
   python demo_cli.py failedover
   # In a second terminal:
   python orchestrator/bifrostctl.py --url http://127.0.0.1:8099 system watch
   ```

## Adding a compute provider

Backup compute providers live in `tofu/providers/<provider>/`. Use `tofu/providers/_template/` as your starting point.

1. Copy the template directory:

   ```bash
   cp -r tofu/providers/_template tofu/providers/<provider>
   ```

2. Implement `main.tf` and `variables.tf` following the Bifrost provider contract:
   - Read all credentials from standard provider environment variables. Never commit secrets or default tokens.
   - Provision a Linux VM that runs `cloud-init`, honoring `var.cloud_init_file` with a default of `${path.module}/../../../cloud-init/init.yaml`.
   - Restrict inbound traffic to TCP ports `80` and `443` (using a provider firewall/security group and/or `ufw` in `cloud-init`).
   - Export a single string output named `backup_ip` containing the server's public IPv4 address.
3. Validate the module locally with OpenTofu:

   ```bash
   cd tofu/providers/<provider>
   tofu fmt -check -diff
   tofu init -backend=false -input=false
   tofu validate
   ```

4. Wire the provider into the orchestrator and tooling:
   - Add its display name to `PROVIDER_LABELS`, its compute resource type to `INSTANCE_RESOURCE_TYPES`, and a summary formatter to `describe_resource()` in `orchestrator/failover.py`.
   - Add credential masking to `SECRETS` in `orchestrator/bifrostctl.py` and commented examples to `.env.example`.
   - Add unit tests for `describe_resource()` and `resolve_tofu_dir()` in `tests/test_providers.py`.
   - Add the provider to the `opentofu` job matrix in `.github/workflows/ci.yml`.
   - Document required environment variables and defaults in `docs/providers.md`.

## Adding a DNS provider

DNS providers live in `orchestrator/dns_providers.py` and keep dependencies minimal (Python standard library and `requests` only).

1. Implement `_update_<provider>(new_ip: str, ttl: int, cfg: dict[str, str] | None) -> tuple[bool, str]` in `orchestrator/dns_providers.py`.
2. Add the provider key to `SUPPORTED_DNS_PROVIDERS` and register it in `update_dns_record()`. IPv4 validation runs before your handler is called.
3. Add any new secret environment variables to `SECRETS` in `orchestrator/bifrostctl.py` and commented configuration to `.env.example`.
4. Add mocked unit tests (no live network calls) in `tests/test_providers.py`.
5. Document setup and required environment variables in `docs/providers.md`.

## Commit and pull request guidelines

- Follow [Conventional Commits](https://www.conventionalcommits.org/) for commit messages and PR titles (`feat:`, `fix:`, `docs:`, `test:`, `ci:`, `refactor:`).
- Keep pull requests focused on a single feature, provider, or bug fix.
- Add or update unit tests for every behavior change. Tests must pass on both Linux and Windows with zero live cloud calls.
- Ensure `ruff check` and `pytest -v tests` pass before opening a pull request.
- If you edit `bifrost_mcp/`, preserve the zero-dependency standard-library design and never weaken sandbox boundaries (fail-closed policy, route allowlist, SSRF blocking, or secret redaction).
- Never commit `.env`, `*.tfstate*`, `*.tfplan`, or real credentials.
- All contributors must follow the [Code of Conduct](CODE_OF_CONDUCT.md).
