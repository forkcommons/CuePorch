# Operating CuePorch

**CuePorch by ForkCommons · Released version 0.9.0 · December 20, 2026**

For public institutional hosting, deploy the published native multi-arch container image `ghcr.io/forkcommons/cueporch:0.9.0` (`linux/amd64` and `linux/arm64`, also tagged `:latest`) via [deploy/compose.server.yml](deploy/compose.server.yml), [deploy/cueporch.service](deploy/cueporch.service), or the source deployment (`--host`, `/healthz`, `/ready`). See the [Server quickstart](docs/quickstart-server.md). The desktop installer runs a loopback operator service.

[Install 0.9.0](README.md#install-and-get-your-first-video-playing) · [Server quickstart](docs/quickstart-server.md) · [Manual](USER-MANUAL.md) · [Architecture](docs/architecture.md) · [Release evidence and limits](docs/release-status.md)

## Operator checklist

1. Choose a desktop loopback workspace or a separately managed public HTTPS server. Do not expose the desktop service through a reverse proxy.
2. Keep the data directory and credentials private. For a public server, configure the canonical origin and proxy Host header, then bootstrap the first Owner on loopback or with `init_owner.py`.
3. Rehearse a private upload, the actual viewer permissions, publication and withdrawal. Default human approvals are off; enable only the gates your institution needs.
4. Configure each external provider and mail relay separately. Check retained errors and delivery state; a fixture or relay acceptance is not proof of a live account or mailbox delivery.
5. Stop or quiesce the service for backups. Preserve every workspace, database, credential, receipt, protected-media generation and separate host volume.
6. Restore into isolated storage and verify public and restricted playback before moving domains or deleting a backup.

The 0.9.0 release (tag `v0.9.0`, commit `9fdd186`, published December 20, 2026) adds deeper 5-role team & organization governance (`12.03`, `15.07`), unified 6-kind workspace presets (`/api/presets`, `16.02`), AI usage & capacity reporting (`/api/ai/usage`, `16.01`), and a synthetic scale & live-event stress suite (`15.04`, `15.05`, `15.08`, `15.09`), verified by `python packaging/verify_release.py --version 0.9.0 --require-arches amd64,arm64` (`RESULT: PASS`, exit `0`). It builds on 0.7.0 (`v0.7.0`, `8d61d30`), which added email-safe animated GIF and HTML thumbnail-link export (`05.10`), atomic bulk Library delete and visibility controls (`03.07`), same-tab Live Studio scene and brand draft recovery, unified Viewer/Team/Operator account and profile navigation (`02.08`), combined player and privacy matrix hardening (`11.04`), live review Web Push with VAPID/ECE and strict origin validation (`06.05`), installed desktop organization-flow checks (`02.07`, `12.01–12.03`), bounded parallel social metrics reporting (`MAX_WORKERS=8`), the mechanical release verifier `packaging/verify_release.py`, and native multi-arch `linux/amd64` + `linux/arm64` server container builds. It builds on 0.6.0 (LinkedIn Live archive publishing, consolidated multi-destination social reporting, Vimeo Event Series discovery with JSON fallback, and the first published GHCR image), 0.5.0 (player Share dialog and click-to-share intents, PeerTube alternate-audio warnings and auxiliary-video publishing, public SEO/Watch navigation, Vimeo migration dispositions and lead-capture forms, and WCAG 2.2 AA accessibility checks), and 0.4.0 server hardening (`X-Forwarded-For` rate limits, SQLite WAL + `foreign_keys=ON`, configurable `CUEPORCH_HTTP_THREADS`, SMTP `STARTTLS`/`SMTPS`, `/healthz`, `/ready`, `init_owner.py`, opt-in `CUEPORCH_MEDIA_KEY`, and Docker/systemd packaging). Validation uses synthetic media, local protocol fixtures, simulated provider responses, the loopback PeerTube check, and container `/healthz` and `/ready` smoke tests across both architectures. That is not a live third-party tenant, multi-WAN, full station pilot, commercial DRM certification or production container rollout proof. Same-tab Live Studio scene/brand recovery and installed desktop organization flows are covered by retained acceptance harnesses; live customer organization tenants, cross-tab or crash draft recovery, and packaged field deployments remain outside those claims. The `python packaging/verify_release.py --version 0.9.0 --require-arches amd64,arm64` release gate returned `RESULT: PASS` (exit `0`) while explicitly flagging the macOS unsigned-dev cutover receipt as `macos_cutover_unsigned_dev: true`. This runbook describes configuration, not live third-party tenant or multi-WAN proof.

## Guide navigation

[Host and first Owner](#set-up-a-host) · [1.0.0 support boundary](#cueporch-100-operational-support-boundary) · [GHCR container](#ghcr-container-image) · [Live and replay](#live-and-replay) · [LinkedIn archives and social reporting](#linkedin-live-archives-and-consolidated-social-reporting) · [Vimeo Event Series discovery](#vimeo-event-series-discovery) · [Recovery](#recover-and-exit) · [Monitoring](#monitor) · [HTTP/API integration](USER-MANUAL.md#http-integrations)

## CuePorch 1.0.0 operational support boundary

### What CuePorch 1.0.0 promises (and what stays beta / out of scope)

- **Production-supported in 1.0.0:** Self-hosted institutional video library, review links, showcases, embeds, 5-role team and organization governance, unified presets, AI usage ledger, Studio & Public Watch UI in Dark & Light Mode, chunked uploads across all 3 media surfaces (new uploads, replace video, alternate audio), PeerTube v8.3.2 HLS/live integration, verified backup/restore (`deploy/recovery.py`), `0.9.0 -> 1.0.0` schema-guarded upgrades and rollback, and signed/notarized Windows/macOS/Linux/GHCR releases verified by `packaging/verify_release.py`.
- **Beta / operator-verified:** Third-party SaaS OAuth connectors (Vimeo/LinkedIn/YouTube/CRM/commerce) exercised against simulated fixtures unless operator-configured; optional local AI models; commercial DRM license servers (Widevine/PlayReady/FairPlay); VR180/Dolby Vision hardware playback; multi-WAN high-concurrency streaming beyond single-node capacity.
- **Explicitly out of scope / post-1.0:** Paid storefronts/subscriptions/OTT apps (retired per Dec 3 product decision); Cloudflare Tunnel deployment track (requires a separate media origin; CuePorch serves video from the same origin as the UI, so Cloudflare Tunnel is post-1.0).

### Supported 1.0.0 deployment tracks and tooling

- **Cloud VPS + Caddy Automatic HTTPS (`vps`):** Recommended public track. Compose mounts `deploy/Caddyfile.docker.example` to proxy to `cueporch:19001` (and optional `peertube:9000`); host-installed Caddy uses `deploy/Caddyfile.example`.
- **Home/Office Linux + Tailscale HTTPS (`tailscale`):** Recommended private track. Keeps ports `80`/`443` closed and exposes CuePorch via `tailscale serve --bg --https=443 http://127.0.0.1:19001`.
- **Guided setup, SMTP diagnostics, backup, and rollback:** Use `deploy/setup-server.sh` / `deploy/setup_wizard.py` (generates `.env` with mode `0600`), verify mail delivery with `deploy/test_smtp.py` (redacts passwords in output), take live-safe verified snapshots with `deploy/recovery.py` (`sqlite3.backup()`, `collection/.catalog.lock`, `PRAGMA integrity_check`, `SHA256SUMS.txt`, and `snapshot.json`), and follow the [1.0.0 to 0.9.0 rollback procedure](docs/quickstart-server.md#rolling-back-from-100-to-090) for schema v2 pre-migration backups (`<data_dir>/backups/pre-schema-2-*/`, including `organization.sqlite` when present) and post-upgrade data caveats. See also [SECURITY.md](SECURITY.md) and [Release status](docs/release-status.md).

## Set up a host

Use one private data directory and isolated PeerTube destination per institution. Protect operator.json and the host .env with the operating system's service account permissions. On Linux the launcher creates private directories and credential files. On Windows select a user-private directory or apply the intended service account ACL. A named operator credential map can be supplied in CUEPORCH_OPERATOR_KEYS as a JSON object keyed by operator name.

Run the launcher as a service under Docker Compose using the published image `ghcr.io/forkcommons/cueporch:0.9.0` (`deploy/compose.server.yml`, `deploy/Dockerfile`, or a local `--build`) or systemd (`deploy/cueporch.service`). Set `CUEPORCH_HTTP_THREADS` (bounded `4..64`, default `16` for `institution.py`) so concurrent uploads or protected streams do not saturate Waitress's default 4-thread pool. Set `CUEPORCH_TRUSTED_PROXIES` (comma-separated IPs/CIDRs; loopback `127.0.0.1,::1` is trusted automatically when `CUEPORCH_PUBLIC_URL` starts with `https://`) so reverse-proxied visitors receive isolated rate-limit buckets while `secure_site()` continues enforcing the real TCP peer. Monitor liveness/readiness with unauthenticated `GET /healthz` and `GET /ready`. Put an HTTPS reverse proxy (see `deploy/Caddyfile.example`) in front of the application (`--host` defaults to `127.0.0.1`; pass `--host 0.0.0.0` inside isolated containers) and PeerTube. Configure the canonical video hostname, public port and HTTPS in the PeerTube host .env before initial publication, and set CUEPORCH_PUBLIC_URL for the stable site origin. Retain that canonical hostname across moves. Configure the reverse proxy's upload size and request timeouts for the institution's masters. Set CUEPORCH_MAX_UPLOAD_BYTES to the chosen limit. Keep private agreements, logs, media and backups on operator-controlled storage. Avoid access logs containing viewing session paths.

### Create the first workspace Owner

A fresh installation has no team member and therefore no workspace Owner.

**Recommended (0.4.0+ CLI, no loopback browser tunnel needed):** Run `init_owner.py` on the server host or inside the container:

```sh
python init_owner.py /data/collection /data/institution.sqlite "$CUEPORCH_INSTITUTION" \
  --email owner@example.org --name "Station Owner" --password-env CUEPORCH_OWNER_PASSWORD
```

**Alternative (loopback browser flow):** Create the first Owner from the server host over its loopback listener. Do not enter the installation operator credential at the public HTTPS origin.

1. On the server host, open `http://127.0.0.1:19001/team/members`, using the configured `--port`. The loopback page works while `CUEPORCH_PUBLIC_URL` is the public HTTPS origin; the application listener stays bound to `127.0.0.1`.
2. Enter the `operator` value from the installation's private `operator.json` under **Operator credential**, then choose **Open team members**. The request goes only to the loopback listener. Keep that credential out of the public origin, logs and receipts. A named key from `CUEPORCH_OPERATOR_KEYS` does not carry ownership transfer.
3. Invite the intended Owner. Choose **Administrator** as the invitation role; an invitation cannot grant Owner. Send the email, or copy the private link and share it out of band. The link uses `CUEPORCH_PUBLIC_URL`, so the recipient opens it at the public HTTPS origin and sets a local password.
4. Return to `http://127.0.0.1:19001/team/members` and choose **Make [member name] owner**. The member must have a local password. If the workspace already has an Owner, that account becomes an Administrator.
5. Sign in as the new Owner at the public HTTPS origin and confirm **Team members** opens without the operator credential.

The installation operator credential remains an independent recovery path. It does not create a team account, and it is not a substitute for the Owner's own local password. Preserve `operator.json` with the installation's private credentials and keep it outside the web root.

The workspace Owner or installation operator can review the configured Library upload limit and current archive volume usage on **Operator Home → Workspace capacity**. The dashboard also shows role counts, bandwidth served through CuePorch, and the rolling AI result limit from **Team settings → AI settings**. Capacity for a separate media host is managed on that host.

For viewer accounts, preserve the public `Host` header at the reverse proxy and set `CUEPORCH_PUBLIC_URL` to the exact HTTPS origin. Local desktop accounts can also use the loopback HTTP address. Take the institution database along when restoring accounts and Watch Later lists. Viewer identities and sessions are separate from operator credentials. The email address starts as a local sign-in identifier, not a verified identity. Configured account mail supports address verification and password recovery through the verified mailbox (`account_email.py`, `account_recovery.py`); second factors are separate account settings. Configure the TLS mail relay and canonical origin, verify an address you control, and test recovery before relying on it. Keep team, public Watch and organization identities separate.

For team invitations, set `CUEPORCH_PUBLIC_URL` to the workspace’s public HTTPS origin and configure `CUEPORCH_SMTP_HOST`, `CUEPORCH_SMTP_FROM`, `CUEPORCH_SMTP_PORT` (`587` for `STARTTLS` or `465` for `SMTPS`), and `CUEPORCH_SMTP_TLS_MODE` (`auto`, `starttls`, or `smtps`; `auto` uses `STARTTLS` on port `587` and `SMTP_SSL` on port `465` or custom implicit-TLS ports). If the relay requires authentication, supply both `CUEPORCH_SMTP_USER` and `CUEPORCH_SMTP_PASSWORD` through the service’s private environment. CuePorch checks the relay certificate against the service’s CA trust and logs sanitized relay errors (without credentials) via Python logging. After restarting, open **Team members** and test against an address you control. If the relay rejects the invitation, the created link remains available to copy. A relay acceptance means it accepted the message for delivery.

For the organization roster on the institutional server, set `CUEPORCH_PUBLIC_URL` to the same canonical HTTPS origin and preserve the public `Host` at the reverse proxy. The workspace Owner opens **Organization members** to create the organization, invite one rostered member and copy a single-use link. The member claims it from another device at that origin and signs in to the organization. These server routes exist only with a valid HTTPS `CUEPORCH_PUBLIC_URL`; without it the pages return 404 and the navigation entry stays hidden. The server creates and keeps one `workspace.json` identity in the workspace directory at startup. Organization cookies are separate from workspace sessions, and the desktop operator credential and `/desktop` routes are not accepted on these paths. Do not proxy the loopback desktop service to expose this page. The Owner can issue or cancel one single-use organization sign-in reset link for an active member who already has organization sign-in. Issuing it does not end current organization sessions; redeeming it ends every organization session for that member and changes only their organization credential. A reset link expires after seven days, is replaced by a newer reset, and stops working when canceled or used. Suspending or removing the member invalidates a pending reset. A reset does not write to a workspace database or change a workspace account, role, session, file or access. The Owner can also suspend, reactivate and remove roster members on this page. Suspending or removing deletes that member's organization sessions and every pending invitation, including a reset, cancels pending access requests, revokes open account links and keeps the member row for audit history; reactivation restores only the roster state so old sessions, reset links, invitations and revoked links stay ended. The Owner cannot suspend or remove their own owner row. These actions do not write to a workspace database or change that workspace's account, role, session, files or access. Account links use the explicit server routes under `/team/account-link` and `/api/team/account-links`; the member and the destination workspace account must both be signed in, and the destination workspace Owner must approve the exact request. The desktop `/team/organization-link` routes stay excluded. The configured server exposes the separate organization-derived grant API at `/api/team/account-grants`, and the desktop `/api/team/organization-grants` path stays absent. An active link grants nothing by itself. The destination workspace Owner can use the page to grant one active linked account view-only access to one private video in that workspace. The grant is separate from team sharing, workspace roles and organization roles. The linked account gets the ordinary Team Library player and first-party media route for that video; it does not get edit, comment, analytics, details, download or an account, role or session change. Withdrawing the exact grant removes that read and leaves independent team grants, roles, sessions and files untouched. If a link, roster member or workspace enrollment stops being active, the grant stops granting access but remains withdrawable by its exact revision; neither reactivation nor a fresh link restores it.

Weekly analytics uses the same TLS relay and sends only to opted-in Owners and Administrators whose current address is verified. Keep `institution.sqlite` with the workspace when restarting or restoring it. The service issues at most one accepted summary per account for the most recently completed UTC week. An explicit temporary SMTP rejection can retry at most twice. An interrupted send with an unknown outcome is left closed for that week so a restart cannot send a duplicate.

### Review link Web Push

Review-link device notifications are enabled when `CUEPORCH_PUSH_CONTACT` is set to a `mailto:` address or operator-controlled HTTPS contact URL and the installation has an HTTPS origin; restart CuePorch after changing it. CuePorch generates and stores its VAPID key in `review_push_key` inside `institution.sqlite`, so retain the database in backups and upgrades to keep browser subscriptions valid. The browser asks for permission from the review page's **Notifications** control, and the existing comment notification preference also applies to device alerts.

Delivery encrypts a small payload with ECE AES-128-GCM using the subscription's P-256 `p256dh` and `auth` values, signs a VAPID token for the push service origin, and posts with `TTL: 900`, a 7-second timeout and redirects disabled. Endpoint validation rejects credentials, fragments, backslashes, control characters, malformed hosts and non-default ports, allows HTTPS only except explicitly configured loopback HTTP for tests, and restricts destinations to default-port origins for `fcm.googleapis.com`, `updates.push.services.mozilla.com`, `*.push.apple.com` and `*.notify.windows.com` unless an operator adds exact space-separated origins to `CUEPORCH_PUSH_SERVICE_ORIGINS`. This blocks redirect and private-target SSRF abuse. Queued jobs are deduplicated, retry HTTP 429/5xx four times with `15 * 2**attempts` delay, remove 404/410 subscriptions unless the endpoint was resubscribed, and prune expired, disabled, revoked or password-changed links. The service worker validates the exact review path and opens the specific comment rather than an arbitrary URL.

Run each workspace with a dedicated data directory, operator credential, listener and HTTPS origin. A shared reverse proxy can route each hostname to its own listener. Use **Manage workspace links** to show approved destinations to groups. Invite members into the destination and assign their role there. For local development, run two desktop services with distinct `CUEPORCH_DESKTOP_PORT` values and use their loopback origins.

For a managed installation with separate public and local addresses use a service account against the actual canonical HTTPS PeerTube origin through --existing-peer. The default local listener configuration is for a workstation or staging host. Set support contact, coverage hours and on-call routing with the institution before offering staffed support.

For same-link replacement on an existing PeerTube server, verify that `video_file.update.enabled` is true and that the connected publishing account can edit the hosted video. CuePorch's provisioned host enables the setting. When an existing host declines replacement, the library retains both cuts and shows the host error in the delivery status. After the host configuration is corrected, retry the delivery for that work.

## GHCR container image

The server image is published to GitHub Container Registry as `ghcr.io/forkcommons/cueporch` (current release tags `ghcr.io/forkcommons/cueporch:0.9.0` and `:latest`, a native multi-arch OCI index for `linux/amd64` + `linux/arm64`). `.github/workflows/container.yml` builds from `deploy/Dockerfile` with a native matrix: `linux/amd64` on `ubuntu-24.04` and `linux/arm64` on `ubuntu-24.04-arm`. Each platform builds and smoke-tests the image with a mounted `/data` volume, `CUEPORCH_OPERATOR_KEY`, `CUEPORCH_INSTITUTION` and `CUEPORCH_PUBLIC_URL`, checking `GET /healthz` and `GET /ready` for HTTP 200. Publishing runs on `v*` tags (or explicit manual dispatch with push enabled): each platform pushes by digest with provenance and SBOM, and the gated merge job requires exactly two valid digests, creates the multi-arch manifest with `docker buildx imagetools create`, applies `0.7.0`, `0.7`, `sha-<short>` and non-prerelease `latest`, and verifies every published tag contains both `linux/amd64` and `linux/arm64`. Pull requests and manual dispatch without push do not publish. See `docs/release-status.md` for the exact published digest and run once recorded.

The image is a multi-stage build: `node:22-bookworm-slim` builds the browser UI, `python:3.13-slim-bookworm` installs Python dependencies into `/opt/venv`, and the `python:3.13-slim-bookworm` runtime stage installs Debian `ffmpeg`, `libxml2`, `libxslt1.1`, `libxmlsec1`, `libxmlsec1-openssl`, `curl` and `ca-certificates`. It runs as non-root user `cueporch`, defaults `CUEPORCH_BIND_HOST=0.0.0.0`, `CUEPORCH_PORT=19001`, `CUEPORCH_HTTP_THREADS=16` and `CUEPORCH_DATA_DIR=/data`, exposes port `19001`, declares `VOLUME ["/data"]`, and defines a `HEALTHCHECK` using `curl` against `/healthz` every 30 seconds (5-second timeout, 15-second start period, 3 retries). The container uses Debian-packaged FFmpeg rather than the bundled desktop binaries; see [NOTICES.md](NOTICES.md).

`deploy/docker-entrypoint.sh` requires `CUEPORCH_OPERATOR_KEY` (at least 24 characters), creates `/data/collection/manifest.json` when absent, and runs `python /app/institution.py --host ... --port ... /data/collection /data/institution.sqlite "$CUEPORCH_INSTITUTION"`. `deploy/compose.server.yml` uses `image: ghcr.io/forkcommons/cueporch:${CUEPORCH_IMAGE_TAG:-0.7.0}` and retains an optional local `build` (context `..`, Dockerfile `deploy/Dockerfile`) for `--build`. The compose `cueporch` service checks `/ready` every 15 seconds, mounts the `cueporch_data` volume at `/data` and binds `127.0.0.1:${CUEPORCH_PORT:-19001}:19001` for the local reverse proxy. Caddy (`caddy:2.9-alpine`), PostgreSQL (`postgres:17-alpine` by digest), Redis (`redis:8-alpine` by digest), PeerTube (`chocobozzz/peertube:v8.3.2` by digest) and optional `coturn` (`--profile turn`) run as separate upstream services.

Pull and start, or upgrade in place after backing up:

```sh
docker compose -f deploy/compose.server.yml pull cueporch
docker compose -f deploy/compose.server.yml up -d
```

Pin another published tag with `CUEPORCH_IMAGE_TAG=0.7` or `sha-<short>` in the compose environment. The `cueporch_data` volume holds `/data`: `collection/`, `institution.sqlite`, receipts and `operator.json`. Back up that volume (inspect the exact generated name with `docker volume ls`), the compose `.env`, PostgreSQL, Redis, PeerTube `media`/`config` and Caddy volumes together while writes are stopped or quiesced; for example:

```sh
docker run --rm -v <cueporch_data_volume>:/data -v "$PWD:/backup" alpine \
  tar czf /backup/cueporch-data.tgz -C /data .
```

Treat the archive as private because it contains instance secrets, rights agreements and unpublished presentations. Restore into a fresh stack or the same volume before routing traffic. Create the first Owner inside the container with:

```sh
docker compose -f deploy/compose.server.yml exec cueporch \
  python /app/init_owner.py /data/collection /data/institution.sqlite "$CUEPORCH_INSTITUTION" \
  --email owner@example.org --name "Station Owner" --password-env CUEPORCH_OWNER_PASSWORD
```

### Verify a published release mechanically

Run the deterministic anonymous release verifier from a checkout to check the published release, image manifests, receipts and CI evidence together:

```sh
python packaging/verify_release.py --version 0.9.0 --require-arches amd64,arm64
```

The command exits 0 only when all five gates pass and 1 otherwise. The `release` gate checks GitHub Release assets, byte counts and SHA-256 values against `SHA256SUMS.txt`; `ghcr` performs anonymous pulls of `0.7.0` and `latest` and requires every listed architecture; `receipts` checks published hashes in `signed-acceptance.json` and `hosted-roles-recovery.json` (and the macOS cutover receipt when supplied); `acceptance` confirms the exact commit referenced by `v0.7.0` has a successful Acceptance CI run; and `leftovers` rejects leftover `*-signed-*` releases/tags and `*-rc.*` tags for the version. The 0.7.0 check returned `RESULT: PASS` (exit `0`) with `macos_cutover_unsigned_dev: true`, because the macOS Cutover CI ran on the unsigned dev package rather than the signed and notarized bytes. Use `--json` for a machine-readable report, `--receipts-dir` and `--macos-receipt` for local receipt files, `--skip` for a bounded partial run, and `--strict-macos` to fail instead of warn on that macOS receipt difference. The verifier has 85 offline tests in `acceptance/test_verify_release.py`.

## Live and replay

CuePorch has no preset limit on concurrent station-produced live inputs. Set `CUEPORCH_MAX_LIVE_INPUTS` to a positive whole number before starting the station to match its encoder capacity. All CuePorch processes serving the same station should use the same setting and database directory. Browser broadcasts, station RTMP/SRT/DASH relays and scheduled prerecorded programs each occupy one slot per occurrence, including a primary and backup configured as one relay. Opening or editing a future event does not reserve a slot. If all slots are in use, stop an active studio input or wait for it to drain before retrying. A scheduled prerecorded program retries within its normal start window and reports when capacity prevents it from starting. The event calendar flags overlapping occurrences that could exceed a configured limit if they all use station production. Direct connections from an encoder to PeerTube and outgoing simulcast destinations use their separately configured capacity.

To run a time-limited station, set `CUEPORCH_MAX_LIVE_SESSION_SECONDS` to a positive whole number before starting it. For example, use `600` for 10-minute demo broadcasts. An occurrence’s time starts at the first encoded video frame that the station observes. A restart or a switch between station inputs for that occurrence uses the same deadline. Leaving the variable unset allows the station to stream for its usual event window. Direct PeerTube input uses the host’s policies.

For scheduled events, connect a live-enabled PeerTube instance and open the event's production controls. The provisioned Compose host listens on the same RTMP port inside and outside the container so the returned encoder address uses the configured port. The local default is 11935. Existing hosts must advertise a reachable ingest hostname and port. Remote encoders need operator-controlled ingest routing.

To offer direct Low-latency RTMP, run [MediaMTX](https://mediamtx.org/docs/features/authentication) as a sidecar on the CuePorch host. Use a separate listener and a high-entropy secret dedicated to this sidecar. The configurations below use the default CuePorch application port and dedicated local relay ports.

```yaml
rtsp: false
rtmp: true
rtmpAddress: 127.0.0.1:11936
hls: false
webrtc: false
srt: false
moq: false
api: true
apiAddress: 127.0.0.1:11937
authMethod: http
authHTTPAddress: http://cueporch-relay:REPLACE_WITH_RANDOM_SECRET@127.0.0.1:19001/api/internal/rtmp/authorize
authHTTPExclude:
  - action: api
paths:
  "~^cueporch/[a-f0-9]{32}$":
    source: publisher
    overridePublisher: false
```

Set `CUEPORCH_RTMP_RELAY_URL=rtmp://127.0.0.1:11936`, `CUEPORCH_RTMP_RELAY_API=http://127.0.0.1:11937` and `CUEPORCH_RTMP_RELAY_SECRET` to the matching secret in the CuePorch service environment. Keep the control API and authorization callback on loopback, and exclude the callback from public proxy routes. Use at least 24 ASCII characters that are safe in the user-info portion of a URL. For remote senders, configure MediaMTX's RTMPS listener and a trusted certificate, keep its CuePorch reader local, and set `CUEPORCH_RTMP_PUBLISH_URL` to the externally reachable RTMPS origin with its port. Never publish the control API. MediaMTX 1.21.1 is the relay version used for source commissioning.

To use two Low-mode encoders, select **Use an independent backup encoder** before preparing the RTMP relay. Set the programme output resolution for the station's CPU and network. Send both sources to the same server using their separate keys and supply audio and video from each. Independent inputs, encoders and networks reduce shared failures. Stream status shows both inputs and the selected feed. CuePorch normalizes both signals and sends the selected programme to PeerTube. When the primary recovers, stop the backup input to return the programme to the primary. The `POST /rtmp` production call accepts `backup` as a boolean and `height` as 360, 720, 1080 or 2160. The default remains one encoder.

For two encrypted SRT encoders in Low mode, choose separate UDP ports on the receiving interface and allow inbound traffic to both ports from the intended encoders. Each caller uses MPEG-TS, 128-bit SRT encryption and the passphrase for its listener. The same audience player and operator health view follow the selected feed. The `POST /srt` production call accepts an optional `backup_port` and an optional `height` selection with the same values as RTMP. Omit `backup_port` to prepare one listener.

For a Fail-safe MPEG-DASH contribution, expose CuePorch on its configured HTTPS origin. In the occurrence's production controls, choose **Prepare MPEG-DASH contribution** and copy its manifest endpoint and upload token. Set `CUEPORCH_DASH_TOKEN` in the transmitter's private environment. Run the transmitter on the encoder workstation with the manifest address shown in CuePorch.

```sh
python dash_transmitter.py --listen "https://media.example.org/event-ingest/EVENT/OCCURRENCE/RECEIVER/feed.mpd"
```

Direct the encoder to `rtmp://127.0.0.1:11938/live` with stream key `cueporch`. Use `--source` to change the listening address or to pull an existing feed when running without `--listen`. The transmitter repackages video and audio, retries transient upload errors, and sends the final manifest when the encoder stops normally. Use `--ca-file` to supply your internal certificate authority. Prefer an HTTPS reverse proxy that accepts at least 32 MiB for individual media fragments. Keep the published media contact domain and ingest credentials under the station's control.

The native launcher also accepts `--dash-transmitter` followed by the same options. It uses the service's bundled FFmpeg.

CuePorch accepts completed fragmented MP4 objects and an MPEG-DASH manifest with relative numbered templates. Each occurrence has its own credentials, delayed playback window and temporary spool. The delayed feed is also sent to the connected PeerTube host. To finish a contribution, send its remaining fragments before the final static manifest. CuePorch accepts exact transmission retries and seals the contribution against changes. Once the delayed audience has received the last fragments, the same watch link shows the event's end or waits for the saved replay. Verify the station's complete sender, receiver and playback path before an event.

For a permanent station signal, create a PeerTube live destination with live_destination.py. Supply PEERTUBE_USERNAME and PEERTUBE_PASSWORD privately. The command writes encoder settings to the specified private file and prints the embed. Send CivicCast's RTMP output to the corresponding address and stream key. Keep the local recording running independently.

Set a stable channel or meeting link with PUT /api/routes/channel/CHANNEL or /api/routes/meeting/MEETING, authorized with the operator credential. Supply revision, destination, description and public_authorized. For required civic records set public_record. The destination may be a PeerTube /videos/embed/UUID or CivicCast /api/public/embed-player/channel/CHANNEL. Choose the captioned CivicCast route until the actual hosted RTMP path carries selectable, synchronized live captions. For a station package the stable replay slug is the returned work ID. Use that same slug for the meeting's live route to preserve its URL at handoff.

For CivicCast-produced WebVTT on MPEG-TS HLS, station_caption_clock.py aligns zero-based cues to the presentation clock. Supply the captions directory and the retained first segment for that program timeline. Run it as new caption segments arrive. Existing timestamp maps are preserved. Retain a separate first segment for a new program or discontinuity. The automated rehearsal used synthetic spoken cues through the real CivicCast subtitle writer and public player.

Live automatic caption jobs use `event_captions.LiveCaptionJobs`, whose stopping event aborts scheduler scans and active workers and whose `close()` joins the scan scheduler and job threads. `library_events.stop()` attempts every teardown step independently and closes live and replay caption jobs before output, program, interpreter, Studio, recording, voice and script teardown, then raises the first error. This ordering prevents caption workers from starting new database work during shutdown.

## LinkedIn Live archives and consolidated social reporting

### Provider connections

CuePorch supports two separate LinkedIn OAuth connections in **Integrations**:

- **LinkedIn Company Page** (`linkedin_upload.py`): set `CUEPORCH_LINKEDIN_CLIENT_ID`, `CUEPORCH_LINKEDIN_CLIENT_SECRET` and `CUEPORCH_LINKEDIN_COMPANY_ID`; callback `/integration/oauth/linkedin/callback`; publication scope `w_organization_social`. Set `CUEPORCH_LINKEDIN_ANALYTICS=1` to request `r_organization_social rw_organization_admin` for reporting. A Company Page administrator and the approved Community Management product are required.
- **LinkedIn Profile** (`linkedin_profile.py`): set `CUEPORCH_LINKEDIN_PROFILE_CLIENT_ID` and `CUEPORCH_LINKEDIN_PROFILE_CLIENT_SECRET`; callback `/integration/oauth/linkedin-profile/callback`; publication scopes `w_member_social r_liteprofile`. The connection calls `GET https://api.linkedin.com/v2/me` (`X-Restli-Protocol-Version: 2.0.0`) for the member identifier and display name and needs no company ID. Set `CUEPORCH_LINKEDIN_PROFILE_ANALYTICS=1` to request `r_member_social` for reporting.

Restart the service and reconnect the account after changing scopes or enabling an analytics option. Publication-only integrations keep their existing scopes while the analytics options are off. Existing LinkedIn upload limits remain: MP4 between 75 KB and 500 MB, 3 seconds to 30 minutes.

### LinkedIn Live archive publishing

After a LinkedIn Live occurrence finishes, an operator or script can publish the retained replay or Library recording to the connected LinkedIn Company Page or personal Profile:

| Destination | Endpoint | Owner URN |
| --- | --- | --- |
| LinkedIn Company Page | `GET/POST /api/live-events/<uid>/<int:opens>/destinations/linkedin/archive` | `urn:li:organization:` |
| LinkedIn Profile | `GET/POST /api/live-events/<uid>/<int:opens>/destinations/linkedin-member/archive` | `urn:li:person:` |

`GET` returns the occurrence state (`completed`, `work`, `recording` and `archive` status, plus connection and allowed-mode fields). `POST` requires the operator credential and same-origin header `X-CuePorch-Social: 1`. Supply `id` (request UUID), `cut` (the current `video_version_key`), optional `work` (or `?work=` on `GET`) to choose a retained Library cut, optional `company` and `title` (defaults to the work or event title truncated to 100 characters, falling back to "LinkedIn Live replay"), plus `description`, `visibility` (default `public`), `connection_scope` (`workspace` or `personal`) and optional `connection_revision`.

The archive source resolver (`linkedin_live_job.archive_source`) requires a completed occurrence and uses either the imported replay (`live_imported_replay`) or a ready Library recording (`live_library_recording`). It returns pending with a reason when the occurrence has not finished, is waiting for Replay approval, or the Library recording is still being prepared, and unavailable when the occurrence was withdrawn or the recording failed. `POST` before completion or without a retained cut returns HTTP 409. Invalid or blocked explicit `work` selections return 404. Protected videos, missing destination connections, connection revision mismatches, changed cuts and a reused request `id` with different arguments return conflicts (409); multiple destinations without `company` return 400; outbound sharing policy is enforced through `enforce_sharing(feature="outbound")`.

Queued archives honor the existing **Publication** approval hold (state `waiting for publication approval` or `rejected`). The worker retries 429 and 5xx responses after 5, 20, 60 and 240 seconds, resumes encrypted chunk sessions after interruption, and records a dedupe row in `linkedin_live_archive` so a repeat request for the same event, occurrence, provider, company and work returns the existing job while it is `queued`, `delivered` or `unconfirmed` (a rejected approval can be retried). When the destination may have accepted the final upload but no confirmation arrived, the job enters the explicit `unconfirmed` state and the operator must check the LinkedIn Page or Profile before sending another copy. A confirmed archive records the LinkedIn link when the remote identifier is a valid URN.

### Consolidated social reporting

The social reporting page is at `GET /operator/analytics/social` (the operator credential form opens it). It lists confirmed social publications across nine destinations—YouTube, Facebook Page, LinkedIn Company Page, LinkedIn Profile, X, Instagram, TikTok Business, Tumblr and Shopify—with per-publication counts for `views` (Video views), `impressions` (Post impressions), `likes`, `comments` (Comments or replies) and `shares` (Shares or reposts). Statuses are `reported`, `permission`, `unavailable`, `rate_limit` and `disconnected`. The page supports filtering by video and platform, **Refresh metrics**, and a consolidated report panel with **Open consolidated report** and **Download CSV report**.

| Route | Method | Behavior |
| --- | --- | --- |
| `/api/analytics/social` | `GET` | List confirmed publications; filters `video` and `provider`, cursor `before`. Returns `{publications, next}`. |
| `/api/analytics/social/<job_id>` | `POST` | Refresh one publication's counts with header `X-CuePorch-Social-Metrics: 1` and body `{"video": "..."}`. |
| `/api/analytics/social/report` | `GET` | Consolidated report as JSON (`format=json`, default) or CSV (`format=csv`); filters `video`, `provider`, `destination`. |
| `/api/analytics/social/report.csv` | `GET` | CSV attachment `cueporch-social-report.csv` with `Cache-Control: no-store` and formula-safe quoting. |

The JSON report contains `filters`, `publications`, `videos`, `destinations`, `truncated`, `count`, `statuses`, `totals` and `reported`. Rows group by overall, each video and each destination (`provider_name · destination`), and reports cap at 100 publications with `truncated` set when more match. CSV columns are `video_id, video_title, provider, provider_name, destination, status, reason, link, views, impressions, likes, comments, shares`; cells beginning with `=`, `+`, `-` or `@` are prefixed with `'`. Team publisher access is scoped to owned or editable works and personal connections; team reports require a `video` filter (otherwise 403), and revoked access returns 403 or 404.

Readers use provider APIs where available: YouTube Data API v3 plus YouTube Analytics shares, Facebook Page video insights and comments, Instagram media insights (views falls back to plays), LinkedIn Company Page share statistics and `videoAnalytics` `VIEW_VIEW`, LinkedIn Profile posts plus `socialActions` and `videoAnalytics` `VIDEO_VIEW`, and X public metrics plus identifiable video attachment `view_count`. `social_metrics.measure_all()` runs provider lookups in a bounded `ThreadPoolExecutor` with `MAX_WORKERS=8` (capped by the batch size, skipping the pool for zero or one item), preserves input order and isolates per-provider errors. SQLite write transactions stay on the calling thread, readers open short-lived connections and OAuth refresh is serialized by the connection lock. TikTok, Tumblr and Shopify report `unavailable` with an explanatory reason rather than invented counts. Counts are from the latest provider read, separate from CuePorch playback, and are not stored in workspace backups, so a denied or removed record can display Unavailable after an earlier success.

## Vimeo Event Series discovery

In **Move from Vimeo**, the **Vimeo Event Series** section supports automatic discovery from the Vimeo account's Event Series API as well as the operator-supplied version 1 JSON fallback. Routes are `POST /api/migration/event-series/discover` for discovery and `POST /api/migration/event-series` for manual import. Discovery uses the same read-only, same-origin Vimeo transport as the rest of the migration inventory to read `/users/N/event_series`, paginated member events and member video IDs. Field-restricted requests retry once without `fields` when Vimeo returns HTTP 400. Discovery is bounded to 100 series, 100 events per series and 1000 videos, and manual inventories are limited to 128 KiB. Paths must be relative, same-origin and bound to the requested account; duplicate or invalid IDs are rejected.

Discovery outcomes are `available`, `empty` or `unavailable`. A top-level 401, 429 or 410 response marks discovery `unavailable`, leaves saved records untouched and shows the fallback hint that an operator-supplied Event Series JSON inventory remains available. A 403, 404 or 5xx response on a member page marks that membership incomplete and retains the issue; partial or truncated pages never create partial drafts. Captured definitions are stored in `vimeo_event_series_cutover`; capture refuses to replace a previously complete definition with an incomplete one.

The version 1 JSON fallback has exact keys `version` (`1`), `account` (`/users/<digits>`) and `series[]`. Each series has `source_id` (1–80 characters from `A-Za-z0-9_-`), `title` (up to 128 characters), optional `description` (up to 5000 characters), `event_ids` (up to 100 distinct numeric strings of 1–24 digits) and `membership_complete` (boolean). Unknown fields are rejected with 422 and a mismatched account returns 409. Download a template from the Move from Vimeo screen to start.

`create_ready` creates private CuePorch series drafts only when membership is complete and every listed event is mapped to a CuePorch event. Reconciliation reports `removed locally`, `source membership incomplete`, `event mappings needed`, `ready to reconstruct`, `destination differs` and `mapped` states in the details report. Local edits and removed drafts are reported and preserved, never recreated or overwritten. The Vimeo account token used by the migration inventory must permit reading the account's Event Series and events; if the API is unavailable or denied, the JSON fallback remains usable without touching saved CuePorch records.

## Recover and exit

Preserve the collection manifest and objects, CuePorch institution.sqlite, destination receipts, operator credentials, each workspace's workspace.json identity file, the optional primary organization.sqlite database, PeerTube database, data/config volumes and host .env. Backing up with `--database` includes the original and rendered files for saved Live Studio presentations. Keep backups off the serving host. Pause publishing jobs and stop the institutional service for an offline snapshot. The backup command temporarily stops PeerTube, captures it and restarts it. An existing snapshot path is protected from overwrite. Treat the snapshot as private because it contains instance secrets, rights agreements and unpublished presentations. Snapshots taken with `--database` also retain the original Vimeo seller CSVs for Owner retrieval after restore. Retain `institution.sqlite` to preserve review Web Push subscriptions and the `review_push_key` VAPID key; losing the database invalidates those subscriptions.

Live Studio scene and brand edits are kept only in the current tab's browser `sessionStorage`, under `cueporch.studio:<path>:<sha256 of operator credential>`. Reloading the same tab restores unsaved fields with the notice "Unsaved Studio scene or brand edits were restored in this tab. Save or discard them before leaving." and a **Discard unsaved edits** control; saving clears only the corresponding scene or brand draft, and a newer saved server base discards a stale local draft. Cross-tab, crash and other unsaved Studio states are not recovered by this mechanism and are not part of a service backup. Verify the same-tab behavior with `acceptance/test_live_studio_recovery.py`.

For protected playback, include the installation's private `protected-dash` directory in the stopped application snapshot and preserve either the dedicated `CUEPORCH_MEDIA_KEY` / `<db>.media-key` secret (when enabled) or the original installation operator secret separately. CuePorch uses that secret to unwrap the content keys in the database (falling back to the legacy operator key on `InvalidTag` so `0.3.0` backups stay readable). If the secret changes or the encrypted artifacts are lost, the Owner can rotate the affected videos from the retained originals. Serve protected watch and license requests from the same HTTPS origin. Keep the application data directory outside the web root because packaging uses private, temporary clear media. The protected routes check authorization on each request and send no-store responses. Preserve those response headers through the proxy.

If a previous public PeerTube job failed, restore its original publishing receipt before retrying protected activation. CuePorch uses the receipt and the original publishing account to make the known copy private and confirm its host status. A missing receipt, unmatched copy, or unconfirmed social publication can leave protected activation blocked. Resolve uncertain external copies at the original provider. Existing retained originals and private recovery snapshots remain available for operator archival work.

```sh
python deploy/recovery.py backup /private/station/host /private/station/collection /backup/station-snapshot --database /private/station/institution.sqlite
python deploy/recovery.py restore /backup/station-snapshot /private/restored --port 29000 --rtmp-port 21935
```

The destination must be a new directory and use fresh volumes. The tool verifies file hashes, restores PostgreSQL and media and preserves the original public URL. Route the institution's test hostname to the recovered listener. Test captions, known UUIDs, restricted screenings, grants and role access before switching public links. For a restored institutional application, run launch.py with its restored directory, the original institution name and --existing-peer pointed to the restored host with its service credentials. For rollback, point the institution-controlled domain to its last verified instance. External Vimeo IDs and URLs remain under Vimeo's control.

The portable institution export records named watch and embed appearances, named registration forms, workspace review defaults and upload defaults for each actor in `rights-and-routes.json`. Matching watch and embed names stay separate. Use the private host or data-directory snapshot for a complete restore.

To move individual presets, check the exported `preset_artwork` and `preset_fonts` files against `SHA256.json`. Upload referenced artwork to the destination with `POST /api/review-logos` using the multipart field `logo`; the returned digest must equal the digest in the preset. Upload referenced fonts through the destination brand kit editor, or transfer a portable preset package that carries its assets. Then call `POST /api/team/presets/import` on the destination with `X-CuePorch-Team: 1` and a JSON body containing `kind` and `record`. Use the array name from `rights-and-routes.json` as `kind` and one object from that array as `record`.

- `video_appearance_preset` and `viewer_form_preset` add named choices to the existing editors. An import changes an existing preset only when the request explicitly sets `replace` to `true`. Apply named presets to the desired videos or registration forms after import.
- `review_defaults` applies to the destination workspace. `library_upload_defaults` applies to the authenticated staff member and follows the destination's sharing policy. Select a source upload record explicitly. Its actor identifies the source and does not select or create a destination account. Setting `replace` to `true` authorizes overwriting saved defaults.
- Appearance, registration and review imports require the workspace Owner or an installation credential. Upload-default imports use the same staff access as the normal upload-defaults editor.
- If `requires_new_password` is true, supply a new destination `password` in the request body alongside `record`. Enter the password on the destination only and keep it out of the archive.

For protected videos, take the host backup with `--database` while the application is stopped. It keeps the private protection settings and wrapped content keys in SQLite and copies the completed generations referenced there. If a generation is incomplete, rotate that video on the source before taking another backup. For local desktop snapshots, keep the corresponding `collection/protected-dash` generations with the database. Leave packaging scratch directories out of copies. Preserve the original installation operator credential from `operator.json` or your service's private credential store.

With a different installation credential, a restored protected cut cannot obtain a playback license. Restart with the original credential to reuse its generation. If you need to keep the new credential, use **Rotate** in **Protected playback** to repackage the retained media as the Owner or installation operator, then check restricted and authorized playback before restoring traffic. Keep the original snapshot available while verifying the new generation.

## Monitor

Check failed or waiting jobs in the operator library and approval queue. Retrying an eligible delivery reconciles its local receipt with the destination before a new upload. Use the dry run and delivery report to distinguish absent media, missing metadata and hosting failures. Monitor free disk space, database backups, transcode queue, ingress, egress and support inbox. Before an upgrade, snapshot and restore a private copy, repeat the affected acceptance cases, and retain the last working source bundle and pinned images. Price egress and archival copies using the institution's own traffic and provider rates.

## Protected live distribution

The protected PeerTube live gateway can share a complete MPEG-TS segment between authorized viewers of the same occurrence. It uses a process-local cache bounded to 32 MiB, 128 segments, 2 MiB per segment and at most five seconds of origin-declared freshness. CuePorch checks the current event publication, access grant, territory and delivery state before serving media, including cache hits. Viewer responses carry `private, no-store`. Manifests, byte-range requests, replay media and local relay files keep their existing paths.

Use a trusted upstream that explicitly identifies an immutable segment version with a strong ETag and `Cache-Control: public, immutable, max-age=…`. It must guarantee the bytes at that URL throughout the declared freshness period. Keep that protected origin directly connected to the gateway so its cache headers do not expose authenticated segment traffic to an intermediary. Preserve its Date and Age headers. Unknown, mutable or partial resources pass through without reuse, and origin failure after freshness expires never falls back to expired bytes. CuePorch withdrawal takes effect on the next request. For a withdrawal performed only on the origin, an already-fresh segment may be served until its short lease expires.

For optional reuse across CuePorch gateway processes, give the parent process a dedicated random `CUEPORCH_LIVE_SEGMENT_SERVE_TOKEN`. Configure the viewer-facing processes with the parent's HTTPS origin as `CUEPORCH_LIVE_SEGMENT_PARENT` and the matching token as `CUEPORCH_LIVE_SEGMENT_PARENT_TOKEN`. Use a random URL-safe token of 43 to 128 characters. Keep the parent route `/internal/live-segment` on the operator-controlled network. This token grants access to the parent's active live segment delivery and is separate from operator, viewer and PeerTube credentials. The internal route resolves the current occurrence from the parent's own installation data. The viewer process sends an occurrence scope and segment name. PeerTube URLs, viewer credentials and clock leases stay on their existing sides of the connection.

Use gateways with current authoritative event and access state for the same installation. CuePorch does not replicate account or live-event state across independent installations. Each viewer gateway enforces access and territory before contacting the parent and again before serving its response. A scope or credential refusal fails closed. An unreachable parent falls back to that gateway's configured protected origin. A transfer interrupted after sending response headers requires a new client request. The parent still applies the same short immutable lease and resource limits. This option reduces duplicate reads at the source where the origin qualifies. Site selection, network provisioning and viewer egress remain operational responsibilities.

### Institution LAN edge

An institution can run a site-local edge for public live events available anywhere without registration. The site shares complete, immutable MPEG-TS segments across LAN viewers. Each request still reaches central CuePorch for authorization, occurrence and revision validation. A warm segment is unavailable as soon as central CuePorch refuses access or becomes unreachable. Private events, registration, geographic restrictions, local production feeds and replays use their regular delivery paths. Range requests go to the central gateway without reading or populating the LAN cache.

1. On central CuePorch and the site edge, configure the same dedicated random URL-safe `CUEPORCH_LAN_EDGE_TOKEN` of 43 to 128 characters. Use a different value from operator and parent-gateway credentials.
2. On the LAN host, set `CUEPORCH_LAN_EDGE_ORIGIN` to central CuePorch's HTTPS origin. Run the installed CuePorch launcher with `--lan-edge` and optionally `--port PORT` (1-65535, default 19002), or from a Python checkout run `python lan_edge.py`. It listens only on the LAN host's loopback port for the institution's HTTPS reverse proxy.
3. On the viewer-facing site proxy, route only `/lan-event-media/<ticket>/<digits>-<digits>.ts` to port 19002. Route playlists and all other paths to central CuePorch as usual. Serve both routes under the same viewer hostname and keep the loopback port private. A Caddy matcher for the local route is `path_regexp edge ^/lan-event-media/[.A-Za-z0-9_-]+/[0-9]+-[0-9]+[.]ts$`.

The site cache holds at most 32 MiB, 128 segments, 2 MiB per segment and five seconds of origin-declared freshness. Measure central bearer-authorized segment body bytes separately from the LAN proxy's viewer egress. A reused segment reduces central body traffic while both viewers still receive a full segment. Central authorization traffic continues on each request. Use the site's own logs for total LAN egress.

Run `python -m pytest -q -o junit_family=xunit1 --junitxml=lan-edge.xml acceptance/test_lan_edge.py` to verify two independent clients, decoded playback, byte counts, range isolation, withdrawal and denial when the central authority is unreachable. The fixture uses loopback by default. Set `CUEPORCH_TEST_LAN_EDGE_BIND` to a dedicated LAN interface address for a site-network rehearsal.

Set `CUEPORCH_TEST_LAN_EDGE_CAPACITY=1` for the bounded reference load. It fetches eight two-second H.264 and AAC segments with batches of 32 simultaneous HTTP clients, interrupts the central authorization route during a warm-cache batch, and repeats that batch after recovery. The XML records successful and denied responses, wall time, request latency percentiles, and central and viewer media bytes. Use a dedicated test interface and host when drawing site-specific capacity conclusions.

For a bounded source rehearsal, run the focused local gateway check with FFmpeg available. It creates 12 separate viewer sessions and two short MPEG-TS segments. The report records cold and post-revocation delivery, upstream reads, elapsed time and the workspace bandwidth total that the client responses reconcile to. The fixture uses a loopback origin and small media payloads, so use its results for functional checks on that host.

```bash
python -m pytest -q -o junit_family=xunit1 --junitxml gateway-rehearsal.xml acceptance/test_live_segment_distribution.py::test_live_segment_reuses_only_current_authorized_immutable_bytes
```

## Live event API

Issue credentials in **Live events → Developer access**. A token belongs to a single CuePorch workspace and is revealed at creation. Send it in the `Authorization: Bearer` header to that workspace's HTTPS origin. Follow the normal watch and embed URLs for audience playback. Registration, privacy, regional restrictions and publication approval apply there as they do in the operator console.

Routes below are relative to `/api/v1/live-events`. The event ID and occurrence timestamp are returned when an event is created or read. Calendar queries accept `from` and `to` as ISO dates, with a range of up to one year. For a finished replay, the event detail response includes watch and embed URLs for the applicable occurrence, subject to the event's publication and embed settings.

| Scope | Routes | Behavior |
| --- | --- | --- |
| `read` | `GET` at the base path, `GET /{event}`, `GET /{event}/{opens}/health` | Read the calendar, current revision, playback URLs, occurrences and host health. |
| `read` | `GET /{event}/{opens}/analytics` | Read CuePorch audience analytics for one live event or webinar occurrence. Use `?format=csv` for the operator report format. |
| `schedule` | `POST` at the base path, `PUT or DELETE /{event}` | Manage the calendar. The update body supplies the last returned `revision`. An older revision returns HTTP 409. Withdraw prepared occurrences and scheduled programs before deleting the event. |
| `produce` | `POST /{event}/{opens}/encoder`, `POST or DELETE /{event}/{opens}/rtmp`, `POST or DELETE /{event}/{opens}/srt`, `POST or DELETE /{event}/{opens}/dash`, `GET or POST /{event}/{opens}/preview`, `GET or PUT /{event}/{opens}/program`, `DELETE /{event}/{opens}/delivery` | Prepare an encoder, start or stop RTMP, SRT or MPEG-DASH contribution, inspect or release a private preview, configure a prerecorded program or withdraw delivery. Encoder credentials are sensitive. |
| `read` | `GET /{event}/{opens}/library-recording` | Read the retention state for this occurrence. A ready recording includes its Library work ID. |
| `produce` | `POST /{event}/{opens}/library-recording` | Request a Library copy. Enable replay and prepare the occurrence first. An unavailable recording returns HTTP 409. |
| `registrations` | `GET or PUT /{event}/registration`, `GET /{event}/registration/export`, `POST /{event}/{opens}/registrants`, `DELETE /{event}/{opens}/registrants/{id}/join`, `GET /{event}/registrants/{id}` | Manage the form, export registrations, enroll for an occurrence, revoke its personal link or retrieve the attendee referenced by a webhook. Only give this scope to an application authorized to handle those records. |
| `registrations` | `GET /{event}/{opens}/registrants`, `GET /{event}/{opens}/registration/export`, `POST /{event}/{opens}/registration/import` | Read or export the occurrence roster, or import contacts from a UTF-8 CSV with optional column mapping. |
| `attendance` | `GET /{event}/{opens}/attendance` | Read aggregate attendance for one occurrence: registered, measured and unmeasured counts and confirmed live attendance. Issue this scope on its own. |

```sh
curl --header "Authorization: Bearer $CUEPORCH_EVENT_TOKEN" "https://media.example.org/api/v1/live-events?from=2026-11-01&to=2026-11-30"
```

Send `application/json` for writes. The event body includes a title, event type, latency, visibility and a schedule. A one-time webinar in the station's local time can use this body.

```json
{
  "title": "Community arts program",
  "slug": "community-arts-program",
  "type": "webinar",
  "latency": "standard",
  "visibility": "public",
  "save_replay": true,
  "schedule": {
    "timezone": "America/Denver",
    "start": "2026-12-10T19:00",
    "end": "2026-12-10T20:00",
    "repeat": "none"
  }
}
```

The response supplies the accepted settings, publication state, stable event links and matching occurrences. Use its event ID to manage registration and its occurrence ID to prepare the encoder. To create a registered webinar, enable its form before preparing the encoder.

For station-delivered SRT, prepare the occurrence with Low or Fail-safe latency. Send `interface` and `port` to its SRT route. Include `backup_port` for a redundant occurrence. Configure the encoder as a caller with the returned `server` address and `passphrase` and keep the passphrase in private storage. Delete the SRT route to close its listener.

When station-delivered Low or Fail-safe playback is live, occurrence health returns `state: "live"`, `transport: "local"`, and the station’s `delivery_settings`. Use `hosted_state` to monitor the connected video host during direct playback. It can be `"waiting_for_encoder"` or `"unavailable"` while the station continues serving viewers.

The occurrence analytics response has two objects, `live` and `replay`. Each reports `loads`, `plays`, `watched_seconds`, `average_seconds_per_load`, `peak`, `current`, `unique_viewers`, `identified_plays`, `finishes` and `average_watched_fraction`. `current` counts recently active players for the current delivery phase. `peak` is observed concurrent playback. `unique_viewers` is null if plays were recorded and none could be identified. Finishes and watched fraction are replay metrics and are null when inapplicable or unavailable. A scheduled occurrence with no samples returns empty totals, and an unknown occurrence returns HTTP 404. The same measurements are shown in **Audience analytics** in the operator console.

The report covers observed playback in CuePorch-controlled players, subject to browser measurement preferences. For webinar integrations migrating viewership metrics, compare live `loads`, `peak`, `average_seconds_per_load` and `watched_seconds` with their previous live report. CuePorch reports replay separately and uses its own playback measurements. Read tokens receive aggregate figures. Use the existing `registrations` endpoints and attendee consent rules for named watch time. [Vimeo webinar analytics and metric definitions](https://help.vimeo.com/hc/en-us/articles/12426978814865-How-to-track-your-webinar-s-attendee-engagement-and-analytics)

Measured webinar attendance has its own scope. Issue a token with only **Read measured webinar attendance counts** (`attendance`) in **Live events → Developer access**. `GET /{event}/{opens}/attendance` returns `registered`, `measured_live`, `unmeasured_live`, `confirmed_live`, `live_attendance_fraction` and `measured_live_attendance_fraction` for that occurrence. A registration counts as measured only when it has an active share and a live playback session, so the attendance fraction is a lower bound while `unmeasured_live` is above zero. Both fractions are null until at least one registration is measured. The response carries no attendee identifiers, addresses, answers or playback samples, and reading it never changes consent or measurement. A `registrations` token cannot read it, and an `attendance` token cannot read the roster or its export. Enable measured attendance in the webinar's registration settings; without measurement the counts still report registered and unmeasured registrations. The operator console shows the same numbers with the occurrence roster.

To register someone through a trusted attendee application, supply `email`, applicable `first_name` and `last_name` values, and the enabled form's required answer keys in the registrant request. Supply checkbox answers as booleans or as `"yes"` and `"no"`. A retry for the same address and occurrence updates the stored answers and returns the same join link. The response includes the registrant identifier, the relative `join` URL and `expires_at` in epoch seconds. Deliver the full URL, including its fragment, privately to that attendee. The browser redeems it using a first-party cookie for the occurrence. An event password still applies. The event's ordinary form serves embedded viewers. When the occurrence ends, the personal link and its playback grants expire. Revoking the link immediately invalidates media URLs issued through it. Registration data remains available to the authorized organizer.

For bulk CSV registration, send `multipart/form-data` with a file part named `attendees`. Use `preview=1` to read the headers, form fields, suggested mapping and form revision without writing registrations. An explicit `mapping` is JSON from form field IDs to zero-based CSV column numbers. Common headers such as `Email address` and `Given name` map automatically. The optional `revision` rejects changes to the form since the preview. An invalid row aborts the batch and reports its source line. The result includes `added`, `existing`, `duplicates` and `occurrence`. Import can queue configured reminders and follow-ups. Imported attendees do not receive confirmation mail.

The occurrence roster supports an optional case-insensitive `email` substring and an `offset` with 50 entries per page. Attendee IDs, form answers and sources are scoped to the occurrence and are private to operators and clients carrying the `registrations` scope. The occurrence CSV exports the full roster regardless of the current filter. Use the series registration export for earlier records that lack a known occurrence.

The occurrence roster's `watch_time` is null until a viewer explicitly shares watch time and the player records playback in that viewing session. The JSON reports live and replay seconds and playback starts. The CSV leaves those columns blank when there is no named measurement. A viewer who stops sharing removes the association from the already collected samples for that session. Aggregate event metrics still include ordinary playback when the browser permits collection. Opt-in and withdrawal operate inside the viewing session's event and occurrence. Public watch and embed responses keep names, addresses and attendee reports private.

The API responds with HTTP 401 for missing, expired or revoked tokens, HTTP 403 for insufficient scope, and HTTP 429 with `Retry-After` after 120 authorized requests in a UTC minute. This limit is per credential. Use the workspace Owner's authenticated panel or `/api/operator/live-api/credentials` to list, issue or revoke tokens. A full private instance backup includes credential records. Portable collection exports exclude them.

When moving a Vimeo Live integration, issue a CuePorch workspace token and map Vimeo event URIs to CuePorch event IDs. Use the event calendar to select the occurrence before asking for encoder settings, health or delivery controls. Read the replay's `watch` and `embed` values from the occurrence after publication. Store those URLs separately from the series URL. Update callback verification and field names using the contract below. [Vimeo event integration reference](https://developer.vimeo.com/api/live/events)

### Organization live analytics

Designate one workspace as the organization’s reporting workspace. On its server, set `CUEPORCH_ORGANIZATION_REPORT_ORIGINS` to the exact space-separated HTTPS origins allowed to contribute. Include ports where required. The reporting workspace must trust each origin’s TLS certificate. A local navigation link does not enroll a workspace.

In each contributing workspace, its Owner opens **Live events → Developer access** and issues a dedicated token with only **Share workspace aggregate analytics** (`analytics_share`) selected. Send the token securely to the reporting workspace’s Owner. That Owner opens **Live events → Organization live analytics** and saves the source name, HTTPS origin and token. CuePorch checks the grant against that source before enrollment. The source’s Owner can revoke it in **Developer access**. The reporting Owner can remove the enrollment or replace its grant. For client access, the reporting Owner issues **Read organization aggregate analytics** (`organization_analytics`) only to authorized organization report readers. A regular workspace `read` token cannot read the organization report.

The reporting workspace’s own metrics are included. The report sums loads, plays and watch time separately for live and replay across reachable sources. Both date fields refer to UTC occurrence start dates, including both endpoints. The default is the last 30 days, and the maximum range is 366 days. The totals count playback observed by CuePorch-controlled players. The report does not combine viewer identities, unique-viewer estimates, peaks or named attendance. For an unreachable workspace or a refused grant, the report is marked partial and lists that source’s status. Its values are blank and excluded from the totals. A new report fetches current source data and does not reuse data from an earlier report.

| Scope | Endpoint | Behavior |
| --- | --- | --- |
| `analytics_share` | `GET /api/v1/live-analytics/workspace` | Return this workspace’s aggregate `metrics.live` and `metrics.replay` objects. |
| `organization_analytics` | `GET /api/v1/live-analytics/organization` | Return organization `totals`, contributing `workspaces` and a `complete` flag. Use `format=csv` for the same report as a CSV. |

Both endpoints accept `from` and `to` as ISO dates and report `loads`, `plays` and `watched_ms`. Roster management uses `GET` or `POST /api/operator/live-api/reporting-workspaces` and `PUT` or `DELETE /api/operator/live-api/reporting-workspaces/{id}`. Use workspace Owner authentication plus `X-CuePorch-Team: 1` on JSON mutations. Send `name`, `origin` and `token` to enroll, adding `revision` to replace a grant. Send the current `revision` to remove an enrollment. The roster supports up to 32 enrolled sources. Enrollment secrets are encrypted in the reporting workspace’s private database and excluded from roster responses. Preserve the installation signing credential with an authorized private backup to recover them.

### Live event webhooks

Set `CUEPORCH_EVENT_WEBHOOK_ORIGINS` to a space-separated list of exact HTTPS receiver origins, including a port when needed, and restart CuePorch. The receiver needs a TLS certificate trusted by CuePorch. Callback URLs may include a path. CuePorch rejects query strings, fragments and embedded credentials, and does not follow redirects.

As workspace Owner, `POST /api/operator/live-api/webhooks` with `endpoint` and a `topics` array. Copy the `signing_secret` from the creation response into your receiver's secret storage. `GET` on the same path lists subscription IDs and supported topics. `GET /api/operator/live-api/webhooks/{id}` lists recent deliveries, attempt counts and HTTP status codes. `DELETE` at that path revokes the subscription and removes its delivery queue and history.

To replace a signing secret, send `POST /api/operator/live-api/webhooks/{id}/rotate` as workspace Owner. The response contains the new `signing_secret` once. Update the receiver's secret storage promptly. Any delivery already in progress can finish before rotation returns. Future attempts use the new secret and retain their delivery ID, body and retry history. During the switch the receiver can return a retryable status until it has the new secret. If a delivery is still finishing and rotation returns HTTP 409, retry the rotation.

| Topic | CuePorch sends it when |
| --- | --- |
| `live-event-updated` | An operator or API client saves a new event or revision. |
| `live-event-deleted` | A client with the `schedule` scope deletes the calendar event at `DELETE /api/v1/live-events/{event}`. Withdraw prepared occurrences and scheduled programs first. The event leaves the calendar and its old link stays reserved. Separately saved library recordings and audit history are retained. Repeating the deletion returns 204 without a second callback. |
| `live-event-clip-created` | CuePorch provisions a live clip on the delivery host. |
| `live-event-started`, `live-event-ended` | CuePorch observes the start and end of the occurrence on the delivery host, or an operator withdraws a live occurrence. |
| `live-event-archive-available` | The retained replay is ready and the event's publication rules allow access. |
| `registration-deleted` | `DELETE /api/v1/live-events/{event}/{occurrence}/registrants/{roster-id}` removes an occurrence roster entry, cancels its join links and returns 204. Other dates keep their registrations. Old anonymous form grants issued before identity tracking require a fresh registration or mailbox sign-in on that date after a removal. The callback contains only the opaque roster ID. |
| `registration-created`, `registration-updated` | An occurrence receives a new attendee or an API or CSV update changes that attendee's stored answers or address casing. The payload includes an opaque `data.registrant` ID. Look up the attendee with `GET /api/v1/live-events/{event}/registrants/{id}` and a token with the `registrations` scope. |

Each JSON delivery contains `id`, `type`, `event`, `occurrence`, `occurred_at` and `data`. The occurrence is null for event-wide changes. Verify the `X-CuePorch-Signature` header against `v1=` followed by the hexadecimal HMAC-SHA256 of the `X-CuePorch-Timestamp` value, a literal period and the raw request body, using the subscription secret. Compare in constant time and reject stale timestamps. Store the `X-CuePorch-Delivery` ID to make processing idempotent, then return HTTP 2xx. CuePorch retries other statuses and connection failures with the same ID and payload, using a fresh timestamp and signature. The five retry delays are 10, 30, 120, 300 and 900 seconds.

### Webinar email relay

Use the public HTTPS origin and the same SMTP-over-TLS settings as team invitations. The relay accepts or rejects each recipient address. The production panel reports `accepted` when the relay accepts a message. Delivery to the recipient's inbox depends on the relay. If the connection fails or the relay rejects a message, CuePorch retries after 15 seconds, one minute and five minutes as long as the message remains applicable. A lost acknowledgment can result in another attempt. Include the event mail queue in private instance backups by preserving `institution.sqlite`.

An operator can read or update `/api/live-events/{event}/registration/email`. Submit the current `revision` and `settings` with `confirmation`, `reminder_minutes` and `follow_up_hours`. Pass an empty reminder list and null follow-up delay to turn those messages off. Turning off a message type cancels its pending jobs. A private, withdrawn or superseded occurrence and revoked personal links prevent sending. Configured publication approval holds the mail until the event is eligible. Use the live event's own settings to control whether a follow-up can link to a released replay.

## Source-only validation

The Acceptance CI workflow builds the browser assets and runs the acceptance suite with pytest on Ubuntu for pull requests and pushes to main. Download the acceptance-results artifact for the tested Git revision and inspect its JUnit results, including skips. The container packaging workflow (`.github/workflows/container.yml`) builds native `linux/amd64` and `linux/arm64` images, merges per-platform digests into the multi-arch GHCR manifest, verifies both platforms are present, and smoke-tests `/healthz` and `/ready` with a mounted `/data` volume on each architecture; `acceptance/test_container_packaging.py` checks the Dockerfile, entrypoint, compose default image and workflow contract. The mechanical release gate (`python packaging/verify_release.py --version 0.9.0 --require-arches amd64,arm64`) checks release assets and hashes, anonymous GHCR pulls and required architectures, signed/hosted receipt hashes, exact-commit Acceptance CI, and leftover tags/releases in one deterministic anonymous command. The WooCommerce Integration workflow exercises storefront playback and revocation on its own disposable WordPress installation. On a developer machine, build the UI first and use pytest with the specific affected file or test ID. Each source cutover receipt records its launcher digest, source revision, working-tree state and platform.

Use the versions in requirements.txt for the product. Browser cases additionally need Playwright and a headless Chromium browser. The Windows rehearsal used Edge. The station integration tests use CivicCast's Python package and, for captions, its built portal-public bundle at revision 0b8ab5accac4fc6ebbc6886d5d3d9006bdc0c65f. Run the exact commands in the acceptance record. Run separate copies for different institutions and migrations. A customer Vimeo account is optional.

For a grouped development rehearsal, build the browser UI with `npm ci --prefix ui` and `npm run build --prefix ui`, then run `python acceptance/installed_package.py desktop_service.py . cutover.json --source --only fresh --cutover-only`. Install the packages in `requirements-acceptance.txt` and have FFmpeg on `PATH`. This starts the local Python service and checks Vimeo migration, workspace permissions, adaptive and progressive playback, embed cutover and recovery. The manually triggered Native packages workflow runs these checks on fresh native installations for Windows, macOS and Linux.

The desktop launcher accepts `--export-archive NEW_DIRECTORY` and `--restore-live-bindings ARCHIVE_DIRECTORY`. Shut down CuePorch before using either action. Supply `--data WORKSPACE_DIRECTORY` to select a different initialized workspace. The second action restores private Vimeo event and series bindings into a workspace for the same institution. A full recovery, including credentials and recordings, uses the private snapshot procedure above.

For a portable exit, pause institutional writes and run `python export_institution.py COLLECTION DATABASE NEW_DIRECTORY`. Choose a destination outside `COLLECTION` and store this export privately. It includes media, hashes, video details and embed placements, screening agreements, case history, routes, saved slide presentations, and the team roster, grants, groups and membership activity. The rights-and-routes file also records showcase settings, ordered videos, Vimeo collection mappings and Channel playback grants. Each grant links to its approval decision by ID. Referenced showcase artwork is stored by checksum. Restoring password access requires the offline snapshot. Team credential hashes, active sessions, invitation tokens and Vimeo seller reports are excluded. Protected videos in the portable collection are marked private. The rights record identifies the protected cuts and their settings. Use it to reapply protection before making the retained media available. Use the full offline snapshot to resume protected playback and retain existing access controls.

To move Vimeo live-event and Event Series bindings separately, initialize the destination for the same institution and stop its service. Run `python portable_live_bindings.py ARCHIVE DESTINATION_DATABASE` against the private export directory. The importer verifies the rights record checksum and restores event schedules, series membership and source IDs as private drafts. Existing source mappings retain destination edits. A destination ID or slug conflict rolls back the import. The command reports any omitted series members that lack a Vimeo event mapping. Use the offline snapshot to carry credentials, live registrations, occurrence delivery, replay attachments and publication state.

To restore subtitle translation history, initialize the destination with the current CuePorch version, shut it down, then run the desktop launcher with `--data WORKSPACE_DIRECTORY --restore-translation-history ARCHIVE_DIRECTORY`. The archive checksum and institution must match. The Library shows the saved results as read-only history, including states at export. Restored history never resumes the saved jobs. A repeated import of the same reports is safe. An archive written before translation history was exported restores nothing and leaves the destination unchanged. A conflicting batch ID rolls back the import. To translate again on the destination, start a new batch using its model and approval settings.

For a local desktop library, shut down CuePorch, then copy its entire data directory to an unused private location. Keep any separate video host's snapshot with it. Start CuePorch with the restored copy as its data directory and preserve the service address when restoring old links. Sign in again and verify known public and password-protected links, group access, and a sample of stored files before restoring traffic.

Configure named editorial contacts with CUEPORCH_OPERATOR_KEYS and publish CUEPORCH_SUPPORT_CONTACT, CUEPORCH_SUPPORT_HOURS, CUEPORCH_ESCALATION_CONTACT and CUEPORCH_RECOVERY_CONTACT. The institution owns these contacts and monitors the case inbox.

The **Source cutover** workflow can also exercise the grouped feature rehearsal on macOS and Linux. Select **features** to exercise the Library, privacy, review, registration, analytics, creator and event workflows against the source service. Select **cutover** for the synthetic account move, rights checks and isolated restore. Each run attaches a receipt identified by scenario, operating system and checkout. The native package workflow covers installed behavior separately. Installed desktop organization coverage (`02.07`, `12.01–12.03`) exercises organization claim, sign-in, account link, derived view grant and withdrawal through `acceptance/installed_organization_flows.py`; live customer organization tenants and packaged field installations remain outside automated fixture claims.

### Verify native delivery against the pinned host

Run the Native packages workflow with the `hosted` suite to rehearse the Linux installer against a disposable PeerTube service from the pinned Docker Compose configuration. The service is reachable only on the runner's loopback interface. The scenario publishes eligible migrated video, verifies that Contributor and Viewer access cannot publish the private hosted record, and checks a Viewer grant and revocation. It then uses the installed launcher's archive command, verifies the exported original against the source digest and decodes the recovered media in a separate installation profile with new credentials and no video-host connection. The receipt records the tested commit, installer hash and Compose image digests.

### Verify a second SAML provider

Download and unpack the SimpleSAMLphp 2.4.13 full release into a disposable directory. Check the archive against SHA-256 `b65c31b28af901e6fac299b3f133eff6f3bdae4b01383a65e6c3e1fc93e9b503`. Use PHP with OpenSSL, mbstring and XML support. Set `CUEPORCH_TEST_SIMPLESAMLPHP` to the extracted directory and `CUEPORCH_TEST_PHP` to the PHP executable if it is outside PATH. Run `python -m pytest -q -o junit_family=xunit1 --junitxml=simplesamlphp.xml acceptance/test_simplesamlphp.py`. [SimpleSAMLphp full release](https://github.com/simplesamlphp/simplesamlphp/releases/tag/v2.4.13)

The isolated browser fixture signs in through a real SimpleSAMLphp tenant and exercises signed group changes, protected media, workspace sign-out, denial of a deactivated provider user and revocation of that user's existing workspace session by the workspace administrator. SimpleSAMLphp supplies browser Redirect/POST logout in this test deployment. CuePorch's signed SOAP logout and SCIM provisioning are covered separately. [SimpleSAMLphp IdP documentation](https://simplesamlphp.org/docs/2.4/simplesamlphp-idp)

## Optional Widevine and PlayReady license proxies

For a commercial protection profile, set **CUEPORCH_DRM_MIN_HDCP** to **1.4**, **2.2** or **2.3** to require a usable display path before the browser requests a license. An unsupported policy API or restricted display prevents playback. Configure the corresponding output restriction in the commercial license as well. A browser-side preflight provides earlier feedback. The content decryption module enforces license terms. [W3C Encrypted Media Extensions](https://www.w3.org/TR/encrypted-media-2/)

CuePorch supports one protection profile per current retained H.264/AAC rendition in MPEG CENC (AES-CTR). Clear Key remains the default. Set `CUEPORCH_WIDEVINE_PROXY_URL` or `CUEPORCH_PLAYREADY_PROXY_URL` on the server to the fixed HTTPS endpoint of the corresponding license proxy you operate or trust. Use a trusted server certificate. The URL uses a fixed path with no credentials, query or fragment. CuePorch connects directly and rejects redirects. Reprovision the rendition if the endpoint URL changes.

Provision the matching KID and AES-128 content key with your license service first. Keep the content key and proxy bearer out of command histories, logs and deployment examples. Using the installation operator or team Owner session, send a same-origin GET to `/api/library/work/<work-id>/protected-playback` to obtain `renditionDigest`. Send a JSON PUT to the same path with `X-CuePorch-Team: 1`. Use `"action": "enable"` for first activation or `"action": "rotate"` with a fresh KID and key. Include exactly one `widevine` or `playready` object.

| Field | Value |
| --- | --- |
| `source` | The returned `renditionDigest` for the intended retained MP4 |
| `kid` | The provider's content key ID as a UUID |
| `key` | The corresponding AES-128 content key as 32 hex digits |
| `pssh` | Widevine only. The provider's complete PSSH box as standard base64, up to 4 KiB decoded |
| `bearer` | A proxy bearer credential scoped to this rendition's KID |

CuePorch posts the bytes from the browser's EME license-request or renewal event as `application/octet-stream` with the provisioned `Authorization: Bearer …` and the server-derived `X-CuePorch-Key-ID`. The proxy must check that the challenge is for that KID and that the bearer permits only that KID before issuing a license. It returns the bytes accepted by the CDM's `MediaKeySession.update()` as HTTP 200 with `application/octet-stream`. For PlayReady, use an adapter for any vendor-specific wrapping, SOAP headers or response formatting. CuePorch supplies the PlayReady 4.2 header with one AES-CTR KID and routes licensing through its authenticated same-origin endpoint. CuePorch limits challenges to 64 KiB and responses to 256 KiB. The bearer remains encrypted under the installation credential in local state. CuePorch clears the wrapped content key from active state after packaging. Preserve the configuration and installation credential when restoring the protected media and database.

Commercial provisioning applies only to the selected current rendition. Historical review cuts are unavailable while either commercial profile is active. Enable or rotate fails closed while external public delivery remains unresolved. Use `{"action":"rotate","keySystem":"clear-key"}` to explicitly switch an active commercial work to Clear Key. An unavailable CDM or denied license stops playback. Withdrawal stops future CuePorch license requests. The license service controls expiry of issued licenses.

Source acceptance exercises both profiles with a local HTTPS proxy. PlayReady targets the `com.microsoft.playready.recommendation` EME profile on compatible clients, including supported versions of Edge on Windows. Actual licensed playback, hardware security level, output restrictions, individualization and other devices require validation with your provider and clients. [Microsoft PlayReady key system strings](https://learn.microsoft.com/en-us/playready/overview/key-system-strings), [Microsoft PlayReady DASH signaling](https://learn.microsoft.com/en-us/playready/specifications/mpeg-dash-playready), [Google Widevine architecture](https://developers.google.com/widevine/drm/overview)

Run `python -m pytest -q acceptance/test_widevine_proxy.py` to exercise both local proxy profiles. On Windows with PlayReady-capable Edge, set `CUEPORCH_TEST_NATIVE_PLAYREADY=1` to also exercise native challenge generation against a proxy that deliberately denies the license.

## Optional FairPlay Streaming for protected video

Configure `CUEPORCH_FAIRPLAY_PROXY_URL` as the fixed HTTPS endpoint of your FairPlay license adapter, `CUEPORCH_FAIRPLAY_CERTIFICATE` as the path to its application certificate in DER format, and `CUEPORCH_FAIRPLAY_PACKAGER` as the absolute path to your trusted Shaka Packager executable on a POSIX host with `/dev/stdin`. Source verification used the upstream Shaka Packager 3.9.3 executable on Linux. CuePorch supplies the raw encryption arguments over a temporary stdin pipe and publishes only the CBCS-encrypted HLS generation. [Shaka Packager raw key encryption](https://shaka-project.github.io/shaka-packager/html/tutorials/raw_key.html), [Apple HLS authoring specification](https://developer.apple.com/streaming/hls-authoring-specification-for-apple-devices.html)

Use the same Owner-controlled provisioning endpoint and rendition digest as above. Submit a `fairplay` object with `source`, `kid`, `key`, and `bearer`. Register that KID and key with the Key Server Module (KSM) first. The HLS key URI uses `skd://<kid>` where `<kid>` is the canonical UUID. The adapter must validate that the browser's opaque SPC is for exactly the KID allowed by the relay bearer and return the corresponding raw CKC over the binary HTTPS contract above. Keep the application certificate's corresponding private key and FairPlay deployment credentials on the license service. Changing the certificate or proxy endpoint requires reprovisioning.

The current rendition uses modern `com.apple.fps` EME with native HLS. Playback requires a compatible Safari client. The playlist and its segments use a short-lived grant bound to the viewing session's cookie. Keep these playback URLs out of access-log exports and cache them only according to their private, no-store response headers. License unavailability, unsupported browsers and withdrawal block playback without a clear fallback. Historical review cuts require the Clear Key profile.

Set `CUEPORCH_TEST_FAIRPLAY_PACKAGER` to the executable path and run `python -m pytest -q acceptance/test_fairplay_proxy.py` in the source acceptance environment. This exercises real local CBCS media and a controlled HTTPS SPC/CKC relay with simulated native HLS and CDM events in Chromium. Production proof requires an Apple-approved application certificate, the corresponding licensed KSM, and successful playback on the intended Safari versions and devices. [Apple FairPlay deployment credentials and SDK](https://developer.apple.com/streaming/fps/)

### Set up local captions on Windows

CuePorch uses a separate TextFlowKit installation for automatic captions on videos, live events and replays. On a fresh Windows x64 account, obtain the 0.1.19 setup executable and `WINDOWS-SHA256SUMS` from the TextFlowKit release. The published Setup is unsigned. Compare its SHA-256 against the release checksum before installing. Choose the default location under the account that runs CuePorch. The Windows package supplies the Python runtime, bundled FFmpeg, Whistle model and streaming engine. [TextFlowKit Windows release](https://github.com/scottconverse/textflowkit/releases/tag/v0.1.19)

Confirm that `%LOCALAPPDATA%\Programs\TextFlowKit\runtime\python.exe` and `%LOCALAPPDATA%\Programs\TextFlowKit\models\whistle.cact` exist, then restart CuePorch. To check the runtime, use TextFlowKit's `doctor` command and confirm it reports a cached Whistle model. In CuePorch, the Languages and subtitles page reports whether the runtime was found and, when its model directory is known, whether `whistle.cact` is present. A found runtime and model are setup evidence, not proof of recognition. Upload a short known recording and set its original language with subtitle generation enabled. Confirm that the track has timed text and the expected words. If caption approval is enabled, approve the pending job before checking the generated track. Translation requires a separately configured loopback model.

On Linux x64 or Apple Silicon, install the TextFlowKit 0.1.19 wheel in a separate Python environment. Set `CUEPORCH_TEXTFLOWKIT` to that environment's `bin/textflowkit` and `CUEPORCH_TEXTFLOWKIT_PYTHON` to its `bin/python` before starting CuePorch. TextFlowKit verifies the platform-specific Needle executable and the Whistle model before use. Run an initial local-file transcription to seed the model cache, then set `TEXTFLOWKIT_OFFLINE=1` and optionally `TEXTFLOWKIT_MODELS_DIR` for a dedicated cache. The published Whistle dependency for this release supports Apple Silicon and the Linux runners used here. [TextFlowKit installation instructions](https://github.com/scottconverse/textflowkit/tree/v0.1.19#quick-start)

The full macOS and Linux native workflow runs a separate offline TextFlowKit preflight before the package build. It uses a synthetic reading of “The council is now in public session. The meeting is open.” generated with Windows System.Speech and encoded as a lossless FLAC. The installed CuePorch check uses a fresh operator workspace, checks the generated timed transcript and custom vocabulary, exercises the approval control, and decodes guest playback. The workflow retains both the standalone runtime and installed-package receipts.

### Rehearse concurrent live production

Build the browser assets and use the source acceptance environment described above. Point `CUEPORCH_TEST_MEDIAMTX` at a MediaMTX executable, `CUEPORCH_TEST_SPEECH` at a short WAV containing intelligible speech, and `CUEPORCH_TEXTFLOWKIT_PYTHON` at the Python interpreter for an installed TextFlowKit with a usable offline caption model. Run the combined case directly:

```shell
python -m pytest -q -o junit_family=xunit1 --junitxml=combined-production.xml acceptance/production_overlap.py::test_combined_production
```

It exercises two encrypted SRT programs, seven browser guest feeds, four concurrent registration clients, a 100-person webinar roster, and live caption generation. The JUnit properties record overlap and continuing playback after one program stops. The test uses synthetic camera feeds, a local PeerTube-compatible control and caption origin, and real media encoders, browser decoders and speech processing. Use it to check production contention on the machine under test. The separate two-hour caption receipt measures duration.

### Social analytics authorization

Enable provider read consent on the workspace OAuth app before connecting the publishing account. With each provider's approval, set `CUEPORCH_YOUTUBE_ANALYTICS=1` to request `youtube.readonly` and `yt-analytics.readonly`, `CUEPORCH_FACEBOOK_ANALYTICS=1` to request `read_insights` alongside Page engagement access, `CUEPORCH_LINKEDIN_ANALYTICS=1` to request `r_organization_social` and `rw_organization_admin`, or `CUEPORCH_LINKEDIN_PROFILE_ANALYTICS=1` to request `r_member_social` for the LinkedIn Profile connection. Restart the workspace and reconnect the original account to grant the additional access. Facebook requires a Page that granted content and insights access. LinkedIn Company Page reporting needs a Company Page administrator and the approved Community Management product; LinkedIn Profile reporting uses the member's own posts and video analytics. X uses the existing `tweet.read` and `users.read` grant and requires the developer application's API entitlement. Publication-only integrations continue with their existing scopes when the analytics options are off.

A refresh reads provider counts for a retained, confirmed CuePorch publication using its authorized account and remote identity. It does not fetch unrelated account data into the report or store provider counts in workspace backups. Counts are from the latest provider read, so a denied, missing or removed record can display Unavailable after a previous successful read. The consolidated report UI and JSON/CSV routes are described under [LinkedIn Live archives and consolidated social reporting](#linkedin-live-archives-and-consolidated-social-reporting).
