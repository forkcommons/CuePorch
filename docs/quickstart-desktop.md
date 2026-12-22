# CuePorch Desktop Quickstart

Get CuePorch 1.0.0 running locally on Windows, macOS, or Linux in five minutes.

1. **Install and launch** CuePorch from the Start menu, Applications, or your Linux app menu. Your default browser opens to `http://127.0.0.1:19001/desktop`.
2. **Name your workspace** and optionally pick an accent color and logo, then click **Save setup**.
3. **Open operator console** (`/operator`) to upload a private test clip, inspect the generated viewing copy, and test captions.
4. **Optional online publishing:** Connect an existing PeerTube host (`https://video.example.org`) in setup, or enable a local Docker-backed host if Docker Desktop / Docker Engine is running.
5. **Diagnostics & backup:** Use **Download diagnostics** on `/desktop` for a sanitized status bundle (`service.log` + SQLite health), and `CuePorch --export-archive <new-directory>` (with optional `--data PATH` or `--headless`) for portable backups.

See the two-track [User Manual](../USER-MANUAL.md) for the non-technical operator guide, Vimeo migration, Live Studio, review links, and screening grants, or the technical guide for CLI flags and self-hosting. For a hosted server alternative, pull `ghcr.io/forkcommons/cueporch:1.0.0` using the [Server Quickstart](quickstart-server.md).
