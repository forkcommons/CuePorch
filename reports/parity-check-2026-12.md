# Parity reconciliation — December 18, 2026 (0.5.0)

**Baseline:** `main` at `119af40` (0.4.0 released December 17, 2026; baseline `32c41bd`).

**Final 0.5.0 result (December 18, 2026):** CuePorch 0.5.0 is published at tag [`v0.5.0`](https://github.com/forkcommons/CuePorch/releases/tag/v0.5.0), commit `067efbc9262e5f592084d23b7a145006a0cd64e6` (tree `f43fa2faaa9ed5443dddea277d4af10c10f64df1`). The scoped items below landed in PRs `#338` (docs CI guard), `#340` (M1 player/library/workspace), `#341` (M2 SEO/Watch shell), `#342`/`#343`/`#344` (M3 migration dispositions, forms/events, operator-inventory Series boundary), `#345` (M4 accessibility), and `#346` (release preparation, narrow live PeerTube v8.3.2 alternate-audio check). The narrow live check verified both the `alternate_audio_unsupported` warning path and the optional separate-private-video `alternate_audio_auxiliary_video` path; it is not a full live station pilot. **Remaining 0.6.0 carry-forward:** LinkedIn Live archive publishing/social reporting and automatic Vimeo Series reconstruction from the Vimeo API. Exact package identity, signing links, hashes, CI runs, and verification limits are in [docs/release-status.md](../docs/release-status.md).

The December 2 parity audit reports (`reports/parity-audit-*.md`) were produced against `bd9d9fc`. The Dec 2–4 parity PR wave (`#280`–`#322`) and the 0.4.0 release (`#327`–`#330`) already landed much of the planned 0.5.0 scope. This report records the delta between the audit and current `main` so the 0.5.0 work verifies shipped behavior with regression tests rather than rebuilding it.

## Already landed on `main` — verify and close

| Row | Feature | Evidence on `main` |
| --- | --- | --- |
| `05.10` | Viewer muted/autoplay preferences | `audience_accounts.py` (`/api/viewer/preferences`), `templates/viewer_account.html`, `ui/viewer_account.ts`, `library_privacy.py` (`autoplay`/`muted`), `templates/library_watch.html`, `acceptance/test_watch_block_relationships.py` |
| `11.04` | Follow creator on player | `library_privacy.py` (`allow_follow`), `templates/save_video.html`, `templates/follow_creator.html`, `ui/follow_creator.ts` |
| `03.11` | Trash permanent purge before expiry | `library_trash.py` (`DELETE /api/library/recently-deleted/<deletion>`), `static/ui/library_console.js`, `acceptance/test_trash_purge.py`, `acceptance/installed_trash.py` |
| `02.07` | Unified 5 MB workspace logo limit | `team_branding.LOGO_BYTES`, `desktop_service.py`, `templates/desktop.html` |
| `03.08` | Translation batch export/restore | `subtitle_translation_batches.py`, `export_institution.py`, `acceptance/test_portable_translation_history.py` |
| `04.14` | Collections Slack topic | `folder_slack.py`, `static/ui/folder_slack.js`, `acceptance/test_folder_slack_collection.py` |

## Partial on `main` — remaining 0.5.0 build

- **`05.05` Share destinations:** eight publish destinations (YouTube, LinkedIn, Facebook, Instagram, X, TikTok, Shopify, Tumblr) and `test_instagram_publication.py` are on `main`. 0.5.0 adds the player Share dialog and social intent links (Bluesky, Threads, Pinterest, Reddit, WhatsApp, SMS, email, copy, embed); LinkedIn Live archive publishing and social reporting move to 0.6.0.
- **`05.17` Alternate audio pass-through:** direct file links (`library_file_links.py`, PR `#292`, `test_file_link_audio.py`) and live HLS switching (`event_audio.py`, `ui/event_audio_tracks.ts`) exist. PeerTube publication still drops alternate audio with an explicit warning (`peertube_destination.py:286-291`); 0.5.0 adds a PeerTube v8.3.2 capability check and either true multi-audio publication or a structured warning plus optional auxiliary upload, and carries alternate audio into live/replay.
- **`15.02` Public SEO:** robots/sitemap, canonical URLs, `og:*` tags and `WebPage`/`VideoObject` JSON-LD landed in `cdcbc4d` (`public_search_metadata.py`, `library_discovery.py`, `acceptance/test_public_search_metadata.py`). 0.5.0 adds `og:video` and Twitter cards, creator/channel metadata, sitemap coverage for creator/channel and Event Series pages, and `noindex` checks.
- **`02.08` Watch shell:** team navigation is complete in `templates/team_navigation.html`; 0.5.0 adds Staff Picks, Categories, Channels, and policy links to the public `templates/viewer_watch_nav.html`.
- **`04.05` Vimeo migration:** event registration forms (`#281`), account inventory (`#282`), private group recreation (`#288`), group dispositions (`#299`), operator-inventory Event Series (`vimeo_event_series.py`), showcase import, and reconciliation CSVs exist. 0.5.0 adds per-resource dispositions for every cutover resource class, account-wide/video form definitions and remaining event settings, and hardens the operator-inventory Series flow while documenting its boundary.
- **`01.02` Accessibility:** custom checks exist (`acceptance/installed_accessibility.py`, `acceptance/test_viewer_playback_accessibility.py`). 0.5.0 adds `@axe-core/playwright` WCAG 2.2 AA scans across operator, creator/review, library/watch, and embed surfaces, plus keyboard/screen-reader and override-safety tests.

## Decisions locked for 0.5.0

1. Player Share dialog + social intents in 0.5.0; LinkedIn Live archive/social reporting deferred to 0.6.0.
2. PeerTube multi-audio spike against pinned v8.3.2; true multi-audio if supported, structured capability warning + optional auxiliary upload otherwise.
3. Series reconstruction remains operator-inventory driven in 0.5.0; automatic Vimeo API reconstruction revisited in 0.6.0.
4. `@axe-core/playwright`, WCAG 2.2 AA, four surfaces plus manual keyboard/screen-reader matrix.
5. `paths-ignore` docs guard in `.github/workflows/acceptance.yml` (verified `main` has no branch protection or required checks).
6. Same release artifact set as 0.4.0 plus one narrow live PeerTube v8.3.2 multi-audio check; no full live station pilot this cycle.
