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
| `--emerald` | `#10b981` | SHA-256 & observed proof status |
| `--amber` | `#f59e0b` | Scope limits & warning badges |

## Typography

- **Display:** `TASA Orbiter` (`400–800`, self-hosted `docs/assets/fonts/tasa-orbiter-latin.woff2`), hero headline `clamp(1.95rem, 2.9vw, 2.44rem)`, tracking `-0.025em`.
- **Body / UI:** `Public Sans` (`400–700`, self-hosted `docs/assets/fonts/public-sans-latin.woff2`), `15px` base, `1.6` line-height, `65ch` max measure.
- **Monospace:** System monospace (`Cascadia Code`, `Consolas`) for timecodes, SHA-256 labels, CLI commands, and tabular numbers (`font-variant-numeric: tabular-nums`).

## Layout & Components

- **Desktop hero stage (`>= 1121px`):** `1344 / 756` aspect-ratio workspace frame (`max-width: 1440px`) pairing left-column pitch, `Download 0.4.0` + `Deploy Server` CTAs, and interactive `01–04` capability rail with a Frame.io-style video player (`docs/assets/plates/player-frame.png`), timeline scrubber, time-coded comments, and SHA-256 storage bar.
- **Responsive (`<= 1120px` & `<= 720px`):** Collapses cleanly to a stacked vertical flow with full-width player (`16 / 9`), 2-column then 1-column grids, and zero horizontal overflow.
- **Motion:** Subtle `150–160ms` state transitions, disabled under `@media (prefers-reduced-motion: reduce)`.
