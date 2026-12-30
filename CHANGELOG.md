# Changelog

All notable changes to CuePorch are documented here.

## [Unreleased]

### Added
- Added ForkCommons Agent-Ready Standard v1.0 Level 2 support on `main` (`agent_readiness_level: 1` on published `v1.0.0`, `unreleased_main_level: 2` on `main`):
  - `GET /health` alias alongside `/healthz` and `/ready`.
  - `GET /robots.txt` now emits `Content-Signal` (`search=yes, ai-input=yes, ai-train=no` by default, controlled via fail-closed `CUEPORCH_PUBLIC_AGENTS_ENABLED` and `CUEPORCH_AI_TRAINING_ALLOWED`) with `Allow: /api/public/` ahead of `Disallow: /api/`, `/operator`, `/desktop`, `/team`, and `/scim/`.
  - `GET /llms.txt` and static `docs/llms.txt` summarizing public endpoints and human-only gates.
  - `GET /api/public/openapi.json` serving a strict public-only OpenAPI 3.1 schema (zero operator, desktop, team, or library mutation routes).
  - `GET /api/public/catalog` serving publicly listed works with per-IP sliding-window rate limiting (`429` + `Retry-After`).
  - `install-manifest.json`, `.github/workflows/agent-manifest.yml` (SHA-pinned `forkcommons/.github` verification), and `acceptance/test_agent_ready_surface.py`.
  - Updated `README.md`, `USER-MANUAL.md` (with non-technical, technical, and Mermaid architecture sections), and `docs/index.html`.

## [1.0.0] - 2026-12-22

- Published signed Windows x64 installer, notarized macOS arm64 package, Linux amd64 `.deb`, and GHCR multi-arch container image (`ghcr.io/forkcommons/cueporch:1.0.0`). See [release notes](https://github.com/forkcommons/CuePorch/releases/tag/v1.0.0) and [docs/release-status.md](docs/release-status.md).
