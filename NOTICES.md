# Source and notices

**CuePorch by ForkCommons**

ForkCommons offers the CuePorch software in this directory under the GNU Affero General Public License, version 3 or later. The complete license is in LICENSE. The LPM media, captions, test data from third parties and linked documentation retain their respective rights. An operator should distribute software and demonstration media separately.

The deployment runs the upstream PeerTube 8.3.2 image by digest. PeerTube is developed by Framasoft and contributors under the GNU Affero General Public License. Its corresponding source and build instructions are available at https://github.com/Chocobozzz/PeerTube/tree/v8.3.2. PostgreSQL and Redis run as separate upstream images. The Python dependencies are installed from their named upstream packages. Retain their distributed notices when packaging dependencies. The Windows and macOS installers include the FFmpeg binary distributed with imageio-ffmpeg 0.6.0.

The Linux x86_64 installer includes the FFmpeg-Builds GPL binary `ffmpeg-n8.1.3-1018-g945159fc5b-linux64-gpl-8.1` and its upstream license, `FFMPEG-LICENSE.txt`. The build verifies the archive SHA-256 `3bd3f0fbc19de29dc1ab395ca8539cd4f202d6a95be6a7ff7a8e2ddb966f92da`. For an offline build, set `CUEPORCH_LINUX_FFMPEG_ARCHIVE` to a local copy of that .tar.xz archive. [Pinned archive and upstream build information](https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/tag/autobuild-2026-11-30-12-45) · [FFmpeg source revision](https://github.com/FFmpeg/FFmpeg/commit/945159fc5ba05803b630b64bfe62ace6d50b85ad)

CuePorch reads the public Vimeo API. The simulated source used in acceptance is a ForkCommons fixture. The optional CivicCast destination works with the station installation. No Vimeo branding or customer account data ships with CuePorch.

Review device notifications use the unmodified [http-ece 1.2.1 source release](https://pypi.org/project/http-ece/1.2.1/), [py-vapid 1.9.6 source release](https://pypi.org/project/py-vapid/1.9.6/), and [cryptography 50.0.2 source release](https://pypi.org/project/cryptography/50.0.2/). Py-vapid is available under the Mozilla Public License 2.0, http-ece under the MIT License, and cryptography under the Apache 2.0 and BSD licenses.

Registered live events use the unmodified browser build of [HLS.js 1.6.18](https://github.com/video-dev/hls.js/tree/v1.6.18), distributed under the Apache License 2.0. Its license is copied into the packaged static files.

Accessibility acceptance tests use the unmodified [@axe-core/playwright 4.14.1](https://www.npmjs.com/package/@axe-core/playwright/v/4.14.1) and [axe-core 4.14.1](https://www.npmjs.com/package/axe-core/v/4.14.1) test-only packages, distributed under the Mozilla Public License 2.0, https://mozilla.org/MPL/2.0/. They are installed with `npm ci --prefix ui`; the browser audit bundle stays in test tooling and is not shipped in CuePorch runtime assets.

Browser camera backgrounds use [MediaPipe selfie segmentation 0.1.1675465747](https://www.npmjs.com/package/@mediapipe/selfie_segmentation/v/0.1.1675465747). The build copies its local browser assets and Apache 2.0 license using `ui/build_vendor.mjs`; the license is retained with the packaged assets.

Live Studio slide rendering uses [pypdfium2 5.15.2](https://pypi.org/project/pypdfium2/5.15.2/), its upstream PDFium binary, and [Pillow 13.0.0](https://pypi.org/project/Pillow/13.0.0/). The packages distribute their original license files. PowerPoint import uses the operator's local LibreOffice Impress executable.
