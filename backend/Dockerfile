# ── ARM64-native base image (Jetson Orin compatible) ──────────────────────────
FROM python:3.11-slim

# Build-time metadata
LABEL org.opencontainers.image.title="LedgerMind Backend"
LABEL org.opencontainers.image.description="FastAPI bookkeeping backend – Jetson Edition"

# Security: run as non-root. uid/gid pinned to 999 so cloud bind mounts
# (./data/attachments) can be chowned deterministically.
RUN groupadd -r -g 999 ledger && useradd -r -u 999 -g ledger ledger

WORKDIR /app

# Install system deps needed for psycopg2-binary on ARM64
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libpq-dev \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Install uv (pinned for reproducibility)
COPY --from=ghcr.io/astral-sh/uv:0.11.6 /uv /usr/local/bin/uv

# Point uv cache to a writable location inside /app (ledger system user has no home dir)
ENV UV_CACHE_DIR=/app/.uv-cache

# /app itself writable by the runtime user (dir only — no tree walk), so the
# venv and uv cache can be created in place as ledger below
RUN chown ledger:ledger /app

# Install Python deps via uv (layer cached until pyproject.toml / uv.lock changes).
# Everything from here down runs as ledger, so the venv, uv cache, and source
# are born owned by the runtime user — no chown -R re-copy of the whole tree
COPY --chown=ledger:ledger pyproject.toml uv.lock* ./
USER ledger
RUN uv sync --frozen --no-dev --no-install-project

# Copy application source
COPY --chown=ledger:ledger . .

# Install the project itself (editable not needed in prod)
RUN uv sync --frozen --no-dev

USER root
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

USER ledger

ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]

# Health check — 10s interval so `compose up --wait` sees healthy within one
# probe; 30s start-period covers cold boot (alembic + imports) on weak boxes
HEALTHCHECK --interval=10s --timeout=10s --start-period=30s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

EXPOSE 8000

CMD ["uv", "run", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "2"]
