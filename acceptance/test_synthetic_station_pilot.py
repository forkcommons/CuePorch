"""Full-stack synthetic station pilot verification for CuePorch 0.5.0."""

from contextlib import ExitStack, closing
import json
import logging
from pathlib import Path
from secrets import token_urlsafe
import smtplib
import sqlite3
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import init_owner
from institution import create_app
import library_privacy
import library_protected_media
import mail_relay


def _stop_app(stack, app):
    for name, stop in app.extensions.items():
        if name.startswith("stop_") and callable(stop):
            stack.callback(stop)


def test_synthetic_station_pilot_end_to_end(tmp_path, monkeypatch, caplog):
    """Exercise 0.5.0 server onboarding, proxy isolation, WAL, media-key custody, and STARTTLS."""
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    root = tmp_path / "pilot-station"
    db_path = tmp_path / "institution.sqlite"

    # 1. Bootstrap first Owner via init_owner CLI (no SSH loopback tunnel)
    monkeypatch.setenv("CUEPORCH_OWNER_PASSWORD", "PilotStationOwnerPassphrase2026!")
    assert init_owner.main([
        str(root), str(db_path), "pilot-station",
        "--email", "pilot-owner@station.example",
        "--name", "Pilot Station Owner",
    ]) == 0

    # 2. Boot institutional server mode with 0.5.0 production settings
    operator_1 = token_urlsafe(32)
    operator_2 = token_urlsafe(32)
    media_key = token_urlsafe(32)
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "https://watch.pilot.test")
    monkeypatch.setenv("CUEPORCH_MEDIA_KEY", media_key)
    monkeypatch.setenv("CUEPORCH_HTTP_THREADS", "16")

    app = create_app(root, db_path, operator_1, "pilot-station", server=True)
    with ExitStack() as stack:
        _stop_app(stack, app)
        client = app.test_client()

        # Health & readiness probes
        hz = client.get("/healthz")
        assert hz.status_code == 200
        assert hz.json["version"] == "0.5.0"
        assert "no-store" in hz.headers["Cache-Control"]

        rd = client.get("/ready")
        assert rd.status_code == 200
        assert rd.json["ready"] is True

        # SQLite WAL + schema version
        with closing(sqlite3.connect(db_path)) as con:
            assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
            assert con.execute("PRAGMA user_version").fetchone()[0] >= 1

        # Trusted loopback proxy X-Forwarded-For rate-limit isolation
        with closing(sqlite3.connect(db_path)) as con:
            con.row_factory = sqlite3.Row
            for _ in range(8):
                with app.test_request_context(
                    "/",
                    environ_base={"REMOTE_ADDR": "127.0.0.1"},
                    headers={"X-Forwarded-For": "203.0.113.20"},
                ):
                    assert library_privacy.try_password(con, operator_1, "work-pilot", "bad", "hash") is False

            with app.test_request_context(
                "/",
                environ_base={"REMOTE_ADDR": "127.0.0.1"},
                headers={"X-Forwarded-For": "203.0.113.20"},
            ):
                with pytest.raises(Exception) as exc:
                    library_privacy.try_password(con, operator_1, "work-pilot", "bad", "hash")
                assert getattr(exc.value, "code", None) == 429

            with app.test_request_context(
                "/",
                environ_base={"REMOTE_ADDR": "127.0.0.1"},
                headers={"X-Forwarded-For": "203.0.113.21"},
            ):
                assert library_privacy.try_password(con, operator_1, "work-pilot", "bad", "hash") is False

    # 3. ProtectedMedia key custody survives operator credential rotation
    pm1 = library_protected_media.ProtectedMedia(None, root, db_path, operator_1, "https://watch.pilot.test")
    sealed = pm1.seal_provider(b"pilot-drm-secret", "widevine", "license", "work-pilot", "gen-1", "src-1", b"kid-0001")
    pm2 = library_protected_media.ProtectedMedia(None, root, db_path, operator_2, "https://watch.pilot.test")
    assert pm2.open_provider(sealed, "widevine", "license", "work-pilot", "gen-1", "src-1", b"kid-0001") == b"pilot-drm-secret"

    # 4. SMTP STARTTLS (port 587) + sanitized failure logging
    smtp_events = []

    class PilotSTARTTLS:
        def __init__(self, host, port, timeout=None):
            smtp_events.append((host, port))

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def ehlo(self):
            smtp_events.append("ehlo")

        def starttls(self, context=None):
            smtp_events.append("starttls")

        def login(self, user, secret):
            smtp_events.append(("login", user))

        def send_message(self, message, from_addr=None, to_addrs=None):
            smtp_events.append(("send", from_addr))

    monkeypatch.setenv("CUEPORCH_SMTP_HOST", "mail.pilot.test")
    monkeypatch.setenv("CUEPORCH_SMTP_PORT", "587")
    monkeypatch.setenv("CUEPORCH_SMTP_TLS_MODE", "starttls")
    monkeypatch.setenv("CUEPORCH_SMTP_FROM", "noreply@pilot.test")
    monkeypatch.setenv("CUEPORCH_SMTP_USER", "pilot-smtp")
    monkeypatch.setenv("CUEPORCH_SMTP_PASSWORD", "pilot-smtp-secret-xyz")
    cfg = mail_relay.configured("https://watch.pilot.test")
    assert cfg is not None
    monkeypatch.setattr(smtplib, "SMTP", PilotSTARTTLS)
    assert mail_relay.delivery_outcome(cfg, "member@pilot.test", "Pilot", "Hello") == "accepted"
    assert smtp_events == [("mail.pilot.test", 587), "ehlo", "starttls", "ehlo", ("login", "pilot-smtp"), ("send", "noreply@pilot.test")]

    def broken_smtp(*args, **kwargs):
        raise OSError("network unreachable")

    monkeypatch.setattr(smtplib, "SMTP", broken_smtp)
    with caplog.at_level(logging.WARNING, logger="mail_relay"):
        assert mail_relay.delivery_outcome(cfg, "member@pilot.test", "Pilot", "Hello") == "failed"
    assert "pilot-smtp-secret-xyz" not in caplog.text

    # 5. Deployment & governance files present
    for rel in (
        "SECURITY.md",
        "deploy/Dockerfile",
        "deploy/compose.server.yml",
        "deploy/cueporch.service",
        "docs/quickstart-desktop.md",
        "docs/quickstart-server.md",
    ):
        assert (ROOT / rel).is_file(), f"Missing expected 0.5.0 artifact: {rel}"
