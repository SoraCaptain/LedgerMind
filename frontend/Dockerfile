# ── ARM64-native base image (Jetson Orin compatible) ──────────────────────────
FROM python:3.11-slim

LABEL org.opencontainers.image.title="LedgerMind Frontend"
LABEL org.opencontainers.image.description="Streamlit dark-mode dashboard – Jetson Edition"

RUN groupadd -r ledger && useradd -r -g ledger ledger

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Install uv (pinned for reproducibility)
COPY --from=ghcr.io/astral-sh/uv:0.11.6 /uv /usr/local/bin/uv

ENV UV_CACHE_DIR=/app/.uv-cache

COPY pyproject.toml uv.lock* ./
RUN uv sync --frozen --no-dev --no-install-project

COPY . .
RUN uv sync --frozen --no-dev

RUN chown -R ledger:ledger /app

USER ledger

HEALTHCHECK --interval=30s --timeout=10s --start-period=20s --retries=3 \
    CMD curl -f http://localhost:8501/_stcore/health || exit 1

EXPOSE 8501

CMD ["uv", "run", "streamlit", "run", "app.py", "--server.address", "0.0.0.0", "--server.port", "8501"]
