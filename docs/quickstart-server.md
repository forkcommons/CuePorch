# CuePorch Server Quickstart

Deploy CuePorch 0.9.0 as an internet-facing HTTPS service behind Caddy, using the published native multi-arch container image `ghcr.io/forkcommons/cueporch:0.9.0` (or `:latest`; `linux/amd64` and `linux/arm64`) or a local build.

1. **Prepare environment variables:** Set `CUEPORCH_INSTITUTION`, `CUEPORCH_PUBLIC_URL=https://watch.example.org`, `CUEPORCH_OPERATOR_KEY` (24+ random characters), and PeerTube/database secrets in `.env`. `deploy/compose.server.yml` defaults to `ghcr.io/forkcommons/cueporch:${CUEPORCH_IMAGE_TAG:-0.9.0}`; set `CUEPORCH_IMAGE_TAG` to pin another published tag such as `0.9`, `latest`, or `sha-<short>`.
2. **Pull and start the production stack:**
   ```bash
   docker compose -f deploy/compose.server.yml pull cueporch
   docker compose -f deploy/compose.server.yml up -d
   ```
   To build the image locally instead of pulling from GHCR, run `docker compose -f deploy/compose.server.yml up -d --build`. Add `--profile turn` to include `coturn` for WebRTC guest speakers. To upgrade later, run `docker compose -f deploy/compose.server.yml pull cueporch` and `up -d` after backing up the volumes (including `cueporch_data` at `/data`).
3. **Create the first Workspace Owner (no SSH tunnel needed):**
   ```bash
   docker compose -f deploy/compose.server.yml exec cueporch \
     python /app/init_owner.py /data/collection /data/institution.sqlite "$CUEPORCH_INSTITUTION" \
     --email owner@example.org --name "Station Owner" --password-env CUEPORCH_OWNER_PASSWORD
   ```
4. **Configure SMTP (`STARTTLS` 587 or `SMTPS` 465):** Set `CUEPORCH_SMTP_HOST`, `CUEPORCH_SMTP_PORT=587`, `CUEPORCH_SMTP_TLS_MODE=auto`, `CUEPORCH_SMTP_FROM`, `CUEPORCH_SMTP_USER`, and `CUEPORCH_SMTP_PASSWORD`.
5. **Verify health & proxy trust:** Check `GET /healthz` and `GET /ready`. The image also defines a `HEALTHCHECK` against `/healthz`; the compose `cueporch` service checks `/ready`. Behind Caddy, `CUEPORCH_TRUSTED_PROXIES` ensures per-visitor rate limiting uses `X-Forwarded-For` without exposing `secure_site()` to spoofed headers.

The container runs as the non-root `cueporch` user with persistent state in the `/data` volume (`/data/collection` and `/data/institution.sqlite`). Back up that volume, PeerTube media, PostgreSQL, Redis and the compose `.env` together while writes are quiesced.

Verify a published release against its manifests, receipts, and exact-commit CI with `python packaging/verify_release.py --version 0.9.0 --require-arches amd64,arm64`.

See [OPERATIONS.md](../OPERATIONS.md) for systemd (`deploy/cueporch.service`), GHCR container backup and upgrade steps, LinkedIn Live archives and social reporting, automatic Vimeo Event Series discovery, SAML/SCIM, MediaMTX, and disaster recovery.
