"""Acceptance tests for CuePorch v1.0.0 M2: Docker Caddyfile, setup wizard, recovery, and SMTP tool."""

from __future__ import annotations

import base64
from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import sys
import threading
import time
import uuid

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deploy import recovery, setup_wizard, test_smtp
from installed_versions import generate_replacement
from institution import create_app


def _stop_app(stack, app):
    for name, stop in app.extensions.items():
        if name.startswith("stop_") and callable(stop):
            stack.callback(stop)


def _parse_env(path: Path) -> dict[str, str]:
    return test_smtp.parse_env_file(path)


def test_compose_mounts_docker_caddyfile_targeting_service_name():
    compose = (ROOT / "deploy" / "compose.server.yml").read_text(encoding="utf-8")
    docker_caddy = (ROOT / "deploy" / "Caddyfile.docker.example").read_text(encoding="utf-8")
    host_caddy = (ROOT / "deploy" / "Caddyfile.example").read_text(encoding="utf-8")

    assert "${CUEPORCH_CADDYFILE:-./Caddyfile.docker.example}:/etc/caddy/Caddyfile:ro" in compose
    assert "./Caddyfile.example:/etc/caddy/Caddyfile:ro" not in compose
    assert "CUEPORCH_DOMAIN:" in compose

    assert "reverse_proxy cueporch:19001" in docker_caddy
    assert "reverse_proxy peertube:9000" in docker_caddy
    assert "127.0.0.1:19001" not in docker_caddy
    assert "127.0.0.1:19000" not in docker_caddy

    # Host-installed Caddyfile stays intact for loopback deployments.
    assert "reverse_proxy 127.0.0.1:19001" in host_caddy
    assert "reverse_proxy 127.0.0.1:19000" in host_caddy


@pytest.mark.parametrize(
    ("track", "mode", "domain"),
    [
        ("vps", "standalone", "watch.station.example"),
        ("vps", "full", "watch.station.example"),
        ("tailscale", "standalone", "cueporch.tailnet.ts.net"),
        ("tailscale", "full", "cueporch.tailnet.ts.net"),
    ],
)
def test_setup_wizard_non_interactive_tracks_and_modes(tmp_path, track, mode, domain):
    out_dir = tmp_path / f"{track}-{mode}"
    argv = [
        "--non-interactive",
        "--track", track,
        "--mode", mode,
        "--domain", domain,
        "--institution", "Civic Station",
        "--owner-email", "owner@station.example",
        "--output-dir", str(out_dir),
    ]
    if mode == "full":
        argv.extend(["--peertube-domain", "video.station.example"])
    assert setup_wizard.main(argv) == 0

    expected_files = {".env", "Caddyfile", "compose.override.yml", "verify_stack.sh", "NEXT_STEPS.md"}
    if track == "vps":
        expected_files.add("firewall-checklist.txt")
    assert expected_files <= {p.name for p in out_dir.iterdir()}
    if track == "tailscale":
        assert not (out_dir / "firewall-checklist.txt").exists()

    for name in expected_files:
        raw = (out_dir / name).read_bytes()
        assert b"\r" not in raw, f"{name} must use pure LF line endings"
        text = raw.decode("utf-8")
        assert "cloudflare" not in text.lower(), f"Cloudflare Tunnel must not appear in {name}"
        assert "cloudflared" not in text.lower(), f"cloudflared must not appear in {name}"

    if os.name == "posix":
        assert (out_dir / ".env").stat().st_mode & 0o777 == 0o600
        assert (out_dir / "verify_stack.sh").stat().st_mode & 0o777 == 0o755

    env = _parse_env(out_dir / ".env")
    assert env["CUEPORCH_PUBLIC_URL"] == f"https://{domain}"
    assert env["CUEPORCH_DOMAIN"] == domain
    assert env["CUEPORCH_INSTITUTION"] == "Civic Station"
    assert len(env["CUEPORCH_OPERATOR_KEY"]) >= 32
    assert len(env["CUEPORCH_MEDIA_KEY"]) >= 32
    assert len(env["CUEPORCH_TURN_SECRET"]) >= 32
    assert len(env["DATABASE_PASSWORD"]) >= 24
    assert len(env["INSTANCE_SECRET"]) >= 32
    assert len(env["OPERATOR_PASSWORD"]) >= 24

    env_text = (out_dir / ".env").read_text(encoding="utf-8")
    caddyfile = (out_dir / "Caddyfile").read_text(encoding="utf-8")
    override = (out_dir / "compose.override.yml").read_text(encoding="utf-8")
    next_steps = (out_dir / "NEXT_STEPS.md").read_text(encoding="utf-8")

    assert "# Generated for Compose profile interpolation;" in env_text
    assert "reverse_proxy cueporch:19001" in caddyfile
    assert "127.0.0.1:19001" not in caddyfile

    if mode == "full":
        assert env["CUEPORCH_PEERTUBE_ORIGIN"] == "http://peertube:9000"
        assert "reverse_proxy peertube:9000" in caddyfile
    else:
        assert env["CUEPORCH_PEERTUBE_ORIGIN"] == ""
        assert 'profiles: ["full"]' in override
        assert "unused-in-standalone-mode" in override

    if track == "vps":
        fw = (out_dir / "firewall-checklist.txt").read_text(encoding="utf-8")
        assert "ufw allow 80/tcp" in fw
        assert "ufw allow 443/tcp" in fw
        assert 'profiles: ["public-proxy"]' not in override
    else:
        assert 'profiles: ["public-proxy"]' in override
        assert "tailscale serve" in next_steps


def test_setup_wizard_custom_port_keeps_docker_caddy_upstream_19001(tmp_path):
    out_dir = tmp_path / "vps-standalone-19201"
    assert setup_wizard.main([
        "--non-interactive",
        "--track", "vps",
        "--mode", "standalone",
        "--domain", "watch.station.example",
        "--port", "19201",
        "--output-dir", str(out_dir),
    ]) == 0

    env = _parse_env(out_dir / ".env")
    assert env["CUEPORCH_PORT"] == "19201"
    for key, min_len in (
        ("CUEPORCH_TURN_SECRET", 32),
        ("DATABASE_PASSWORD", 24),
        ("INSTANCE_SECRET", 32),
        ("OPERATOR_PASSWORD", 24),
    ):
        assert len(env[key]) >= min_len, f"{key} must be generated with a strong CSPRNG value"

    caddyfile = (out_dir / "Caddyfile").read_text(encoding="utf-8")
    assert "reverse_proxy cueporch:19001" in caddyfile
    assert "reverse_proxy cueporch:19201" not in caddyfile

    verify_sh = (out_dir / "verify_stack.sh").read_text(encoding="utf-8")
    assert 'LOCAL_BASE="http://127.0.0.1:19201"' in verify_sh

    compose = (ROOT / "deploy" / "compose.server.yml").read_text(encoding="utf-8")
    assert "${DATABASE_PASSWORD:?set database password}" in compose
    assert "${INSTANCE_SECRET:?set peertube secret}" in compose
    assert "${OPERATOR_PASSWORD:?set peertube root password}" in compose
    assert "${CUEPORCH_TURN_SECRET:?set TURN shared secret}" in compose


def test_setup_wizard_rejects_cloudflare_and_missing_flags(tmp_path):
    wizard_src = (ROOT / "deploy" / "setup_wizard.py").read_text(encoding="utf-8").lower()
    wrapper_src = (ROOT / "deploy" / "setup-server.sh").read_text(encoding="utf-8").lower()
    assert "cloudflare" not in wizard_src
    assert "cloudflare" not in wrapper_src

    with pytest.raises(SystemExit) as exc:
        setup_wizard.main([
            "--non-interactive",
            "--track", "cloudflare",
            "--mode", "standalone",
            "--domain", "watch.example.org",
            "--output-dir", str(tmp_path / "cf"),
        ])
    assert exc.value.code != 0

    assert setup_wizard.main(["--non-interactive", "--output-dir", str(tmp_path / "empty")]) == 1


def test_recovery_concurrent_upload_restore_and_playback(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_PEERTUBE_ORIGIN", "")
    monkeypatch.setenv("CUEPORCH_AUTO_BACKFILL_POSTERS", "0")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)

    source_dir = tmp_path / "source"
    collection = source_dir / "collection"
    (collection / "objects").mkdir(parents=True)
    (collection / "manifest.json").write_text(
        json.dumps({"institution": "station", "schema": 1, "works": []}),
        encoding="utf-8",
    )
    database = source_dir / "institution.sqlite"
    operator_key = secrets.token_urlsafe(32)
    (source_dir / "operator.json").write_text(
        json.dumps({"operator": operator_key}),
        encoding="utf-8",
    )
    (source_dir / ".env").write_text(
        f"CUEPORCH_OPERATOR_KEY={operator_key}\nCUEPORCH_INSTITUTION=station\n",
        encoding="utf-8",
    )
    auth = {"Authorization": "Bearer " + operator_key}

    clip_a = generate_replacement(tmp_path / "seed.mp4", width=320)
    clip_b = generate_replacement(tmp_path / "live.mp4", width=320)
    privacy = json.dumps({"visibility": "public", "embed": "anywhere", "domains": [], "download": False})

    app = create_app(collection, database, operator_key, "station")
    with ExitStack() as stack:
        _stop_app(stack, app)
        client = app.test_client()

        # Upload a seeded public video that must definitely be present in the restored library.
        with clip_a.open("rb") as stream:
            res = client.post(
                "/api/library/uploads",
                headers=auth,
                data={
                    "upload_id": str(uuid.uuid4()),
                    "file": (stream, "Seeded Broadcast.mp4", "video/mp4"),
                    "privacy": privacy,
                },
            )
        assert res.status_code == 201, res.get_data(as_text=True)
        seeded_uid = res.get_json()["id"]

        # Launch concurrent live uploads while taking a live standalone snapshot.
        upload_errors: list[str] = []
        upload_results: list[int] = []
        stop_uploads = threading.Event()
        started_upload = threading.Event()

        def upload_worker():
            worker_client = app.test_client()
            idx = 0
            while not stop_uploads.is_set() and idx < 3:
                started_upload.set()
                with clip_b.open("rb") as stream:
                    reply = worker_client.post(
                        "/api/library/uploads",
                        headers=auth,
                        data={
                            "upload_id": str(uuid.uuid4()),
                            "file": (stream, f"Live Concurrent {idx}.mp4", "video/mp4"),
                            "privacy": privacy,
                        },
                    )
                upload_results.append(reply.status_code)
                if reply.status_code not in (200, 201):
                    upload_errors.append(f"{reply.status_code}: {reply.get_data(as_text=True)}")
                idx += 1

        thread = threading.Thread(target=upload_worker, daemon=True)
        thread.start()
        assert started_upload.wait(timeout=5)
        time.sleep(0.05)

        backups_dir = tmp_path / "backups"
        snapshot = backups_dir / "snap-live"
        recovery.backup(source_dir, collection, database, snapshot, standalone=True)
        stop_uploads.set()
        thread.join(timeout=30)

        assert not upload_errors, f"Concurrent uploads failed: {upload_errors}"
        assert upload_results and all(code in (200, 201) for code in upload_results)

    # Integrity manifests and SQLite integrity_check must exist and verify cleanly.
    sums_path = snapshot / "SHA256SUMS.txt"
    assert sums_path.is_file()
    sums_text = sums_path.read_text(encoding="utf-8")
    assert "institution.sqlite" in sums_text
    assert "collection/manifest.json" in sums_text
    assert "-wal" not in sums_text
    assert "-shm" not in sums_text
    assert not any(p.name.endswith(("-wal", "-shm")) for p in snapshot.iterdir())
    if os.name == "posix":
        assert (snapshot / "institution.sqlite").stat().st_mode & 0o777 == 0o600
    with closing(sqlite3.connect((snapshot / "institution.sqlite").resolve().as_uri() + "?mode=ro", uri=True)) as con:
        assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
        assert [r[0] for r in con.execute("PRAGMA integrity_check").fetchall()] == ["ok"]

    # Tampered SHA256SUMS.txt must be rejected BEFORE creating destination directory.
    bad_dest = tmp_path / "should-not-exist"
    tampered = tmp_path / "tampered-snap"
    import shutil
    shutil.copytree(snapshot, tampered)
    with (tampered / "collection" / "manifest.json").open("ab") as fh:
        fh.write(b"\n")
    with pytest.raises(ValueError, match="Backup verification failed"):
        recovery.restore(tampered, bad_dest, 29000, 21935, standalone=True)
    assert not bad_dest.exists()

    # Restore valid live snapshot into a brand-new empty directory, boot CuePorch, and play video + poster.
    restored = tmp_path / "restored"
    recovery.restore(snapshot, restored, 29000, 21935, standalone=True)
    assert (restored / "collection" / "manifest.json").is_file()
    assert (restored / "institution.sqlite").is_file()

    restored_app = create_app(
        restored / "collection",
        restored / "institution.sqlite",
        operator_key,
        "station",
    )
    with ExitStack() as stack:
        _stop_app(stack, restored_app)
        rc = restored_app.test_client()

        watch = rc.get(f"/watch/work/{seeded_uid}")
        assert watch.status_code == 200, watch.get_data(as_text=True)
        html = watch.get_data(as_text=True)
        match = re.search(r'src="(/shared-video/[^"#]+)"', html)
        assert match, f"Watch page missing /shared-video/ src: {html[:500]}"
        media = rc.get(match.group(1))
        assert media.status_code == 200
        assert len(media.data) > 1024

        poster = rc.get(f"/media/poster/{seeded_uid}")
        assert poster.status_code == 200
        assert poster.data[:2] == b"\xff\xd8"

    # Retention pruning (--keep 2) keeps newest 2 snapshots and deletes oldest (snap-live).
    newer_1 = backups_dir / "snap-newer-1"
    newer_2 = backups_dir / "snap-newer-2"
    time.sleep(0.05)
    recovery.backup(source_dir, collection, database, newer_1, standalone=True, keep=2)
    time.sleep(0.05)
    recovery.backup(source_dir, collection, database, newer_2, standalone=True, keep=2)
    remaining = sorted(p.name for p in backups_dir.iterdir() if p.is_dir())
    assert remaining == [newer_1.name, newer_2.name]
    assert not snapshot.exists()


def test_test_smtp_local_mock_server_and_no_secret_leak(tmp_path, capsys):
    received: dict[str, object] = {"auth": None, "from": None, "to": None, "data": ""}
    expected_user = "station-mailer"
    expected_secret = "SuperSecretSmtpPassphrase-987654!"

    server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server_sock.bind(("127.0.0.1", 0))
    server_sock.listen(4)
    port = server_sock.getsockname()[1]
    stop = threading.Event()

    def handle_client(conn):
        with conn:
            conn.sendall(b"220 mock.local ESMTP ready\r\n")
            buf = b""
            in_data = False
            auth_step = 0
            auth_user = ""
            while True:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                buf += chunk
                while b"\r\n" in buf:
                    line, buf = buf.split(b"\r\n", 1)
                    text = line.decode("utf-8", errors="replace")
                    if in_data:
                        if text == ".":
                            in_data = False
                            conn.sendall(b"250 2.0.0 OK queued\r\n")
                        else:
                            received["data"] = str(received["data"]) + text + "\n"
                        continue
                    if auth_step == 1:
                        auth_user = base64.b64decode(text).decode("utf-8")
                        auth_step = 2
                        conn.sendall(b"334 UGFzc3dvcmQ6\r\n")
                        continue
                    if auth_step == 2:
                        auth_pass = base64.b64decode(text).decode("utf-8")
                        received["auth"] = (auth_user, auth_pass)
                        auth_step = 0
                        if (auth_user, auth_pass) == (expected_user, expected_secret):
                            conn.sendall(b"235 2.7.0 Authentication successful\r\n")
                        else:
                            conn.sendall(b"535 5.7.8 Authentication failed\r\n")
                        continue
                    upper = text.upper()
                    if upper.startswith("EHLO") or upper.startswith("HELO"):
                        conn.sendall(b"250-mock.local\r\n250 AUTH PLAIN LOGIN\r\n")
                    elif upper.startswith("AUTH PLAIN "):
                        payload = base64.b64decode(text.split(" ", 2)[2]).split(b"\x00")
                        user = payload[1].decode("utf-8")
                        pw = payload[2].decode("utf-8")
                        received["auth"] = (user, pw)
                        if (user, pw) == (expected_user, expected_secret):
                            conn.sendall(b"235 2.7.0 Authentication successful\r\n")
                        else:
                            conn.sendall(b"535 5.7.8 Authentication failed\r\n")
                    elif upper == "AUTH LOGIN":
                        auth_step = 1
                        conn.sendall(b"334 VXNlcm5hbWU6\r\n")
                    elif upper.startswith("MAIL FROM:"):
                        received["from"] = text.split(":", 1)[1].strip()
                        conn.sendall(b"250 2.1.0 OK\r\n")
                    elif upper.startswith("RCPT TO:"):
                        received["to"] = text.split(":", 1)[1].strip()
                        conn.sendall(b"250 2.1.5 OK\r\n")
                    elif upper == "DATA":
                        in_data = True
                        conn.sendall(b"354 End data with <CR><LF>.<CR><LF>\r\n")
                    elif upper == "QUIT":
                        conn.sendall(b"221 Bye\r\n")
                        return
                    else:
                        conn.sendall(b"250 OK\r\n")

    def serve():
        server_sock.settimeout(0.2)
        while not stop.is_set():
            try:
                conn, _ = server_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            handle_client(conn)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        env_file = tmp_path / ".env"
        env_file.write_text(
            "\n".join([
                "CUEPORCH_SMTP_HOST=127.0.0.1",
                f"CUEPORCH_SMTP_PORT={port}",
                "CUEPORCH_SMTP_TLS_MODE=auto",
                "CUEPORCH_SMTP_FROM=noreply@station.example",
                f"CUEPORCH_SMTP_USER={expected_user}",
                f"CUEPORCH_SMTP_PASSWORD={expected_secret}",
            ]) + "\n",
            encoding="utf-8",
        )
        rc = test_smtp.main(["--env", str(env_file), "--to", "admin@station.example", "--insecure-no-tls"])
        out, err = capsys.readouterr()
        assert rc == 0, err
        assert "RESULT: PASS" in out
        assert expected_secret not in out
        assert expected_secret not in err
        assert received["auth"] == (expected_user, expected_secret)
        assert "CuePorch SMTP diagnostic test" in str(received["data"])

        # Failure path must also never leak the password.
        rc_fail = test_smtp.main([
            "--env", str(env_file),
            "--port", "1",
            "--timeout", "1",
            "--tls-mode", "starttls",
        ])
        out_f, err_f = capsys.readouterr()
        assert rc_fail == 1
        assert "RESULT: FAIL" in err_f
        assert expected_secret not in out_f
        assert expected_secret not in err_f
    finally:
        stop.set()
        server_sock.close()
        thread.join(timeout=5)
