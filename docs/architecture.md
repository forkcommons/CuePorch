# CuePorch architecture

CuePorch 1.0.0 (tag `v1.0.0`, commit `dbd45c0`, published December 21–22, 2026) has two deployment surfaces: a loopback desktop service opened in the system browser, and an operator-managed HTTPS institutional service. The institutional service can run from source or from the published native multi-arch GHCR container image `ghcr.io/forkcommons/cueporch:1.0.0` (`linux/amd64` and `linux/arm64`) built by `deploy/Dockerfile`. They share product code, but not the same exposure or bootstrap path. `institution.sqlite` runs with SQLite `WAL` mode, `PRAGMA foreign_keys=ON`, `busy_timeout=30000`, `PRAGMA user_version` (`SCHEMA_VERSION = 2`, with fail-closed forward guard and verified `0700`/`0600` pre-migration backups), and mtime/size-guarded `manifest.json` caching.

[Manual](../USER-MANUAL.md#architecture) · [Operations](../OPERATIONS.md) · [Release evidence and limits](release-status.md)

## System and deployment topology

```mermaid
flowchart LR
    subgraph Desktop["Desktop surface: loopback"]
        R["Rust desktop launcher (native/src/main.rs)"] --> DS["desktop_service.py: lock and lifecycle"]
        U["TypeScript browser UI (ui/)"] --> A
        DS --> A["Python service: Flask and Waitress (institution.py)"]
    end
    subgraph Server["Institutional HTTPS surface"]
        C["Caddy reverse proxy (deploy/Caddyfile.docker.example)"] --> GHCR["GHCR multi-arch image ghcr.io/forkcommons/cueporch:1.0.0 (deploy/Dockerfile)"]
        GHCR --> A
        COMPOSE["deploy/compose.server.yml: PostgreSQL, Redis, PeerTube, optional coturn"] --> P["PeerTube video host"]
    end
    CI[".github/workflows/container.yml: native linux/amd64 and linux/arm64 builds, digest merge and manifest verification"] --> GHCR
    GATE["packaging/verify_release.py: anonymous release, GHCR, receipt, Acceptance CI and leftover gates"] --> GHCR
    A --> D["Private SQLite (WAL) and media collection (/data volume in container)"]
    D --> F["Local FFmpeg preparation and jobs"]
    F --> D
    A --> L["Access-checked local playback"]
    D --> L
    A --> W["Publication worker"]
    D --> W
    W --> P
    P --> B["Hosted public playback"]
    L --> E["Authorized viewer or venue"]
    A --> PUSH["review_push.py: VAPID and ECE Web Push with strict endpoint origin validation"]
```

`native/src/main.rs` starts the bundled `service/cueporch-service` executable, checks a loopback desktop-ready URL and opens the system browser. It is not an embedded WebView application. `desktop_service.py` owns the desktop data lock, local lifecycle and maintenance entry points. `institution.py:create_app` wires the shared service, routes and workers.

The container image is a multi-stage build: `node:22-bookworm-slim` builds the UI bundle, `python:3.13-slim-bookworm` installs Python dependencies into `/opt/venv`, and a final `python:3.13-slim-bookworm` runtime installs Debian `ffmpeg`, `libxml2`, `libxslt1.1`, `libxmlsec1`, `libxmlsec1-openssl`, `curl` and `ca-certificates`, runs as non-root user `cueporch`, stores state in the `/data` volume (`CUEPORCH_DATA_DIR=/data`, port `19001`) and probes `/healthz`. `deploy/docker-entrypoint.sh` requires `CUEPORCH_OPERATOR_KEY` (at least 24 characters), initializes `/data/collection/manifest.json` when absent, and runs `institution.py` against `/data/collection` and `/data/institution.sqlite`. `.github/workflows/container.yml` builds native `linux/amd64` on `ubuntu-24.04` and native `linux/arm64` on `ubuntu-24.04-arm`, smoke-tests `/healthz` and `/ready` on each platform with a mounted `/data` volume, pushes per-architecture digests for `v*` tags, and merges them in a gated job with `docker buildx imagetools create`. The merge job requires exactly two valid digests, writes the version, major.minor, `sha-<short>` and non-prerelease `latest` tags with provenance and SBOM, and verifies every published tag contains both `linux/amd64` and `linux/arm64`. `deploy/compose.server.yml` defaults to `ghcr.io/forkcommons/cueporch:${CUEPORCH_IMAGE_TAG:-1.0.0}` and keeps a local `build` fallback. `packaging/verify_release.py` is the deterministic, anonymous release gate: it exits 0 only when the `release`, `ghcr`, `receipts`, `acceptance` and `leftovers` checks pass, supports `--require-arches amd64,arm64`, `--json`, `--skip` and `--strict-macos`, and explicitly flags the macOS unsigned-dev receipt difference as `macos_cutover_unsigned_dev: true` rather than treating unsigned bytes as signed. `network_runtime.py` resolves trusted `X-Forwarded-For` rate-limit IPs, bounded HTTP threads and version identity.

The browser is an active runtime, not only a form renderer. TypeScript implements recording, composition, guests, review and viewer controls, and a unified Viewer, Team and Operator account/profile navigation with one theme control and matching policy links. Navigation visibility is presentation, not an access grant. `ui/package.json` pins hls.js 1.6.18 and MediaPipe selfie segmentation 0.1.1675465747; `ui/build_vendor.mjs` copies their browser assets and licenses. Camera backgrounds run in the browser and background files stay there. The composed recording has an opaque program background.

PeerTube handles a separate hosted copy, its transcoding and hosted player. A receipt and stable CuePorch route bind publication to that destination. CuePorch also serves first-party media with access checks for local, private, review and exhibition workflows. CivicCast supplies station packages and retains responsibility for cable schedule, playout and local recording. Separate upstream images for PostgreSQL, Redis, PeerTube, Caddy and optional coturn keep their own release, license and backup boundaries; see `NOTICES.md` and `OPERATIONS.md#ghcr-container-image`.

## Identity is not permission

```mermaid
flowchart TD
    O["Organization membership and sign-in"] --> Q["Request account link"]
    T["Existing workspace account and sign-in"] --> Q
    Q --> A["Destination Owner approves exact pairing"]
    A --> L["Active link: no access by itself"]
    L --> G["Separate Owner grant for one private video"]
    G --> V["View-only player and media"]
    W["Workspace team role: view, edit, comment or manage"] --> V
    P["Public Watch account or venue screening grant"] --> V
    S["Withdrawal or inactive member, link, enrollment or grant"] --> N["Derived view access ends"]
    G --> N
    W --> N
```

Workspace team roles, per-file view/edit/comment/manage grants, public Watch accounts and organization sessions are distinct. Enrollment adds a directory entry, not an account or inherited policy. Account linking records a pairing, not a role or permission change. An explicit derived grant gives one video read, not download, details, analytics, comment or edit.

Desktop organization routes use the same-device loopback surface. Public server routes require the configured HTTPS origin and use separate organization cookies. `/team/account-link` and `/api/team/account-grants` are server paths; desktop `/team/organization-link` and `/api/team/organization-grants` are excluded there. Revoked links and grants do not return merely because a roster member is reactivated. See [server setup](../OPERATIONS.md#set-up-a-host) and the detailed [manual account flows](../USER-MANUAL.md#invite-people-to-your-team).

Installed desktop organization coverage (`02.07`, `12.01–12.03`) is exercised by `acceptance/installed_organization_flows.py`: organization claim, organization sign-in, proposed and Owner-approved account links, creation and withdrawal of a derived view grant, and confirmation that workspace roles remain unchanged. Live customer organization tenants and packaged-release field installations remain outside automated fixture claims.

## Media ingest, transcode, live and replay pipeline

```mermaid
flowchart LR
    subgraph Ingest["Intake"]
        UP["Direct upload and station ingest"]
        VM["Vimeo migration and cloud import"]
        ED["Editor file exchange (Adobe Express, HeyGen, exports)"]
        CC["CivicCast station packages"]
    end
    subgraph Prep["Local preparation"]
        COL["Hashed private collection and SQLite records"]
        FF["Local FFmpeg jobs: viewing copies, SDR/HDR, eligible Dolby Vision copy, timeline render, alternate audio, dubs, captions, email GIFs"]
    end
    subgraph Live["Live and replay"]
        DRAFT["Live Studio same-tab sessionStorage scene and brand drafts"] --> SRC["Browser Studio or external RTMP/SRT encoder"]
        OCC["Occurrence input and production controls"]
        PROG["Released program"]
        DEST["PeerTube or configured direct live path"]
        SIM["Simulcast destinations and captions"]
        CAP["Live caption scheduler: stop scan and workers, then join before database teardown"]
        REC["Retained Library recording or imported replay"]
    end
    UP --> COL
    VM --> COL
    ED --> COL
    CC --> COL
    COL --> FF
    FF --> COL
    COL --> PLAY["Access-checked local playback"]
    COL --> PUB["Publication worker to PeerTube"]
    SRC --> OCC
    OCC --> PROG
    PROG --> DEST
    PROG --> SIM
    PROG --> CAP
    PROG --> REC
    REC --> COL
    COL --> EMAIL["Email-safe public poster and GIF export: max 480 px, 12 fps"]
    COL --> BULK["Atomic bulk privacy and delete: validate every selected work before mutation"]
    COL --> PUSH["review_push.py: VAPID and ECE Web Push with strict origin and SSRF validation"]
    COL --> SOC["Social publication and metrics"]
```

Local FFmpeg preparation creates viewing copies, recordings and email-safe GIF excerpts independently of PeerTube. Direct uploads may disable original retention; accessible Vimeo originals are retained when retrieved. Optional high-quality SDR copies are disposable caches excluded from exports. Retained originals keep source Dolby Vision metadata; a separate Dolby Vision viewing copy is offered only for eligible self-contained HEVC Profile 8.1 originals, while other profiles and unsupported containers fall back to HDR/SDR choices. Dolby Vision rendering on compatible browser, OS and display combinations remains unverified. See [work actions](../USER-MANUAL.md#work-actions) and `media_tools.py`.

`media_tools.py` bounds email GIF excerpts to a maximum 480 px edge and 12 fps, preserves aspect ratio with even dimensions, omits audio and uses palette generation for email-safe size. Editors can retain up to four GIFs per video across versions and delete a saved GIF. `library_privacy.py` serves `/email-preview/<uid>/poster` and `/email-preview/<uid>/gif/<gid>` (with `?download=1` for an attachment) only for the current, publicly eligible version, bound to the saved GIF version, with `Cache-Control: no-store` and `X-Content-Type-Options: nosniff`; unavailable previews degrade to the text link. Bulk privacy (`PUT /api/library/privacy`, 2 MiB JSON cap) and `library_trash.remove` deduplicate IDs and validate every selected work, role, sharing policy, protected route and designated public record before mutating. Player and privacy matrix hardening (`11.04`) gates recommendations on playback engagement, excludes ineligible/private/protected/region/rating/handoff/registration/blocked candidates, suppresses follow where group, alias or embed scope makes it ineligible, scopes report and save controls to public engagement, and marks private, group, alias and recommendation responses `private, no-store` with `Vary: Accept-Language`.

`institution.py` connects event services, recording/attendance APIs, publication controls and background workers. Browser Studio composes the program; an external encoder uses its configured transport. Private preview, audience release, simulcast and recording are distinct states. Input capacity and per-program simulcast destination capacity are separate limits. Network/latency claims require measurements for the actual deployment.

Local captions use configured TextFlowKit/Whistle. Transcript and optional sampled-frame tasks use configured loopback Ollama; cloud aliases are refused. Dubbing uses available stock OS voices. These facilities need their runtime, models and device resources. They are not a promise of bundled models or universal language/device quality.

Live automatic caption jobs are owned by `event_captions.LiveCaptionJobs`. Its stopping event aborts scheduler scans and workers, and `close()` joins both the scan scheduler and active job threads. `library_events.stop()` attempts every teardown step independently, closes live and replay caption jobs before output, program, interpreter, Studio, recording, voice and script teardown, and then raises the first error. Live Studio scene and brand edits are captured in same-tab `sessionStorage` under a key derived from the path and the SHA-256 of the operator credential (`cueporch.studio:<path>:<sha256>`). Reloading the same tab restores fields with a visible recovery notice and `Discard unsaved edits`; saving one item clears only that draft and removes the storage key when empty, while a stale draft is dropped when a newer server-saved base exists. Cross-tab, crash and other unsaved Studio states remain unverified.

Integrations include cloud intake, editor file exchange, social publication, CRM registration delivery, webhooks, mail and review Web Push. Workers retain delivery state in the workspace database. Missing authorization, provider denial or an uncertain send outcome remains a workflow error to resolve, not proof of delivery. Fixture evidence is bounded to the tested contract.

Review Web Push (`review_push.py`) is enabled only when `CUEPORCH_PUSH_CONTACT` is set and the site has an HTTPS origin. The VAPID key is generated and stored in `review_push_key` in `institution.sqlite`, so backups must retain the database to keep subscriptions valid. Payloads are encrypted with `http_ece` AES-128-GCM using the browser subscription's 65-byte P-256 `p256dh` key and 16-byte `auth` secret; the VAPID JWT uses the push origin as `aud`, the configured contact as `sub` and a one-hour expiry. Delivery uses `TTL: 900`, a 7-second timeout and `allow_redirects=False`. `endpoint_origin` and `configured_origin` validate printable ASCII length, host syntax and absence of credentials, fragments, backslashes and control characters, allow HTTPS only except explicitly configured loopback HTTP for tests, and accept only configured origins or default-port provider origins (`fcm.googleapis.com`, `updates.push.services.mozilla.com`, `*.push.apple.com`, `*.notify.windows.com`); custom origins require the space-separated `CUEPORCH_PUSH_SERVICE_ORIGINS` allowlist. Jobs are deduplicated, retry 429/5xx four times with `15 * 2**attempts` delay, remove 404/410 subscriptions unless resubscribed, and prune expired, disabled, revoked or password-changed links. The service worker validates the exact review path and opens the specific comment.

## Vimeo Event Series discovery and JSON fallback

```mermaid
flowchart TD
    OP["Operator: Move from Vimeo screen"] --> DISC["POST /api/migration/event-series/discover"]
    OP --> JSON["POST /api/migration/event-series: version 1 JSON up to 128 KiB"]
    OP --> TPL["Download series inventory template"]
    DISC --> API["vimeo_event_series.py: read-only same-origin Vimeo transport"]
    API --> ES["GET /users/N/event_series (max 100 series)"]
    ES --> MEM["Paginated member events and videos (max 100 events, 1000 videos)"]
    MEM --> VAL["Validate same-origin account-bound paths, IDs and limits; retry once without fields on HTTP 400"]
    TPL --> JSON
    JSON --> CHECK["Validate exact version 1 schema and account binding"]
    VAL --> CAP["vimeo_event_series_cutover: never overwrite a complete definition with an incomplete one"]
    CHECK --> CAP
    API -->|"401, 429 or 410 top-level error"| UNAVAIL["state unavailable: keep saved records, show fallback hint"]
    ES -->|"403, 404 or 5xx on a member page"| INCOMP["Membership incomplete: record issue, keep other pages"]
    VAL --> INCOMP
    CAP --> MAP["Map source events to CuePorch events"]
    CHECK --> MAP
    INCOMP --> RECON["Reconcile: local edits and removed drafts preserved; report mapping and membership gaps"]
    MAP --> RECON
    RECON -->|"Complete membership and every event mapped"| DRAFT["Create private CuePorch series draft"]
    RECON -->|"Incomplete, unmapped, locally edited or removed"| REPORT["Report state and details without recreating or overwriting"]
```

`vimeo_event_series.py` discovers Vimeo Event Series, paginated member events and member video IDs through the account's Event Series API (`/users/N/event_series`, member events and member videos) using the same read-only, same-origin Vimeo transport as the rest of the migration inventory. It validates owner-supplied version 1 Event Series inventories (`version`, `account`, `series[]` with `source_id`, `title`, optional `description`, `event_ids` and `membership_complete`) as a fallback. `capture` stores the definition in `vimeo_event_series_cutover` and refuses to replace a previously complete definition with an incomplete one. `create_ready` creates a private series draft only when membership is complete and every listed event is mapped to a CuePorch event. Reconciliation reports `removed locally`, `source membership incomplete`, `event mappings needed`, `ready to reconstruct`, `destination differs` and `mapped` states; local edits and removed drafts are preserved and never overwritten. Top-level 401, 429 or 410 responses make discovery `unavailable` with the operator JSON fallback hint while leaving saved records in place; 403, 404 or 5xx member-page responses mark that membership incomplete and retain issues. Partial or truncated pages and invalid members never create partial drafts. See [Operations](../OPERATIONS.md#vimeo-event-series-discovery) and [Event series](../USER-MANUAL.md#event-series).

## LinkedIn Live archive publishing and consolidated social reporting

```mermaid
sequenceDiagram
    participant OP as Operator or script
    participant API as social_publication.py routes
    participant LJ as linkedin_live_job.py
    participant WK as Publication worker
    participant LI as LinkedIn Company Page or Profile
    OP->>API: POST /api/live-events/uid/opens/destinations/linkedin or linkedin-member/archive
    API->>API: Require operator credential, same-origin marker and outbound sharing policy
    API->>LJ: archive_source for completed occurrence and retained cut
    LJ-->>API: completed, work, replay or ready Library recording, or pending or unavailable reason
    alt Occurrence not completed or cut unavailable
        API-->>OP: 409 or 404 with state and error
    else Retained cut ready
        API->>API: Check protected video, destination connection, scope and revision, dedupe
        API->>WK: Queue archive job with optional Publication approval hold
        WK->>WK: Retry 429 and 5xx at 5, 20, 60 and 240 seconds with resumable chunks
        WK->>LI: Upload retained cut to organization urn or person urn
        LI-->>WK: Confirmed response or uncertain send outcome
        WK-->>API: delivered state and link, or unconfirmed state to check before resending
        API-->>OP: Archive job state, link and approval status
    end
```

`linkedin_profile.py` adds a "LinkedIn Profile" OAuth connection (`w_member_social r_liteprofile`; analytics scope `r_member_social`; environment variables `CUEPORCH_LINKEDIN_PROFILE_CLIENT_ID` and `CUEPORCH_LINKEDIN_PROFILE_CLIENT_SECRET`; callback `/integration/oauth/linkedin-profile/callback`) alongside the existing LinkedIn Company Page connection in `linkedin_upload.py` (`w_organization_social`, analytics scopes `r_organization_social rw_organization_admin`). The profile connection reads `/v2/me` for the member identifier and display name and needs no company ID. `social_publication.py` supports both `LinkedinPublisher` for `urn:li:organization:` destinations and `LinkedinProfilePublisher` for `urn:li:person:` destinations, including the operator-only archive endpoints `GET/POST /api/live-events/<uid>/<int:opens>/destinations/linkedin/archive` (Company Page) and `.../linkedin-member/archive` (Profile). Mutations require an operator credential and the `X-CuePorch-Social` same-origin marker. An optional retained Library cut can be selected with `?work=`; otherwise the imported replay or ready Library recording is used. The archive flow honors `enforce_sharing(feature="outbound")`, protected-video refusal, connection scope and revision checks, publication approval holds, retry backoff for 429/5xx, resumable encrypted chunk sessions, a `linkedin_live_archive` dedupe table, and an explicit `unconfirmed` state telling the operator to check LinkedIn before sending again. See [Operations](../OPERATIONS.md#linkedin-live-archives-and-consolidated-social-reporting) and [LinkedIn Live archive](../USER-MANUAL.md#linkedin-live-archive-and-social-reporting).

```mermaid
flowchart LR
    PUB["Confirmed social publications: YouTube, Facebook Page, LinkedIn Company Page, LinkedIn Profile, X, Instagram, TikTok, Tumblr, Shopify"] --> SM["social_metrics.py readers"]
    ENV["Opt-in analytics grants: CUEPORCH_YOUTUBE_ANALYTICS, CUEPORCH_FACEBOOK_ANALYTICS, CUEPORCH_LINKEDIN_ANALYTICS, CUEPORCH_LINKEDIN_PROFILE_ANALYTICS"] --> SM
    SM --> POOL["measure_all(): bounded ThreadPoolExecutor, MAX_WORKERS=8, input order preserved"]
    POOL --> LATEST["Latest provider read per publication: views, impressions, likes, comments, shares and status"]
    LATEST --> STATUS["Statuses: reported, permission, unavailable, rate_limit, disconnected"]
    LATEST --> UI["GET /operator/analytics/social: filter, Refresh metrics, consolidated report panel"]
    LATEST --> JSON["GET /api/analytics/social/report: JSON, filters video, provider, destination"]
    LATEST --> CSV["GET /api/analytics/social/report.csv: formula-safe CSV, limit 100 publications"]
    UI --> GROUP["Rows: overall, each video, each destination"]
    JSON --> GROUP
    CSV --> GROUP
```

`social_metrics.py` reads counts separately from CuePorch playback and never stores them in backups. `measure_all()` runs provider lookups in a bounded `ThreadPoolExecutor` (`MAX_WORKERS=8`, capped by the number of pending items; zero or one item skips the pool), returns results in input order and isolates per-provider errors. SQLite write transactions remain on the calling thread, readers use short-lived connections and OAuth refresh is serialized by the connection lock. Nine destinations are listed; TikTok, Tumblr and Shopify report `unavailable` with an explanatory reason rather than inventing counts. Provider permissions, rate limits, disconnects and missing metrics surface as explicit statuses. JSON and CSV reports group by overall, video and destination, cap at 100 publications per report (`truncated`), and apply formula-safe quoting to CSV fields. Team publisher access is limited to owned or editable works and personal connections; team reports require a `video` filter. See [LinkedIn Live archive and social reporting](../USER-MANUAL.md#linkedin-live-archive-and-social-reporting) and [Operations](../OPERATIONS.md#linkedin-live-archives-and-consolidated-social-reporting).

## Vimeo cutover reporting and manual boundaries

`vimeo_cutover_disposition.py` classifies every inventoried Vimeo resource into `migrated`, `owner-export`, `reconstructed` or `unavailable` and summarizes the rows. `institution.py` builds the per-resource rows from saved inventory, local library state, registration records and saved manual follow-ups, serving them through `GET /api/migration/dispositions.csv` and `.json` as well as the Move from Vimeo summary. Manual dispositions are stored separately from source transfer state and never mark a source transferred or complete.

Account-wide lead-capture form definitions are owner-supplied version 1 JSON documents validated by `library_registration.vimeo_form_document`, stored in `vimeo_account_form`, and saved as a registration preset without enabling registration. Video, showcase and event forms continue to use the existing private draft and registration editors. Vimeo-only form logic—conditional branching, payment or ticketing fields, capacity or waitlist limits and third-party integrations—is reported as a manual boundary rather than translated. Live event drafts carry supported production settings and record source visibility and registration flow as review notes.

## Durable state and recovery

The private data directory includes the collection, `institution.sqlite`, receipts and `operator.json`. Inside the container, `/data` is the persistent volume (`/data/collection` and `/data/institution.sqlite`). Keep each workspace's `workspace.json`, subordinate workspace directories, organization database and separately managed PeerTube volumes/environment. Protected media generations need the original secret or a deliberate key rotation.

Stop or quiesce writes before snapshots. Database-backed backups retain saved slide decks, private seller CSVs, email GIF previews, review push subscriptions and the VAPID key in `institution.sqlite`. Portable collection exports include retained email previews and rights records, but do not resume all jobs or replace full disaster recovery. Social metrics are read from providers on demand and are not stored in backups. Browser recording drafts and Live Studio scene/brand drafts live in browser `sessionStorage`; a private service backup is not a backup of unsaved browser state. Same-tab scene and brand recovery is verified by `acceptance/test_live_studio_recovery.py`; cross-tab, crash and other unsaved Studio states remain unverified. [Recovery runbook](../OPERATIONS.md#recover-and-exit)

## Source map and build

| Source | Responsibility |
| --- | --- |
| `native/src/main.rs` | Native launch, data path, headless and archive flags |
| `desktop_service.py` | Loopback service lifecycle, lock and maintenance |
| `institution.py` | Application composition, routes and worker wiring |
| `ui/` | Browser interfaces, player, recording, Studio and social metrics UI |
| `ui/package.json`, `ui/build_vendor.mjs` | TypeScript build and vendor assets |
| `team_accounts.py`, `audience_accounts.py` | Independent team and public Watch accounts |
| `account_email.py`, `account_recovery.py`, `account_totp.py`, `account_email_factor.py` | Verified email, reset and second factors |
| `media_tools.py`, `library_protected_media.py`, `protected_dash_media.py` | Local media, email-safe GIF preparation and protected delivery |
| `library_privacy.py`, `library_editing.py`, `library_trash.py` | Email previews, player/privacy matrix, atomic bulk privacy and delete |
| `library_caption_jobs.py`, `live_caption_worker.py`, `event_captions.py`, `library_events.py` | Caption work, live caption shutdown ordering and event teardown |
| `event_media.py`, `event_backup.py`, `live_slide_recovery.py`, `ui/event_scenes.ts` | Event media, saved state and same-tab Live Studio draft recovery |
| `review_push.py` | Review Web Push VAPID/ECE delivery, origin/SSRF validation, retry and subscription cleanup |
| `organization_live_analytics.py` | Explicitly enrolled aggregate reporting |
| `vimeo_event_series.py` | Automatic Vimeo Event Series discovery, local-edit preservation and JSON fallback |
| `vimeo_cutover_disposition.py` | Per-resource migration disposition classification and CSV/JSON summary |
| `linkedin_upload.py`, `linkedin_profile.py` | LinkedIn Company Page and LinkedIn Profile OAuth connections and publishing |
| `linkedin_live.py`, `linkedin_live_job.py` | LinkedIn Live occurrence handling and archive source resolution |
| `social_publication.py` | Social publication jobs, LinkedIn Live archive endpoints and approval/dedupe state |
| `social_metrics.py` | Consolidated multi-destination social reporting, bounded `MAX_WORKERS=8` provider pool, JSON and CSV export |
| `network_runtime.py` | Trusted `X-Forwarded-For` rate-limit IP resolution, bounded HTTP threads, and version identity |
| `init_owner.py` | Headless CLI bootstrap for the first active workspace Owner |
| `deploy/Dockerfile`, `deploy/docker-entrypoint.sh`, `deploy/compose.server.yml`, `deploy/Caddyfile.example` | Container runtime, compose stack and reverse proxy configuration |
| `.github/workflows/container.yml` | Native `linux/amd64` and `linux/arm64` image build matrix, digest merge, manifest verification, tagging and smoke checks |
| `packaging/build.py`, `packaging/release_identity.py`, `packaging/verify_release.py` | Native packaging, coherent version identity and mechanical release gate |
| `.github/workflows/acceptance.yml`, `.github/workflows/native.yml`, `acceptance/installed_organization_flows.py`, `acceptance/test_live_studio_recovery.py` | Source, installed organization and same-tab Studio recovery validation |

Build the TypeScript UI before packaging. The Python service is bundled for the native launcher; the web site in `docs/index.html` is a separate static marketing page with no product build step. See the [README](../README.md#build-and-test-from-source).

These diagrams describe shipped code boundaries, not proof that every path has installed acceptance. Read the [release status](release-status.md) before using them as evidence.
