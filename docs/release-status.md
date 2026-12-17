# CuePorch 0.4.0 & 0.3.0 release evidence and limits

## CuePorch 0.4.0 (Production Server Hardening & Synthetic Pilot)

CuePorch `0.4.0` adds production server hardening, catalog scale caching, opt-in DRM key custody decoupling, Day-1 onboarding (`init_owner.py`, desktop session persistence & diagnostics, quickstart guides), and container/systemd server packaging (`deploy/Dockerfile`, `deploy/compose.server.yml`, `deploy/cueporch.service`):

- **Trusted reverse-proxy rate limiting (`network_runtime.py`):** Honors `X-Forwarded-For` only from configured/loopback trusted proxies across all 7 rate-limit sites while keeping `secure_site()` and `observed_region()` bound to the real TCP peer.
- **SQLite & HTTP concurrency:** Enables `WAL` mode, `foreign_keys=ON`, `busy_timeout=30000`, read-only `tx(write=False)` on pure-SELECT routes, `PRAGMA user_version` schema tracking, mtime/size-guarded `manifest.json` caching, and configurable Waitress threads (`CUEPORCH_HTTP_THREADS`).
- **Operational readiness:** Adds SMTP `STARTTLS` (port 587) with sanitized error logging, `/healthz` and `/ready` probes, native `service.log` rotation (> 10 MiB), and `SECURITY.md`.
- **Verification boundary:** Verified on the full `Acceptance CI` suite and a synthetic full-stack station pilot (`acceptance/test_synthetic_station_pilot.py`) using synthetic media and local protocol fixtures. Live third-party vendor tenants and multi-WAN deployments remain outside automated fixture claims.

---

## CuePorch 0.3.0 (Historical Release Evidence)

**Current release, published December 5, 2026.** This page separates package availability, retained runtime evidence and work that remains unverified. It does not assign full-equivalence credit to a feature ledger.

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

- Installed desktop organization claim, sign-in, account-link, view-grant and withdrawal flows remain unverified. Organization membership, links and grants are distinct from workspace accounts and roles.
- Recovery proof covers **saved** slides and saved scene references. Unsaved same-tab Live Studio scenes and brand recovery remain unverified.
- Provider fixtures do not establish live customer accounts, OAuth approval, marketplace availability or interoperability. Manual recording import is not automatic provider archive ingestion.
- Mail delivery, weekly analytics and AI usage include source-only evidence. Relay acceptance is not mailbox delivery.
- Sparse variable-frame-rate stepping (presentation times 0.1, 36 and 70 seconds) and prior folder versions have source evidence; exact installed behavior and other engines/providers remain unverified.
- Review push evidence used controlled HTTPS and simulated push. Live latency and capacity evidence is bounded. Navigation visibility does not prove an access grant.
- Retained HTTPS evidence was inherited, not rerun on the frozen product. Isolated guest networks and real TURN do not establish separate-WAN operation.
- No full Vimeo parity, sustained production scale, enterprise guarantee, commercial DRM certification or standalone mobile/TV/OTT application is claimed.
- Future or announced-only upstream features are not counted as currently available equivalents.

Before a production migration, rehearse on copies with the actual provider accounts, devices, audience, network and recovery plan. Keep originals, transfer exceptions and private backup records. [Historical accounting](../evidence/vimeo-comparison.md) · [Source workflow evidence](../evidence/ACCEPTANCE.md)
