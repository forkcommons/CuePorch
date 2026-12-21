"""Regression tests for CuePorch v1.0.0 Wave 2 security hardening."""

from __future__ import annotations

import base64
from contextlib import ExitStack, closing
import hashlib
import io
import json
import math
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deploy import recovery, setup_wizard, test_smtp
from institution import create_app
import library_upload

ORIGIN = "https://watch.station.example"
TEAM_HEADER = {"X-CuePorch-Team": "1"}
TEAM_SESSION = TEAM_HEADER | {"Authorization": "Bearer team-session"}
PASSWORD = "Wave2StrongPassword!2026"
CHUNK_SIZE = 65536


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _stop_all(app, cleanup):
    for name, stop in app.extensions.items():
        if name.startswith("stop_") and callable(stop):
            cleanup.callback(stop)


def _make_app(tmp_path: Path, monkeypatch, *, extra_keys=None, public_url="", chunk_bytes=None):
    data_dir = tmp_path / "data"
    collection = data_dir / "collection"
    (collection / "objects").mkdir(parents=True, exist_ok=True)
    (collection / "manifest.json").write_text(
        json.dumps({"institution": "station", "schema": 1, "works": []}),
        encoding="utf8",
    )
    database = data_dir / "institution.sqlite"
    operator = secrets.token_urlsafe(32)
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", public_url)
    monkeypatch.setenv("CUEPORCH_PEERTUBE_ORIGIN", "")
    monkeypatch.setenv("CUEPORCH_AUTO_BACKFILL_POSTERS", "0")
    monkeypatch.setenv("CUEPORCH_ASYNC_UPLOAD_TRANSCODE", "0")
    if chunk_bytes is None:
        monkeypatch.delenv("CUEPORCH_UPLOAD_CHUNK_BYTES", raising=False)
    else:
        monkeypatch.setenv("CUEPORCH_UPLOAD_CHUNK_BYTES", str(chunk_bytes))
    if extra_keys:
        monkeypatch.setenv("CUEPORCH_OPERATOR_KEYS", json.dumps(extra_keys))
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    app = create_app(collection, database, operator, "station")
    return app, data_dir, collection, database, operator


def _make_mp4(path: Path, duration: int = 3) -> Path:
    subprocess.run(
        [
            "ffmpeg", "-y", "-nostdin", "-v", "error",
            "-f", "lavfi", "-i", f"testsrc2=size=320x240:rate=24:duration={duration}",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "22", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "96k",
            "-movflags", "+faststart",
            str(path),
        ],
        check=True,
    )
    return path


def _make_wav(path: Path, duration: int = 2) -> Path:
    subprocess.run(
        [
            "ffmpeg", "-y", "-nostdin", "-v", "error",
            "-f", "lavfi", "-i", f"sine=frequency=523.25:duration={duration}",
            "-ar", "44100", "-ac", "2", "-c:a", "pcm_s16le",
            str(path),
        ],
        check=True,
    )
    return path


def _upload_chunks(client, headers, session_id: str, payload: bytes, chunk_bytes: int, *, base_url=None):
    kw = {"base_url": base_url} if base_url else {}
    chunk_count = math.ceil(len(payload) / chunk_bytes)
    for idx in range(chunk_count):
        part = payload[idx * chunk_bytes:(idx + 1) * chunk_bytes]
        digest = _sha256_bytes(part)
        resp = client.put(
            f"/api/library/uploads/sessions/{session_id}/chunks/{idx}",
            headers=headers | {"Content-Type": "application/octet-stream", "X-Chunk-SHA256": digest},
            data=part,
            **kw,
        )
        assert resp.status_code == 200, resp.get_data(as_text=True)


def test_chunked_upload_session_caps_quota_and_chunk_floor(tmp_path, monkeypatch):
    other_key = secrets.token_urlsafe(32)
    app, data_dir, collection, database, operator = _make_app(
        tmp_path, monkeypatch, extra_keys={"other-staff": other_key}
    )
    monkeypatch.setenv("CUEPORCH_MAX_UPLOAD_SESSIONS_PER_ACTOR", "2")
    monkeypatch.setenv("CUEPORCH_MAX_UPLOAD_SESSIONS_TOTAL", "3")
    monkeypatch.setenv("CUEPORCH_MAX_UPLOAD_STAGING_BYTES", "10000000")
    auth = {"Authorization": "Bearer " + operator}
    other_auth = {"Authorization": "Bearer " + other_key}

    assert library_upload.MAX_SESSION_CHUNKS == 4096
    assert library_upload.MIN_CHUNK_BYTES == 256 * 1024

    with ExitStack() as cleanup:
        _stop_all(app, cleanup)
        client = app.test_client()

        def open_session(hdrs, total_bytes, *, chunk_bytes=None):
            body = {
                "target": "upload",
                "filename": "cap.mp4",
                "total_bytes": total_bytes,
                "upload_id": str(uuid.uuid4()),
            }
            if chunk_bytes is not None:
                body["chunk_bytes"] = chunk_bytes
            return client.post("/api/library/uploads/sessions", headers=hdrs, json=body)

        # Tiny chunk below MIN_CHUNK_BYTES rejected for large files.
        assert open_session(auth, 1024 * 1024, chunk_bytes=1024).status_code == 400
        # File smaller than MIN_CHUNK_BYTES allows 1 chunk equal to total_bytes.
        small = open_session(auth, 1000, chunk_bytes=1000)
        assert small.status_code == 201
        client.delete(f"/api/library/uploads/sessions/{small.get_json()['session_id']}", headers=auth)

        # Per-actor cap (2) -> 3rd returns 429.
        s1 = open_session(auth, 100_000)
        s2 = open_session(auth, 100_000)
        assert s1.status_code == 201 and s2.status_code == 201
        assert open_session(auth, 100_000).status_code == 429

        # Global cap (3) -> other actor gets 1, then 429.
        s3 = open_session(other_auth, 100_000)
        assert s3.status_code == 201
        assert open_session(other_auth, 100_000).status_code == 429

        # Clear sessions and verify staging byte quota (507).
        for resp, hdrs in ((s1, auth), (s2, auth), (s3, other_auth)):
            assert client.delete(
                f"/api/library/uploads/sessions/{resp.get_json()['session_id']}", headers=hdrs
            ).status_code == 200

        monkeypatch.setenv("CUEPORCH_MAX_UPLOAD_SESSIONS_PER_ACTOR", "10")
        monkeypatch.setenv("CUEPORCH_MAX_UPLOAD_SESSIONS_TOTAL", "10")
        monkeypatch.setenv("CUEPORCH_MAX_UPLOAD_STAGING_BYTES", "250000")
        assert open_session(auth, 150_000).status_code == 201
        assert open_session(auth, 150_000).status_code == 507


def test_chunked_upload_oracle_and_race_guards(tmp_path, monkeypatch):
    other_key = secrets.token_urlsafe(32)
    app, data_dir, collection, database, operator = _make_app(
        tmp_path, monkeypatch, extra_keys={"other-staff": other_key}, chunk_bytes=CHUNK_SIZE
    )
    auth = {"Authorization": "Bearer " + operator}
    other_auth = {"Authorization": "Bearer " + other_key}
    staging_root = data_dir / "upload_staging"

    with ExitStack() as cleanup:
        _stop_all(app, cleanup)
        client = app.test_client()

        # Unauthenticated POST must return 403 before validating size limits (no 413 oracle).
        assert client.post(
            "/api/library/uploads/sessions",
            json={
                "target": "upload",
                "filename": "huge.mp4",
                "total_bytes": 999_999_999_999,
                "upload_id": str(uuid.uuid4()),
            },
        ).status_code == 403

        active = client.post(
            "/api/library/uploads/sessions",
            headers=auth,
            json={
                "target": "upload",
                "filename": "active.mp4",
                "total_bytes": CHUNK_SIZE * 2,
                "upload_id": str(uuid.uuid4()),
            },
        )
        expired = client.post(
            "/api/library/uploads/sessions",
            headers=auth,
            json={
                "target": "upload",
                "filename": "expired.mp4",
                "total_bytes": CHUNK_SIZE * 2,
                "upload_id": str(uuid.uuid4()),
            },
        )
        assert active.status_code == 201 and expired.status_code == 201
        sid = active.get_json()["session_id"]
        esid = expired.get_json()["session_id"]
        with closing(sqlite3.connect(database)) as con, con:
            con.execute(
                "UPDATE library_upload_session SET expires_at=? WHERE session_id=?",
                (time.time() - 60, esid),
            )

        # Unauthenticated requests return uniform 403 for active, expired, and nonexistent sessions.
        for target_sid in (sid, esid, "0" * 32):
            assert client.get(f"/api/library/uploads/sessions/{target_sid}").status_code == 403
            assert client.put(
                f"/api/library/uploads/sessions/{target_sid}/chunks/0",
                data=b"x" * 16,
                headers={"Content-Type": "application/octet-stream"},
            ).status_code == 403
            assert client.post(f"/api/library/uploads/sessions/{target_sid}/complete", json={}).status_code == 403
            assert client.delete(f"/api/library/uploads/sessions/{target_sid}").status_code == 403

        # Expired session MUST NOT have been deleted by unauthenticated or other-actor requests.
        assert client.get(f"/api/library/uploads/sessions/{esid}", headers=other_auth).status_code == 403
        with closing(sqlite3.connect(database)) as con:
            assert con.execute(
                "SELECT 1 FROM library_upload_session WHERE session_id=?", (esid,)
            ).fetchone() is not None

        # DELETE rejects status='completing' with 409 without deleting session.
        with closing(sqlite3.connect(database)) as con, con:
            con.execute("UPDATE library_upload_session SET status='completing' WHERE session_id=?", (sid,))
        assert client.delete(f"/api/library/uploads/sessions/{sid}", headers=auth).status_code == 409
        with closing(sqlite3.connect(database)) as con:
            assert con.execute(
                "SELECT 1 FROM library_upload_session WHERE session_id=?", (sid,)
            ).fetchone() is not None

        # PUT does NOT recreate a deleted session_dir (returns 404).
        with closing(sqlite3.connect(database)) as con, con:
            con.execute("UPDATE library_upload_session SET status='open' WHERE session_id=?", (sid,))
        shutil.rmtree(staging_root / sid)
        assert client.put(
            f"/api/library/uploads/sessions/{sid}/chunks/0",
            headers=auth | {"Content-Type": "application/octet-stream"},
            data=b"A" * CHUNK_SIZE,
        ).status_code == 404
        assert not (staging_root / sid).exists()

        # cleanup_expired_sessions skips symlinks even if named like a session ID.
        outside = tmp_path / "outside_dir"
        outside.mkdir()
        marker = outside / "keep.txt"
        marker.write_text("do-not-delete", encoding="utf8")
        sym_name = "f" * 32
        sym_path = staging_root / sym_name
        sym_path.symlink_to(outside, target_is_directory=True)
        app.extensions["cleanup_upload_sessions"](now=time.time() + 100_000)
        assert sym_path.is_symlink()
        assert marker.exists()


def test_contributor_plus_chunked_replace_version_and_alternate_audio(tmp_path, monkeypatch):
    app, data_dir, collection, database, operator = _make_app(
        tmp_path, monkeypatch, public_url=ORIGIN, chunk_bytes=CHUNK_SIZE
    )
    op_auth = TEAM_HEADER | {"Authorization": "Bearer " + operator}
    clip_v1 = _make_mp4(tmp_path / "v1.mp4", duration=3)
    clip_v2 = _make_mp4(tmp_path / "v2.mp4", duration=4)
    dub_wav = _make_wav(tmp_path / "dub.wav", duration=2)
    v2_bytes = clip_v2.read_bytes()
    wav_bytes = dub_wav.read_bytes()

    with ExitStack() as cleanup:
        _stop_all(app, cleanup)
        op = app.test_client()

        with clip_v1.open("rb") as stream:
            uploaded = op.post(
                "/api/library/uploads",
                base_url=ORIGIN,
                headers=op_auth,
                data={"file": (stream, "Source.mp4"), "upload_id": str(uuid.uuid4())},
            )
        assert uploaded.status_code == 201, uploaded.get_data(as_text=True)
        uid = uploaded.get_json()["id"]

        inv = op.post(
            "/api/team/invitations",
            base_url=ORIGIN,
            headers=op_auth,
            json={"email": "editor@station.example", "role": "contributor_plus", "send_email": False},
        )
        assert inv.status_code == 201, inv.get_data(as_text=True)
        token = inv.get_json()["path"].split("#", 1)[1]

        plus = app.test_client()
        joined = plus.post(
            "/api/team/join",
            base_url=ORIGIN,
            headers=TEAM_HEADER,
            json={"invitation": token, "name": "Plus Editor", "password": PASSWORD},
        )
        assert joined.status_code == 201, joined.get_data(as_text=True)
        member_id = joined.get_json()["id"]

        grant = op.put(
            f"/api/team/members/{member_id}/works/{uid}",
            base_url=ORIGIN,
            headers=op_auth,
            json={"permission": "view", "capabilities": ["details", "media"]},
        )
        assert grant.status_code in (200, 204), grant.get_data(as_text=True)

        # (1) Chunked replace_version as contributor_plus (octet-stream PUT + JSON complete).
        versions = op.get(f"/api/library/work/{uid}/versions", base_url=ORIGIN, headers=op_auth).get_json()
        current_key = versions[0]["key"]
        rsess = plus.post(
            "/api/library/uploads/sessions",
            base_url=ORIGIN,
            headers=TEAM_SESSION,
            json={
                "target": "replace_version",
                "work_id": uid,
                "current": current_key,
                "filename": "Source v2.mp4",
                "total_bytes": len(v2_bytes),
                "sha256": _sha256_bytes(v2_bytes),
            },
        )
        assert rsess.status_code == 201, rsess.get_data(as_text=True)
        rdata = rsess.get_json()
        rsid = rdata["session_id"]

        # CSRF checks remain enforced on raw PUT chunks.
        assert plus.put(
            f"/api/library/uploads/sessions/{rsid}/chunks/0",
            base_url=ORIGIN,
            headers={"Authorization": "Bearer team-session", "Content-Type": "application/octet-stream"},
            data=v2_bytes[:rdata["chunk_bytes"]],
        ).status_code == 403
        assert plus.put(
            f"/api/library/uploads/sessions/{rsid}/chunks/0",
            base_url=ORIGIN,
            headers=TEAM_SESSION | {"Origin": "https://evil.example", "Content-Type": "application/octet-stream"},
            data=v2_bytes[:rdata["chunk_bytes"]],
        ).status_code == 403

        _upload_chunks(plus, TEAM_SESSION, rsid, v2_bytes, rdata["chunk_bytes"], base_url=ORIGIN)
        rdone = plus.post(
            f"/api/library/uploads/sessions/{rsid}/complete",
            base_url=ORIGIN,
            headers=TEAM_SESSION,
            json={},
        )
        assert rdone.status_code == 200, rdone.get_data(as_text=True)
        new_key = rdone.get_json()["current"]
        assert new_key != current_key

        # (2) Bodyless DELETE of a contributor_plus replace_version session succeeds.
        cancel_sess = plus.post(
            "/api/library/uploads/sessions",
            base_url=ORIGIN,
            headers=TEAM_SESSION,
            json={
                "target": "replace_version",
                "work_id": uid,
                "current": new_key,
                "filename": "CancelMe.mp4",
                "total_bytes": len(v2_bytes),
            },
        )
        assert cancel_sess.status_code == 201
        csid = cancel_sess.get_json()["session_id"]
        assert plus.delete(
            f"/api/library/uploads/sessions/{csid}",
            base_url=ORIGIN,
            headers=TEAM_SESSION,
        ).status_code == 200

        # (3) Chunked alternate_audio as contributor_plus.
        asess = plus.post(
            "/api/library/uploads/sessions",
            base_url=ORIGIN,
            headers=TEAM_SESSION,
            json={
                "target": "alternate_audio",
                "work_id": uid,
                "filename": "es_dub.wav",
                "total_bytes": len(wav_bytes),
                "language": "es",
                "kind": "dubbed",
                "version": new_key,
                "revision": "",
                "sha256": _sha256_bytes(wav_bytes),
            },
        )
        assert asess.status_code == 201, asess.get_data(as_text=True)
        adata = asess.get_json()
        _upload_chunks(plus, TEAM_SESSION, adata["session_id"], wav_bytes, adata["chunk_bytes"], base_url=ORIGIN)
        adone = plus.post(
            f"/api/library/uploads/sessions/{adata['session_id']}/complete",
            base_url=ORIGIN,
            headers=TEAM_SESSION,
            json={},
        )
        assert adone.status_code == 200, adone.get_data(as_text=True)


def test_setup_wizard_security_hardening(tmp_path, monkeypatch, capsys):
    # Newline and NUL injection rejected in .env values.
    for bad_value in ("Foo\nCUEPORCH_OPERATOR_KEY=evil", "Foo\rBar", "Foo\x00Bar"):
        rc = setup_wizard.main([
            "--non-interactive",
            "--track", "vps",
            "--mode", "standalone",
            "--domain", "watch.station.example",
            "--institution", bad_value,
            "--output-dir", str(tmp_path / "bad-inst"),
        ])
        assert rc == 1
    capsys.readouterr()

    with pytest.raises(ValueError):
        setup_wizard._render_env({
            "track": "vps",
            "mode": "standalone",
            "domain": "watch.station.example",
            "peertube_domain": "video.station.example",
            "institution": "Good",
            "image_tag": "0.9.0\nEVIL=1",
            "port": 19001,
            "smtp_host": "smtp.example.org",
            "smtp_port": 587,
            "smtp_tls_mode": "auto",
            "smtp_from": "a@example.org",
            "smtp_user": "u",
            "smtp_password": "p",
        })

    # Tailscale narrows CUEPORCH_TRUSTED_PROXIES to loopback only; shell args are shlex-quoted.
    out_dir = tmp_path / "dir with spaces"
    evil_inst = 'Station $(echo PWN) "Quoted"'
    monkeypatch.setenv("MY_SMTP_SECRET", "EnvSecretPass!123")
    rc = setup_wizard.main([
        "--non-interactive",
        "--track", "tailscale",
        "--mode", "standalone",
        "--domain", "cueporch.tailnet.ts.net",
        "--institution", evil_inst,
        "--smtp-host", "smtp.example.org",
        "--smtp-user", "mailer",
        "--smtp-password-env", "MY_SMTP_SECRET",
        "--output-dir", str(out_dir),
    ])
    assert rc == 0
    env_text = (out_dir / ".env").read_text(encoding="utf-8")
    assert "CUEPORCH_TRUSTED_PROXIES=127.0.0.1,::1\n" in env_text
    assert "CUEPORCH_SMTP_PASSWORD=EnvSecretPass!123\n" in env_text
    override_text = (out_dir / "compose.override.yml").read_text(encoding="utf-8")
    assert '- "' in override_text and ":/etc/caddy/Caddyfile:ro\"" in override_text
    next_steps = (out_dir / "NEXT_STEPS.md").read_text(encoding="utf-8")
    assert f'"{evil_inst}"' not in next_steps
    assert "'Station $(echo PWN) \"Quoted\"'" in next_steps

    # --smtp-password-stdin works without argv warning; --smtp-password emits warning.
    monkeypatch.setattr(sys, "stdin", io.StringIO("StdinSecretPass!456\n"))
    stdin_dir = tmp_path / "stdin-cfg"
    assert setup_wizard.main([
        "--non-interactive", "--track", "vps", "--mode", "standalone",
        "--domain", "watch.example.org",
        "--smtp-host", "smtp.example.org", "--smtp-user", "mailer",
        "--smtp-password-stdin",
        "--output-dir", str(stdin_dir),
    ]) == 0
    assert "CUEPORCH_SMTP_PASSWORD=StdinSecretPass!456\n" in (stdin_dir / ".env").read_text(encoding="utf-8")

    argv_dir = tmp_path / "argv-cfg"
    assert setup_wizard.main([
        "--non-interactive", "--track", "vps", "--mode", "standalone",
        "--domain", "watch.example.org",
        "--smtp-host", "smtp.example.org", "--smtp-user", "mailer",
        "--smtp-password", "ArgvSecret!789",
        "--output-dir", str(argv_dir),
    ]) == 0
    _, err = capsys.readouterr()
    assert "Warning: --smtp-password" in err

    # Symlink at .env is rejected even with --force and target stays untouched.
    sym_dir = tmp_path / "sym-cfg"
    sym_dir.mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_text("UNTOUCHED", encoding="utf-8")
    (sym_dir / ".env").symlink_to(victim)
    assert setup_wizard.main([
        "--non-interactive", "--track", "vps", "--mode", "standalone",
        "--domain", "watch.example.org", "--force",
        "--output-dir", str(sym_dir),
    ]) == 1
    assert victim.read_text(encoding="utf-8") == "UNTOUCHED"


def test_recovery_symlink_json_and_container_guards(tmp_path):
    snap = tmp_path / "snap"
    (snap / "collection" / "objects").mkdir(parents=True)
    manifest = snap / "collection" / "manifest.json"
    manifest.write_text(json.dumps({"institution": "station", "schema": 1, "works": []}), encoding="utf-8")
    recovery._write_integrity_manifests(snap)

    # Unmanifested symlink inside snapshot/collection fails closed before creating destination.
    secret = tmp_path / "host_secret.txt"
    secret.write_text("SECRET", encoding="utf-8")
    (snap / "collection" / "leak.txt").symlink_to(secret)
    dest = tmp_path / "restored-bad"
    with pytest.raises(ValueError, match="symlink"):
        recovery.restore(snap, dest, 29000, 21935, standalone=True)
    assert not dest.exists()
    (snap / "collection" / "leak.txt").unlink()

    # Malformed non-dict snapshot.json fails closed.
    (snap / "snapshot.json").write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="JSON object"):
        recovery._verify_snapshot(snap)

    # Invalid container name fails closed.
    for bad_name in ("pg;id", "-exec", "bad name", ""):
        with pytest.raises(ValueError, match="Invalid PostgreSQL container name"):
            recovery._dump_postgres_container(bad_name, tmp_path)


def test_institution_backup_rejects_symlinks(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_PEERTUBE_ORIGIN", "")
    monkeypatch.setenv("CUEPORCH_AUTO_BACKFILL_POSTERS", "0")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)

    data_dir = tmp_path / "data"
    collection = data_dir / "collection"
    (collection / "objects").mkdir(parents=True)
    (collection / "manifest.json").write_text(
        json.dumps({"institution": "station", "schema": 1, "works": []}),
        encoding="utf8",
    )
    database = data_dir / "institution.sqlite"
    with closing(sqlite3.connect(database)) as con, con:
        con.execute("CREATE TABLE owner(institution TEXT PRIMARY KEY)")
        con.execute("INSERT INTO owner VALUES('station')")
        con.execute("PRAGMA user_version=1")

    other_dir = tmp_path / "elsewhere"
    other_dir.mkdir()
    backups_link = data_dir / "backups"
    backups_link.symlink_to(other_dir, target_is_directory=True)
    with pytest.raises(RuntimeError, match="symlink"):
        create_app(collection, database, secrets.token_urlsafe(32), "station")
    assert list(other_dir.iterdir()) == []
    backups_link.unlink()

    # Symlinked organization.sqlite also fails closed.
    real_org = tmp_path / "real_org.sqlite"
    real_org.write_bytes(b"SQLite format 3\x00")
    org_link = data_dir / "organization.sqlite"
    org_link.symlink_to(real_org)
    with pytest.raises(RuntimeError, match="symlink"):
        create_app(collection, database, secrets.token_urlsafe(32), "station")
    org_link.unlink()


def test_compose_turn_secret_and_media_key_wired():
    compose = (ROOT / "deploy" / "compose.server.yml").read_text(encoding="utf-8")
    assert "CUEPORCH_MEDIA_KEY: ${CUEPORCH_MEDIA_KEY:-}" in compose
    assert "--static-auth-secret=${CUEPORCH_TURN_SECRET:?set TURN shared secret}" in compose
    assert "change-me-turn-secret" not in compose


def test_smtp_sanitize_base64_and_insecure_warning(capsys, monkeypatch):
    user = "mailer"
    secret = "TopSecretPass!999"
    b64_pw = base64.b64encode(secret.encode("utf-8")).decode("ascii")
    b64_plain = base64.b64encode(f"\0{user}\0{secret}".encode("utf-8")).decode("ascii")
    raw = f"535 failed echoing raw={secret} login={b64_pw} plain={b64_plain}"
    cleaned = test_smtp._sanitize(raw, secret, user)
    assert secret not in cleaned
    assert b64_pw not in cleaned
    assert b64_plain not in cleaned
    assert cleaned.count("[REDACTED]") == 3

    # --insecure-no-tls with auth emits explicit stderr warning even on connection failure.
    rc = test_smtp.main([
        "--host", "127.0.0.1",
        "--port", "1",
        "--user", user,
        "--password", secret,
        "--timeout", "1",
        "--insecure-no-tls",
    ])
    assert rc == 1
    _, err = capsys.readouterr()
    assert "WARNING: --insecure-no-tls" in err
    assert secret not in err
