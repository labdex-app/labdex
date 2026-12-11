# ---- web UI ---------------------------------------------------------------
# Built once on the build machine's own platform: the result is the same files for every
# architecture, so an arm64 image doesn't build the UI under emulation.
FROM --platform=$BUILDPLATFORM node:26.13-alpine AS ui
WORKDIR /src/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
# vite writes to ../backend/labdex/static
RUN mkdir -p /src/backend/labdex && npm run build

# ---- the Go host agent ---------------------------------------------------------
# One static binary per host architecture, built once on the build machine (Go cross-compiles), so
# every image serves both to hosts (GET /api/agents/download/labdex-agent-linux-<arch>).
FROM --platform=$BUILDPLATFORM golang:1.27-alpine AS agent
WORKDIR /src/agent
COPY agent/go.mod agent/go.sum ./
RUN go mod download
COPY agent/ ./
# no build id and no paths: the same source gives the same SHA-256
RUN for arch in amd64 arm64; do \
      CGO_ENABLED=0 GOOS=linux GOARCH=$arch go build -trimpath -buildvcs=false -ldflags "-s -w -buildid=" \
        -o /out/labdex-agent-linux-$arch ./cmd/labdex-agent || exit 1; \
    done

# ---- app --------------------------------------------------------------------
FROM python:3.15-slim
# what the GHCR package page and `docker inspect` show
LABEL org.opencontainers.image.title="labdex" \
      org.opencontainers.image.description="A small homelab inventory with zones, naming rules, IPAM, plans you approve and plugins." \
      org.opencontainers.image.source="https://github.com/labdex-app/labdex" \
      org.opencontainers.image.documentation="https://labdex-app.github.io/labdex/" \
      org.opencontainers.image.licenses="AGPL-3.0-only"
# nmap for service discovery (TCP connect scans, no root); git for the YAML mirror.
# ansible-core is optional: docker build --build-arg ANSIBLE=1 .
# Pulumi (SDK, Cloudflare provider and CLI) for the Pulumi integration too: --build-arg PULUMI=1
# OpenTofu for the OpenTofu stacks integration: --build-arg TOFU=1
# ANSIBLE=1 brings the sops CLI too, for SOPS files in a repository (community.sops).
ARG ANSIBLE=0
ARG PULUMI=0
ARG TOFU=0
# pinned with the checksums their releases publish
ARG SOPS_VERSION=3.13.3
ARG SOPS_SHA256_AMD64=e5bec3346a873ae91d871550f3e698c1aad962aff462a080e40f25fde17fef6b
ARG SOPS_SHA256_ARM64=53b0abacd38ef1b12a66d6c100956691b9cefce018d91f81e73ddf7438b94d77
ARG TOFU_VERSION=1.13.11
ARG TOFU_SHA256_AMD64=3bbd03884e96daa05e11c94ae3d785ba4506d945993c636868eb9b847e3298ba
ARG TOFU_SHA256_ARM64=9ac9aba534832edfa9d667a818841374ec04c3355dd22d746fc3ca66a50f4c6a
# the CLI and the SDK move together
ARG PULUMI_VERSION=3.276.0
ARG PULUMI_SHA256_AMD64=99f6b4626be083a3326517a46ba33b995f44812058143a018d9dffaa027ec3bf
ARG PULUMI_SHA256_ARM64=dbf8d1efd39f3fc3f0d9cefa37c6caba8fdf937562dbaa93b6c284ded4f2c904
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    LABDEX_DATA=/data \
    LABDEX_CONTAINER=1 \
    LABDEX_AGENT_BIN_DIR=/app/agent-bin \
    HOME=/tmp
WORKDIR /app
# System packages and Python dependencies first: they change rarely, so this layer comes
# from the build cache unless pyproject.toml (or ANSIBLE, PULUMI, TOFU) changes.
COPY backend/pyproject.toml ./
RUN apt-get update && apt-get install -y --no-install-recommends nmap git openssh-client \
 && rm -rf /var/lib/apt/lists/* \
 && mkdir -p labdex && echo '__version__ = "0"' > labdex/__init__.py \
 && pip install --no-cache-dir ".[server,postgres,uptimekuma]" && pip uninstall -y labdex \
 && if [ "$ANSIBLE" = "1" ]; then pip install --no-cache-dir "ansible-core>=2.17" \
      && arch="$(dpkg --print-architecture)" \
      && sum="$([ "$arch" = arm64 ] && echo "$SOPS_SHA256_ARM64" || echo "$SOPS_SHA256_AMD64")" \
      && python -c "import sys, urllib.request; open(sys.argv[2], 'wb').write(urllib.request.urlopen(sys.argv[1]).read())" \
         "https://github.com/getsops/sops/releases/download/v${SOPS_VERSION}/sops-v${SOPS_VERSION}.linux.${arch}" /usr/local/bin/sops \
      && echo "${sum}  /usr/local/bin/sops" | sha256sum -c - && chmod 0755 /usr/local/bin/sops; fi \
 && if [ "$TOFU" = "1" ]; then arch="$(dpkg --print-architecture)" \
      && sum="$([ "$arch" = arm64 ] && echo "$TOFU_SHA256_ARM64" || echo "$TOFU_SHA256_AMD64")" \
      && python -c "import sys, urllib.request; open(sys.argv[2], 'wb').write(urllib.request.urlopen(sys.argv[1]).read())" \
         "https://github.com/opentofu/opentofu/releases/download/v${TOFU_VERSION}/tofu_${TOFU_VERSION}_linux_${arch}.zip" /tmp/tofu.zip \
      && echo "${sum}  /tmp/tofu.zip" | sha256sum -c - \
      && python -c "import zipfile; zipfile.ZipFile('/tmp/tofu.zip').extract('tofu', '/usr/local/bin')" \
      && chmod 0755 /usr/local/bin/tofu && rm /tmp/tofu.zip; fi \
 && if [ "$PULUMI" = "1" ]; then pip install --no-cache-dir "pulumi==${PULUMI_VERSION}" "pulumi-cloudflare>=6,<7" \
      && arch="$(dpkg --print-architecture)" \
      && sum="$([ "$arch" = arm64 ] && echo "$PULUMI_SHA256_ARM64" || echo "$PULUMI_SHA256_AMD64")" \
      && python -c "import sys, urllib.request; open(sys.argv[2], 'wb').write(urllib.request.urlopen(sys.argv[1]).read())" \
         "https://github.com/pulumi/pulumi/releases/download/v${PULUMI_VERSION}/pulumi-v${PULUMI_VERSION}-linux-$(echo "$arch" | sed 's/amd64/x64/').tar.gz" /tmp/pulumi.tar.gz \
      && echo "${sum}  /tmp/pulumi.tar.gz" | sha256sum -c - \
      && tar -xzf /tmp/pulumi.tar.gz -C /opt && rm /tmp/pulumi.tar.gz \
      && ln -s /opt/pulumi/* /usr/local/bin/; fi \
 && rm -rf labdex build *.egg-info \
 && useradd --system --uid 10001 --home-dir /data labdex \
 && mkdir -p /data/plugins && chown -R labdex /data
# then labdex itself (quick: no dependencies to fetch)
COPY backend/labdex ./labdex
COPY CHANGELOG.md ./labdex/CHANGELOG.md
COPY --from=ui /src/backend/labdex/static ./labdex/static
COPY --from=agent /out/ /app/agent-bin/
RUN pip install --no-cache-dir --no-deps . && rm -rf build *.egg-info
COPY examples /app/examples

USER labdex
VOLUME /data
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz')" || exit 1
# One process with threads: SQLite likes a single writer. Each connected host agent holds a thread.
CMD ["gunicorn", "--workers", "1", "--threads", "64", "--worker-tmp-dir", "/tmp", \
     "--bind", "0.0.0.0:8080", "--access-logfile", "-", "labdex:create_app()"]
