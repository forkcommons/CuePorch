# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

Anyone with video who wants what Vimeo does today without paying Vimeo's rising fees and diminishing services: independent creators, filmmakers, businesses, production teams, PEG and community media stations, museums, nonprofits, and educators.

## Product Purpose

CuePorch (by ForkCommons, v0.6.0, AGPL-3.0-or-later) is a self-hosted video library, publishing, review, live-event, and studio platform. It gives people and organizations full ownership of their hashed originals and viewing copies, a four-step migration path out of Vimeo (including automatic Event Series API discovery), public hosting via their own PeerTube instance, password- and expiry-protected review links with time-coded comments, browser-based recording and timeline editing, live events and webinars with up to seven remote guests, LinkedIn Live archive publishing to a Company Page or personal Profile, consolidated cross-destination social reporting, customizable embeds and Player API, team roles and permissions, and optional origin-bound timed venue screenings.

Success on the landing page means a visitor immediately understands that CuePorch is a free, open-source, self-hosted escape hatch from Vimeo, trusts its real capabilities and honest scope disclosures, and takes the primary action: downloading the 0.6.0 desktop installer (Windows x64, macOS arm64, or Ubuntu amd64) or deploying the self-hosted server stack via the published GHCR image (`ghcr.io/forkcommons/cueporch:0.6.0`), `deploy/compose.server.yml`, or `deploy/cueporch.service`.

## Positioning

Unlike commercial SaaS video hosts that raise prices, restrict storage/bandwidth, and lock libraries behind subscriptions, CuePorch separates what you must keep (hashed originals and an SQLite database on your own disk) from what you show (viewing copies, review links, timed venue grants, or public PeerTube playback). Everything runs locally on your desktop or on a server you control, with zero per-seat or per-gigabyte rent.

## Operating Context

- **Desktop surface:** Native Rust launcher (`native/src/main.rs`) starts a loopback Python/Flask/Waitress service and opens the system browser. Works offline/locally without requiring a remote video host.
- **Public server surface:** Operator-managed HTTPS deployment via the published GHCR image `ghcr.io/forkcommons/cueporch:0.6.0` (`deploy/Dockerfile`, `deploy/docker-entrypoint.sh`, `.github/workflows/container.yml`), Docker Compose (`deploy/compose.server.yml`) or systemd (`deploy/cueporch.service`) with Caddy reverse proxy, trusted `X-Forwarded-For` rate limits (without global `ProxyFix`), SQLite WAL + `foreign_keys=ON`, configurable Waitress threads, SMTP `STARTTLS` (587) / `SMTPS` (465), `/healthz` and `/ready` probes, and `init_owner.py` CLI bootstrap.
- **Container image:** `ghcr.io/forkcommons/cueporch:0.6.0` (linux/amd64), multi-stage Node 22 UI build + Python 3.13 runtime + FFmpeg, non-root `cueporch` user, `/data` volume holding collection and `institution.sqlite`, container `/healthz` healthcheck, and tags `0.6.0`, `0.6`, `sha-<short>` and `latest`.
- **Publishing host:** Connects to an existing PeerTube host or provisions one via Docker Compose for public Watch/embed delivery.

## Capabilities and Constraints

- **Vimeo migration:** Inventory preview, private transfer with checkpoints/hashes, PeerTube delivery, and CSV embed-map export; per-resource cutover dispositions (CSV/JSON), lead-capture form definitions, and automatic Vimeo Event Series API discovery with paginated member events/videos, local-edit preservation and a validated version 1 JSON inventory fallback (`vimeo_event_series.py`).
- **Library & originals:** Hashed object store + SQLite `institution.sqlite` with `verify` check and `export_institution.py` portable export; configurable original retention on direct uploads.
- **Review & approval:** Expiring, optional-password review links, time-coded comments with replies and `@mentions`, version restore, 19 human approval switches (all off by default).
- **Live & recording:** Scheduled recurring events, RTMP/RTMPS/SRT or Browser Studio with scenes, PDF/PowerPoint decks (up to 100 MB / 500 slides), Q&A, polls, up to 7 remote guests, DVR/replay, Record Studio with teleprompter, and LinkedIn Live archive publishing of the retained Library cut from a completed occurrence to a Company Page or member Profile.
- **Editing & catalog:** Timeline editor, trim, brand kits, captions (WebVTT/SRT + optional TextFlowKit), alternate audio, public Watch catalog, Player API, webhooks/integrations, and outbound social publishing to YouTube, Facebook, LinkedIn Company Page, LinkedIn Profile, Instagram, X, TikTok for Business, Tumblr and Shopify.
- **Social reporting:** Consolidated cross-destination analytics (`/operator/analytics/social`, `/api/analytics/social/report` JSON/CSV) with overall, per-video and per-destination summaries for confirmed publications; explicit provider statuses (`reported`, `permission`, `unavailable`, `rate_limit`, `disconnected`) and counts from the latest provider read (not stored in workspace backups).
- **Venue screenings (optional capability):** Origin-bound, time-limited screening grants (`POST /api/grants/<uid>/session`) for exhibitors/venues—one capability among many, not the brand identity.
- **Terminology:** "Work" and "cut", "original" vs. "viewing copy", "workspace role", "screening grant", "portable export" vs. "private backup".

## Brand Commitments

- **Name:** CuePorch by ForkCommons.
- **License:** AGPL-3.0-or-later.
- **Current release:** v0.6.0 (December 18, 2026; release tag, package hashes and CI links finalized in `docs/release-status.md`).
- **Voice:** Sharp, direct, honest, anti-rent-seeking, and technically grounded—never hype, never corporate SaaS fluff, never framed as museum-only software.
- **Craft bar (category standard):** Execute at the product-craft level of Vimeo, Wistia, and Frame.io—conventions embraced cleanly without irony or smuggled quirk.

## Evidence on Hand

- **0.6.0 release artifacts (release preparation):** `CuePorch-0.6.0-Windows-x64-Setup.exe`, `CuePorch-0.6.0-macOS-arm64.pkg`, `cueporch_0.6.0_amd64.deb`, and `SHA256SUMS.txt` at the `v0.6.0` release tag; exact sizes, hashes and signing/CI links are recorded in `docs/release-status.md` when published.
- **Published container image:** `ghcr.io/forkcommons/cueporch:0.6.0` built by `.github/workflows/container.yml` from `deploy/Dockerfile` and `deploy/docker-entrypoint.sh`, with linux/amd64 build, provenance/SBOM, and `/healthz` + `/ready` smoke test; compose default in `deploy/compose.server.yml` (`CUEPORCH_IMAGE_TAG:-0.6.0`).
- **Previous 0.5.0 installers (historical):** `CuePorch-0.5.0-Windows-x64-Setup.exe` (65.7 MiB), `CuePorch-0.5.0-macOS-arm64.pkg` (62.1 MiB), `cueporch_0.5.0_amd64.deb` (101.1 MiB), and `SHA256SUMS.txt` at tag `v0.5.0`; retained in [docs/release-status.md](docs/release-status.md).
- **Documentation & source links:** `README.md`, `USER-MANUAL.md`, `OPERATIONS.md`, `docs/quickstart-desktop.md`, `docs/quickstart-server.md`, `docs/architecture.md`, `docs/release-status.md`, `evidence/ACCEPTANCE.md`, `reports/parity-check-2026-12.md`, `SECURITY.md`, `NOTICES.md`.
- **Honest disclosures (must not overclaim):** 0.6.0 feature evidence uses synthetic media, local protocol fixtures and simulated providers plus container build/health smoke checks. LinkedIn Live archive publishing, LinkedIn Profile publishing, consolidated social reporting and automatic Vimeo Event Series discovery are not live-account or live-tenant interoperability proof. A full live station pilot, multi-WAN TURN deployments, installed desktop organization claim/sign-in/linking flows and unsaved same-tab Live Studio scene/brand recovery remain outside automated fixture claims. Optional local AI (`TextFlowKit`, `Ollama`) and commercial DRM require separate operator setup. Never invent customer counts, pricing comparisons, testimonials, or live-vendor parity claims.

## Product Principles

1. **Own the master, control the stream:** Your video files and database live on your disk, independent of any SaaS host.
2. **Escape Vimeo without losing control:** Migrate privately first, verify quality and captions, and publish only what you choose.
3. **Honest scope over marketing hype:** State exact capabilities, package sizes, signatures, and test boundaries plainly.
4. **Desktop simplicity, server durability:** Run locally in one click or deploy publicly with a published container image, systemd/Docker and health probes.
5. **No gatekeeping rent:** Free and open-source (AGPL-3.0-or-later) for creators, teams, stations, museums, and businesses alike.
