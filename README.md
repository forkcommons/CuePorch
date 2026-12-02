# CuePorch by ForkCommons
Development version 0.3.0 · Windows, macOS and Linux

Project site source: [docs/index.html](docs/index.html). Plain static HTML and CSS with no build step. To preview it, run `python -m http.server -d docs` and open http://localhost:8000/. It is written to be served by GitHub Pages from `/docs` on the default branch.

CuePorch helps organizations and independent creators preserve, publish and control access to their video. TypeScript drives the operator, creator and screening interfaces. Python owns the institutional service, Vimeo importer, grants and publication queue. The Rust desktop launcher starts the bundled service and opens your browser. PeerTube provides public hosting. CivicCast is optional.

## Development status

Full Vimeo parity is in development. No 0.3.0 installers are released. The 0.2.0 package has been withdrawn; its tag and history are preserved. The installation notes below are historical 0.2.0 layout reference. No upgrade testing is required going forward.

## Historical Windows installation (0.2.0, withdrawn)
Historical 0.2.0 instructions, retained for reference only. Double-click the signed Setup EXE, check the publisher is Scott Converse, and follow the wizard. Keep the suggested video library folder for a new institution. Open CuePorch from the Start menu. Enter your institution name and select **Save setup**, then **Open operator console**. To publish online, enter the HTTPS address and publishing credentials of an existing PeerTube host. Local library and exhibition workflows can start before a host is connected. A Windows desktop installation includes Python and FFmpeg. To provision a local video host, start a Docker-compatible Linux container engine and select **Set up a local video host**. Public hosting requires institution-controlled domains and HTTPS.

## Historical 0.2.0 upgrade procedure
Stop the previous version and back up its complete private data directory and video host. In Windows Setup select the existing folder containing operator.json, institution.sqlite and collection. The application reuses the keys, routes, jobs, grants and media in that directory. Reconnect the same PeerTube destination when prompted. Keep the backup for rollback. Uninstall removes program files separately from the library.

## macOS and Linux
Install the native macOS package and open CuePorch in Applications, or install the Debian package and launch CuePorch from the applications menu. The Mac package uses an ad-hoc application signature and has no Apple notarization. The native launcher accepts --data PATH for a previous library and --headless for unattended runs. macOS defaults to ~/Library/Application Support/ForkCommons/CuePorch and Linux to $XDG_DATA_HOME/cueporch (normally ~/.local/share/cueporch).

## Use
In **Move from Vimeo**, preview the owner account, transfer privately, then load the library and publish eligible imports. Supply the actual account owner's token when migrating from Vimeo. Check retrieval quality, captions, visibility and missing files before replacing embeds. For a museum loan, submit a private master, select its screening derivative and issue a separate timed grant for each exhibitor. All human approval switches default to automatic. Use **Quit CuePorch** on the desktop page before updating or backing up. Keep the private library folder and credentials outside the program installation folder.

## Build
Install Python 3.13, Rust, Node.js with npm, the dependencies in `requirements.txt`, PyInstaller 6.17.0 and imageio-ffmpeg 0.6.0. For an offline Linux build, set `CUEPORCH_LINUX_FFMPEG_ARCHIVE` to the pinned upstream archive identified in NOTICES.md. Run `python packaging/build.py build` and then `python packaging/build.py package` on the target OS. Windows uses the Windows SDK resource compiler and Inno Setup 6. The product version comes from `native/Cargo.toml`. Run `python packaging/release_identity.py` after a version change to check the Cargo and npm manifests and lockfiles. The v0.1.0 tag preserves the prior runnable source.

For an authorized Windows release, build from a clean checkout and run `python packaging/build.py package --signing-script <path-to-azure-sign.py>` with Scott Converse’s established Azure signing helper. Inno signs the launcher, service, Setup and uninstaller. The package receipt records the build commit, exact artifact hash and verified signatures. Run `python packaging/package_receipt.py dist` before installed acceptance to verify the package against its receipt. Keep the signed Setup file and receipt together for release verification. The native GitHub Actions workflow creates development packages and retains its package and acceptance evidence for 30 days.

CuePorch is licensed under AGPL-3.0-or-later. The native installers include FFmpeg for offline use. Windows and macOS use imageio-ffmpeg 0.6.0. Linux x86_64 uses the pinned FFmpeg-Builds binary listed in NOTICES.md. See the [upstream source and build information](https://github.com/imageio/imageio-ffmpeg/tree/v0.6.0) and the [FFmpeg distribution project](https://github.com/imageio/imageio-ffmpeg/tree/v0.6.0/binaries). Other components retain their respective licenses.

## Documentation and package tests

The [user manual](USER-MANUAL.md) covers station imports, exhibitions, review settings and system architecture. The [operations guide](OPERATIONS.md) covers public deployments and recovery. The [acceptance record](evidence/ACCEPTANCE.md) identifies tested development revisions and the historical 0.2.0 package results. The next release requires fresh-install migration, playback and recovery on Windows, macOS and Linux. The [Vimeo feature comparison](evidence/vimeo-comparison.md) records remaining gaps.
