# Image of the Bifrost orchestrator: Python + OpenTofu + the orchestrator code and the bifrostctl CLI.
FROM python:3.12-slim

ARG TOFU_VERSION=1.10.7
ARG TARGETARCH=amd64

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl unzip \
 && curl -fsSL -o /tmp/tofu.zip \
      "https://github.com/opentofu/opentofu/releases/download/v${TOFU_VERSION}/tofu_${TOFU_VERSION}_linux_${TARGETARCH}.zip" \
 && unzip -q /tmp/tofu.zip tofu -d /usr/local/bin \
 && rm /tmp/tofu.zip \
 && apt-get purge -y curl unzip && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY orchestrator/requirements.txt orchestrator/requirements.txt
RUN pip install --no-cache-dir -r orchestrator/requirements.txt

COPY orchestrator/ orchestrator/
COPY tofu/*.tf tofu/
COPY cloud-init/ cloud-init/
RUN chmod +x orchestrator/bifrostctl.py \
 && ln -s /app/orchestrator/bifrostctl.py /usr/local/bin/bifrostctl \
 && mkdir -p /data

# Runs as root on purpose: tofu/ and data/ are bind-mounted from the host and must be writable
# whatever user owns them there. The container publishes no port outside 127.0.0.1.
ENV PYTHONUNBUFFERED=1 \
    TOFU_DIR=/app/tofu \
    EVENTS_FILE=/data/failover_events.json \
    LOG_FILE=/data/bifrost.log \
    UI_HOST=0.0.0.0
WORKDIR /app/orchestrator

EXPOSE 8080 9108
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/health', timeout=3)"
CMD ["python", "failover.py"]
