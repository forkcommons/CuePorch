# CuePorch Server Quickstart

Deploy CuePorch as an internet-facing HTTPS service behind Caddy.

1. **Prepare environment variables:** Set `CUEPORCH_INSTITUTION`, `CUEPORCH_PUBLIC_URL=https://watch.example.org`, `CUEPORCH_OPERATOR_KEY` (24+ random characters), and PeerTube/DB secrets in `.env`.
2. **Start the production stack:**
   ```bash
   docker compose -f deploy/compose.server.yml up -d --build
   ```
   Add `--profile turn` to include `coturn` for WebRTC guest speakers.
3. **Create the first Workspace Owner (no SSH tunnel needed):**
   ```bash
   docker compose -f deploy/compose.server.yml exec cueporch \
     python /app/init_owner.py /data/collection /data/institution.sqlite "$CUEPORCH_INSTITUTION" \
     --email owner@example.org --name "Station Owner" --password-env CUEPORCH_OWNER_PASSWORD
   ```
4. **Configure SMTP (`STARTTLS` 587 or `SMTPS` 465):** Set `CUEPORCH_SMTP_HOST`, `CUEPORCH_SMTP_PORT=587`, `CUEPORCH_SMTP_TLS_MODE=auto`, `CUEPORCH_SMTP_FROM`, `CUEPORCH_SMTP_USER`, and `CUEPORCH_SMTP_PASSWORD`.
5. **Verify health & proxy trust:** Check `GET /healthz` and `GET /ready`. Behind Caddy, `CUEPORCH_TRUSTED_PROXIES` ensures per-visitor rate limiting uses `X-Forwarded-For` without exposing `secure_site()` to spoofed headers.

See [OPERATIONS.md](../OPERATIONS.md) for systemd (`deploy/cueporch.service`), SAML/SCIM, MediaMTX, and disaster recovery.
