"""ForkCommons Agent-Ready Standard v1.0 discovery & public catalog helpers for CuePorch."""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import deque

from flask import Response, jsonify, make_response, request, url_for

import network_runtime
from library_privacy import unrestricted_for_search

LOGGER = logging.getLogger("cueporch.agent_ready")

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})
DEFAULT_CATALOG_RATE_LIMIT = 60
WINDOW_SECONDS = 60.0
MAX_RATE_KEYS = 4096


def env_flag(name: str, *, default: bool) -> bool:
    """Parse boolean env var; unrecognized values warn and fail closed to False."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    norm = raw.strip().lower()
    if norm in _TRUTHY:
        return True
    if norm in _FALSY:
        return False
    LOGGER.warning("Unrecognized boolean value %r for %s; failing closed to False.", raw, name)
    return False


def public_agents_enabled() -> bool:
    return env_flag("CUEPORCH_PUBLIC_AGENTS_ENABLED", default=True)


def ai_training_allowed() -> bool:
    return env_flag("CUEPORCH_AI_TRAINING_ALLOWED", default=False)


def content_signal_value() -> str:
    pub = public_agents_enabled()
    train = ai_training_allowed()
    return (
        f"search={'yes' if pub else 'no'}, "
        f"ai-input={'yes' if pub else 'no'}, "
        f"ai-train={'yes' if train else 'no'}"
    )


def render_robots_txt(sitemap_url: str | None = None, *, public_origin: bool = True) -> str:
    """Render /robots.txt emitting Content-Signal with Allow rules before Disallow."""
    pub = public_agents_enabled() and public_origin
    lines = [
        "# CuePorch — ForkCommons Agent-Ready Standard v1.0",
        "User-agent: *",
        f"Content-Signal: {content_signal_value()}",
    ]
    if not pub:
        lines.append("Disallow: /")
    else:
        lines.extend(
            [
                "Allow: /api/public/",
                "Allow: /health",
                "Allow: /healthz",
                "Allow: /llms.txt",
                "Disallow: /api/",
                "Disallow: /operator",
                "Disallow: /desktop",
                "Disallow: /team",
                "Disallow: /scim/",
            ]
        )
        if sitemap_url:
            lines.append(f"Sitemap: {sitemap_url}")
    return "\n".join(lines) + "\n"


def render_llms_txt(institution: str, version: str) -> str:
    """Render plain Markdown /llms.txt describing CuePorch's public read-only surface."""
    return "\n".join(
        [
            f"# CuePorch ({institution})",
            "",
            "> Self-hosted institutional video library, review, exhibition, and publishing platform by ForkCommons.",
            "",
            f"Version: {version}",
            "Standard: ForkCommons Agent-Ready Standard v1.0",
            "",
            "## Public Read-Only & Discovery",
            "- `/health` — JSON health check (`{ok, service, version}`).",
            "- `/healthz` — JSON health check alias.",
            "- `/ready` — JSON readiness check (SQLite, manifest, local model workers).",
            "- `/robots.txt` — crawler policy with `Content-Signal` (`ai-train=no` by default).",
            "- `/api/public/openapi.json` — public-only OpenAPI 3.1 schema (no operator, team, desktop, or library mutation routes).",
            "- `/api/public/catalog` — read-only JSON catalog of publicly listed works, meetings, and channels (rate-limited with `Retry-After`).",
            "- `/api/public/oembed` — oEmbed discovery for eligible public videos.",
            "- `/showcases/tv/roku/{uid}.json` — public Roku JSON feed for an eligible showcase.",
            "",
            "## Limits & Help",
            "- Public catalog rate limit defaults to 60 requests/minute per client IP (`CUEPORCH_PUBLIC_RATE_LIMIT_PER_MINUTE`, range 1–600).",
            "- Set `CUEPORCH_PUBLIC_AGENTS_ENABLED=false` to disable `/api/public/catalog` (`403`) and emit `Disallow: /` in `/robots.txt`.",
            "- Set `CUEPORCH_AI_TRAINING_ALLOWED=true` only if you want `ai-train=yes` in `Content-Signal`.",
            "",
            "## Human-Only & Private Areas",
            "- Operator console (`/operator`), desktop shell (`/desktop`), team management (`/team`, `/api/team/*`, `/scim/v2/*`), and library/migration APIs require authenticated human/operator credentials.",
            "- Publication and access-policy changes remain human-controlled.",
            "",
        ]
    ) + "\n"


def build_public_openapi(version: str) -> dict:
    """Return a strict public-only OpenAPI 3.1 document with zero private routes."""
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "CuePorch Public API",
            "version": version,
            "description": "Unauthenticated read-only discovery and public video catalog endpoints for CuePorch.",
        },
        "paths": {
            "/health": {
                "get": {
                    "summary": "Service health check",
                    "responses": {"200": {"description": "Service is running."}},
                }
            },
            "/healthz": {
                "get": {
                    "summary": "Service health check alias",
                    "responses": {"200": {"description": "Service is running."}},
                }
            },
            "/ready": {
                "get": {
                    "summary": "Service readiness check",
                    "responses": {
                        "200": {"description": "Database and manifest are ready."},
                        "503": {"description": "Service is not ready."},
                    },
                }
            },
            "/api/public/catalog": {
                "get": {
                    "summary": "List publicly browsable works",
                    "responses": {
                        "200": {"description": "JSON list of publicly listed works."},
                        "403": {"description": "Public agent access is disabled."},
                        "429": {"description": "Rate limit exceeded (includes Retry-After)."},
                    },
                }
            },
            "/api/public/oembed": {
                "get": {
                    "summary": "oEmbed metadata for eligible public watch URLs",
                    "parameters": [
                        {"name": "url", "in": "query", "required": True, "schema": {"type": "string"}},
                        {"name": "format", "in": "query", "required": False, "schema": {"type": "string"}},
                    ],
                    "responses": {
                        "200": {"description": "oEmbed JSON metadata."},
                        "404": {"description": "Eligible public video not found."},
                    },
                }
            },
            "/showcases/tv/roku/{uid}.json": {
                "get": {
                    "summary": "Public Roku JSON feed for an eligible showcase",
                    "parameters": [
                        {"name": "uid", "in": "path", "required": True, "schema": {"type": "string"}},
                    ],
                    "responses": {
                        "200": {"description": "Showcase feed JSON."},
                        "404": {"description": "Showcase feed not found."},
                    },
                }
            },
        },
    }


class _SlidingRateLimiter:
    def __init__(self, limit_per_minute: int = DEFAULT_CATALOG_RATE_LIMIT) -> None:
        self._limit = max(1, limit_per_minute)
        self._lock = threading.Lock()
        self._windows: dict[str, deque[float]] = {}

    def check(self, key: str, *, now: float | None = None) -> int | None:
        ts = time.monotonic() if now is None else now
        cutoff = ts - WINDOW_SECONDS
        with self._lock:
            stale = [k for k, dq in self._windows.items() if not dq or dq[-1] <= cutoff]
            for k in stale:
                del self._windows[k]
            dq = self._windows.get(key)
            if dq is None:
                while len(self._windows) >= MAX_RATE_KEYS:
                    oldest_key = min(self._windows, key=lambda k: self._windows[k][-1] if self._windows[k] else float("-inf"))
                    del self._windows[oldest_key]
                dq = deque()
                self._windows[key] = dq
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= self._limit:
                return max(1, int(dq[0] + WINDOW_SECONDS - ts + 0.999))
            dq.append(ts)
            return None


def _catalog_rate_limit() -> int:
    raw = os.environ.get("CUEPORCH_PUBLIC_RATE_LIMIT_PER_MINUTE", "").strip()
    if not raw:
        return DEFAULT_CATALOG_RATE_LIMIT
    try:
        value = int(raw)
        if 1 <= value <= 600:
            return value
    except ValueError:
        pass
    LOGGER.warning(
        "Invalid CUEPORCH_PUBLIC_RATE_LIMIT_PER_MINUTE=%r; using default %d.",
        raw,
        DEFAULT_CATALOG_RATE_LIMIT,
    )
    return DEFAULT_CATALOG_RATE_LIMIT


def register(app, tx, public_listing, institution: str, team_origin: str) -> None:
    """Register Level 0-2 Agent-Ready discovery and public catalog routes."""
    limiter = _SlidingRateLimiter(_catalog_rate_limit())

    @app.get("/health")
    def health_alias():
        return (
            jsonify(ok=True, service="cueporch", version=network_runtime.app_version()),
            200,
        )

    @app.get("/llms.txt")
    def llms_txt():
        return Response(
            render_llms_txt(institution, network_runtime.app_version()),
            mimetype="text/plain; charset=utf-8",
        )

    @app.get("/api/public/openapi.json")
    def public_openapi():
        return jsonify(build_public_openapi(network_runtime.app_version()))

    @app.get("/api/public/catalog")
    def public_catalog():
        if not public_agents_enabled():
            return (
                jsonify(error="public_agents_disabled", message="Public agent access is disabled by operator policy."),
                403,
            )
        client_key = network_runtime.client_ip(request) or request.remote_addr or "local"
        retry_after = limiter.check(client_key)
        if retry_after is not None:
            return (
                jsonify(error="rate_limited", message="Too many requests to public catalog."),
                429,
                {"Retry-After": str(retry_after)},
            )
        items = []
        with tx(write=False) as con:
            entries = public_listing(con)
            for (kind, slug), entry in sorted(entries.items()):
                if kind not in ("work", "meeting", "channel") or not unrestricted_for_search(con, slug):
                    continue
                items.append(
                    {
                        "kind": kind,
                        "slug": slug,
                        "title": entry.get("title", ""),
                        "description": entry.get("description", ""),
                        "categories": entry.get("categories", []),
                        "tags": entry.get("tags", []),
                        "duration_seconds": entry.get("duration_seconds"),
                        "added": entry.get("added", ""),
                        "watch_path": url_for("watch", kind=kind, slug=slug),
                    }
                )
        return jsonify(
            {
                "institution": institution,
                "version": network_runtime.app_version(),
                "count": len(items),
                "items": items,
            }
        )
