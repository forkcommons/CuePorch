# CuePorch by ForkCommons

**0.5.0 released · December 18, 2026 · Windows x64, macOS Apple Silicon, Linux amd64, and Docker/systemd server**

CuePorch helps organizations and independent creators preserve, publish and control access to video. Keep a private library, move accessible work from Vimeo, review cuts, record and edit in the browser, run live events, and grant a venue a timed screening. Publish eligible viewing copies through a PeerTube host you control.

[Download 0.5.0](https://github.com/forkcommons/CuePorch/releases/tag/v0.5.0) · [Desktop quickstart](docs/quickstart-desktop.md) · [Server quickstart](docs/quickstart-server.md) · [User manual](USER-MANUAL.md) · [Operations](OPERATIONS.md) · [Architecture](docs/architecture.md) · [Release evidence and limits](docs/release-status.md)

## Install and get your first video playing

Download the package for your platform from the [0.5.0 release](https://github.com/forkcommons/CuePorch/releases/tag/v0.5.0) and verify it against the release `SHA256SUMS.txt`.

| Platform | Package | Release verification |
| --- | --- | --- |
| Windows x64 | `CuePorch-0.5.0-Windows-x64-Setup.exe` | Authenticode signed by Scott Converse and timestamped |
| macOS arm64 | `CuePorch-0.5.0-macOS-arm64.pkg` | Signed, notarized and stapled |
| Linux amd64 | `cueporch_0.5.0_amd64.deb` | SHA-256 verified; Ubuntu installation evidence |
| Server stack | `deploy/compose.server.yml` / `deploy/cueporch.service` | Docker + Caddy + PeerTube + systemd (`--host`, `/healthz`, `/ready`) |

On Windows, check the downloaded hash with `Get-FileHash .\CuePorch-0.5.0-Windows-x64-Setup.exe -Algorithm SHA256` and the publisher with `Get-AuthenticodeSignature .\CuePorch-0.5.0-Windows-x64-Setup.exe`. Require `Valid` and Scott Converse. On macOS use `shasum -a 256` and `pkgutil --check-signature`; on Linux use `sha256sum`. Compare the entire digest with the release checksum file before installing. Do not bypass an unexpected signature or hash failure.

1. Run Windows Setup, install the macOS package, or install the Debian package with `sudo apt install ./cueporch_0.5.0_amd64.deb`.
2. Open CuePorch from the Start menu, Applications or your Linux applications menu. The native launcher starts a local service and opens your **system browser**.
3. Enter your institution name, choose **Save setup**, then **Open operator console**.
4. Start with a short private upload. Check the viewing copy and captions in the Library before sharing or publishing. Check the original-file retention setting first: direct uploads can opt out of retaining the original.
5. For online publication, connect an existing PeerTube host with its HTTPS address and publishing credentials. Local library and exhibition work can begin without it. Provisioning a local video host needs a Docker-compatible Linux container engine.

The desktop service is loopback-only. It is not a public institutional server. For a public site, follow the [HTTPS deployment and first Owner procedure](OPERATIONS.md#create-the-first-workspace-owner), not a proxy of `/desktop`.

## Choose your workflow

- **Creator:** upload privately, organize folders, adjust Watch and Embed appearance, edit subtitles, record a take or render a timeline.
- **Reviewer:** open the exact review link and comment on its cut. Comment, edit, management and viewing grants are separate.
- **Venue:** obtain its own origin-bound, time-limited screening grant. Withdrawing one venue grant does not withdraw another.
- **Station:** import CivicCast packages, publish eligible work, or prepare a live occurrence with the intended audience.
- **Team Owner:** invite accounts and set roles, capacity and optional approvals. All 19 human approval switches start off, so the default is automatic.
- **Viewer:** open an eligible Watch page or register for an event. Public Watch identities are separate from workspace and organization accounts.

Organization enrollment and account linking grant nothing by themselves. A separate, explicit organization-derived grant can allow one linked account to view one private video, without edit, comment, download or role changes. See the [manual](USER-MANUAL.md#new-user-guide).

## What this release establishes

CuePorch 0.5.0 is the everyday Vimeo parity and discovery release. It adds the player Share dialog with click-to-share intents, PeerTube alternate-audio warning and auxiliary-video fallback (with a narrow live check against pinned PeerTube v8.3.2), public SEO metadata and Watch navigation completion, per-resource Vimeo migration dispositions, account/video lead-capture forms, operator-inventory Event Series hardening, and a WCAG 2.2 AA `@axe-core/playwright` accessibility pass. Acceptance CI skips documentation-only changes via `paths-ignore`.

The release bar remains a **verified core subset with disclosure**, not full Vimeo parity. Validation uses synthetic media and local protocol fixtures plus the narrow PeerTube v8.3.2 alternate-audio check; it is not a full live station pilot or live external Vimeo account test. LinkedIn Live archive publishing and social reporting and automatic Vimeo Series reconstruction are deferred to 0.6.0. Optional local AI and commercial DRM require separate operator setup. [Full evidence and limits](docs/release-status.md)

## How it fits together

TypeScript runs the browser interfaces and Studio composition. Python/Flask/Waitress runs the library, local media preparation, access checks, live/event services, jobs and integrations. SQLite and private media storage retain workspace state. Rust starts the bundled desktop service and opens the browser. FFmpeg prepares local viewing copies and recordings; PeerTube is a separate hosting and transcoding destination. CivicCast is optional. Local AI needs configured local runtimes and models, not a cloud account or a promise that every model is bundled.

[Architecture and data flows](docs/architecture.md) · [Player API compatibility](docs/player-api-compatibility.md)

## Build and test from source

Install Python 3.13, Rust, Node.js 22 with npm, the dependencies in `requirements.txt`, PyInstaller 6.17.0 and imageio-ffmpeg 0.6.0. Run `npm ci --prefix ui` and `npm run build --prefix ui`. Then run `python packaging/build.py build` and `python packaging/build.py package` on the target OS. Windows needs the Windows SDK resource compiler and Inno Setup 6. For offline Linux builds, set `CUEPORCH_LINUX_FFMPEG_ARCHIVE` to the pinned archive in [NOTICES.md](NOTICES.md).

The product version comes from `native/Cargo.toml`; `python packaging/release_identity.py` checks Cargo and npm manifests and lockfiles. The [acceptance workflow](.github/workflows/acceptance.yml) specifies system dependencies, Playwright, TextFlowKit and MediaMTX fixtures. Run the tests for changed files after each fix, then `python -m pytest acceptance -q` once at the end. Optional provider tests need their configured fixtures.

For an authorized Windows release, build from a clean checkout and use `python packaging/build.py package --signing-script <path-to-azure-sign.py>` with the established Azure signing helper. Verify the package receipt with `python packaging/package_receipt.py dist`. Release signing, evidence, publication and source merges are separate decisions.

## Recovery, history and license

Use **Quit CuePorch** before updates or offline backups. Preserve the complete private data directory, credentials and separate video-host data. A portable export is not a full disaster-recovery backup. Defaults are `%LOCALAPPDATA%\ForkCommons\CuePorch\Data` on Windows, `~/Library/Application Support/ForkCommons/CuePorch` on macOS, and `$XDG_DATA_HOME/cueporch` (normally `~/.local/share/cueporch`) on Linux. The native launcher accepts `--data PATH` and `--headless`. [Backup and restore](OPERATIONS.md#recover-and-exit)

The withdrawn 0.2.0 release, its checksums and earlier 0.3.0/0.2.0 acceptance reports are historical provenance, not current downloads or an automated upgrade guarantee. [Historical comparison](evidence/vimeo-comparison.md) · [Acceptance record](evidence/ACCEPTANCE.md) · [Security policy](SECURITY.md)

CuePorch is AGPL-3.0-or-later. Native packages include FFmpeg; third-party components retain their licenses. See [LICENSE](LICENSE) and [NOTICES.md](NOTICES.md).

The [project site](docs/index.html) is static HTML/CSS with bundled fonts and no build step. Preview with `python -m http.server -d docs` at `http://localhost:8000/`. GitHub Pages serves `/docs` from the default branch.
