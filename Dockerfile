# CSCI 599 A3 — Hermes personal assistant for Google Cloud Run Instances.
# Pinned: Hermes v0.22.7 (git tag, uv.lock frozen), Python 3.14, router deps in requirements.txt.
FROM tailscale/tailscale:stable AS tailscale
FROM ghcr.io/astral-sh/uv:0.11.32 AS uv

FROM python:3.14-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HERMES_HOME=/opt/data \
    PATH=/opt/hermes/.venv/bin:$PATH
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates tini \
    && rm -rf /var/lib/apt/lists/*
COPY --from=uv /uv /usr/local/bin/uv
# Tailscale binaries (userspace networking only; Cloud Run has no TUN device)
# Adapted from https://tailscale.com/docs/install/cloud/cloudrun — multi-stage copy of the binaries.
COPY --from=tailscale /usr/local/bin/tailscaled /usr/local/bin/tailscale /usr/local/bin/

ARG HERMES_TAG=v0.22.7
RUN git clone --depth 1 --branch "$HERMES_TAG" https://github.com/NousResearch/hermes-agent /opt/hermes \
    && cd /opt/hermes \
    && UV_PYTHON_DOWNLOADS=never uv sync --frozen --no-dev --extra messaging --extra ddgs \
         --python /usr/local/bin/python3 \
    && rm -rf /root/.cache /opt/hermes/.git

COPY router/requirements.txt /app/router/requirements.txt
RUN python3 -m venv /opt/router-venv \
    && /opt/router-venv/bin/pip install --no-cache-dir -r /app/router/requirements.txt
COPY router/a3_router.py /app/router/a3_router.py
COPY container/ /app/container/
COPY hermes_home/ /app/hermes_home/

# Non-root runtime user; only HERMES_HOME (local disk) and the bucket mount are writable.
RUN useradd -u 1000 -m -d /home/agent agent \
    && mkdir -p /opt/data /mnt/agent-state \
    && chown agent:agent /opt/data /mnt/agent-state \
    && chmod 0755 /app/container/*.sh
USER agent
WORKDIR /opt/data
EXPOSE 8080
ENTRYPOINT ["/usr/bin/tini", "--", "/app/container/entrypoint.sh"]
