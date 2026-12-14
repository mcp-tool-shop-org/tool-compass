# Tool Compass - Semantic MCP Tool Discovery
# Multi-stage build for minimal production image

# =============================================================================
# Stage 1: Builder
# =============================================================================
# Base image is digest-pinned (CT-B-003) so re-published 3.12-slim tags cannot
# silently change what we ship; Dependabot's docker ecosystem (CT-B-005) bumps
# the digest monthly via .github/dependabot.yml.
FROM python:3.14-slim@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604 AS builder

WORKDIR /build

# Install build dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements first for layer caching
COPY requirements.txt .
COPY requirements/runtime.txt requirements/build-backend.txt /tmp/requirements/
COPY pyproject.toml README.md LICENSE ./
COPY cli.py gateway.py ui.py indexer.py embedder.py chain_indexer.py \
     analytics.py config.py sync_manager.py tool_manifest.py \
     bootstrap.py backend_client_simple.py backend_client_mcp.py \
     _version.py llms.txt compass_config.example.json ./

# Create build-tools venv (stays in builder) and runtime venv (/opt/venv),
# installing every dependency with --require-hashes and building the package
# wheel locally with --no-build-isolation so `tool-compass` ends up on PATH.
RUN python -m venv /opt/tools && python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
# hnswlib publishes no wheel for this interpreter, so pip compiles it here, and
# its setup.py adds -march=native unless HNSWLIB_NO_NATIVE is set. That bakes the
# build machine's CPU extensions (AVX-512 on some hosted runners) into the image;
# on a CPU without them the first `import hnswlib` dies with SIGILL ("Illegal
# instruction") before the gateway prints anything. Observed as an intermittent
# CI smoke failure when a cached layer built on one runner ran on another, and
# it is the same hazard for anyone pulling the published image onto an older CPU.
# Builder stage only: the production stage copies the venv, not the variable.
ENV HNSWLIB_NO_NATIVE=1
RUN /opt/tools/bin/pip install --no-cache-dir --require-hashes --no-deps -r /tmp/requirements/build-backend.txt && \
    pip install --no-cache-dir --require-hashes --no-deps -r /tmp/requirements/runtime.txt && \
    /opt/tools/bin/pip wheel --no-cache-dir --no-deps --no-build-isolation --wheel-dir /tmp/wheels . && \
    pip install --no-cache-dir --no-deps /tmp/wheels/*.whl && \
    pip check && \
    rm -rf /tmp/wheels /tmp/requirements

# =============================================================================
# Stage 2: Production
# =============================================================================
# Digest-pinned base (CT-B-003). Dependabot keeps both FROMs in lockstep.
FROM python:3.14-slim@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604 AS production

LABEL maintainer="Tool Compass <github.com/mcp-tool-shop-org/tool-compass>"
LABEL description="Semantic search gateway for MCP tools"
# Version label is set automatically at publish-time by docker/metadata-action
# (publish.yml) via the OCI annotation opencontainers.image.version, computed
# from the git release tag. The hand-maintained "LABEL version" was dropped
# per CT-B-015 to remove the manual sync hazard.

# Security: Run as non-root user
RUN groupadd -r compass && useradd -r -g compass compass

WORKDIR /app/tool_compass

# Copy virtualenv from builder
COPY --from=builder /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# Copy only the runtime artifacts the builder explicitly assembled (CT-B-004).
# This excludes tests/, docs/, site/, .github/, .hypothesis/, archive/,
# translation READMEs, SCORECARD/SHIP_GATE drafts, etc. from the production
# image — both attack-surface reduction and image-size win. Mirrors the
# builder's explicit module list at line 19-22.
COPY --chown=compass:compass --from=builder /build /app/tool_compass

# Create data directory for indexes
RUN mkdir -p /app/tool_compass/db && \
    chown -R compass:compass /app/tool_compass/db

# Environment configuration
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app \
    # Tool Compass settings (flat layout lives in /app/tool_compass)
    TOOL_COMPASS_BASE_PATH=/app/tool_compass \
    OLLAMA_URL=http://host.docker.internal:11434
# UI-DOCKER-BIND-001: the container UI bind is set explicitly on the CMD below
# (--host 0.0.0.0), NOT via GRADIO_SERVER_NAME. ui.py calls
# demo.launch(server_name=args.host, ...) with a truthy default, which
# overrides Gradio's native GRADIO_SERVER_NAME env support — so setting that env
# here was a silent no-op and left the containerized UI bound to loopback
# (unreachable through the published port). The prior GRADIO_SERVER_NAME/PORT
# ENV lines were dropped to remove that misleading dead configuration.

# Expose Gradio UI port
EXPOSE 7860

# Warn when the index directory is not a volume. The compose file mounts
# `compass-data` so compose users never see it; this is for the bare
# `docker run ghcr.io/...` path, which has no volume and silently rebuilds the
# index on every start. `exec "$@"` so BOTH stage CMDs (ui.py here, gateway.py
# in mcp-gateway below) pass through unchanged, and so
# `--entrypoint tool-compass` in publish.yml's post-publish handshake still
# overrides it cleanly.
COPY --chmod=0755 docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
ENTRYPOINT ["docker-entrypoint.sh"]

# Switch to non-root user
USER compass

# Fail closed: load_index() False (missing/unloadable index) must exit 1.
# print() always exits 0, so a string like 'no index' still marked healthy.
HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD python -c "from indexer import CompassIndex; import sys; idx = CompassIndex(); sys.exit(0 if idx.load_index() else 1)"

# Default command: Run Gradio UI.
# UI-DOCKER-BIND-001: bind 0.0.0.0 explicitly so the UI is reachable through the
# published port mapping; without this the UI bound to 127.0.0.1 inside the
# container and was unreachable. Because 0.0.0.0 is non-loopback, startup
# refuses to run unless GRADIO_AUTH=user:pass is set (or
# TOOL_COMPASS_UI_ALLOW_NO_LOGIN=1 is set behind a proxy that does its own login).
CMD ["python", "ui.py", "--host", "0.0.0.0", "--port", "7860"]

# =============================================================================
# Stage 3: MCP Gateway (alternative entrypoint)
# =============================================================================
FROM production AS mcp-gateway

# Override for HTTP mode (Fly.io / Smithery / reverse-proxy deployments).
# ci-infra-01: gateway.py's _run_http defaults HOST to 127.0.0.1 (loopback), so
# without this the published image binds loopback and orchestrators reaching the
# container over the network cannot connect. Because HOST=0.0.0.0 is non-loopback,
# the container refuses to start (exit 2) unless the operator passes
# TOOL_COMPASS_GATEWAY_AUTH_TOKEN (or sets gateway_auth_token in config), or sets
# TOOL_COMPASS_GATEWAY_ALLOW_NO_TOKEN=1 behind an authenticating proxy. Neither
# variable is set here so the image fails closed by default; /health stays exempt
# so the HEALTHCHECK below works with a token set.
ENV PORT=8080 \
    HOST=0.0.0.0

# Expose MCP HTTP port
EXPOSE 8080

# Health check via /health endpoint
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import httpx; r = httpx.get('http://localhost:8080/health'); r.raise_for_status()" || exit 1

CMD ["python", "gateway.py"]
