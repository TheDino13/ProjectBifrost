## Summary

Briefly describe what this pull request changes and why.

Closes #(issue)

## Type of change

- [ ] Bug fix
- [ ] New feature
- [ ] Compute or DNS provider
- [ ] Documentation / CI
- [ ] Security hardening

## Verification

Describe how you verified these changes:

- [ ] `python -m pytest -v tests` passes locally
- [ ] `ruff check orchestrator bifrost_mcp tests demo_cli.py` passes with zero errors
- [ ] Updated or added unit tests (no live cloud calls required)
- [ ] Updated documentation / `.env.example` if configuration or behavior changed
- [ ] If touching OpenTofu modules: `tofu fmt -check -diff && tofu init -backend=false && tofu validate` passes
- [ ] If touching Helm chart: `helm lint deploy/helm/bifrost` passes
- [ ] If touching `bifrost_mcp/`: preserved zero third-party deps and all sandbox invariants

## Security checklist

- [ ] No secrets, `.env` files, or `*.tfstate*` files committed
- [ ] No unauthenticated mutating endpoints added
- [ ] No weakening of `UI_TOKEN` vs `MCP_PROPOSE_TOKEN` separation
