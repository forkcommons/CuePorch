# Marketing Claims Audit — CuePorch Website v2

This document maps every substantive capability, licensing, cost, backup, upload, migration, live-studio, venue-screening, institutional, and deployment claim across the six CuePorch Website v2 pages to its exact implementation file(s), acceptance tests, or documented boundaries in `forkcommons/CuePorch` (`v1.0.0`).

**Audited pages:**
1. `docs/index.html` (Homepage)
2. `docs/vimeo-alternative/index.html`
3. `docs/live-studio/index.html`
4. `docs/public-media/index.html`
5. `docs/self-hosted-video/index.html`
6. `docs/costs/index.html`

**Maturity labels used across the site:**
- **Built in** — Included in the standard CuePorch installation.
- **Self-hosted integration** — Connects to separate self-hosted infrastructure the operator runs (e.g., PeerTube, MediaMTX, CivicCast).
- **Connected service** — Requires the operator's own external account or API credentials.
- **Operator-configured** — Optional local runtime configured separately by the operator (e.g., TextFlowKit captions, Ollama).
- **Beta** — Implemented with limited live third-party production validation.

---

## 1. Licensing, Cost & Accuracy Amendments

| Claim (on site) | Pages | Implementation / Evidence | Status & Qualification |
|---|---|---|---|
| **Free and open-source software (AGPL-3.0)**; no software subscriptions, per-seat fees, or license keys | All 6 pages | `LICENSE` (AGPL-3.0-or-later), `PRODUCT.md` | **Verified.** Replaced earlier unqualified `"100% free"` phrasing in `docs/index.html` and `docs/costs/index.html`. Every page notes hosting, storage, domain names, email delivery, and optional services remain the operator's responsibility. |
| **Private, locally hosted video library** on desktop (Windows/macOS/Linux) | Home, Self-Hosted, Public Media | `native/src/main.rs`, `desktop_service.py`, `catalog.py`, `acceptance/test_desktop_worker_lifecycle.py` | **Verified.** Replaced earlier `"100% offline"` phrasing; optional connected services and remote hosts require network access when enabled. |
| **3-scenario interactive cost calculator + cited 5-year comparison table** with compound storage growth, hardware depreciation, labor hours, retained subscriptions, and honest unfavorable verdict | Home (`compact`), `/costs/` (`full`) | `docs/index.html`, `docs/costs/index.html`, `docs/assets/calculator.js`, `docs/assets/calculator.css`, `test_calculator.mjs` | **Verified.** Zero external network calls/tracking; 11 unit checks covering published December 2026 preset defaults, table arithmetic, compound storage growth, depreciation convergence, break-even edge cases, tiny-input `commercial_cheaper` verdict, retained subscriptions, currency formatting, and URL sanitization. Presets and the on-page table use published December 2026 annual-billed commercial rates and real infrastructure benchmarks (Backblaze B2 backups, Bunny.net CDN, electricity, paid IT upkeep, and modeled hardware), with clickable source links and editable invoice notes. Default existing (`$1,152/mo` vs. `$208/mo`; `$56,640` 5-year savings), purchased (`$1,439/mo` vs. `$286/mo`), and cloud (`$364/mo` vs. `$145.50/mo` in year one) scenarios show self-hosted savings; tiny-scale inputs still produce `commercial_cheaper`. |
| **Simple desktop installation** (never promises server setup "in minutes") | Home, Self-Hosted | `docs/quickstart-desktop.md`, `packaging/verify_release.py`, `docs/release-status.md` | **Verified.** Removed `"in minutes"` from `docs/index.html` server setup copy. |

---

## 2. Release Artifacts & Verification

| Claim (on site) | Pages | Evidence | Status |
|---|---|---|---|
| Windows x64 signed Setup EXE (`69,214,456` B, SHA-256 `f7576f6a...5980468`, Azure Trusted Signing) | Home | `docs/release-status.md#L40`, `packaging/verify_release.py`, signed acceptance run `50987040894` | **Verified.** Exact byte count, hash prefix/suffix, and GitHub Release asset URL match `v1.0.0`. |
| macOS Apple Silicon PKG (`65,530,436` B, SHA-256 `e8e02eb6...dc18b38c`, Developer ID signed, notarized & stapled) | Home | `docs/release-status.md#L41`, signing run `50986201841` | **Verified.** Exact byte count, hash prefix/suffix, and GitHub Release asset URL match `v1.0.0`. |
| Ubuntu amd64 `.deb` (`106,384,026` B, SHA-256 `8d93e713...5ecd771`) | Home | `docs/release-status.md#L42`, Hosted Native CI run `50986138189` | **Verified.** Exact byte count, hash prefix/suffix, and GitHub Release asset URL match `v1.0.0`. |
| Multi-arch container `ghcr.io/forkcommons/cueporch:1.0.0` (`linux/amd64` + `linux/arm64`), non-root `cueporch` user, single `/data` volume, `/healthz` | Home, Self-Hosted | `deploy/Dockerfile` (`USER cueporch`), `deploy/compose.server.yml`, `deploy/docker-entrypoint.sh`, `docs/release-status.md#L43` (Container CI `50986086382`), `acceptance/test_container_packaging.py` | **Verified.** |
| Guided VPS (Caddy auto-HTTPS) and Tailscale HTTPS setup + systemd option | Home, Self-Hosted | `deploy/setup-server.sh`, `deploy/setup_wizard.py`, `deploy/Caddyfile.docker.example`, `deploy/cueporch.service`, `deploy/test_smtp.py`, `acceptance/test_v1_deployment_and_recovery.py` | **Verified.** |

---

## 3. Core Media, Uploads, Review & Backups

| Claim (on site) | Pages | Implementation / Tests | Status & Boundary |
|---|---|---|---|
| **Resumable uploads with configurable file-size limits (8 GiB default)** across new uploads, cut replacements, and alternate audio | Home, Vimeo Alt, Public Media, Self-Hosted | `library_upload.py#L242-L243` (`CUEPORCH_MAX_UPLOAD_BYTES`, default `8 * 1024**3`), `acceptance/test_chunked_uploads.py`, `docs/release-status.md#L47` | **Verified.** Staging budget defaults to `max(2 * max_upload_bytes(), 16 GiB)`. |
| SHA-256 hashed originals, version history, cut replacement & rollback | Home, Vimeo Alt, Public Media | `catalog.py`, `library_versions.py`, `export_institution.py`, `acceptance/installed_versions.py`, `acceptance/installed_library.py` | **Verified.** Direct uploads can optionally retain viewing copies only when configured. |
| Expiring, password-protected review links with time-coded comments, threaded replies & `@mentions` | Home, Vimeo Alt | `review_links.py`, `review_feedback.py`, `acceptance/installed_review_links.py`, `acceptance/test_team_comments.py`, `acceptance/test_review_frame_stepping.py` | **Verified.** Screenshot `assets/screenshots/review.png` captured live from `1.0.0`. |
| **19 optional human approval switches**, all off by default | Home, Public Media | `review_settings.py`, `portable_governance.py`, `PRODUCT.md#L34`, `acceptance/installed_approval_controls.py`, `acceptance/installed_governance_matrix.py` | **Verified.** |
| **Automatic pre-upgrade database/catalog backups** (`<data_dir>/backups/pre-schema-*/`) vs. **full media + PeerTube archive backups** (`deploy/recovery.py`) | Home, Self-Hosted | `institution.py#L419` (`_create_pre_migration_backup`), `deploy/recovery.py#L287-L388`, `acceptance/test_schema_upgrade_guard.py`, `acceptance/test_v1_deployment_and_recovery.py` | **Verified & corrected.** Earlier homepage phrasing claiming live snapshots "without taking your library offline" was removed. Copy now explicitly states: **"Integrated backups temporarily stop PeerTube. Duration depends on archive size and infrastructure."** (`deploy/recovery.py#L313` runs `compose(host, "stop", "peertube")` unless `--standalone`). |
| Portable archive exports (media, checksums, metadata, governance) | Home, Public Media | `export_institution.py`, `portable_governance.py`, `acceptance/test_portable_governance.py`, `acceptance/installed_host_recovery.py` | **Verified.** Distinct from live private backups; third-party social read counts are excluded from workspace backups. |

---

## 4. Vimeo Migration, Live Studio, Screening Rights & Integrations

| Claim (on site) | Pages | Implementation / Tests | Status & Boundary |
|---|---|---|---|
| **4-step private-first Vimeo migration** (Preview → Transfer privately → Deliver → Publish & swap), resumable checkpoints, CSV embed maps, Event Series recovery | Home, Vimeo Alt | `vimeo_transfer.py`, `vimeo_event_series.py`, `vimeo_cutover_disposition.py`, `acceptance/test_migration.py`, `acceptance/test_vimeo_event_series_discovery.py`, `acceptance/installed_vimeo_events.py` | **Verified with qualification.** Explicitly notes available downloads, captions, chapters, and Event Series discovery depend on the user's Vimeo plan tier, API token scopes, and privacy settings. Validation uses loopback simulation/fixtures (`docs/release-status.md#L51`, `#L167`); `assets/screenshots/migration.png` is explicitly labeled as built-in loopback simulation data. |
| **Browser Live Studio**: up to 7 remote guests by one-use link, backstage vs. on-air control, scenes, PDF/PPTX decks, Q&A, polls, private MP4 replays | Home, Live Studio | `event_program.py`, `event_scenes.py`, `event_slide_decks.py`, `event_questions.py`, `event_polls.py`, `event_peer.py`, `acceptance/test_live_event_stress_suite.py` (1 host + 7 guests), `acceptance/installed_studio_slides.py`, `acceptance/installed_live_parity.py` | **Verified.** Marked `Built in` for browser controls; relay ingest (`RTMP/RTMPS/SRT`) marked `Self-hosted integration`. |
| RTMP/RTMPS/SRT ingest via self-hosted **MediaMTX (>= 1.21.1)** | Home, Live Studio, Self-Hosted | `event_rtmp.py`, `OPERATIONS.md#L135-L157`, `acceptance/installed_rtmp_relay.py`, `acceptance/test_live_studio_recovery.py` | **Verified (`Self-hosted integration`).** Operator runs MediaMTX separately; keep control API on loopback. |
| **Venue screening rights**: isolated, origin-bound, time-limited screening grants | Home, Public Media | `USER-MANUAL.md#L51`, `#L68`, `#L1032-L1034`, `PRODUCT.md#L38`, `acceptance/test_exhibition.py` | **Verified with mandatory disclosure.** Both pages explicitly state: **"Controls application access per venue — not commercial DRM copy prevention."** Commercial Widevine/FairPlay/PlayReady DRM proxies (`widevine_proxy.py`, `fairplay_proxy.py`, `playready_proxy.py`) stay outside standard core installs and are not claimed as bundled DRM certification. |
| **Public Watch & embeds via PeerTube v8.3.2** | Home, Vimeo Alt, Self-Hosted | `peertube_destination.py`, `deploy/compose.server.yml#L78` (`chocobozzz/peertube:v8.3.2`), `docs/player-api-compatibility.md`, `acceptance/peertube_playback.py`, `acceptance/test_website_embeds.py` | **Verified (`Self-hosted integration`).** |
| **CivicCast package handoff** | Public Media | `civiccast_destination.py`, `USER-MANUAL.md#L1141-L1147`, `docs/architecture.md#L75` | **Verified (`Self-hosted integration`).** |
| **Social publishing & reporting** (YouTube, LinkedIn Company Pages & Profiles + LinkedIn Live archive, Facebook Pages, Instagram, X, TikTok, Tumblr, Shopify) | Home, Live Studio | `youtube_upload.py`, `linkedin_upload.py`, `linkedin_live.py`, `facebook_upload.py`, `instagram_publication.py`, `x_upload.py`, `tiktok_business.py`, `tumblr_publication.py`, `shopify_product_media.py`, `social_metrics.py`, `acceptance/test_social_reporting.py` | **Verified (`Connected service` / `Beta`).** Requires the operator's own platform API credentials/apps. Live third-party production tenants are outside automated fixture runs (`docs/release-status.md#L167`, `#L190`). |
| **Captions & optional local AI** (WebVTT/SRT built in; TextFlowKit live/VOD captions & Ollama assistants optional) | Home, Live Studio, Public Media, Self-Hosted | `subtitles.py`, `caption_adapter.py`, `local_model.py`, `library_caption_jobs.py`, `USER-MANUAL.md#L560-L562`, `#L928`, `acceptance/test_local_caption_setup.py`, `acceptance/test_real_local_ai.py` | **Verified (`Built in` for WebVTT/SRT; `Operator-configured` for TextFlowKit/Ollama).** Streaming live captions via TextFlowKit documented as Windows-side local setup (`USER-MANUAL.md#L928`). |
| **Institutional scope / compliance disclaimer** | Home, Public Media | `docs/public-media/index.html#L176`, `docs/index.html` | **Verified.** Framed as **"Built for public media and government video archives"** — explicitly disclaims automatic legal records-retention, regulatory, or ADA/WCAG certification. |

---

## 5. Claims Flagged & Resolved During Website v2 Audit

1. **`"100% free"` without hosting qualification** (`docs/index.html`, `docs/costs/index.html`) → Replaced with **"Free and open-source software (AGPL-3.0)"** plus explicit micro-note that hosting, storage, and optional connected services remain the operator's responsibility.
2. **`"100% on your machine"`** (Deployment Architecture SVG Diagram 1 in `docs/index.html`) → Replaced with **"Stored on your local disk"** and aligned copy to **"Private, locally hosted video library"**.
3. **`"Launch a secure team server in minutes"`** (`docs/index.html`) → Removed time promise; desktop copy uses **"Simple desktop installation"**.
4. **`"captures live, integrity-checked snapshots without taking your library offline"`** (`docs/index.html`) → Removed; replaced with explicit disclosure distinguishing automatic pre-upgrade database/catalog backups (`<data_dir>/backups/pre-schema-*/`) from full media archive backups (`deploy/recovery.py`) and stating **"Integrated backups temporarily stop PeerTube. Duration depends on archive size and infrastructure."**
5. **Duplicate `Open full 5-year shareable calculator` button & duplicate initial `Library` gallery preview** (`docs/index.html`) → Removed duplicate CTA button (retaining `calculator.js`'s own action button) and defaulted the 6-tab screenshot gallery to **Public Watch** so the demo poster and gallery show two distinct live captures immediately.
6. **Accessibility findings caught by `axe-core` (WCAG 2.2 AA)** → Added underlines to inline prose links inside `main` (`docs/assets/site.css`) to resolve `link-in-text-block`, and added `tabindex="0"` + region labels to horizontally scrollable `.table-wrap`, `<pre class="code-block">`, and `.calc-table-scroll` containers (`docs/index.html`, `docs/vimeo-alternative/index.html`, `docs/self-hosted-video/index.html`, `docs/assets/calculator.js`) to resolve `scrollable-region-focusable`.
7. **Marketing copywriting polish pass (`docs/1.0.0-marketing-pass`)** → Tightened all 6 landing pages against the `forkcommons-marketing` standard while keeping every disclosure and release checksum intact: removed subtle competitor-softening phrasing on `index.html`, `vimeo-alternative/`, and `live-studio/`; removed unused `.cell-tag-credit` and `.cell-tag-note` rules from `docs/assets/subpages.css` (bumping `?v=1.0.0-v3` on the 4 linked subpages); scrubbed internal paths, script names, old-version tokens, and component version pins from marketing prose (`<data_dir>/backups/pre-schema-*/`, `deploy/recovery.py`, `deploy/setup-server.sh`, `0.9.x`, `v8.3.2`, `>= 1.21.1`, `TURN/relay`, `loopback`) while keeping exact copy-paste commands in code blocks and technical links in Docs/Operations; added missing hero hosting-responsibility note on `public-media/` and `costs/`; replaced `"100% client-side"` in `costs/` footer with `"entirely in your browser"`.
8. **Real-pricing calculator pass (`docs/real-commercial-pricing`)** → Updated all three calculator presets and descriptions to December 2026 annual-billed commercial rates and real infrastructure benchmarks; added the "What a full video stack really costs vs. CuePorch" responsive comparison table plus linked `*` sources footnote above the calculator on `docs/index.html` and `docs/costs/index.html`; updated the costs methodology to cite published benchmarks; and bumped `calculator.js`, `calculator.css`, and `site.css` to `?v=1.0.0-v4` across all 6 pages.

---

## 6. Screenshot & Demo Capture Provenance

All product captures live under `docs/assets/screenshots/` and `docs/assets/demo/`:
- `library.png` (`1280×800`), `watch.png` (`1280×800`), `review.png` (`1280×800`), `live-studio.png` (`1280×800`), `analytics.png` (`1280×800`): captured directly from a running CuePorch `1.0.0` Dark Mode instance using synthetic demo media.
- `migration.png` (`1280×800`): captured directly from CuePorch `1.0.0` using the built-in loopback `simulation` source (explicitly labeled in the gallery chrome and caption on `docs/index.html`).
- `cueporch-1.0-demo.mp4` (`1280×720`, H.264, `yuv420p`, `faststart`, `68.28s`, `2,230,239` bytes) + `poster.png` (`1280×720`).
- Automated verification status (Website v2): **PASS** across all 6 pages at `1344×800` desktop and `390×844` mobile — **0** `axe-core` WCAG 2.2 AA violations (`total=0`, `serious=0`, `critical=0`), **0** horizontal overflows, **0** console/page/network errors, **0** broken links, **0** mismatched `v1.0.0` release asset URLs, unique `<title>` / `<meta name="description">` / `og:title` on all 6 pages, HTTP `200` `video/mp4` (`68.28s`), all 6 gallery tabs, expandable 2-SVG architecture panel, compact calculator switching, and mobile nav drawer verified.
