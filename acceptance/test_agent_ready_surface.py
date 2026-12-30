"""Standalone Level 2 Agent-Ready verification tests for CuePorch (no Playwright needed)."""

from __future__ import annotations

import json
import re
import socket
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
import requests
from waitress import create_server

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import agent_ready  # noqa: E402
import desktop_service  # noqa: E402
from institution import create_app  # noqa: E402


@contextmanager
def _make_app(tmp_path: Path, *, works: list[dict] | None = None):
    col = tmp_path / "collection"
    (col / "objects").mkdir(parents=True, exist_ok=True)
    (col / "manifest.json").write_text(
        json.dumps({"schema": 1, "institution": "Fixture Station", "works": works or []}),
        encoding="utf-8",
    )
    db = tmp_path / "institution.sqlite"
    app = create_app(col, db, "fixture-operator-key-0123456789", "Fixture Station")
    try:
        yield app, db
    finally:
        desktop_service._stop_app(app)


def test_env_flag_typos_fail_closed(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv("CUEPORCH_PUBLIC_AGENTS_ENABLED", "flase")
    assert agent_ready.public_agents_enabled() is False
    assert "failing closed" in caplog.text.lower()
    monkeypatch.setenv("CUEPORCH_AI_TRAINING_ALLOWED", "yes")
    assert agent_ready.ai_training_allowed() is True
    monkeypatch.delenv("CUEPORCH_PUBLIC_AGENTS_ENABLED")
    monkeypatch.delenv("CUEPORCH_AI_TRAINING_ALLOWED")
    assert agent_ready.public_agents_enabled() is True
    assert agent_ready.ai_training_allowed() is False


def test_discovery_robots_openapi_catalog_and_route_truth(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CUEPORCH_PUBLIC_AGENTS_ENABLED", raising=False)
    monkeypatch.delenv("CUEPORCH_AI_TRAINING_ALLOWED", raising=False)
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "https://library.example")
    with _make_app(tmp_path) as (app, _):
        client = app.test_client()

        health = client.get("/health")
        assert health.status_code == 200
        assert health.get_json()["ok"] is True
        assert health.get_json()["service"] == "cueporch"

        robots = client.get("/robots.txt")
        assert robots.status_code == 200
        assert "Content-Signal: search=yes, ai-input=yes, ai-train=no" in robots.text
        assert robots.text.index("Allow: /api/public/") < robots.text.index("Disallow: /api/")
        assert "Disallow: /operator" in robots.text
        assert "Disallow: /desktop" in robots.text

        llms = client.get("/llms.txt")
        assert llms.status_code == 200
        assert "/api/public/openapi.json" in llms.text
        assert "/api/public/catalog" in llms.text
        assert "/showcases/tv/roku/{uid}.json" in llms.text

        spec = client.get("/api/public/openapi.json").get_json()
        paths = set(spec["paths"].keys())
        assert {"/health", "/healthz", "/ready", "/api/public/catalog", "/api/public/oembed"}.issubset(paths)
        forbidden = ("/operator", "/desktop", "/api/library", "/api/migration", "/api/team", "/scim")
        assert not any(p.startswith(forbidden) for p in paths)

        # Route-truth: every route in OpenAPI, runtime /llms.txt, and static docs/llms.txt
        # exists in Flask's registered url_map (except explicitly documented private prefixes).
        registered = {rule.rule for rule in app.url_map.iter_rules()}
        allowed_prefixes = {"/operator", "/desktop", "/team"}
        for op_path in paths:
            flask_path = op_path.replace("{uid}", "<uid>")
            assert flask_path in registered, f"OpenAPI route missing from url_map: {op_path}"
        for text in (llms.text, (ROOT / "docs" / "llms.txt").read_text(encoding="utf-8")):
            for match in re.findall(r"`(/[A-Za-z0-9_./{}-]+)`", text):
                flask_path = match.replace("{uid}", "<uid>")
                assert flask_path in registered or match in allowed_prefixes, f"Missing route: {match}"

        # Policy off flips robots.txt and blocks /api/public/catalog with 403.
        monkeypatch.setenv("CUEPORCH_PUBLIC_AGENTS_ENABLED", "false")
        r_off = client.get("/robots.txt").text
        assert "search=no, ai-input=no, ai-train=no" in r_off
        assert "Disallow: /" in r_off
        assert client.get("/api/public/catalog").status_code == 403


def test_robots_preserves_disallow_without_public_https_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CUEPORCH_PUBLIC_URL", raising=False)
    monkeypatch.delenv("CUEPORCH_PUBLIC_AGENTS_ENABLED", raising=False)
    with _make_app(tmp_path) as (app, _):
        robots = app.test_client().get("/robots.txt")
        assert robots.status_code == 200
        assert "Content-Signal:" in robots.text
        assert "Disallow: /" in robots.text


def test_public_catalog_filters_restricted_meetings_and_channels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CUEPORCH_PUBLIC_AGENTS_ENABLED", raising=False)
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "https://library.example")
    with _make_app(tmp_path) as (app, db):
        with sqlite3.connect(db) as con:
            # Public unrestricted meeting route + region-restricted meeting + restricted channel.
            con.execute(
                "INSERT INTO route (kind, slug, description, public_record) VALUES (?, ?, ?, ?)",
                ("meeting", "open-council", "Open meeting", 1),
            )
            con.execute(
                "INSERT INTO route (kind, slug, description, public_record) VALUES (?, ?, ?, ?)",
                ("meeting", "restricted-council", "Region restricted meeting", 1),
            )
            con.execute(
                "INSERT INTO route (kind, slug, description, public_record) VALUES (?, ?, ?, ?)",
                ("channel", "restricted-ch", "Region restricted channel", 1),
            )
            con.execute(
                "INSERT INTO library_regional_availability (work, policy) VALUES (?, ?)",
                ("restricted-council", json.dumps({"mode": "allow", "countries": ["US"]})),
            )
            con.execute(
                "INSERT INTO library_regional_availability (work, policy) VALUES (?, ?)",
                ("restricted-ch", json.dumps({"mode": "allow", "countries": ["US"]})),
            )
            con.commit()

        resp = app.test_client().get("/api/public/catalog")
        assert resp.status_code == 200
        payload = resp.get_json()
        slugs = [item["slug"] for item in payload["items"]]
        assert "open-council" in slugs
        assert "restricted-council" not in slugs
        assert "restricted-ch" not in slugs
        assert payload["count"] == len(payload["items"])


def test_public_catalog_rate_limit_and_retry_after(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CUEPORCH_PUBLIC_RATE_LIMIT_PER_MINUTE", "3")
    monkeypatch.delenv("CUEPORCH_PUBLIC_AGENTS_ENABLED", raising=False)
    with _make_app(tmp_path) as (app, _):
        client = app.test_client()
        for _ in range(3):
            assert client.get("/api/public/catalog").status_code == 200
        blocked = client.get("/api/public/catalog")
        assert blocked.status_code == 429
        assert "Retry-After" in blocked.headers


def test_live_waitress_50_loops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CUEPORCH_PUBLIC_AGENTS_ENABLED", raising=False)
    with _make_app(tmp_path) as (app, _):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        server = create_server(app, host="127.0.0.1", port=port, threads=8)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        try:
            deadline = time.time() + 10
            while time.time() < deadline:
                try:
                    if requests.get(f"http://127.0.0.1:{port}/health", timeout=1.0).status_code == 200:
                        break
                except Exception:
                    time.sleep(0.05)
            for _ in range(50):
                r = requests.get(f"http://127.0.0.1:{port}/api/public/openapi.json", timeout=5.0)
                assert r.status_code == 200
                assert "/api/public/catalog" in r.json()["paths"]
        finally:
            server.close()
            thread.join(timeout=5)


def test_manifest_truth_rules() -> None:
    manifest = json.loads((ROOT / "install-manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == "1.0.0"
    assert manifest["agent_readiness_level"] == 1
    assert manifest["unreleased_main_level"] == 2
    assert manifest["health_endpoints"] == ["/healthz", "/ready"]
    assert manifest["operator_controls"]["token_auth"] == "none"
