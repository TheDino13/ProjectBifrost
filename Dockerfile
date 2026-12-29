# Image of the Bifrost orchestrator: Python + OpenTofu + the orchestrator code, MCP package, and bifrostctl CLI.
FROM python:3.15-slim

ARG TOFU_VERSION=1.10.7
ARG TARGETARCH=amd64

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl unzip \
 && curl -fsSL -o "/tmp/tofu_${TOFU_VERSION}_linux_${TARGETARCH}.zip" \
      "https://github.com/opentofu/opentofu/releases/download/v${TOFU_VERSION}/tofu_${TOFU_VERSION}_linux_${TARGETARCH}.zip" \
 && curl -fsSL -o /tmp/SHA256SUMS \
      "https://github.com/opentofu/opentofu/releases/download/v${TOFU_VERSION}/tofu_${TOFU_VERSION}_SHA256SUMS" \
 && (cd /tmp && grep "tofu_${TOFU_VERSION}_linux_${TARGETARCH}.zip" /tmp/SHA256SUMS | sha256sum -c -) \
 && unzip -q "/tmp/tofu_${TOFU_VERSION}_linux_${TARGETARCH}.zip" tofu -d /usr/local/bin \
 && rm -f "/tmp/tofu_${TOFU_VERSION}_linux_${TARGETARCH}.zip" /tmp/SHA256SUMS \
 && apt-get purge -y curl unzip && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY orchestrator/requirements.txt orchestrator/requirements.txt
RUN pip install --no-cache-dir -r orchestrator/requirements.txt

COPY orchestrator/ orchestrator/
COPY bifrost_mcp/ bifrost_mcp/
COPY tofu/ tofu/
COPY cloud-init/ cloud-init/
RUN chmod +x orchestrator/bifrostctl.py \
 && ln -s /app/orchestrator/bifrostctl.py /usr/local/bin/bifrostctl \
 && mkdir -p /data

# Runs as root on purpose: tofu/ and data/ are bind-mounted from the host and must be writable
# whatever user owns them there. The container publishes no port outside 127.0.0.1.
# TOFU_DIR is intentionally left unset so resolve_tofu_dir() automatically selects
# /app/tofu/providers/<BACKUP_PROVIDER> (unless the operator explicitly sets TOFU_DIR).
ENV PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    BACKUP_PROVIDER=ovh \
    STATE_FILE=/data/state.json \
    PROPOSALS_FILE=/data/proposals.json \
    EVENTS_FILE=/data/failover_events.json \
    LOG_FILE=/data/bifrost.log \
    UI_HOST=0.0.0.0
WORKDIR /app/orchestrator

EXPOSE 8080 9108
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/health', timeout=3)"
CMD ["python", "failover.py"]
