# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

Anyone with video who wants what Vimeo does today without paying Vimeo's rising fees and diminishing services: independent creators, filmmakers, businesses, production teams, PEG and community media stations, museums, nonprofits, and educators.

## Product Purpose

CuePorch (by ForkCommons, v0.5.0, AGPL-3.0-or-later) is a self-hosted video library, publishing, review, live-event, and studio platform. It gives people and organizations full ownership of their hashed originals and viewing copies, a four-step migration path out of Vimeo, public hosting via their own PeerTube instance, password- and expiry-protected review links with time-coded comments, browser-based recording and timeline editing, live events and webinars with up to seven remote guests, customizable embeds and Player API, team roles and permissions, and optional origin-bound timed venue screenings.

Success on the landing page means a visitor immediately understands that CuePorch is a free, open-source, self-hosted escape hatch from Vimeo, trusts its real capabilities and honest scope disclosures, and takes the primary action: downloading the 0.5.0 desktop installer (Windows x64, macOS arm64, or Ubuntu amd64) or deploying the self-hosted server stack (`deploy/compose.server.yml` / `deploy/cueporch.service`).

## Positioning

Unlike commercial SaaS video hosts that raise prices, restrict storage/bandwidth, and lock libraries behind subscriptions, CuePorch separates what you must keep (hashed originals and an SQLite database on your own disk) from what you show (viewing copies, review links, timed venue grants, or public PeerTube playback). Everything runs locally on your desktop or on a server you control, with zero per-seat or per-gigabyte rent.

## Operating Context

- **Desktop surface:** Native Rust launcher (`native/src/main.rs`) starts a loopback Python/Flask/Waitress service and opens the system browser. Works offline/locally without requiring a remote video host.
- **Public server surface:** Operator-managed HTTPS deployment via Docker Compose (`deploy/compose.server.yml`) or systemd (`deploy/cueporch.service`) with Caddy reverse proxy, trusted `X-Forwarded-For` rate limits (without global `ProxyFix`), SQLite WAL + `foreign_keys=ON`, configurable Waitress threads, SMTP `STARTTLS` (587) / `SMTPS` (465), `/healthz` and `/ready` probes, and `init_owner.py` CLI bootstrap.
- **Publishing host:** Connects to an existing PeerTube host or provisions one via Docker Compose for public Watch/embed delivery.

## Capabilities and Constraints

- **Vimeo migration:** Inventory preview, private transfer with checkpoints/hashes, PeerTube delivery, and CSV embed-map export.
- **Library & originals:** Hashed object store + SQLite `institution.sqlite` with `verify` check and `export_institution.py` portable export; configurable original retention on direct uploads.
- **Review & approval:** Expiring, optional-password review links, time-coded comments with replies and `@mentions`, version restore, 19 human approval switches (all off by default).
- **Live & recording:** Scheduled recurring events, RTMP/RTMPS/SRT or Browser Studio with scenes, PDF/PowerPoint decks (up to 100 MB / 500 slides), Q&A, polls, up to 7 remote guests, DVR/replay, and Record Studio with teleprompter.
- **Editing & catalog:** Timeline editor, trim, brand kits, captions (WebVTT/SRT + optional TextFlowKit), alternate audio, public Watch catalog, Player API, and webhooks/integrations.
- **Venue screenings (optional capability):** Origin-bound, time-limited screening grants (`POST /api/grants/<uid>/session`) for exhibitors/venues—one capability among many, not the brand identity.
- **Terminology:** "Work" and "cut", "original" vs. "viewing copy", "workspace role", "screening grant", "portable export" vs. "private backup".

## Brand Commitments

- **Name:** CuePorch by ForkCommons.
- **License:** AGPL-3.0-or-later.
- **Current release:** v0.5.0 (commit `067efbc`, December 18, 2026).
- **Voice:** Sharp, direct, honest, anti-rent-seeking, and technically grounded—never hype, never corporate SaaS fluff, never framed as museum-only software.
- **Craft bar (category standard):** Execute at the product-craft level of Vimeo, Wistia, and Frame.io—conventions embraced cleanly without irony or smuggled quirk.

## Evidence on Hand

- **Signed/verified 0.5.0 installers** at `https://github.com/forkcommons/CuePorch/releases/tag/v0.5.0`:
  - `CuePorch-0.5.0-Windows-x64-Setup.exe` (65.7 MiB, Authenticode signed by Scott Converse and timestamped)
  - `CuePorch-0.5.0-macOS-arm64.pkg` (62.1 MiB, Developer ID signed, Apple notarized `Accepted`, stapled)
  - `cueporch_0.5.0_amd64.deb` (101.1 MiB, SHA-256 verified, Ubuntu 24.04 installed acceptance)
  - `SHA256SUMS.txt`
- **Documentation & source links:** `README.md`, `USER-MANUAL.md`, `OPERATIONS.md`, `docs/quickstart-desktop.md`, `docs/quickstart-server.md`, `docs/architecture.md`, `docs/release-status.md`, `evidence/ACCEPTANCE.md`, `SECURITY.md`, `NOTICES.md`.
- **Honest disclosures (must not overclaim):** 0.5.0 validation used synthetic media and local protocol fixtures plus the narrow live PeerTube v8.3.2 alternate-audio check, not a full live station pilot, live external Vimeo accounts, or multi-WAN TURN deployments. LinkedIn Live archive publishing/social reporting and automatic Vimeo Series reconstruction are deferred to 0.6.0. No separate server container image is published in this release. Installed desktop organization claim/sign-in/linking flows and unsaved same-tab Live Studio scene/brand recovery carry forward their 0.3.0 disclosure boundaries. Optional local AI (`TextFlowKit`, `Ollama`) and commercial DRM require separate operator setup. Never invent customer counts, pricing comparisons, testimonials, or live-vendor parity claims.

## Product Principles

1. **Own the master, control the stream:** Your video files and database live on your disk, independent of any SaaS host.
2. **Escape Vimeo without losing control:** Migrate privately first, verify quality and captions, and publish only what you choose.
3. **Honest scope over marketing hype:** State exact capabilities, package sizes, signatures, and test boundaries plainly.
4. **Desktop simplicity, server durability:** Run locally in one click or deploy publicly with systemd/Docker and health probes.
5. **No gatekeeping rent:** Free and open-source (AGPL-3.0-or-later) for creators, teams, stations, museums, and businesses alike.
