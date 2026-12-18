# Design System

## Aesthetic Direction

- **World:** Category standard executed at the product-craft level of Vimeo, Wistia, and Frame.io (`seed:482be6616f045329`).
- **Surface mode:** Persuade (`docs/index.html`).
- **Tone:** High-contrast dark-slate control room / video-review workspace—sharp, direct, technically grounded, zero SaaS fluff.

## Color Tokens

| Token | Value | Role |
|---|---|---|
| `--bg` | `#0b0f17` | Page ground |
| `--bg-elevated` | `#111622` | Elevated bands and workspace shell |
| `--bg-panel` | `#131926` | Cards, panels, masthead bar |
| `--bg-card` | `#161d2d` | Interactive chips, code badges, buttons |
| `--bg-active` | `#141e33` | Active capability rail item |
| `--border` | `#1e293b` | Hairline dividers |
| `--border-strong` | `#2c3a52` | Elevated panel & button borders |
| `--text` | `#f8fafc` | Primary headings & ink |
| `--text-muted` | `#cbd5e1` | Body copy & secondary labels |
| `--text-dim` | `#94a3b8` | Metadata & captions |
| `--cobalt` | `#275fe9` | Primary CTA fill |
| `--cobalt-hover` | `#1d4ed8` | Primary CTA hover |
| `--focus` | `#7cb3ff` | Keyboard focus rings (`:focus-visible`) & doc kickers |
| `--emerald` | `#10b981` | SHA-256 & observed proof status |
| `--amber` | `#f59e0b` | Scope limits & warning badges |

## Typography

- **Display:** `TASA Orbiter` (`400–800`, self-hosted `docs/assets/fonts/tasa-orbiter-latin.woff2`), hero headline `clamp(1.95rem, 2.9vw, 2.44rem)`, tracking `-0.025em`.
- **Body / UI:** `Public Sans` (`400–700`, self-hosted `docs/assets/fonts/public-sans-latin.woff2`), `15px` base, `1.6` line-height, `65ch` max measure.
- **Monospace:** System monospace (`Cascadia Code`, `Consolas`) for timecodes, SHA-256 labels, CLI commands, and tabular numbers (`font-variant-numeric: tabular-nums`).
- **Font inventory:** `docs/assets/fonts/` holds the landing page fonts—**TASA Orbiter** and **Public Sans** (loaded by `site.css`, with `latin-ext` companions)—plus `dm-serif-text-latin-400-normal.woff2` and `source-sans-3-latin-{400,600,700}-normal.woff2` (and their OFL licenses). The latter are **not** loaded by the landing page; they are retained as production runtime assets for `timeline_text_raster.py` (fallback under `docs/assets/fonts/`) and copied to `static/fonts/` by `packaging/build.py`.

## Layout & Components

- **Desktop hero stage (`>= 1121px`):** `1344 / 756` aspect-ratio workspace frame (`max-width: 1440px`) pairing left-column pitch, `Download 0.6.0` + `Deploy Server` CTAs, and interactive `01–04` capability rail (`role="tablist"`, arrow/Home/End keyboard navigation) with a Frame.io-style video player (`docs/assets/plates/player-frame.png`), timeline scrubber, time-coded comments, and SHA-256 storage bar. Installer strip lists Windows x64, macOS arm64, Ubuntu amd64, GHCR container, and systemd.
- **0.6.0 release band (`#whats-new`):** `2 × 2` `.release-grid` with `.release-card-featured` cobalt tint, `.badge-new` labels, and four shipped 0.6.0 capabilities: LinkedIn Live archive publishing, consolidated social reporting, automatic Vimeo Event Series reconstruction (with v1 JSON fallback), and the published GHCR server container (`ghcr.io/forkcommons/cueporch:0.6.0`).
- **Migration & docs:** `#migrate` pairs the 4-step grid with a `.callout` explaining automatic Event Series discovery and JSON fallback; `#capabilities` is a 9-card index; `#docs` is a 4-card `.docs-grid` linking the two-track `USER-MANUAL.md` (Non-Technical & Technical), `docs/architecture.md` (Mermaid diagrams), `OPERATIONS.md`, and `docs/release-status.md`.
- **Install & server:** `#install` exposes signed `v0.6.0` packages (Windows x64, macOS arm64, Ubuntu amd64) plus `#server` split pairing the hardened server stack description with `docker pull ghcr.io/forkcommons/cueporch:0.6.0` / `deploy/compose.server.yml` commands.
- **Status:** `#status` three-panel grid—Observed 0.6.0 proof (emerald), Scope limits (amber), and Carry-forward (amber)—grounded in real shipped behavior and honest boundaries.
- **Responsive (`<= 1120px` & `<= 720px`):** Collapses cleanly to a stacked vertical flow with full-width player (`16 / 9`), 2-column then 1-column grids, `44px` minimum CTA targets, padded rail buttons, and zero horizontal overflow.
- **Motion:** Subtle `150–160ms` state transitions, disabled under `@media (prefers-reduced-motion: reduce)`.
