# Security Policy

## Supported Versions

Security updates are provided for the CuePorch 1.0.0 release line and the 0.9.x rollback line:

| Version | Supported |
| --- | --- |
| `1.0.x` | Yes (current shipped release) |
| `0.9.x` | Yes (previous / rollback line) |
| `< 0.9.0` | No |

## Supported Deployment Assumptions (1.0.0)

CuePorch 1.0.0 supports two server deployment tracks for HTTPS hosting, plus a loopback-only desktop mode:

- **Cloud VPS + Caddy Automatic HTTPS (`vps`) — recommended public track:** Caddy terminates TLS on ports `80`/`443` and proxies to the internal Compose service names (`cueporch:19001`, and optional `peertube:9000`) using `deploy/Caddyfile.docker.example`. For host-installed Caddy, use `deploy/Caddyfile.example`.
- **Home/Office Linux + Tailscale HTTPS (`tailscale`) — recommended private track:** Keeps ports `80`/`443` closed and exposes CuePorch only over your tailnet via `tailscale serve --bg --https=443 http://127.0.0.1:19001`.
- **Desktop loopback mode:** The native desktop launcher binds strictly to `127.0.0.1` for single-user local use. **Do not** expose the desktop `/desktop` service through a public reverse proxy.
- **Out of scope for 1.0.0 — Cloudflare Tunnel:** Cloudflare Tunnel is deferred to post-1.0 because hosting streamed video behind Tunnel requires a separate media origin; CuePorch 1.0.0 serves video from the same origin as the UI.

Configure `CUEPORCH_TRUSTED_PROXIES` accurately behind a reverse proxy so per-visitor rate limits honor `X-Forwarded-For` without global `ProxyFix`, preserving real TCP peer checks for `secure_site()`. The `tailscale` track defaults `CUEPORCH_TRUSTED_PROXIES` to `127.0.0.1,::1` (loopback only); on Docker Compose / `vps` deployments, narrow `CUEPORCH_TRUSTED_PROXIES` to the reverse proxy or Docker bridge subnet rather than broad RFC1918 ranges. `deploy/compose.server.yml` wires `CUEPORCH_MEDIA_KEY` through to the application container and fails closed on `CUEPORCH_TURN_SECRET` when `--profile turn` is enabled (no hardcoded default secret). Keep private media, databases, logs, and backups outside the web root on operator-controlled storage.

## Authentication, Sessions, and CSRF Model

- **Owner/Admin browser sessions:** Workspace session cookies are set with `HttpOnly`, `SameSite=Lax`, and `Path=/`, and add `Secure` plus the `__Host-` prefix on HTTPS origins (scoped per workspace). Cookie-only `/operator/*` auth is restricted to `GET`/`HEAD` requests for authenticated Workspace Owners (`role == "owner"`); state-changing requests require an explicit `Authorization` header and same-origin verification. Native desktop launcher (`cueporch_desktop`) and protected-media playback cookies use `HttpOnly` and `SameSite=Strict`.
- **CSRF enforcement on state-changing routes:** Mutating endpoints enforce same-origin checks (`same_origin()`) against the canonical origin and, on JSON mutation APIs, require explicit custom request-marker headers (such as `X-CuePorch-Team: 1`, `X-CuePorch-Viewer: 1`, `X-CuePorch-Organization: 1`, `X-CuePorch-Social: 1`, and `X-CuePorch-Social-Metrics: 1`) together with `application/json` content types via `json_mutation()`.
- **5-role RBAC & identity separation:** Workspace access is governed by five distinct roles: `owner`, `admin`, `contributor_plus`, `contributor`, and `viewer`. Public Watch viewer identities, workspace team sessions, and organization roster sessions are strictly separate. Organization enrollment and account linking grant no workspace privileges by themselves; derived view grants are explicit, single-video, view-only, and independently revocable.
- **Operator credential separation:** `operator.json` / `CUEPORCH_OPERATOR_KEY` (minimum 24 random characters) is an independent installation recovery credential separate from team accounts. It is not required for day-to-day Owner/Admin browser work at a public origin. Named credentials in `CUEPORCH_OPERATOR_KEYS` cannot perform ownership transfer.
- **SSRF and outbound origin guards:** Review-link Web Push endpoints, live-event webhooks, and Vimeo Event Series discovery validate destination origins against explicit allowlists/same-origin checks, reject embedded credentials/fragments/unexpected ports, and disable redirects where required.

## Upload and Media Security

- **Unified chunked upload sessions:** New uploads (`upload`), video replacements (`replace_version`), and alternate audio tracks (`alternate_audio`) share the unified chunked/resumable upload session API (`/api/library/uploads/sessions`).
- **Session ID and staging containment:** Session IDs are strictly validated as 32-character lowercase hexadecimal values (`^[0-9a-f]{32}$`), and staging paths are resolved and contained inside the workspace staging directory to prevent path traversal or symlink escape.
- **Auth, validation, and integrity:** Chunked session routes enforce the same authentication, role, and CSRF checks as single-POST upload routes. Uploads enforce configured size quotas (`CUEPORCH_MAX_UPLOAD_BYTES`), per-actor and global concurrent session and staged-bytes caps, MIME/extension checks, streaming byte-length verification, optional per-chunk and overall SHA-256 verification, and idempotent chunk retries.
- **Lifecycle cleanup:** Staging artifacts are cleaned up automatically on completion, explicit abort (`DELETE /api/library/uploads/sessions/<sid>`), or **24-hour TTL expiration**.
- **Private delivery headers:** Protected playback, review links, private media routes, and sensitive CSV/JSON exports emit `no-store` caching headers and verify authorization on each request.

## Database and Recovery Hygiene

- **SQLite hardening:** Databases run with `WAL` mode, `PRAGMA foreign_keys=ON`, and `busy_timeout=30000`.
- **Schema v2 upgrade safety & fail-closed forward guard:** Before executing *any* database write (including `PRAGMA journal_mode=WAL`, DDL, or migrations), CuePorch reads `PRAGMA user_version` and checks table existence read-only. Databases reporting `user_version > 2` are refused and left untouched. Existing databases with tables (`user_version` in `(0, 1)`) trigger an automatic, verified pre-migration backup under `<data_dir>/backups/pre-schema-2-*/` (including `organization.sqlite` when present, online `sqlite3.backup()`, `PRAGMA integrity_check`, `manifest.json`, and `SHA256SUMS.txt`). Pre-migration backup directories and files enforce `0700`/`0600` permissions and reject symlinks. If backup creation or verification fails, startup aborts and the live database remains unchanged.
- **Verified snapshots (`deploy/recovery.py`):** Backups use online `sqlite3.backup()` coordinated with live uploads via `collection/.catalog.lock`, run `PRAGMA integrity_check`, verify collection and poster files, and write `SHA256SUMS.txt` and `snapshot.json`. Restores reject symlinks in snapshot trees, verify all hashes and SQLite integrity before writing into a new destination directory, and enforce `0600` permissions on restored `operator.json` and `.env`.
- **Secret and SMTP hygiene:** `deploy/setup_wizard.py` creates `.env` directly with `0600` permissions (no world-readable window, rejecting symlinks) and strong random secrets; `deploy/recovery.py` enforces `0600` permissions on backed-up and restored `operator.json` and `.env`. `deploy/test_smtp.py` tests `STARTTLS`/`SMTPS` delivery and authentication while redacting passwords (`[REDACTED]`) from diagnostic and error output.
- **Protected media key custody:** `CUEPORCH_MEDIA_KEY` / `<db>.media-key` (wired in `deploy/compose.server.yml`) separates protected-playback content-key wrapping from the installation operator credential (falling back to the legacy operator key when migrating `0.3.0` backups).

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities.

Instead, report vulnerabilities privately through one of the following channels:

1. **GitHub Security Advisories:** Open a private advisory at `https://github.com/forkcommons/CuePorch/security/advisories/new`.
2. **Direct maintainer contact:** If you cannot use GitHub Security Advisories, contact the ForkCommons maintainers via the contact details published on `https://forkcommons.org/.well-known/security.txt`.

Please include:
- A clear description of the vulnerability and its potential impact.
- Steps to reproduce, proof-of-concept request/payload, or affected file paths.
- The CuePorch version, deployment mode (desktop loopback vs. HTTPS server), and platform.

We will acknowledge receipt, investigate, and coordinate a fix and disclosure timeline with you before any public announcement.
