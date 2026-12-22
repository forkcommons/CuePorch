# CuePorch Server Quickstart

Deploy CuePorch as a self-hosted HTTPS service using the native multi-arch container image `ghcr.io/forkcommons/cueporch:1.0.0` (or `:latest`; `linux/amd64` and `linux/arm64`) or a local build.

## Supported 1.0.0 Deployment Tracks

CuePorch 1.0.0 supports **two** server deployment tracks:

1. **Cloud VPS + Caddy Automatic HTTPS (`vps`)** — recommended **public** track. Docker Compose runs Caddy on ports `80`/`443` and proxies to the internal Compose service name (`cueporch:19001`, and optional `peertube:9000`).
2. **Home/Office Linux + Tailscale HTTPS (`tailscale`)** — recommended **private** track. Keeps ports `80`/`443` closed and exposes CuePorch over your tailnet using `tailscale serve --bg --https=443 http://127.0.0.1:19001`.

> **Note:** Cloudflare Tunnel is deferred to post-1.0 because hosting streamed video behind Tunnel requires a separate media origin.

Both tracks support **standalone** mode (CuePorch only) and **full** mode (CuePorch + PeerTube + PostgreSQL + Redis).

## Guided Setup Wizard (Recommended)

Run the guided setup script to generate `.env` (`chmod 600` with strong random secrets), a tailored `Caddyfile`, `compose.override.yml`, a `ufw` firewall checklist (`vps`), `verify_stack.sh`, and `NEXT_STEPS.md`:

```bash
./deploy/setup-server.sh
```

Or run non-interactively for automation:

```bash
# Public Cloud VPS (standalone CuePorch + Caddy HTTPS)
python3 deploy/setup_wizard.py --non-interactive \
  --track vps --mode standalone \
  --domain watch.example.org \
  --institution "Community Media Center" \
  --owner-email owner@example.org \
  --output-dir ./cueporch-deploy

# Private Home/Office Linux (Tailscale HTTPS + full PeerTube stack)
python3 deploy/setup_wizard.py --non-interactive \
  --track tailscale --mode full \
  --domain cueporch.tailnet.ts.net \
  --peertube-domain video.tailnet.ts.net \
  --institution "Community Media Center" \
  --output-dir ./cueporch-deploy
```

Review the generated `NEXT_STEPS.md` inside `./cueporch-deploy` for the exact startup, firewall/Tailscale, and `init_owner.py` commands.

## Manual Docker Compose Deployment

1. **Prepare environment variables:** Set `CUEPORCH_INSTITUTION`, `CUEPORCH_DOMAIN`, `CUEPORCH_PUBLIC_URL=https://watch.example.org`, `CUEPORCH_OPERATOR_KEY` (24+ random characters), and (for full mode) PeerTube/database secrets in `.env`. `deploy/compose.server.yml` defaults to `ghcr.io/forkcommons/cueporch:${CUEPORCH_IMAGE_TAG:-1.0.0}`; set `CUEPORCH_IMAGE_TAG` to pin another published tag.
2. **Docker Caddyfile upstream:** `deploy/compose.server.yml` mounts `${CUEPORCH_CADDYFILE:-./Caddyfile.docker.example}` which proxies to Compose service names (`cueporch:19001` and optional `peertube:9000`). **Do not** mount `deploy/Caddyfile.example` inside Docker — that file targets `127.0.0.1` for host-installed Caddy.
3. **Pull and start the stack:**
   ```bash
   docker compose -f deploy/compose.server.yml pull cueporch
   docker compose -f deploy/compose.server.yml up -d
   ```
   To build locally instead of pulling from GHCR, pass `--build`. Add `--profile turn` to include `coturn` for WebRTC guest speakers.
4. **Create the first Workspace Owner (no SSH tunnel needed):**
   ```bash
   docker compose -f deploy/compose.server.yml exec cueporch \
     python /app/init_owner.py /data/collection /data/institution.sqlite "$CUEPORCH_INSTITUTION" \
     --email owner@example.org --name "Station Owner" --password-env CUEPORCH_OWNER_PASSWORD
   ```
5. **Configure and test SMTP (`STARTTLS` 587 or `SMTPS` 465):** Set `CUEPORCH_SMTP_HOST`, `CUEPORCH_SMTP_PORT=587`, `CUEPORCH_SMTP_TLS_MODE=auto`, `CUEPORCH_SMTP_FROM`, `CUEPORCH_SMTP_USER`, and `CUEPORCH_SMTP_PASSWORD`, then run:
   ```bash
   python3 deploy/test_smtp.py --env .env --to owner@example.org
   ```
   `test_smtp.py` verifies TLS negotiation, optional authentication, and message acceptance without printing passwords.
6. **Verify health & proxy trust:** Check `GET /healthz` and `GET /ready`. Behind Caddy, `CUEPORCH_TRUSTED_PROXIES` ensures per-visitor rate limiting uses `X-Forwarded-For` without exposing `secure_site()` to spoofed headers.

## Backup and Restore (`deploy/recovery.py`)

`deploy/recovery.py` creates live-safe snapshots using SQLite online backup (`sqlite3.backup()`), coordinates with active uploads via `collection/.catalog.lock`, runs `PRAGMA integrity_check` on the backed-up database, verifies all collection/poster objects, and writes both `SHA256SUMS.txt` and `snapshot.json`.

**Standalone / live backup (with retention pruning):**

```bash
python3 deploy/recovery.py backup --standalone \
  ./cueporch-deploy /path/to/data/collection ./backups/cueporch-$(date +%Y%m%d-%H%M%S) \
  --database /path/to/data/institution.sqlite --keep 7
```

Add `--postgres-container <name>` to also include a `database.pgdump` dump from a PeerTube PostgreSQL container. For full Compose snapshots that quiesce PeerTube and archive Docker volumes, omit `--standalone`.

**Verify and restore into a brand-new directory:**

```bash
python3 deploy/recovery.py restore --standalone \
  ./backups/cueporch-20261221-120000 /path/to/restored-data
```

`restore` verifies `SHA256SUMS.txt`, `snapshot.json`, `PRAGMA integrity_check`, and collection/poster object checksums before writing into the destination directory.

## Rolling Back from 1.0.0 to 0.9.0

> **Before upgrading to 1.0.0:** Always take a full `deploy/recovery.py` snapshot before upgrading a live server so you have an independently verified copy of the database, media objects, `.env`, and configuration.

Before upgrading the database schema to version 2, CuePorch writes an automatic pre-migration backup under:

```text
<data_dir>/backups/pre-schema-2-*/
```

When `organization.sqlite` is present alongside `institution.sqlite`, it is included in that verified pre-migration backup.

> **Important rollback caveats:**
> - **Work added after the upgrade is not in the restored library.** Rolling back restores the database to its state immediately before the 1.0.0 upgrade.
> - **Media permanently deleted since the upgrade cannot be recovered from this pre-migration backup.** Take a full `deploy/recovery.py` backup before upgrading a server if you need complete point-in-time media recovery.

To roll back from `1.0.0` to `0.9.0`:

1. **Stop the `1.0.0` container/service** so no writes occur during rollback:
   ```bash
   docker compose -f deploy/compose.server.yml stop cueporch
   ```
2. **Locate the latest pre-migration backup** inside `<data_dir>/backups/pre-schema-2-*/` (or verify your own `deploy/recovery.py` snapshot from before the upgrade).
3. **Preserve the current `1.0.0` data directory** by moving it aside (never overwrite it in place until rollback is verified):
   ```bash
   mv /path/to/data /path/to/data.v1-backup
   ```
4. **Restore the pre-schema-2 database and collection files** into `/path/to/data` (or restore your `deploy/recovery.py` snapshot into `/path/to/data`).
5. **Pin the container image tag back to `0.9.0`** in `.env`:
   ```env
   CUEPORCH_IMAGE_TAG=0.9.0
   ```
6. **Pull and start `0.9.0`**, then confirm `/healthz` reports `"version": "0.9.0"` and `/ready` returns `200`:
   ```bash
   docker compose -f deploy/compose.server.yml pull cueporch
   docker compose -f deploy/compose.server.yml up -d cueporch
   curl -fsS http://127.0.0.1:19001/healthz
   curl -fsS http://127.0.0.1:19001/ready
   ```

## Release Verification & Operations

Verify a published release against its manifests, receipts, and exact-commit CI with `python packaging/verify_release.py --version 1.0.0 --require-arches amd64,arm64`.

See [OPERATIONS.md](../OPERATIONS.md) for systemd (`deploy/cueporch.service`), GHCR container upgrade steps, LinkedIn Live archives and social reporting, automatic Vimeo Event Series discovery, SAML/SCIM, MediaMTX, and disaster recovery.
