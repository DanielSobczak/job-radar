# syntax=docker/dockerfile:1

# Production image: one uvicorn process serves the API and the static Next.js export.
# The scheduler needs that single process, so don't add workers.
# State lives in mounted folders: /app/data, /app/profiles, /app/reports, /app/logs.
# The dev setup (docker-compose.yml, Dockerfile.api, Dockerfile.web) is separate.

FROM node:20-bookworm-slim AS web
WORKDIR /web
ENV NEXT_TELEMETRY_DISABLED=1
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web/ ./
# NEXT_PUBLIC_API_URL stays unset, so the export calls the origin that serves it.
RUN npm run build

FROM python:3.11-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/app/data \
    PROFILES_DIR=/app/profiles
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY api/ api/
COPY src/ src/
# The start script copies this template into the mounted profiles folder.
COPY profiles/example/ defaults/profiles/example/
COPY --from=web /web/out web/out
COPY --chmod=755 deploy/docker-entrypoint.sh /usr/local/bin/docker-entrypoint

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "from urllib.request import urlopen; urlopen('http://127.0.0.1:8000/api/health', timeout=4)"]
ENTRYPOINT ["docker-entrypoint"]
CMD ["uvicorn", "api.main:app", "--host", "0.0.0.0", "--port", "8000"]
