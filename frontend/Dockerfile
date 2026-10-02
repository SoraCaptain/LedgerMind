# ── Stage 1: build React bundle ──────────────────────────────────────────────
# Build context must be the repo ROOT (docker-compose.cloud.yml sets this) so
# that the root nginx.conf can be copied in stage 2.
FROM node:20-alpine AS build
WORKDIR /app
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

# ── Stage 2: serve static + proxy /api → backend ────────────────────────────
FROM nginx:alpine
LABEL org.opencontainers.image.title="LedgerMind Frontend"
LABEL org.opencontainers.image.description="React dashboard – nginx static + /api reverse proxy"

COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/dist /usr/share/nginx/html

EXPOSE 80
