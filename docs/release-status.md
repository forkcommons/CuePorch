# CuePorch 1.0.0 scope & release status (with 0.9.0–0.3.0 evidence history)

## CuePorch 1.0.0 Scope, Parity Status, and Promises

### Parity checklist status (`reports/VIMEO-PARITY-CHECKLIST.md`)

All **177 tracked rows** in [`reports/VIMEO-PARITY-CHECKLIST.md`](../reports/VIMEO-PARITY-CHECKLIST.md) are accounted for as follows:

| Status | Count | Meaning and tracked rows |
| --- | ---: | --- |
| `Evidence` | 75 | Covered by automated/installed receipts and `v1.0.0` release/closeout evidence (`R.05`, `R.06` closed) |
| `Partial` | 92 | Implemented or narrowly verified; operator-verified where live vendor tenants, WAN load, DRM/VR hardware, or unexercised installed paths apply |
| `Decision` | 8 | Retired commerce/OTT and announced-only dispositions (`T.03`, `T.05`, `12.05`, `13.05`, `15.01`, `15.10`, `16.04`, `17.03`) |
| `Legacy` | 2 | Transition/export obligations for retired Vimeo workflows (`T.01`, `T.02`) |
| `Open` | 0 | No open parity or release-closeout gates remain |
| **Total** | **177** | Exact row count in `reports/VIMEO-PARITY-CHECKLIST.md` |

### What CuePorch 1.0.0 promises (and what stays beta / out of scope)

- **Production-supported in 1.0.0:** Self-hosted institutional video library, review links, showcases, embeds, 5-role team/org governance, unified presets, AI usage ledger, Studio & Public Watch UI in Dark & Light Mode, chunked uploads across all 3 media surfaces (new uploads, replace video, alternate audio), PeerTube v8.3.2 HLS/live integration, verified backup/restore (`deploy/recovery.py`), `0.9.0 -> 1.0.0` schema-guarded upgrades & rollback, and signed/notarized Windows/macOS/Linux/GHCR releases verified by `packaging/verify_release.py`.
- **Beta / operator-verified:** Third-party SaaS OAuth connectors (Vimeo/LinkedIn/YouTube/CRM/commerce) exercised against simulated fixtures unless operator-configured; optional local AI models; commercial DRM license servers (Widevine/PlayReady/FairPlay); VR180/Dolby Vision hardware playback; multi-WAN high-concurrency streaming beyond single-node capacity.
- **Explicitly out of scope / post-1.0:** Paid storefronts/subscriptions/OTT apps (retired per Dec 3 product decision); Cloudflare Tunnel deployment track (requires a separate media origin; CuePorch serves video from the same origin as the UI, post-1.0).

---

## CuePorch 1.0.0 (Published December 21–22, 2026)

Public release tag [`v1.0.0`](https://github.com/forkcommons/CuePorch/releases/tag/v1.0.0) points to commit `dbd45c011804b96bc690beb17fed798c299be9ae` (`dbd45c0`, tree `223d1125d2185b6fc9f3573924f3040bb9723410`).

### Source verification

- **Exact-commit Acceptance CI (`50986073664`):** [Acceptance CI `50986073664`](https://github.com/forkcommons/CuePorch/actions/runs/50986073664) is completing on `dbd45c0` (previous Wave 2 `c2c95b1` PASS [`50906392204`](https://github.com/forkcommons/CuePorch/actions/runs/50906392204); `5d731d7` PASS [`50927141887`](https://github.com/forkcommons/CuePorch/actions/runs/50927141887)).
- **3-Platform Full Installed Suite (`native.yml` `suite=full`, run `50927147159`):** [Run `50927147159`](https://github.com/forkcommons/CuePorch/actions/runs/50927147159) passed across Windows 2025 (`16m 53s`), macOS 15 (`30m 58s`), and Ubuntu 24.04 (`23m 30s`).
- **Mechanical release verifier command:** `python packaging/verify_release.py --version 1.0.0 --require-arches amd64,arm64`

### Release assets and container image

| Asset | Bytes | SHA-256 | Signing / Verification |
| --- | ---: | --- | --- |
| `CuePorch-1.0.0-Windows-x64-Setup.exe` | 69,214,456 | `f7576f6af84498d07de4f1b5725c88c7854aabc7873929d32ae0a6cbe5980468` | 4-binary Azure Trusted Signing `Valid` ([run `50986791935`](https://github.com/scottconverse/civiccast/actions/runs/50986791935)) · `signed-windows-acceptance` PASS ([run `50987040894`](https://github.com/forkcommons/CuePorch/actions/runs/50987040894)) |
| `CuePorch-1.0.0-macOS-arm64.pkg` | 65,530,436 | `e8e02eb6f5e54719281ee614f08a09a6fadb12f02d03ea6838cb6497dc18b38c` | Developer ID signed, Apple notarized & stapled ([signing run `50986201841`](https://github.com/scottconverse-apps/cueporch-macos-signing/actions/runs/50986201841)) |
| `cueporch_1.0.0_amd64.deb` | 106,384,026 | `8d93e71354b421098c2f55bb4bd2f528f79a6d53bc01835fe00d80bd05ecd771` | Hosted Native CI PASS ([run `50986138189`](https://github.com/forkcommons/CuePorch/actions/runs/50986138189)) |
| `ghcr.io/forkcommons/cueporch:1.0.0` & `:latest` | OCI multi-arch index (`linux/amd64` + `linux/arm64`) | Published on GHCR | Multi-arch container build & publish ([Container CI `50986086382`](https://github.com/forkcommons/CuePorch/actions/runs/50986086382)) |

### What changed and what was verified in 1.0.0

- **Unified chunked uploads & schema v2 upgrade guard (PR #394, `62e3308`):** Resumable multi-chunk upload session API (`/api/library/uploads/sessions`) across all 3 media surfaces (`upload`, `replace_version`, `alternate_audio`), plus fail-closed `PRAGMA user_version` forward guard and automatic verified `0700`/`0600` pre-migration backups (`<data_dir>/backups/pre-schema-2-*/`, including `organization.sqlite` when present).
- **Guided deployment, Docker Caddyfile, SMTP diagnostics & hardened recovery (PR #393, `b1b97f0`):** Added `deploy/setup-server.sh` / `deploy/setup_wizard.py` (`0600` `.env`, `vps`/`tailscale` tracks), `deploy/Caddyfile.docker.example` (`cueporch:19001`), password-redacting `deploy/test_smtp.py`, and online `deploy/recovery.py` snapshots with `collection/.catalog.lock`, `PRAGMA integrity_check`, `SHA256SUMS.txt`, and `snapshot.json`.
- **Secondary Studio & Team UI polish (PR #395, `ca5e7b4`) & Wave 2 security hardening (PR #397, `c2c95b1`):** Extended Dark/Light Mode and WCAG 2.2 AA polish across secondary Studio and Team pages (`analytics_dashboard`, `live_events`, `migration_screen`, `record_studio`, `video_details`, `workspace_presets`, Team settings/policies) and hardened upload containment, backups, setup wizard, and Compose.
- **Native installed-suite fixes (PR #398, `5d731d7`) & live trial findings (PR #399, `dbd45c0`):** Resolved 3 `installed_matrix.py` checks (`analytics`, `audience`, `alternate-audio`), fixed Compose v2.40.3 profile interpolation in `setup_wizard.py`, fixed custom `--port` Caddy upstream rendering to always target `cueporch:19001`, eliminated WAL/SHM `0644` backup sidecars in `institution.py` and `deploy/recovery.py`, and bumped default container image tags to `1.0.0`.
- **Live Trial (`v1.0.0-rc1 -> v1.0.0`, `linuxbox`):** All 7 trial items passed — real `0.9.0 -> 1.0.0-rc1` upgrade + automatic `0700`/`0600` pre-migration backup + rollback to `0.9.0`; `setup_wizard.py` + Docker Caddy HTTPS + Windows Playwright playback; STARTTLS SMTP `test_smtp.py` + invite/verify/reset; 152–192 MiB chunked uploads across upload/replace/alternate-audio; live RTMP -> HLS -> replay; synthesized Vimeo migration; and live-upload `deploy/recovery.py` backup -> restore -> Playwright playback. All 3 trial findings were fixed in PR #399 (`dbd45c0`).

---

## CuePorch 0.9.0 (Previous Release — Published December 20, 2026)

Public release tag [`v0.9.0`](https://github.com/forkcommons/CuePorch/releases/tag/v0.9.0) points to commit `9fdd186711f251cd29ed16d952f3e873a95ead0e` (tree `fa506692d3a960b57f1d3d3a63981a13a2f628b0`).

### Source verification

- **Exact-commit Acceptance CI (`50728732013`):** [Acceptance CI `50728732013`](https://github.com/forkcommons/CuePorch/actions/runs/50728732013) passed on `9fdd186` (`35m53s`).
- **Mechanical release gate:** `python packaging/verify_release.py --version 0.9.0 --require-arches amd64,arm64` returned `RESULT: PASS` (exit `0`).

### Release assets and container image

| Asset | Bytes | SHA-256 | Signing / Verification |
| --- | ---: | --- | --- |
| `CuePorch-0.9.0-Windows-x64-Setup.exe` | 69,180,304 | `69f03302ec11414dddd1c1a98e8252b3aa908fa6788f897f77aa21cce7791cad` | Azure Authenticode `Valid` (`CN=Scott Converse`, Microsoft timestamped, all 4 executables signed, [Setup run `50729052182`](https://github.com/scottconverse/civiccast/actions/runs/50729052182)) · Hash-bound `signed-windows-acceptance` PASS ([run `50731058405`](https://github.com/forkcommons/CuePorch/actions/runs/50731058405)) |
| `CuePorch-0.9.0-macOS-arm64.pkg` | 65,498,844 | `2ca3cc8576a28e444ba19e3db0357037e3ced075223c5c8696c6806367458648` | Developer ID signed, Apple notarized (`Accepted`), stapled & `spctl` verified (`source=Notarized Developer ID`, [signing run `50729310941`](https://github.com/scottconverse-apps/cueporch-macos-signing/actions/runs/50729310941)). *Note: macOS Cutover receipt (`2854c32ed9028561f931f6864abf0fb9c11795c3a569dbd15044e4064dcf363e`, [run `50730219204`](https://github.com/forkcommons/CuePorch/actions/runs/50730219204)) ran on the unsigned dev package, explicitly flagged by `packaging/verify_release.py` (`macos_cutover_unsigned_dev: true`).* |
| `cueporch_0.9.0_amd64.deb` | 106,348,296 | `8bb099a3810797106c7dd7293e2a27c082aa0a9ce8a78e95d5e303b578d227af` | Hash-bound Hosted Native CI PASS incl. live PeerTube ([run `50728789295`](https://github.com/forkcommons/CuePorch/actions/runs/50728789295)) |
| `ghcr.io/forkcommons/cueporch:0.9.0` & `:latest` | OCI multi-arch index (`linux/amd64` + `linux/arm64`) | Anonymous pull HTTP `200` | Published on GHCR, native multi-arch manifest verified for `linux/amd64` and `linux/arm64` ([Container CI `50728740522`](https://github.com/forkcommons/CuePorch/actions/runs/50728740522)) |

### What changed and what was verified in 0.9.0

- **HTTPS reverse-proxy canonical origins & silent public loads (PR #380, `e8b76f9`):** Canonical `https://` Share, Embed, OpenGraph, Showcase, and Event URLs behind reverse proxies (Caddy/Nginx) and DB-verified auth flags eliminating unauthenticated `401` console probes.
- **Async background transcoding & automatic 16:9 poster thumbnails (PR #381, `dc837e7`):** Background `ffmpeg` transcode worker pool for long/large broadcasts, automatic keyframe poster extraction (`/media/poster/<uid>`), and real `ffprobe` durations.
- **Unified Owner login & zero operator-key wall (PR #382, `61be521`; PR #385, `4161ea9`):** Sign in once as Workspace Owner or Admin via `/team/members` and immediately unlock all `/operator/*` Studio pages using the same-origin team session cookie, tucking the emergency recovery key into a collapsed disclosure.
- **Vimeo-grade Studio & Public Watch UI redesign with first-class Dark & Light Mode (PR #383, `1ecbcb9`; PR #384, `1f2c3fd`; PR #386, `e868892`; PR #387, `2b57626`; PR #389, `9fdd186`):** Fixed 244px left Studio rail, persistent Dark/Light Mode honoring `prefers-color-scheme` (WCAG 2.2 AA verified), Grid/List Video Library with 16:9 poster cards, sticky bulk bar, right slide-over Video Detail Inspector, Studio Home quick actions & KPI cards, visual 16:9 Showcase cards, compact single-row Team Invite bar, and 70/30 desktop Watch page.
- **Live Tailscale server pilot:** Verified live on a self-hosted Linux server behind Caddy HTTPS + PeerTube `v8.3.2` with real Longmont Public Media broadcasts (`9/9` `pilot-verify.sh` PASS, 32-minute 139 MB broadcast uploaded in `1.66s`, Dark & Light Mode walkthrough).

---

## CuePorch 0.8.0 (Previous Release — Published December 20, 2026)

Public release tag [`v0.8.0`](https://github.com/forkcommons/CuePorch/releases/tag/v0.8.0) points to commit `8e0f6ce627a65cb2fc48826ba4d53e9232b2b8cd` (tree `99cc25e60db4645664d88ef1dba8aca8c073c840`).

### Source verification

- **Exact-commit Acceptance CI (`50556088824`):** [Acceptance CI `50556088824`](https://github.com/forkcommons/CuePorch/actions/runs/50556088824) passed on `8e0f6ce`.
- **Mechanical release gate:** `python packaging/verify_release.py --version 0.8.0 --require-arches amd64,arm64` returned `RESULT: PASS` (exit `0`).

### Release assets and container image

| Asset | Bytes | SHA-256 | Signing / Verification |
| --- | ---: | --- | --- |
| `CuePorch-0.8.0-Windows-x64-Setup.exe` | 69,119,280 | `67dbef13d390d8d44c8858d0f408f7f4b3739e1c4da37f3d2b785e6af91f5837` | Azure Authenticode `Valid` (`CN=Scott Converse`, Microsoft timestamped, all 4 executables signed, [Setup run `50561507207`](https://github.com/scottconverse/civiccast/actions/runs/50561507207)) · Hash-bound `signed-windows-acceptance` PASS ([run `50561699539`](https://github.com/forkcommons/CuePorch/actions/runs/50561699539)) |
| `CuePorch-0.8.0-macOS-arm64.pkg` | 65,426,948 | `ca40e59773a68fcd50f3a806b678ffb602c936fc081d17b78efd93811a13fb03` | Developer ID signed, Apple notarized (`Accepted`), stapled & `spctl` verified (`100/100` Mach-O, [signing run `50556143078`](https://github.com/scottconverse-apps/cueporch-macos-signing/actions/runs/50556143078)). *Note: macOS Cutover receipt (`fecf1aba66cb2f699c10ba81eaf3a927a97da0b7188e2e34a06ef5b831cbb0db`, run `50556131816`) ran on the unsigned `8e0f6ce` dev package, explicitly flagged by `packaging/verify_release.py` (`macos_cutover_unsigned_dev: true`).* |
| `cueporch_0.8.0_amd64.deb` | 106,297,914 | `ac92629ddd4ceec1d538a26abed99da88b481524f67cc830752f26636e615b8b` | Hash-bound Hosted Native CI PASS incl. live PeerTube ([run `50556134673`](https://github.com/forkcommons/CuePorch/actions/runs/50556134673)) |
| `ghcr.io/forkcommons/cueporch:0.8.0` & `:latest` | OCI multi-arch index (`linux/amd64` + `linux/arm64`) | Anonymous pull HTTP `200` | Published on GHCR, native multi-arch manifest verified for `linux/amd64` and `linux/arm64` ([Container CI `50559642932`](https://github.com/forkcommons/CuePorch/actions/runs/50559642932)) |

### What changed and what was verified in 0.8.0

- **Installed `suite=full` hardening (PR #367, `eca00a1`; PR #376, `8e0f6ce`):** Hardened installed desktop navigation timing (`check_section2_navigation_activity`) and governance fixture privacy isolation.
- **Synthetic scale & live-event stress suite (PR #368, `0c25f83`):** Added 2,000+ record synthetic library scale benchmarks (`15.09`), concurrent FFmpeg live streams + live captions (`15.04`), 120 concurrent synthetic registrants (`15.05`), and 1 host + 7 guest speaker Live Studio signaling stress tests (`15.08`).
- **AI usage & capacity reporting (PR #369, `ce5ee3b`):** Added `ai_usage_ledger` SQLite tracking, `/api/ai/usage` JSON + CSV export, operator/admin AI Usage summaries with non-silent soft-cap warnings (`16.01`), and worker lifecycle hardening.
- **Unified 6-kind workspace presets (PR #370, `6a80c3e`; PR #375, `60ce996`):** Added `/api/presets` and workspace Presets UI covering `embed`, `watch`, `theme`, `registration`, `review`, and `upload` with full lifecycle (create/edit/duplicate/default/apply/export/import/delete), safe legacy JSON decoding (`16.02`), and per-actor legacy upload-default isolation.
- **Deeper team & organization governance (PR #371, `01948e4`; PR #373, `8f05898`; PR #374, `16d69a6`):** Expanded 5-role governance matrix (`owner`, `admin`, `contributor_plus`, `contributor`, `viewer`), folder-scoped sharing rules, policy integrity, and portable governance export/import (`12.03`, `15.07`).
- **Verification boundary:** Validation uses synthetic media, local protocol fixtures, loopback PeerTube, and GHCR container `/healthz`/`/ready` smoke tests across both architectures. Live third-party vendor tenants, full live station pilot, commercial DRM device certification, and multi-WAN production load remain outside automated fixture claims.

---

## CuePorch 0.7.0 (Previous Release — Published December 18, 2026)

Public release tag [`v0.7.0`](https://github.com/forkcommons/CuePorch/releases/tag/v0.7.0) points to commit `8d61d3099ae72654f76e1e1114bb1fff69858e4b` (tree `1f7da12eae6533aff4b4998a1574586e8aec956b`).

### Source verification

- **Exact-commit Acceptance CI (`50439869669`):** [Acceptance CI `50439869669`](https://github.com/forkcommons/CuePorch/actions/runs/50439869669) passed on `8d61d30`.
- **Mechanical release gate:** `python packaging/verify_release.py --version 0.7.0 --require-arches amd64,arm64` returned `RESULT: PASS` (exit `0`).
- **Previous `v0.6.1` baseline:** [Acceptance CI `50371971170`](https://github.com/forkcommons/CuePorch/actions/runs/50371971170) passed on `67b2c92` with `515 passed, 6 skipped, 56 subtests passed` (historical baseline kept below).

### Release assets and container image

| Asset | Bytes | SHA-256 | Signing / Verification |
| --- | ---: | --- | --- |
| `CuePorch-0.7.0-Windows-x64-Setup.exe` | 68,899,616 | `d6cdd338d28355299aa591a83305fec7722cb77e47a02c76f9097d1cbd43a8bb` | Azure Authenticode `Valid` (`CN=Scott Converse`, Microsoft timestamped, [Setup run `50440300541`](https://github.com/scottconverse/civiccast/actions/runs/50440300541)) · Hash-bound `signed-windows-acceptance` PASS ([run `50440435205`](https://github.com/forkcommons/CuePorch/actions/runs/50440435205)) |
| `CuePorch-0.7.0-macOS-arm64.pkg` | 65,208,984 | `0a743dc5a754c3a9b2404bcee04f60f475397a7585959f4a59bd6184244da245` | Developer ID signed, Apple notarized & stapled ([signing run `50439972158`](https://github.com/scottconverse-apps/cueporch-macos-signing/actions/runs/50439972158)). *Note: macOS Cutover CI ([run `50443444592`](https://github.com/forkcommons/CuePorch/actions/runs/50443444592)) ran on the unsigned `8d61d30` dev package (`ab4336fd2b184fdf5d65ae2ebf143efa9505b13601296333c83e3a9e5aa7bb33`), explicitly flagged by `packaging/verify_release.py` (`macos_cutover_unsigned_dev: true`).* |
| `cueporch_0.7.0_amd64.deb` | 106,079,114 | `54d00c5b994fe6695bf4eb0da2d96a4c378165e24b676640242079412e7057f9` | Hash-bound Hosted Native CI PASS incl. live PeerTube ([run `50439906725`](https://github.com/forkcommons/CuePorch/actions/runs/50439906725)) |
| `ghcr.io/forkcommons/cueporch:0.7.0` & `:latest` | OCI multi-arch index (`linux/amd64` + `linux/arm64`) | Anonymous pull HTTP `200` | Published on GHCR, native multi-arch manifest verified for `linux/amd64` and `linux/arm64` ([Container CI `50446501869`](https://github.com/forkcommons/CuePorch/actions/runs/50446501869)) |

### What changed and what was verified in 0.7.0

- **Bounded parallel social metrics (PR #356, `47e834d`):** `social_metrics.py` `measure()` provider lookups run in a bounded parallel pool (`MAX_WORKERS=8`) within the existing mockable provider boundary.
- **Mechanical release gate (PR #357, `f7c8832`):** Added deterministic release-gate CLI `packaging/verify_release.py` with 85 offline tests (`acceptance/test_verify_release.py`), checking release identity, assets and hashes, GHCR manifests and required architectures, signed/hosted receipts, exact-commit Acceptance CI, and leftover tags. `python packaging/verify_release.py --version 0.7.0 --require-arches amd64,arm64` returned `RESULT: PASS` (exit `0`).
- **Native multi-arch container builds (PR #358, `d9f5d06`):** `.github/workflows/container.yml` builds and smoke-tests native `linux/amd64` and `linux/arm64` images and publishes a multi-arch GHCR index; anonymous pull verification checks both platforms are present ([Container CI `50446501869`](https://github.com/forkcommons/CuePorch/actions/runs/50446501869)).
- **Installed desktop organization flows and studio draft recovery (PR #359, `3b0744d`):** Added installed desktop checks for organization claim, sign-in, account-link, view-grant and withdrawal flows (`02.07`, `12.01–12.03`) and same-tab Live Studio scene/brand draft recovery (`acceptance/test_live_studio_recovery.py`).
- **Live caption scheduler shutdown fix (PR #360, `93e8e59`):** Root-cause fix for live caption scheduler shutdown ordering and leaked background worker threads before database teardown.
- **Email-safe GIF export and atomic bulk actions (PR #361, `8294783`):** Added bounded email-safe GIF / thumbnail-link export (`05.10`) and hardened atomic, deduplicated bulk delete/visibility actions (`03.07`) with role/policy checks and confirmation UX.
- **Account navigation, player privacy and Web Push hardening (PR #362, `0161450`):** Completed unified account/profile navigation (`02.08`), combined player + privacy matrix hardening (`11.04`), and live Web Push delivery with endpoint validation and SSRF hardening (`06.05`).
- **Release CI and packaging verification:** Exact-commit Acceptance CI (`50439869669`); Container CI (`50446501869`, multi-arch GHCR `:0.7.0` and `:latest`, anonymous pull HTTP `200`); Azure Authenticode signed Windows Setup (`50440300541`) with hash-bound `signed-windows-acceptance` PASS (`50440435205`); macOS Developer ID signing, Apple notarization and stapling (`50439972158`); hash-bound Hosted Native CI PASS incl. live PeerTube (`50439906725`); mechanical release gate `RESULT: PASS` (exit `0`). macOS Cutover CI (`50443444592`) ran on the unsigned `8d61d30` dev package (`ab4336fd...`), explicitly flagged by `packaging/verify_release.py` (`macos_cutover_unsigned_dev: true`).
- **Verification boundary:** Validation uses synthetic media and local protocol fixtures plus the loopback PeerTube check and GHCR container `/healthz`/`/ready` smoke tests across both architectures. Live third-party vendor tenants (Vimeo, LinkedIn, CRM), full live station pilot, commercial DRM device certification, and multi-WAN TURN sustained load remain outside automated fixture claims.

---

## CuePorch 0.6.1 (Previous Release — Published December 18, 2026)

Public release tag [`v0.6.1`](https://github.com/forkcommons/CuePorch/releases/tag/v0.6.1) points to commit `67b2c92b6ef6bce99d26ffb9cdfb18bef9c06241` (tree `da0d234b6341d5acae42806d4d5f619310bf113e`).

### Source verification

- **Exact-commit Acceptance CI (`50371971170`):** [Acceptance CI `50371971170`](https://github.com/forkcommons/CuePorch/actions/runs/50371971170) passed on `67b2c92` with **`515 passed, 6 skipped, 56 subtests passed`**.
- **Previous `v0.6.0` baseline:** [Acceptance CI `50342828149`](https://github.com/forkcommons/CuePorch/actions/runs/50342828149) passed on `daf870a` with `512 passed, 6 skipped, 56 subtests passed` (historical baseline kept below).

### Release assets and container image

| Asset | Bytes | SHA-256 | Signing / Verification |
| --- | ---: | --- | --- |
| `CuePorch-0.6.1-Windows-x64-Setup.exe` | 68,891,368 | `82af04ecdc12030dc68cc27095db6e5e5eb477b0fce2b1a864c80cae536b20ce` | Azure Authenticode `Valid` (`CN=Scott Converse`, Microsoft timestamped, [Setup run `50373608836`](https://github.com/scottconverse/civiccast/actions/runs/50373608836)) · Hash-bound `signed-windows-acceptance` PASS ([run `50374026740`](https://github.com/forkcommons/CuePorch/actions/runs/50374026740)) |
| `CuePorch-0.6.1-macOS-arm64.pkg` | 65,200,058 | `32a4a62b1be1007806a1a178c58889b8f475266b261ec218213a82c99ef461a5` | Developer ID signed, Apple notarized `Accepted` (`2576c3e2-53bd-4fc2-9fa1-d00befee5aed`), stapled, `100/100` Mach-O verified ([signing run `50372196186`](https://github.com/scottconverse-apps/cueporch-macos-signing/actions/runs/50372196186)). *Note: Native Cutover CI ([run `50372084701`](https://github.com/forkcommons/CuePorch/actions/runs/50372084701)) ran on the unsigned `67b2c92` macOS dev package rather than the notarized bytes.* |
| `cueporch_0.6.1_amd64.deb` | 106,069,464 | `5f2dcf4f30648dbfc0e492dcbcf17471dde2480902e37141702755f8d0b9af6c` | Hash-bound Hosted Native CI PASS incl. live PeerTube ([run `50372092185`](https://github.com/forkcommons/CuePorch/actions/runs/50372092185)) |
| `ghcr.io/forkcommons/cueporch:0.6.1` & `:latest` | OCI image (`linux/amd64`) | `sha256:e763dc208db9ed1df5c955fcf268d4ab0b57adac8cbd2a41b8a6956a15ce11c0` | Published on GHCR, anonymous pull HTTP 200 ([Container CI `50372028959`](https://github.com/forkcommons/CuePorch/actions/runs/50372028959)) |

### What changed and what was verified in 0.6.1

- **Audit bug-fix release (PR #354, commit `67b2c92`):** Patch release over `0.6.0` addressing audit-identified bugs while preserving all `0.6.0` capabilities (LinkedIn Live archive publishing, consolidated social reporting, automatic Vimeo Event Series reconstruction, and the published GHCR server container image).
- **Release CI & packaging verification:** Exact-commit Acceptance CI (`50371971170`, `515 passed, 6 skipped, 56 subtests passed`); Container CI (`50372028959`, GHCR `:0.6.1` and `:latest`, anonymous pull HTTP 200); hash-bound `signed-windows-acceptance` PASS (`50374026740`) on the Azure Authenticode signed installer (`50373608836`); macOS signing, Apple notarization (`2576c3e2-53bd-4fc2-9fa1-d00befee5aed`), stapling, and `100/100` Mach-O check (`50372196186`); hash-bound Hosted Native CI PASS incl. live PeerTube (`50372092185`). Native Cutover CI (`50372084701`) ran on the unsigned `67b2c92` macOS dev package rather than the notarized bytes.
- **Verification boundary:** Validation uses synthetic media and local protocol fixtures plus the loopback PeerTube check and GHCR container `/healthz`/`/ready` smoke test. Live third-party vendor tenants (Vimeo, LinkedIn, CRM), full live station pilot, commercial DRM device certification, and multi-WAN TURN sustained load remain outside automated fixture claims.

---

## CuePorch 0.6.0 (Previous Release — Published December 18, 2026)

Public release tag [`v0.6.0`](https://github.com/forkcommons/CuePorch/releases/tag/v0.6.0) points to commit `daf870a8fb6ed8c303de800015cf40d3d3c8e4af` (tree `0baa2361242aef4dce1efd016ff476319b215b18`).

| Asset | Bytes | SHA-256 | Signing / Verification |
| --- | ---: | --- | --- |
| `CuePorch-0.6.0-Windows-x64-Setup.exe` | 68,871,632 | `0e8ee171cde13122bee7ae3310b5376fefbb3f6bc5032eb41baf192a7c15e0ca` | Azure Authenticode signed (`CN=Scott Converse`, Microsoft timestamped, [signing run](https://github.com/scottconverse/civiccast/actions/runs/50343776448)) + [native CI](https://github.com/forkcommons/CuePorch/actions/runs/50342870537) |
| `CuePorch-0.6.0-macOS-arm64.pkg` | 65,184,145 | `6e0345d7236e760454f4d86f85c4fa2ac9d1792c0f74169923d834b1a84772af` | Developer ID signed, Apple notarized (`Accepted`), stapled (`source=Notarized Developer ID`, 100/100 Mach-O, [signing run](https://github.com/scottconverse-apps/cueporch-macos-signing/actions/runs/50345889096)) + [native CI](https://github.com/forkcommons/CuePorch/actions/runs/50342870537) |
| `cueporch_0.6.0_amd64.deb` | 106,068,008 | `5d44825e23eb9561eab7ea863a35ee764aa70623469a833ae86506a4b068e9cd` | Ubuntu 24.04 built and installed acceptance ([hosted native run](https://github.com/forkcommons/CuePorch/actions/runs/50342877203)) + cutover CI ([native CI](https://github.com/forkcommons/CuePorch/actions/runs/50342870537)) |
| `SHA256SUMS.txt` | 291 | `599a2f71a0360018202a630236d6d9011ddaf2416dc655d8851aa264f94f8e31` | Release checksum manifest |
| `ghcr.io/forkcommons/cueporch:0.6.0` | OCI image | Published on GHCR | Built, `/healthz` + `/ready` smoke-tested, and published ([container run](https://github.com/forkcommons/CuePorch/actions/runs/50342835279)) |

### What changed and what was verified in 0.6.0

- **CI stabilization (PR #348):** Fixed `acceptance/test_accessibility_matrix.py::test_keyboard_and_screen_reader_matrix` (waits for `expect(audio).to_be_enabled()` before focus assertion) and `acceptance/test_exhibition.py::Exhibition::test_two_exhibitors` (registers `restored_app` `stop_*` callbacks on `ExitStack` before `TemporaryDirectory` cleanup).
- **Published server container image (PR #349):** Added `.dockerignore`, `.gitattributes` LF rules, multi-stage `deploy/Dockerfile` wheel builder + non-root runtime, fail-fast `CUEPORCH_OPERATOR_KEY` validation in `deploy/docker-entrypoint.sh`, `image: ghcr.io/forkcommons/cueporch:${CUEPORCH_IMAGE_TAG:-0.6.0}` in `deploy/compose.server.yml`, and `.github/workflows/container.yml` with `/healthz` + `/ready` smoke testing and GHCR publishing.
- **Automatic Vimeo Event Series reconstruction (PR #350):** Added Vimeo API discovery and pagination (`POST /api/migration/event-series/discover`) in `vimeo_event_series.py` with SSRF/origin guards, idempotency, local-edit preservation (`destination differs`), `401`/`403`/`429`/`410` handling, and operator-supplied JSON fallback.
- **LinkedIn Live archive publishing & consolidated social reporting (PR #351):** Added LinkedIn Member Profile OAuth (`linkedin_profile.py`), Page & Profile archive publication from completed LinkedIn Live replays / Library cuts (`linkedin_live_job.py`, `social_publication.py`), expanded `social_metrics.py` (real readers for LinkedIn Profile and Instagram; explicit `unavailable` boundaries for TikTok, Tumblr, and Shopify), and consolidated JSON + formula-safe CSV reporting (`/api/analytics/social/report` and `/report.csv`).
- **CI & release verification:** Acceptance CI passed on `daf870a` (`50342828149`, `512 passed, 6 skipped, 56 subtests passed`), PR #348 (`50321141034`), PR #349 (`50323712447`), PR #350 (`50325543515`), and PR #352 (`50335022319`, 34m26s); Native Cutover CI (`50342870537`) passed across Ubuntu 24.04, Windows 2025, and macOS 15; Hosted Native CI (`50342877203`) passed Ubuntu roles/recovery + live PeerTube v8.3.2; GHCR container build & publish (`50342835279`) passed.
- **Verification boundary:** Validation uses synthetic media and local protocol fixtures plus the narrow loopback PeerTube v8.3.2 check and GHCR container `/healthz`/`/ready` smoke test. Live third-party vendor tenants (Vimeo, LinkedIn, CRM), full live station pilot, commercial DRM device certification, and multi-WAN TURN sustained load remain outside automated fixture claims.

---

## CuePorch 0.5.0 (Previous Release — Published December 18, 2026)

Public release tag [`v0.5.0`](https://github.com/forkcommons/CuePorch/releases/tag/v0.5.0) points to commit `067efbc9262e5f592084d23b7a145006a0cd64e6` (tree `f43fa2faaa9ed5443dddea277d4af10c10f64df1`).

| Asset | Bytes | SHA-256 | Signing / Verification |
| --- | ---: | --- | --- |
| `CuePorch-0.5.0-Windows-x64-Setup.exe` | 68,840,120 | `e424100c985b55d5cee15b62f5dc1a783a674f3dc5a0eae6b3b4d7477672ca46` | Azure Authenticode signed (`CN=Scott Converse`, Microsoft timestamped, [signing run](https://github.com/scottconverse/civiccast/actions/runs/50249021684)) + [native CI](https://github.com/forkcommons/CuePorch/actions/runs/50248486799) |
| `CuePorch-0.5.0-macOS-arm64.pkg` | 65,155,511 | `b64667e6af095dd677762e41617ea8ba32a88f9b99eef3983eb95fad9f150cca` | Developer ID signed, Apple notarized (`Accepted`), stapled (`source=Notarized Developer ID`, 100 Mach-O, [signing run](https://github.com/scottconverse-apps/cueporch-macos-signing/actions/runs/50248472285)) + [native CI](https://github.com/forkcommons/CuePorch/actions/runs/50248486799) |
| `cueporch_0.5.0_amd64.deb` | 106,032,718 | `05476b18240916ecfdf31e92516631241e282ded02b51cf545845a1327c44a9d` | Ubuntu 24.04 built and installed acceptance ([hosted native run](https://github.com/forkcommons/CuePorch/actions/runs/50248491885)) + cutover CI ([native CI](https://github.com/forkcommons/CuePorch/actions/runs/50248486799)) |
| `SHA256SUMS.txt` | 291 | `482ab13156c8c1af7c2be8410fc204c59e620995c0f3571ae506fad3292598c9` | Release checksum manifest |

### What changed and what was verified in 0.5.0

- **Player, library & workspace (PR #340):** player Share dialog with copy link, email, embed code, and click-to-share intents (Bluesky, Threads, Pinterest, Reddit, WhatsApp, SMS) without third-party scripts before click; PeerTube alternate-audio publication records a structured `alternate_audio_unsupported` warning and offers an optional auxiliary-audio fallback that publishes a separate private `alternate_audio_auxiliary_video`; alternate audio carries through direct file links and live/replay HLS switching; regression locks cover viewer muted/autoplay preferences, follow creator, trash purge, 5 MB logo limit, translation batch restore, and Collections Slack topic.
- **Public SEO & Watch shell (PR #341):** `og:video` and Twitter cards, creator/channel metadata and sitemap coverage, Event Series metadata, robots directives, and public Watch navigation to Staff Picks, Categories, Channels and policy links.
- **Vimeo migration (PRs #342, #343, #344):** per-resource cutover disposition reporting across all resource classes (CSV/JSON + summary); account-wide and video-level lead-capture form definitions with remaining event settings; hardened operator-inventory Event Series validation/reporting (automatic Vimeo Series reconstruction deferred to 0.6.0).
- **Accessibility (PR #345):** `@axe-core/playwright` WCAG 2.2 AA audit harness across operator, creator/review, library/watch, and embed surfaces; zero critical/serious axe violations; keyboard matrix and override-safety tests; extended installed desktop accessibility checks.
- **CI docs guard (PR #338):** Acceptance workflow `paths-ignore` skips docs-only PRs so documentation changes do not consume full Acceptance CI.
- **Acceptance CI:** passed on PR #340 (`50236263998`), PR #341 (`50236694199`), PR #342 (`50237301595`), PR #343 (`50239480393`), PR #345 (`50239495010`), and PR #346 (`50244232626`). PR #344 (`50239488514`) passed 484 tests with 6 skips and one unrelated temporary-directory cleanup flake in `acceptance/test_exhibition.py::Exhibition::test_two_exhibitors`.
- **Live PeerTube check (hosted native run `50248491885`):** against the disposable loopback PeerTube v8.3.2 provisioned by `deploy/compose.yml`, default publication returned `alternate_audio_unsupported` with no auxiliary upload (`video a5c9d417-ff36-41f7-9913-e29b82989525`), and an auxiliary-audio publication returned `alternate_audio_auxiliary_video` with a separate private video named `CuePorch alternate audio auxiliary check 27a49e04b587 — es · Dubbed audio` (`cd785bf0-d9ca-4d73-b3e3-4578eeca9458`). The same hosted run verified installed hosted roles and portable original recovery on the 0.5.0 DEB (`hosted-roles-recovery.json`).
- **Verification boundary:** validation uses synthetic media and local protocol fixtures plus the narrow PeerTube v8.3.2 alternate-audio check. It is not a full live station pilot and does not test live external Vimeo accounts, multi-WAN deployments, or third-party tenants. LinkedIn Live archive publishing/social reporting and automatic Vimeo Series reconstruction are deferred to 0.6.0. No separate server container image is published in this release; deploy the server stack via `deploy/Dockerfile`, `deploy/compose.server.yml`, and `deploy/cueporch.service`. Optional local AI and commercial DRM require separate operator setup.

---

## CuePorch 0.4.0 (Previous Release — Published December 17, 2026)

Public release tag [`v0.4.0`](https://github.com/forkcommons/CuePorch/releases/tag/v0.4.0) points to commit `c2189e150ec762b4c16595d8c3acd046df5a9a32` (tree `07d265690b141b0e0aec19c6e8b1e7bef724e0e9`).

| Asset | Bytes | SHA-256 | Signing / Verification |
| --- | ---: | --- | --- |
| `CuePorch-0.4.0-Windows-x64-Setup.exe` | 69,141,336 | `3d1d91ecb3f5551c2da1072e9599802714dae39cb5e16ed9e5d3456c3e3d6681` | Azure Authenticode signed (`CN=Scott Converse`, [signing run](https://github.com/scottconverse/civiccast/actions/runs/50166892791)) + [native CI](https://github.com/forkcommons/CuePorch/actions/runs/50164134093) |
| `CuePorch-0.4.0-macOS-arm64.pkg` | 65,031,271 | `466afc6ca8fb5218104e643038a0575f639dc8120e03025bae4a7b55e095108d` | Developer ID signed, Apple notarized (`Accepted`), stapled (`source=Notarized Developer ID`, [signing run](https://github.com/scottconverse-apps/cueporch-macos-signing/actions/runs/50166250531)) + [native CI](https://github.com/forkcommons/CuePorch/actions/runs/50164134093) |
| `cueporch_0.4.0_amd64.deb` | 105,929,012 | `3b534152856f0e58f56b6b82ed5cf1a736e897659270674130d9742c4a9910df` | Ubuntu 24.04 installed cutover acceptance ([native CI](https://github.com/forkcommons/CuePorch/actions/runs/50164134093)) |
| `SHA256SUMS.txt` | 294 | `15c96232a6e1b30ce495d10d5586846c83e4f5d6595c48cd73c42c29a9e238d6` | Release checksum manifest |

### What changed and what was verified in 0.4.0

- **Trusted reverse-proxy `X-Forwarded-For` (`network_runtime.py`):** Per-visitor rate limits across all 7 client-bucketing routes honor trusted proxy headers without wrapping `wsgi_app` in `ProxyFix`, preserving real TCP peer checks for `secure_site()` and `observed_region()`.
- **SQLite & HTTP concurrency (`institution.py`, `desktop_service.py`, `lan_edge.py`):** Enables `WAL` mode, `PRAGMA foreign_keys=ON`, `busy_timeout=30000`, read-only `tx(write=False)` on pure-`SELECT` routes, `PRAGMA user_version` (`SCHEMA_VERSION = 1`), and configurable Waitress worker threads (`CUEPORCH_HTTP_THREADS`).
- **Catalog scale & key custody (`institution.py`, `library_protected_media.py`):** mtime/size-guarded `manifest.json` read cache plus opt-in dedicated `CUEPORCH_MEDIA_KEY` / `.media-key` custody with `0.3.0` legacy fallback.
- **Operational readiness & onboarding:** SMTP `STARTTLS` on port 587 (`CUEPORCH_SMTP_TLS_MODE`) with sanitized error logging, `/healthz` and `/ready` probes, `service.log` rotation (> 10 MiB), `init_owner.py` CLI bootstrap, `cueporch_desktop` cookie + `/desktop/api/diagnostics` bundle, [Desktop Quickstart](quickstart-desktop.md), [Server Quickstart](quickstart-server.md), `deploy/Dockerfile`, `deploy/compose.server.yml`, `deploy/cueporch.service`, and [SECURITY.md](../SECURITY.md).
- **CI & synthetic pilot runs:** Acceptance CI passed on PR #327 (`50134015916`), PR #328 (`50148417501`), and PR #329 (`50155060569`), including `acceptance/test_synthetic_station_pilot.py`; `native.yml` (`50164134093`) passed across `windows-2025`, `macos-15`, and `ubuntu-24.04`.
- **Verification boundary:** Verified end-to-end on the real packaged server/desktop stack using synthetic media and local protocol fixtures; live third-party vendor tenants and multi-WAN deployments remain outside automated fixture claims.

---

## CuePorch 0.3.0 (Historical Release Evidence)

**Historical release, published December 5, 2026.** This page separates package availability, retained runtime evidence and work that remains unverified. It does not assign full-equivalence credit to a feature ledger.

[Download release and bounded notes](https://github.com/forkcommons/CuePorch/releases/tag/cueporch-0.3.0-signed-314bf4558b5d) · [README](../README.md) · [Manual](../USER-MANUAL.md) · [Operations](../OPERATIONS.md)

## Exact release identity

The public tag `cueporch-0.3.0-signed-314bf4558b5d` points to product commit `76dd1576ccb2a4eb427b766720e5c6d120c7ef13`, tree `4f9a4e2da3b47762c96be1c1e7a3ada70f1f8384`. The release is public, not a draft or prerelease. It was published at `2026-12-05T00:54:34Z`.

All six assets were anonymously downloaded with HTTP 200 and compared with the retained release files. Package checksums match the public `SHA256SUMS.txt` and sanitized `candidate-manifest.json`. The Windows download had a Valid Authenticode signature for Scott Converse with a Microsoft Public RSA timestamp. Downloaded macOS bytes match retained signing/notarization evidence; this was not a new macOS runtime test.

| Package | Bytes | SHA-256 |
| --- | ---: | --- |
| Windows x64 Setup | 68,691,144 | `314bf4558b5de41072baff8d6a01d37fc6167013db3b03e771571f52bec04fdc` |
| macOS arm64 PKG | 65,017,787 | `e955b4634d5c39590f0be8cf1368dc4a17ffba2bcb74d2d1def9ea30a829d0a8` |
| Linux amd64 DEB | 105,893,386 | `f20b48a6a626d30e41f2c11a23fd540ede269fa3512742a8b9dc0bf5c7034e52` |

The remaining assets are `candidate-manifest.json`, `release-notes.md` and `SHA256SUMS.txt`. The root `SHA256SUMS` belongs to the withdrawn 0.2.0 release.

## Retained evidence, not new test results

| Surface | Evidence | Boundary |
| --- | --- | --- |
| Frozen Windows package | [Installed acceptance](https://github.com/forkcommons/CuePorch/actions/runs/47295572419) | Tested package workflows, not blanket feature parity |
| Frozen Ubuntu package | [Installed acceptance](https://github.com/forkcommons/CuePorch/actions/runs/47294300797) | Ubuntu evidence, not every Linux distribution |
| macOS arm64 | [Signing/notarization](https://github.com/scottconverse-apps/cueporch-macos-signing/actions/runs/47295647530), [installation](https://github.com/scottconverse-apps/cueporch-macos-signing/actions/runs/47299405474) | Gatekeeper, clean installation and headless startup; not full behavior, Finder/quarantine or WebView coverage |
| Source acceptance | [Final proof run](https://github.com/forkcommons/CuePorch/actions/runs/47445142241) | 460 tests, 56 subtests, six skips, no failures; harness commit `cd95b70d`, product frozen at `76dd1576` |
| Ubuntu core journey and recovery | [Core proof](https://github.com/forkcommons/CuePorch/actions/runs/47437764801) | Private upload/playback, review, venue grant, station publication, finish CSV, withdrawal and portable hashes; saved PDF/PPTX decks restored with scene references and decoded frame |
| Attendee and consent | [Attendee proof](https://github.com/forkcommons/CuePorch/actions/runs/47433596191) | Independent peer, consent/watch CSV, GPC and withdrawal on the frozen product |
| Concurrency | [Bounded local fixture](https://github.com/forkcommons/CuePorch/actions/runs/47425276348) | 22 receivers across three programs, counts 20/1/1; a 21st destination denied for one program. Not sustained load or WAN capacity |

The final proof run includes test lifecycle/cleanup harness corrections, not product changes. Its six opt-in skips were FairPlay/Shaka, Keycloak, Ollama, SimpleSAMLphp, spoken-script WAV/TextFlowKit and configured WooCommerce. It is not evidence that those opt-in cases passed.

## The release bar

0.3.0 shipped on a **core-subset-plus-disclosure** bar. Historical R.05/R.06 ledger labels remain historical records; structural reconciliation is not proof of full parity, completeness or production readiness. Release publication and anonymous asset verification are complete. Documentation can describe shipped source behavior without promoting every source test to installed or field evidence.

## Carry-forward limits

- Installed desktop organization claim, sign-in, account-link, view-grant and withdrawal flows now have installed-harness coverage (`acceptance/installed_organization_flows.py`), but live customer tenants and packaged-release field runs remain unverified. Organization membership, links and grants are distinct from workspace accounts and roles.
- Recovery proof covers **saved** slides and saved scene references plus same-tab Live Studio scene and brand draft recovery (`acceptance/test_live_studio_recovery.py`); cross-tab, crash and other unsaved states remain unverified.
- Provider fixtures do not establish live customer accounts, OAuth approval, marketplace availability or interoperability. Manual recording import is not automatic provider archive ingestion.
- Mail delivery, weekly analytics and AI usage include source-only evidence. Relay acceptance is not mailbox delivery.
- Sparse variable-frame-rate stepping (presentation times 0.1, 36 and 70 seconds) and prior folder versions have source evidence; exact installed behavior and other engines/providers remain unverified.
- Review push covers live Web Push delivery with endpoint validation and SSRF hardening alongside controlled-HTTPS tests; live latency, capacity and real-device delivery evidence remain bounded. Navigation visibility does not prove an access grant.
- Retained HTTPS evidence was inherited, not rerun on the frozen product. Isolated guest networks and real TURN do not establish separate-WAN operation.
- No full Vimeo parity, sustained production scale, enterprise guarantee, commercial DRM certification or standalone mobile/TV/OTT application is claimed.
- Future or announced-only upstream features are not counted as currently available equivalents.

Before a production migration, rehearse on copies with the actual provider accounts, devices, audience, network and recovery plan. Keep originals, transfer exceptions and private backup records. [Historical accounting](../evidence/vimeo-comparison.md) · [Source workflow evidence](../evidence/ACCEPTANCE.md)
