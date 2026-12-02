# What it takes to finish CuePorch

**A completion report for Vimeo parity · 2026-12-02 · `main` = `bd9d9fc`**

This report answers one question: what stands between the current product and a defensible claim of Vimeo parity. It is based on the 177-row parity ledger, the code at `bd9d9fc`, and three read-only audits that examined every Partial, Open, Decision and Legacy row against that code.

---

## 1. Bottom line

**The feature work is much further along than the ledger suggests. The release work is much further behind.**

- 177 parity rows. **31 Evidence** (18%), **132 Partial** (75%), **4 Open**, **8 Decision**, **2 Legacy**.
- Of the 146 rows that are not yet Evidence, **about 80 need no product change**. They close with a test run, an installed artifact, or an analysis — evidence debt, not engineering. A further 15 or so need an external account or a decision; about 50 carry some product work.
- The four Open rows are all the same thing: **no release candidate exists.** R.03–R.06 cover a signed 0.3.0 installer, a three-platform installed matrix, per-row dispositions, and publication verification.
- The real product gaps are a short, identifiable list: **workspace creation, organization-wide membership, public SEO, a Roku client (or a decision), CDN byte reconciliation, branded event email with attendance, event/org analytics rollups, scene layouts, hosted ASR with recognizer biasing, visual AI, alternate audio in live/PeerTube, accessibility, and the Adobe/CRM/provider integrations that depend on commercial access.**
- The critical path is release engineering, not features: **release identity → installed matrix → dispositions → publish and verify.**

Planning estimate, stated with its assumptions: **60–90 engineer-weeks** of work to a defensible parity release, plus vendor approvals that run on other people's calendars. With three engineers in parallel that is roughly **5–7 months**; with one engineer, **18 months or more**. Eight Decision rows and several vendor-dependent rows are not engineering work at all: until they are scoped, "done" means a documented non-goal, not a shipped feature.

---

## 2. What "done" means

The ledger's definition, which this report adopts: a row is done when its stated case runs **on the final release artifact**, not on source code, a simulated provider, or a historical receipt.

A defensible release needs all five:

1. One clean candidate commit.
2. An artifact manifest tying each installer to that commit and to exact product and dependency versions.
3. Fresh installs on Windows, macOS and Linux, with Vimeo migration, playback and recovery.
4. A per-row disposition backed by an artifact receipt or an explicit, justified carry-forward.
5. Publication whose downloads, hashes and Windows Authenticode signature are independently verified.

Anything less is a source rehearsal. The ledger is explicit that source receipts do not replace installed evidence.

---

## 3. Scoreboard

| Status | Rows | Share | Meaning |
| --- | --- | --- | --- |
| Evidence | 31 | 18% | A passing candidate test or receipt covers the row |
| Partial | 132 | 75% | Code and some evidence exist; open work remains |
| Open | 4 | 2% | R.03–R.06, the release gates |
| Decision | 8 | 5% | Needs a product or commercial disposition |
| Legacy | 2 | 1% | Transition obligation that survives a retired workflow |

Remaining rows by section, with the auditors' size for each row (S ≤ 3 days, M 4–10 days, L > 10 days):

| Section | Rows | S | M | L | Character |
| --- | --- | --- | --- | --- | --- |
| 1 Transitions and baseline | 2 | 1 | 1 | 0 | One package run and one accessibility pass |
| 2 Navigation and shell | 9 | 8 | 1 | 0 | Eight package runs; one account-menu gap |
| 3 Library | 8 | 6 | 2 | 0 | Mostly package; export rows, purge action, Slack |
| 4 Upload, import, integrations | 14 | 4 | 7 | 3 | The heaviest section; vendor and import work |
| 5 Video workspace | 12 | 8 | 3 | 1 | Player and appearance proof; AI and audio gaps |
| 6 Reviews | 3 | 3 | 0 | 0 | Pure verification |
| 7 Record Studio and editor | 9 | 7 | 2 | 0 | Device, GPU and package proof; licensed stock |
| 8 Showcases and registration | 9 | 7 | 1 | 1 | Roku is the real gap; the rest is verification and CRM tenants |
| 9 Live events and webinars | 16 | 4 | 11 | 1 | The only section with substantial infra debt |
| 10 Analytics | 9 | 3 | 6 | 0 | Provider reconciliation and rollups |
| 11 Watch and community | 4 | 4 | 0 | 0 | One small player gap, then package |
| 12 Team administration | 9 | 1 | 7 | 1 | Workspace creation and org membership |
| 13 Account settings | 7 | 3 | 4 | 0 | Source-complete; package and policy breadth |
| 14 What's New | 2 | 2 | 0 | 0 | Package only |
| 15 Plan, scale, commercial | 11 | 0 | 7 | 4 | The vendor-dependent cluster |
| 16 Cross-cutting | 8 | 3 | 5 | 0 | Built; package and device evidence |
| 17 Reference limits | 3 | 1 | 2 | 0 | Proof discipline, not features |
| R Release acceptance | 6 | 0 | 2 | 4 | The critical path |
| T Transitions | 5 | 4 | 1 | 0 | Closure records and decisions |
| **Total** | **146** | **69** | **62** | **15** | |

Two facts matter more than the counts:

- **About 80 rows need no product change.** Their closing need is a test, an installed artifact or an analysis. That is why a release program, not a feature backlog, is the fastest route to "done".
- **The 15 L rows are not 15 projects.** Four are the release gates, four are vendor or commercial dependencies, and the rest are three or four genuine multi-week product efforts.

---

## 4. The critical path: release, not features

All four release gates are Open. None can be closed by writing features.

| Gate | Requires | What exists | What is missing |
| --- | --- | --- | --- |
| **R.03** | Traceable candidate commit, artifact manifest, aligned versions, fresh normal-user install of the signed Windows installer | `packaging/package_receipt.py` already records commit, tree, artifact SHA-256, Python/Node/Rust versions, FFmpeg hash and lockfile hashes. `packaging/build.py` builds all three platforms. | No signed 0.3.0 installer, no manifest, no install receipt. `NOTICES.md` says 0.2.0; `SHA256SUMS` lists only 0.2.0; five independent `0.3.0` literals in four files; no Windows version resource in `native/`. |
| **R.04** | Fresh macOS and Linux installs on intended systems, verifying paths, permissions, runtimes, migration, playback, recovery | `.github/workflows/native.yml` builds `.pkg` and `.deb`, installs them, and runs `acceptance/installed_package.py`. It is manual-dispatch only and retains artifacts for **one day**. | No final 0.3.0 run on real macOS or Linux. The macOS package is ad-hoc signed (`codesign --sign -`) and not notarized. This Windows machine cannot perform a fresh macOS install. |
| **R.05** | Every applicable row dispositioned against the artifact, plus integrated installed recovery, playback, role/privacy, integrity and approval checks | `installed_package.py` stamps each result with execution, platform, machine, launcher SHA-256, installer SHA-256, product version. | Results are keyed by workflow, not ledger row. There is no row-to-check manifest. `native.yml` runs only cutover by default. Vendor, device and load rows need carry-forward dispositions. |
| **R.06** | Publish installers and checksums, re-download every asset, compare hashes, independently verify the Windows signature | The evidence shape exists in `evidence/windows-signatures.json`, but only for 0.2.0. | No publication, download-verification or signing automation in the repo. Windows signing uses an external Azure workflow, outside this repository. Publication needs explicit authorization. |

**Consequences.** Until R.03 lands, every installed claim is unproven. Until R.04 lands, macOS and Linux parity is an assertion. Until R.05 lands, 132 rows remain Partial by definition. R.06 is the only gate that is mostly operational rather than engineering.

**Three defects that make the release path fragile, and should be fixed first:**

1. **No single version source.** `ui/package.json`, `native/Cargo.toml`, `packaging/build.py`, and `packaging/windows.iss` (twice) each hardcode `0.3.0`. A drift goes unnoticed until an artifact disagrees with its manifest.
2. **Windows signing is not in the build.** `packaging/windows.iss` has a dormant `#ifdef Signed` block pointing at a sign tool named `owner`; nothing in the repository defines it. The default Windows build is unsigned.
3. **Artifact retention is one day.** Even a successful `native.yml` run leaves nothing to audit the next day.

---

## 5. The genuine product gaps

About fifty rows carry some product work, but most of it is narrow — policy breadth, a missing field, one default. The substantive engineering collapses into the eleven programs below, with rows and rough effort.

| Program | Rows | What has to be built | Size |
| --- | --- | --- | --- |
| **Release identity and packaging** | R.03, R.04 | Single version source; Windows version resource; signing hook; manifest; full installed battery | 5–8 weeks |
| **Organization model** | 12.01, 12.03, 15.07 | Create-workspace flow; organization-wide membership, roles and policy above the workspace; org configuration for SSO/SCIM | 6–8 weeks |
| **Public discovery and shell** | 15.02, 02.08 | Sitemap, robots, canonical, Open Graph and JSON-LD; account-menu destinations (All videos, Staff Picks, categories, channels, legal) | 2–3 weeks |
| **Player and appearance completeness** | 05.10, 05.05, 05.17, 11.04, 02.07, 03.11, 04.14 | Account-level muted default; more share destinations; alternate audio to PeerTube/live; Follow on the player; unify the 2 MB/5 MB logo limit; purge-before-expiry in trash; Collections Slack topic | 3–4 weeks |
| **AI and captions** | 05.16, 05.19, 09.12, 03.08 | Bundle TextFlowKit and models (or document and test an operator prerequisite); custom caption vocabulary; hosted ASR option; recognizer-level biasing; visual/iterative AI; export translation batches | 6–9 weeks |
| **Live production** | 09.08, 09.11, 09.13, 09.02, 15.04 | Additional scene layouts; HTML and localized event email; attendance percentage; health fields (latency, speaker status); stream limits after the commercial decision; sustained contention evidence | 6–8 weeks |
| **Analytics** | 10.02, 10.04, 10.07, 10.08 | Metric definition reconciliation; provider-direct track reporting; CDN/provider byte reconciliation; event and organization rollups in Team Analytics | 4–6 weeks |
| **Import and integrations** | 04.05, 04.11, 04.03, 04.13 | Vimeo form and Series reconstruction plus full resource disposition; Instagram publishing; external age verification; native Shopify/WordPress panels | 6–8 weeks |
| **Accessibility** | 01.02 | WCAG/axe audit and fixes; keyboard and screen-reader matrix; override tests | 3–4 weeks |
| **Roku** | 08.03 | A channel app, or an explicit decision that feed compatibility is the bar | 6–8 weeks, or a decision |
| **Vendor-dependent** | 04.10, 04.12, 08.09, 09.17, 15.06 | Adobe host/marketplace approval; seven live CRM tenants and two provider-side deployments; five live providers and OTT provisioning; eCDN/commercial DRM | External approval dominates |

**Smallest real fixes, worth doing early because they are cheap and visible:** 02.07 (logo limit mismatch), 03.11 (purge action), 03.08 (export translation batches), 04.14 (Collections Slack topic), 05.10 (muted default), 11.04 (Follow on player). Together these are roughly two weeks and close six rows.

**The one packaging finding that can turn green tests into a failed install:** TextFlowKit, the local models and the speech runtimes are operator-supplied. `packaging/build.py` bundles FFmpeg and the live caption worker but none of those. AI, caption and translation rows (03.08, 05.16, 05.19, 09.12) can pass source CI and still fail on a clean machine.

---

## 6. The evidence campaigns

Eighty rows close without new code. They cluster into four campaigns, and doing them row by row would overstate the work by a factor of three or more.

| Campaign | Closes | Effort | Dependency |
| --- | --- | --- | --- |
| **A. Signed three-platform candidate + full installed battery** | About 40 S rows across sections 2, 3, 5, 6, 7, 8, 11, 13, 14, 16 | 3–4 weeks | R.03/R.04; signing credentials; runner access |
| **B. Provider tenants** (Drive, Dropbox, Box, Meet, Zoom, Webex, seven CRMs) | 04.08, 04.09, 04.12, 08.09, plus parts of 09.11 | 1–2 weeks engineering, 3–6 weeks calendar | Customer or trial tenancy per provider |
| **C. Device, GPU, TURN and load** | 07.01, 07.04, 07.06, 09.07, 09.09, 09.16, 15.04, 15.08, 15.09 | 4–6 weeks | Physical cameras/mics, GPU, remote network, load harness |
| **D. Reference media and hardware** | 03.12, 05.13, 15.02, 16.06 | 2–3 weeks | 4K/HDR reference clips, VR180/APMP headset, cast receivers |

A fifth, ongoing obligation sits underneath all of them: **the ledger's evidence anchor is internally inconsistent.** Its Candidate gate section still names `46582105642` at `86ccecf`, while its December 2 postscript records run `46898656485` at `bd9d9fc` (400 cases, 4 skips, 0 failures). Two tests are known flaky.

---

## 7. Decisions that are not engineering work

Eight rows are explicitly Decision rows. They are the difference between "parity" as a product claim and parity as a wish.

| Row | Decision needed | Recommendation |
| --- | --- | --- |
| **T.03** | Commerce: legacy storefront, purchases, subscriptions, rentals, VOD, revenue and pre-orders | Declare commerce out of scope for the parity release; document the retained seller-export boundary. Building it is a separate product. |
| **T.05** | Announced Vimeo features: offline viewing, vertical manage/review, profile likes, ticket hub | Record as a dated tracking list; do not promise availability. |
| **12.05** | Plan, trial, renewal, seats, payment method | Self-hosted equivalent: capacity and AI budgets instead of plans and bills. |
| **13.05** | Membership and purchase summaries | Follows from 12.05 and T.03; leave as "not applicable" with the export preserved. |
| **15.01** | Self-hosting and managed-offer policy translating Creator/Core/Professional/Enterprise | Publish a capability matrix, not prices. |
| **15.10** | Prices, upgrades, AI credits, encoder licenses, Experts/Referrals, SLA, HIPAA, residency, OTT | Define which are operator responsibilities and which are out of scope. |
| **16.04** | How an owner-managed install represents upgrades, badges and limits | Capability explanation, no upgrade prompts. |
| **17.03** | Scope boundary for OTT, mobile and TV apps | Exclude separate services; state it in the report. |

**Scope calls that behave like decisions even where the row is Partial:**

- **Roku (08.03):** build a client, or accept feed compatibility. The ledger's wording implies a client.
- **eCDN and commercial DRM (15.06):** vendor selection and spend, or an explicit enterprise non-goal.
- **Adobe hosts and marketplace (04.10):** partner approval is outside engineering's control.
- **Age verification (04.03):** third-party service or operator-supplied.
- **VR180/APMP (03.12):** whether reference headset hardware will be obtained.
- **TextFlowKit/models (05.16, 05.19, 09.12):** bundled or documented operator prerequisite. This changes what "installs cleanly" means.

---

## 8. The ledger needs correcting before it can govern a release

The audits found the ledger wrong in both directions. Publishing it as written would mislead a release decision.

**Rows that overstate remaining work** (code and tests already close the stated gap): 06.03, 06.06, 07.07, 09.05, 11.06, 11.07. The ledger appendix already names five of these; 06.03 now has a variable-frame-rate frame-stepping test, and 11.07's channel grants exist and are source-tested. Each should be re-examined for an Evidence promotion or a narrowed description.

**Correction to the section 8 audit:** it reported showcase duplication (08.01) as absent. The route and control do exist — `POST /api/showcases/<uid>` copies videos and settings under a "(copy)" title, and `templates/showcase_editor.html` renders "Make a copy". Row 08.01 therefore belongs with the evidence rows, not the product gaps.

**Rows resting on historical-only evidence** and flagged as such: 05.22, 09.03, 09.10, 09.14, 09.20, 11.01, 11.03. They are Evidence in name only until tied to a candidate.

**Known flaky or skipped tests** that cannot serve as row evidence without a clean rerun: `test_timeline_templates::test_inline_camera` (Playwright `play()` abort), `test_interpreter_replay_releases_automatically_while_host_is_offline` (audio-tone capture, failed once on PR 238 and passed on re-run), and `test_record_live_and_guest_voice`, which is skipped in CI without `CUEPORCH_TEST_PROMPTER_SPEECH`.

**Documentation drift** that would contradict a parity claim: `NOTICES.md` says 0.2.0; `SHA256SUMS` lists only 0.2.0; `evidence/ACCEPTANCE.md` cites PR 232 with 378 cases and an over-broad Dolby statement; `evidence/vimeo-comparison.md` uses present-tense gap language; `docs/index.html` omits parity-in-development and HDR. `OPERATIONS.md` names MediaMTX 1.21.1 while CI downloads 1.21.4.

---

## 9. The sequence

Batches in dependency order. Product work runs in parallel with the release spine, but must not delay it.

| Batch | Contents | Closes | Duration |
| --- | --- | --- | --- |
| **0. Decisions and documentation** | The eight Decision rows; scope calls; fix NOTICES/SHA256SUMS/ACCEPTANCE/comparison/index; correct the six stale rows | 8 Decision, 2 Legacy closure records, doc truth-up | 1–2 weeks |
| **1. Release identity** | Single version source; Windows version resource; signing hook; clean candidate; manifest; signed Windows installer | R.03 identity half | 2–3 weeks |
| **2. Installed matrix** | Full `native.yml` dispatch on Windows, macOS, Linux; full installed battery; retain artifacts; attach receipts | R.04 and ~40 S rows | 3–4 weeks |
| **3. Product programs** | Organization model, discovery, player completeness, AI/captions, live, analytics, import, accessibility, Roku decision | The product-gap rows | 20–30 weeks, parallelizable |
| **4. Dispositions** | Row-to-check manifest; per-row disposition with artifact receipt or carry-forward | R.05 | 2–3 weeks |
| **5. Publication** | Authorize, publish, re-download, verify hashes and Authenticode | R.06 | 1 week |

**Critical path:** 0 → 1 → 2 → 4 → 5, about **9–13 weeks** if the product programs run alongside. The calendar risk is external: signing credentials, runner access, provider tenancies and vendor approvals.

**Parallelism:** the release spine is small enough for one release engineer. The product programs need two to three engineers to hit the 5–7 month range.

---

## 10. Effort

| Work | Engineer-weeks |
| --- | --- |
| Release spine (batches 0–2, 4–5) | 9–14 |
| Product programs (batch 3, excluding vendor approvals) | 45–65 |
| Evidence campaigns A–D | 8–12 (partly overlapping the release spine) |
| **Total** | **60–90** |

Assumptions: one engineer-week is five focused days; estimates exclude waiting on vendor approvals, customer tenancies and signing credentials; they assume no new scope beyond the 177 rows.

**Calendar:**

| Team | Time to a defensible release |
| --- | --- |
| 3 engineers + release engineer | 5–7 months |
| 2 engineers | 8–10 months |
| 1 engineer | 18 months or more |

The single largest schedule risk is not any one feature. It is that **R.05 requires evidence the repository cannot generate** for vendor, device and load rows. Those need carry-forward dispositions, and the decisions in section 7 determine how many rows can be closed honestly rather than deferred.

---

## 11. Risks, in order

1. **Release gates are all Open and the default build is not release-grade.** Unsigned Windows, ad-hoc-signed macOS, no notarization, one-day artifact retention, no manifest. Every installed claim waits on this.
2. **Version and provenance drift.** Five `0.3.0` literals, `NOTICES.md` at 0.2.0, no 0.3.0 checksums, no Windows version resource. An auditor cannot tie a download to a commit from the repository alone.
3. **Evidence debt masquerading as feature debt.** About 80 rows need no product change. Planning them as development would triple the estimate and delay the release for no gain.
4. **Vendor and commercial dependencies.** eCDN, DRM, Adobe marketplace, five live providers, seven CRMs, OTT. These are calendar-bound and partly commercial; they need scope decisions, not sprints.
5. **Packaging exclusions.** TextFlowKit and models are not bundled, so AI/caption rows can pass source CI and fail a clean install.
6. **Ledger inaccuracies.** Six rows overstate work, seven rest on historical receipts, and the Candidate gate still names the pre-#238 run while the appendix records the newer one.
7. **Flaky tests.** Two known flakes and four CI skips undermine a clean candidate gate and make installed acceptance noisier than it needs to be.

---

## 12. Method and where the detail lives

- **Row-level detail, per section:** `reports/parity-audit-sections-1-5.md` (sections 1–5), `reports/parity-audit-sections-6-11.md` (6–11), `reports/parity-audit-sections-12-17-release.md` (12–17, T, R).
- **Ledger:** the 177-row checklist that governs this report is retained in the project workspace and is not published with the repository, because it restates requirements from a privately held specification. The report cites rows by their ledger IDs (for example 05.09 or R.03); the audits quote the acceptance text they assessed.
- **Method:** each audit read the row's acceptance text and the code at `bd9d9fc`, recorded whether the path is implemented, partial or absent with a file reference, classified what would close it, and assigned S/M/L. Disagreements between ledger and code were reported, not resolved.
- **Caveats:** sizes are the auditor's judgment of remaining work per row and overlap heavily across rows; they are not additive. The effort totals in section 10 are program estimates after de-duplication, not sums of the row sizes. Vendor-dependent rows are costed only after the scope decisions in section 7.
