# CuePorch architecture

CuePorch 0.5.0 has two deployment surfaces: a loopback desktop service opened in the system browser, and an operator-managed HTTPS institutional service. They share product code, but not the same exposure or bootstrap path. `institution.sqlite` runs with SQLite `WAL` mode, `PRAGMA foreign_keys=ON`, `busy_timeout=30000`, `PRAGMA user_version` (`SCHEMA_VERSION`), and mtime/size-guarded `manifest.json` caching.

[Manual](../USER-MANUAL.md#architecture) · [Operations](../OPERATIONS.md) · [Release evidence and limits](release-status.md)

## Runtime and storage boundaries

```mermaid
flowchart LR
    R["Rust desktop launcher"] --> A["Python service: Flask and Waitress"]
    U["TypeScript browser UI"] --> A
    V["Vimeo and file intake"] --> A
    A --> D["Private SQLite and media collection"]
    D --> F["Local FFmpeg preparation and jobs"]
    F --> D
    A --> L["Access-checked local playback"]
    D --> L
    A --> W["Publication worker"]
    D --> W
    W --> P["Separate PeerTube host"]
    P --> B["Hosted public playback"]
    L --> E["Authorized viewer or venue"]
```

`native/src/main.rs` starts the bundled `service/cueporch-service` executable, checks a loopback desktop-ready URL and opens the system browser. It is not an embedded WebView application. `desktop_service.py` owns the desktop data lock, local lifecycle and maintenance entry points. `institution.py:create_app` wires the shared service, routes and workers.

The browser is an active runtime, not only a form renderer. TypeScript implements recording, composition, guests, review and viewer controls. `ui/package.json` pins hls.js 1.6.18 and MediaPipe selfie segmentation 0.1.1675465747; `ui/build_vendor.mjs` copies their browser assets and licenses. Camera backgrounds run in the browser and background files stay there. The composed recording has an opaque program background.

Local FFmpeg preparation creates viewing copies and recordings independently of PeerTube. Direct uploads may disable original retention; accessible Vimeo originals are retained when retrieved. Optional high-quality SDR copies are disposable caches excluded from exports. HDR/Dolby output depends on the source profile and playback device. See [work actions](../USER-MANUAL.md#work-actions) and `media_tools.py`.

PeerTube handles a separate hosted copy, its transcoding and hosted player. A receipt and stable CuePorch route bind publication to that destination. CuePorch also serves first-party media with access checks for local, private, review and exhibition workflows. CivicCast supplies station packages and retains responsibility for cable schedule, playout and local recording.

## Identity is not permission

```mermaid
flowchart TD
    O["Organization membership and sign-in"] --> Q["Request account link"]
    T["Existing workspace account and sign-in"] --> Q
    Q --> A["Destination Owner approves exact pairing"]
    A --> L["Active link: no access by itself"]
    L --> G["Separate Owner grant for one private video"]
    G --> V["View-only player and media"]
    X["Withdrawal or inactive member, link or enrollment"] --> N["Derived view access ends"]
    G --> N
```

Workspace team roles, per-file view/edit/comment/manage grants, public Watch accounts and organization sessions are distinct. Enrollment adds a directory entry, not an account or inherited policy. Account linking records a pairing, not a role or permission change. An explicit derived grant gives one video read, not download, details, analytics, comment or edit.

Desktop organization routes use the same-device loopback surface. Public server routes require the configured HTTPS origin and use separate organization cookies. `/team/account-link` and `/api/team/account-grants` are server paths; desktop `/team/organization-link` and `/api/team/organization-grants` are excluded there. Revoked links and grants do not return merely because a roster member is reactivated. See [server setup](../OPERATIONS.md#set-up-a-host) and the detailed [manual account flows](../USER-MANUAL.md#invite-people-to-your-team).

## Live, captions and integrations

```mermaid
flowchart LR
    S["Browser Studio or external encoder"] --> I["Occurrence input and production controls"]
    I --> P["Released program"]
    P --> H["PeerTube or configured direct live path"]
    P --> M["Independent simulcast destinations"]
    P --> C["Caption and recording jobs"]
    H --> V["Eligible event audience"]
    C --> D["Private retained recordings and reports"]
```

`institution.py` connects event services, recording/attendance APIs, publication controls and background workers. Browser Studio composes the program; an external encoder uses its configured transport. Private preview, audience release, simulcast and recording are distinct states. Input capacity and per-program simulcast destination capacity are separate limits. Network/latency claims require measurements for the actual deployment.

Local captions use configured TextFlowKit/Whistle. Transcript and optional sampled-frame tasks use configured loopback Ollama; cloud aliases are refused. Dubbing uses available stock OS voices. These facilities need their runtime, models and device resources. They are not a promise of bundled models or universal language/device quality.

Integrations include cloud intake, editor file exchange, social publication, CRM registration delivery, webhooks and mail. Workers retain delivery state in the workspace database. Missing authorization, provider denial or an uncertain send outcome remains a workflow error to resolve, not proof of delivery. Fixture evidence is bounded to the tested contract.

## Vimeo cutover reporting and manual boundaries

`vimeo_cutover_disposition.py` classifies every inventoried Vimeo resource into `migrated`, `owner-export`, `reconstructed` or `unavailable` and summarizes the rows. `institution.py` builds the per-resource rows from saved inventory, local library state, registration records and saved manual follow-ups, serving them through `GET /api/migration/dispositions.csv` and `.json` as well as the Move from Vimeo summary. Manual dispositions are stored separately from source transfer state and never mark a source transferred or complete.

Account-wide lead-capture form definitions are owner-supplied version 1 JSON documents validated by `library_registration.vimeo_form_document`, stored in `vimeo_account_form`, and saved as a registration preset without enabling registration. Video, showcase and event forms continue to use the existing private draft and registration editors. Vimeo-only form logic—conditional branching, payment or ticketing fields, capacity or waitlist limits and third-party integrations—is reported as a manual boundary rather than translated. Live event drafts carry supported production settings and record source visibility and registration flow as review notes. `vimeo_event_series.py` discovers Vimeo Event Series, paginated member events and member video IDs through the account's Event Series API using the same read-only, same-origin Vimeo transport, validates owner-supplied version 1 Event Series inventories as a fallback, and creates private series drafts only when membership is complete and every listed event is mapped. Partial or truncated pages, denied sub-collections and local edits are reported without creating partial drafts or overwriting saved records; unavailable discovery leaves the operator-supplied JSON records in place.

## Durable state and recovery

The private data directory includes the collection, `institution.sqlite`, receipts and `operator.json`. Keep each workspace's `workspace.json`, subordinate workspace directories, organization database and separately managed PeerTube volumes/environment. Protected media generations need the original secret or a deliberate key rotation.

Stop or quiesce writes before snapshots. Database-backed backups retain saved slide decks and private seller CSVs. Portable collection exports serve migration/exit, but do not resume all jobs or replace full disaster recovery. Browser recording drafts live in browser storage; a private service backup is not a backup of unsaved browser state. Saved slide restoration has bounded proof; unsaved same-tab scene/brand recovery remains unverified. [Recovery runbook](../OPERATIONS.md#recover-and-exit)

## Source map and build

| Source | Responsibility |
| --- | --- |
| `native/src/main.rs` | Native launch, data path, headless and archive flags |
| `desktop_service.py` | Loopback service lifecycle, lock and maintenance |
| `institution.py` | Application composition, routes and worker wiring |
| `ui/` | Browser interfaces, player, recording and Studio |
| `ui/package.json`, `ui/build_vendor.mjs` | TypeScript build and vendor assets |
| `team_accounts.py`, `audience_accounts.py` | Independent team and public Watch accounts |
| `account_email.py`, `account_recovery.py`, `account_totp.py`, `account_email_factor.py` | Verified email, reset and second factors |
| `media_tools.py`, `library_protected_media.py`, `protected_dash_media.py` | Local media and protected delivery |
| `library_caption_jobs.py`, `live_caption_worker.py` | Caption work |
| `event_media.py`, `event_backup.py`, `live_slide_recovery.py` | Event media and saved state |
| `organization_live_analytics.py` | Explicitly enrolled aggregate reporting |
| `network_runtime.py` | Trusted `X-Forwarded-For` rate-limit IP resolution, bounded HTTP threads, and version identity |
| `init_owner.py` | Headless CLI bootstrap for the first active workspace Owner |
| `packaging/build.py`, `packaging/release_identity.py` | Native packaging and coherent version identity |
| `.github/workflows/acceptance.yml`, `.github/workflows/native.yml` | Source and native validation |

Build the TypeScript UI before packaging. The Python service is bundled for the native launcher; the web site in `docs/index.html` is a separate static marketing page with no product build step. See the [README](../README.md#build-and-test-from-source).

These diagrams describe shipped code boundaries, not proof that every path has installed acceptance. Read the [release status](release-status.md) before using them as evidence.
