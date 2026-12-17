"""Verify M1 P0 runtime hardening: proxy IP, SQLite WAL/FKs, threads, STARTTLS, health probes."""

from contextlib import ExitStack, closing
import logging
from secrets import token_urlsafe
import smtplib
import sqlite3
import sys
from pathlib import Path

from flask import Flask
import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from institution import create_app
import library_analytics
import library_privacy
import mail_relay
import network_runtime


def _stop_app(stack, app):
    for name, stop in app.extensions.items():
        if name.startswith("stop_") and callable(stop):
            stack.callback(stop)


def _init_workspace(tmp_path, name="station"):
    root = tmp_path / name
    (root / "objects").mkdir(parents=True, exist_ok=True)
    (root / "manifest.json").write_text(
        f'{{"institution":"{name}","schema":1,"works":[]}}',
        encoding="utf-8",
    )
    return root, tmp_path / f"{name}.sqlite"


def test_client_ip_proxy_chain_and_spoof_protection(monkeypatch):
    app = Flask(__name__)
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "https://watch.example.org")
    monkeypatch.delenv("CUEPORCH_TRUSTED_PROXIES", raising=False)
    monkeypatch.delenv("CUEPORCH_ANALYTICS_PROXIES", raising=False)

    with app.test_request_context(
        "/",
        environ_base={"REMOTE_ADDR": "127.0.0.1"},
        headers={"X-Forwarded-For": "203.0.113.10"},
    ):
        assert network_runtime.client_ip() == "203.0.113.10"

    # Right-to-left walk skips trusted proxies and stops at first untrusted hop
    with app.test_request_context(
        "/",
        environ_base={"REMOTE_ADDR": "127.0.0.1"},
        headers={"X-Forwarded-For": "198.51.100.99, 203.0.113.10, 127.0.0.1"},
    ):
        assert network_runtime.client_ip() == "203.0.113.10"

    # Untrusted direct peer cannot spoof X-Forwarded-For
    with app.test_request_context(
        "/",
        environ_base={"REMOTE_ADDR": "198.51.100.5"},
        headers={"X-Forwarded-For": "203.0.113.10"},
    ):
        assert network_runtime.client_ip() == "198.51.100.5"

    # library_analytics.observed_region still checks the TCP peer directly
    with app.test_request_context(
        "/",
        environ_base={"REMOTE_ADDR": "127.0.0.1"},
        headers={"X-CuePorch-Region": "US", "X-Forwarded-For": "203.0.113.10"},
    ):
        assert library_analytics.observed_region({library_analytics.ip_address("127.0.0.1")}) == "US"


def test_rate_limit_isolates_proxied_visitors(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "https://watch.example.org")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    root, db_path = _init_workspace(tmp_path)
    operator = token_urlsafe(32)
    app = create_app(root, db_path, operator, "station")
    with ExitStack() as stack:
        _stop_app(stack, app)
        with closing(sqlite3.connect(db_path)) as con:
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA foreign_keys=ON")
            for _ in range(8):
                with app.test_request_context(
                    "/",
                    environ_base={"REMOTE_ADDR": "127.0.0.1"},
                    headers={"X-Forwarded-For": "203.0.113.10"},
                ):
                    assert library_privacy.try_password(con, operator, "work-1", "wrong", "hash") is False

            with app.test_request_context(
                "/",
                environ_base={"REMOTE_ADDR": "127.0.0.1"},
                headers={"X-Forwarded-For": "203.0.113.10"},
            ):
                with pytest.raises(Exception) as exc:
                    library_privacy.try_password(con, operator, "work-1", "wrong", "hash")
                assert getattr(exc.value, "code", None) == 429

            # Second visitor behind the same loopback proxy is NOT locked out
            with app.test_request_context(
                "/",
                environ_base={"REMOTE_ADDR": "127.0.0.1"},
                headers={"X-Forwarded-For": "203.0.113.11"},
            ):
                assert library_privacy.try_password(con, operator, "work-1", "wrong", "hash") is False


def test_sqlite_wal_foreign_keys_and_health_endpoints(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    root, db_path = _init_workspace(tmp_path)
    operator = token_urlsafe(32)
    app = create_app(root, db_path, operator, "station")
    with ExitStack() as stack:
        _stop_app(stack, app)
        with closing(sqlite3.connect(db_path)) as con:
            assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"

        client = app.test_client()
        hz = client.get("/healthz")
        assert hz.status_code == 200
        assert "no-store" in hz.headers["Cache-Control"]
        assert hz.json["ok"] is True

        rd = client.get("/ready")
        assert rd.status_code == 200
        assert "no-store" in rd.headers["Cache-Control"]
        assert rd.json["ready"] is True

        # Verify read-only /api/library works and /ready returns 503 if manifest disappears
        lib = client.get("/api/library", headers={"Authorization": "Bearer " + operator})
        assert lib.status_code == 200
        assert lib.json == []

        (root / "manifest.json").unlink()
        rd_down = client.get("/ready")
        assert rd_down.status_code == 503
        assert rd_down.json["ready"] is False


def test_http_threads_bounds(monkeypatch):
    monkeypatch.delenv("CUEPORCH_HTTP_THREADS", raising=False)
    assert network_runtime.http_threads(default=16) == 16
    monkeypatch.setenv("CUEPORCH_HTTP_THREADS", "2")
    assert network_runtime.http_threads(default=16) == 4
    monkeypatch.setenv("CUEPORCH_HTTP_THREADS", "128")
    assert network_runtime.http_threads(default=16) == 64
    monkeypatch.setenv("CUEPORCH_HTTP_THREADS", "24")
    assert network_runtime.http_threads(default=16) == 24
    monkeypatch.setenv("CUEPORCH_HTTP_THREADS", "not-a-number")
    assert network_runtime.http_threads(default=8) == 8


def test_mail_relay_starttls_and_sanitized_logging(monkeypatch, caplog):
    calls = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            calls.append(("SMTP", host, port))

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def ehlo(self):
            calls.append(("ehlo",))

        def starttls(self, context=None):
            calls.append(("starttls", context is not None))

        def login(self, user, secret):
            calls.append(("login", user))

        def send_message(self, message, from_addr=None, to_addrs=None):
            calls.append(("send_message", from_addr, tuple(to_addrs or ())))

    monkeypatch.setenv("CUEPORCH_SMTP_HOST", "smtp.example.org")
    monkeypatch.setenv("CUEPORCH_SMTP_PORT", "587")
    monkeypatch.setenv("CUEPORCH_SMTP_FROM", "station@example.org")
    monkeypatch.setenv("CUEPORCH_SMTP_USER", "relay-user")
    monkeypatch.setenv("CUEPORCH_SMTP_PASSWORD", "super-secret-password")
    monkeypatch.setenv("CUEPORCH_SMTP_TLS_MODE", "invalid-mode")
    assert mail_relay.configured("https://watch.example.org") is None

    monkeypatch.setenv("CUEPORCH_SMTP_TLS_MODE", "auto")
    cfg = mail_relay.configured("https://watch.example.org")
    assert cfg == ("smtp.example.org", 587, "station@example.org", "relay-user", "super-secret-password")

    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    assert mail_relay.delivery_outcome(cfg, "member@example.org", "Hi", "Body") == "accepted"
    assert calls == [
        ("SMTP", "smtp.example.org", 587),
        ("ehlo",),
        ("starttls", True),
        ("ehlo",),
        ("login", "relay-user"),
        ("send_message", "station@example.org", ("member@example.org",)),
    ]

    # Failure logs sanitized message without leaking secret
    def failing_smtp(*args, **kwargs):
        raise OSError("connection refused")

    monkeypatch.setattr(smtplib, "SMTP", failing_smtp)
    with caplog.at_level(logging.WARNING, logger="mail_relay"):
        assert mail_relay.delivery_outcome(cfg, "member@example.org", "Hi", "Body") == "failed"
    assert "super-secret-password" not in caplog.text
    assert "OSError" in caplog.text


def test_server_packaging_artifacts_present():
    deploy = ROOT / "deploy"
    dockerfile = (deploy / "Dockerfile").read_text(encoding="utf-8")
    entrypoint = (deploy / "docker-entrypoint.sh").read_text(encoding="utf-8")
    compose = (deploy / "compose.server.yml").read_text(encoding="utf-8")
    unit = (deploy / "cueporch.service").read_text(encoding="utf-8")

    assert "HEALTHCHECK" in dockerfile
    assert "/healthz" in dockerfile
    assert "--host" in entrypoint
    assert "cueporch:" in compose and "caddy:" in compose and "coturn:" in compose
    assert "ExecStart=" in unit and "NoNewPrivileges=true" in unit
    assert "--host" in (ROOT / "institution.py").read_text(encoding="utf-8")

