# syntax=docker/dockerfile:1

FROM node:22-bookworm-slim AS ui-builder
WORKDIR /build
COPY ui ./ui
COPY static ./static
COPY integrations ./integrations
RUN cd ui && npm ci && npm run build

FROM python:3.13-slim-bookworm AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    CUEPORCH_BIND_HOST=0.0.0.0 \
    CUEPORCH_PORT=19001 \
    CUEPORCH_HTTP_THREADS=16

RUN apt-get update && apt-get install -y --no-install-recommends \
      ffmpeg \
      libxml2 \
      libxmlsec1-openssl \
      curl \
      ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --home-dir /home/cueporch --shell /usr/sbin/nologin cueporch
WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
COPY --from=ui-builder /build/static ./static
COPY --from=ui-builder /build/integrations ./integrations
RUN chmod +x /app/deploy/docker-entrypoint.sh \
    && mkdir -p /data/collection/objects \
    && chown -R cueporch:cueporch /data /app

USER cueporch
VOLUME ["/data"]
EXPOSE 19001

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD curl -fsS "http://127.0.0.1:${CUEPORCH_PORT:-19001}/healthz" || exit 1

ENTRYPOINT ["/app/deploy/docker-entrypoint.sh"]
