"""Verify unified chunked/resumable uploads across new video, replace-video, and alternate audio."""

from contextlib import ExitStack, closing
import hashlib
import json
import math
from pathlib import Path
import secrets
import sqlite3
import subprocess
import time
import uuid

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from institution import create_app
from test_drive_import import QuietHandler, service_worker

CHUNK_SIZE = 65536  # 64 KiB for fast multi-chunk verification


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_multichunk_mp4(path: Path, *, color="navy", duration=4, min_bytes=CHUNK_SIZE * 2 + 10000) -> Path:
    """Generate a valid playable MP4 larger than two 64 KiB chunks."""
    subprocess.run(
        [
            "ffmpeg", "-y", "-nostdin", "-v", "error",
            "-f", "lavfi", "-i", f"testsrc2=size=640x360:rate=24:duration={duration}",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "96k",
            "-movflags", "+faststart",
            str(path),
        ],
        check=True,
    )
    assert path.stat().st_size > min_bytes, (
        f"Generated MP4 {path.stat().st_size} bytes is not > {min_bytes}"
    )
    return path


def _make_multichunk_wav(path: Path, duration=2) -> Path:
    """Generate a valid stereo PCM WAV (~352 KiB for 2s -> 6 chunks at 64 KiB)."""
    subprocess.run(
        [
            "ffmpeg", "-y", "-nostdin", "-v", "error",
            "-f", "lavfi", "-i", f"sine=frequency=523.25:duration={duration}",
            "-ar", "44100", "-ac", "2", "-c:a", "pcm_s16le",
            str(path),
        ],
        check=True,
    )
    assert path.stat().st_size > CHUNK_SIZE * 2
    return path


def _make_app(tmp_path: Path, monkeypatch, *, extra_keys=None):
    data_dir = tmp_path / "data"
    collection = data_dir / "collection"
    (collection / "objects").mkdir(parents=True)
    manifest = collection / "manifest.json"
    manifest.write_text(json.dumps({"institution": "station", "schema": 1, "works": []}), encoding="utf8")
    database = data_dir / "institution.sqlite"
    operator = secrets.token_urlsafe(32)
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_PEERTUBE_ORIGIN", "")
    monkeypatch.setenv("CUEPORCH_AUTO_BACKFILL_POSTERS", "0")
    monkeypatch.setenv("CUEPORCH_UPLOAD_CHUNK_BYTES", str(CHUNK_SIZE))
    monkeypatch.setenv("CUEPORCH_ASYNC_UPLOAD_TRANSCODE", "0")
    if extra_keys:
        monkeypatch.setenv("CUEPORCH_OPERATOR_KEYS", json.dumps(extra_keys))
    monkeypatch.setattr("institution.library_worker.start", lambda *args: None)
    app = create_app(collection, database, operator, "station")
    return app, data_dir, collection, manifest, database, operator


def _stop_all(app, cleanup):
    for name, stop in app.extensions.items():
        if name.startswith("stop_") and callable(stop):
            cleanup.callback(stop)


def _upload_all_chunks(client, auth, session_id: str, payload: bytes, chunk_bytes: int, *, retry_index=None):
    chunk_count = math.ceil(len(payload) / chunk_bytes)
    for index in range(chunk_count):
        start = index * chunk_bytes
        part = payload[start:start + chunk_bytes]
        digest = _sha256_bytes(part)
        if retry_index == index:
            # First simulate a corrupted chunk transfer and verify it fails closed.
            bad = client.put(
                f"/api/library/uploads/sessions/{session_id}/chunks/{index}",
                headers=auth | {"Content-Type": "application/octet-stream", "X-Chunk-SHA256": "0" * 64},
                data=part,
            )
            assert bad.status_code == 400
            # Upload clean chunk, then idempotently overwrite it once more.
            ok1 = client.put(
                f"/api/library/uploads/sessions/{session_id}/chunks/{index}",
                headers=auth | {"Content-Type": "application/octet-stream", "X-Chunk-SHA256": digest},
                data=part,
            )
            assert ok1.status_code == 200, ok1.get_data(as_text=True)
        resp = client.put(
            f"/api/library/uploads/sessions/{session_id}/chunks/{index}",
            headers=auth | {"Content-Type": "application/octet-stream", "X-Chunk-SHA256": digest},
            data=part,
        )
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert resp.get_json()["index"] == index
        assert resp.get_json()["sha256"] == digest


def test_chunked_new_upload_replace_version_and_alternate_audio(tmp_path, monkeypatch):
    app, data_dir, collection, manifest, database, operator = _make_app(tmp_path, monkeypatch)
    auth = {"Authorization": "Bearer " + operator}
    staging_root = data_dir / "upload_staging"
    clip_v1 = _make_multichunk_mp4(tmp_path / "v1.mp4", duration=4)
    clip_v2 = _make_multichunk_mp4(tmp_path / "v2.mp4", duration=5)
    dub_wav = _make_multichunk_wav(tmp_path / "es_dub.wav", duration=2)
    v1_bytes = clip_v1.read_bytes()
    v2_bytes = clip_v2.read_bytes()
    wav_bytes = dub_wav.read_bytes()
    v1_sha = _sha256_bytes(v1_bytes)
    v2_sha = _sha256_bytes(v2_bytes)
    wav_sha = _sha256_bytes(wav_bytes)

    with ExitStack() as cleanup:
        _stop_all(app, cleanup)
        client = app.test_client()

        # (1) Chunked new video upload across multiple chunks with mid-transfer retry.
        sess = client.post(
            "/api/library/uploads/sessions",
            headers=auth,
            json={
                "target": "upload",
                "filename": "Town Hall.mp4",
                "total_bytes": len(v1_bytes),
                "upload_id": str(uuid.uuid4()),
                "sha256": v1_sha,
            },
        )
        assert sess.status_code == 201, sess.get_data(as_text=True)
        sdata = sess.get_json()
        assert sdata["chunk_count"] >= 3
        sid = sdata["session_id"]
        _upload_all_chunks(client, auth, sid, v1_bytes, sdata["chunk_bytes"], retry_index=1)
        done = client.post(f"/api/library/uploads/sessions/{sid}/complete", headers=auth, json={})
        assert done.status_code == 201, done.get_data(as_text=True)
        receipt = done.get_json()
        uid = receipt["id"]
        assert receipt["poster_url"] == f"/media/poster/{uid}"
        assert not (staging_root / sid).exists()

        # Verify byte-identical original + valid JPEG poster.
        assert (collection / "objects" / v1_sha).read_bytes() == v1_bytes
        poster = client.get(f"/media/poster/{uid}", headers=auth)
        assert poster.status_code == 200
        assert poster.data[:2] == b"\xff\xd8"

        # (2) Chunked replace-video.
        versions_before = client.get(f"/api/library/work/{uid}/versions", headers=auth).get_json()
        current_key = versions_before[0]["key"]
        rsess = client.post(
            "/api/library/uploads/sessions",
            headers=auth,
            json={
                "target": "replace_version",
                "work_id": uid,
                "current": current_key,
                "filename": "Town Hall v2.mp4",
                "total_bytes": len(v2_bytes),
                "sha256": v2_sha,
            },
        )
        assert rsess.status_code == 201, rsess.get_data(as_text=True)
        rdata = rsess.get_json()
        assert rdata["chunk_count"] >= 3
        rsid = rdata["session_id"]
        _upload_all_chunks(client, auth, rsid, v2_bytes, rdata["chunk_bytes"], retry_index=0)
        rdone = client.post(f"/api/library/uploads/sessions/{rsid}/complete", headers=auth, json={})
        assert rdone.status_code == 200, rdone.get_data(as_text=True)
        new_key = rdone.get_json()["current"]
        assert new_key != current_key
        assert (collection / "objects" / v2_sha).read_bytes() == v2_bytes
        assert not (staging_root / rsid).exists()

        # (3) Chunked alternate audio.
        asess = client.post(
            "/api/library/uploads/sessions",
            headers=auth,
            json={
                "target": "alternate_audio",
                "work_id": uid,
                "filename": "spanish_dub.wav",
                "total_bytes": len(wav_bytes),
                "language": "es",
                "kind": "dubbed",
                "version": new_key,
                "revision": "",
                "sha256": wav_sha,
            },
        )
        assert asess.status_code == 201, asess.get_data(as_text=True)
        adata = asess.get_json()
        assert adata["chunk_count"] >= 3
        asid = adata["session_id"]
        _upload_all_chunks(client, auth, asid, wav_bytes, adata["chunk_bytes"], retry_index=2)
        adone = client.post(f"/api/library/uploads/sessions/{asid}/complete", headers=auth, json={})
        assert adone.status_code == 200, adone.get_data(as_text=True)
        tracks = adone.get_json()["tracks"]
        assert any(t["language"] == "es" and t["kind"] == "dubbed" and t["revision"] == wav_sha for t in tracks)
        dl = client.get(f"/api/library/work/{uid}/audio-tracks/dubbed/es", headers=auth)
        assert dl.status_code == 200
        assert dl.data == wav_bytes
        assert not (staging_root / asid).exists()

        with closing(sqlite3.connect(database)) as con:
            assert con.execute("SELECT COUNT(*) FROM library_upload_session").fetchone()[0] == 0
            assert con.execute("SELECT COUNT(*) FROM library_upload_session_chunk").fetchone()[0] == 0


def test_chunked_upload_async_transcode_preserved(tmp_path, monkeypatch):
    app, data_dir, collection, manifest, database, operator = _make_app(tmp_path, monkeypatch)
    monkeypatch.setenv("CUEPORCH_ASYNC_UPLOAD_TRANSCODE", "1")
    monkeypatch.setenv("CUEPORCH_ASYNC_TRANSCODE_MIN_BYTES", "1024")
    auth = {"Authorization": "Bearer " + operator}
    clip = _make_multichunk_mp4(tmp_path / "async.mp4", duration=4)
    payload = clip.read_bytes()
    with ExitStack() as cleanup:
        _stop_all(app, cleanup)
        client = app.test_client()
        sess = client.post(
            "/api/library/uploads/sessions",
            headers=auth,
            json={
                "target": "upload",
                "filename": "Async Brief.mp4",
                "total_bytes": len(payload),
                "upload_id": str(uuid.uuid4()),
            },
        )
        assert sess.status_code == 201
        sdata = sess.get_json()
        _upload_all_chunks(client, auth, sdata["session_id"], payload, sdata["chunk_bytes"])
        done = client.post(f"/api/library/uploads/sessions/{sdata['session_id']}/complete", headers=auth, json={})
        assert done.status_code == 201, done.get_data(as_text=True)
        receipt = done.get_json()
        uid = receipt["id"]
        assert receipt["transcode_status"] == "processing"
        assert receipt["poster_url"] == f"/media/poster/{uid}"
        deadline = time.time() + 30
        status = "processing"
        while time.time() < deadline:
            polled = client.get(f"/api/library/work/{uid}/transcode", headers=auth).get_json()
            status = polled["transcode_status"]
            if status == "ready":
                break
            time.sleep(0.2)
        assert status == "ready"
        poster = client.get(f"/media/poster/{uid}", headers=auth)
        assert poster.status_code == 200 and poster.data[:2] == b"\xff\xd8"


def test_chunked_upload_security_validation_and_abort_expiry(tmp_path, monkeypatch):
    other_key = secrets.token_urlsafe(32)
    app, data_dir, collection, manifest, database, operator = _make_app(
        tmp_path, monkeypatch, extra_keys={"other-staff": other_key}
    )
    auth = {"Authorization": "Bearer " + operator}
    other_auth = {"Authorization": "Bearer " + other_key}
    staging_root = data_dir / "upload_staging"
    payload = b"A" * (CHUNK_SIZE * 2 + 500)

    with ExitStack() as cleanup:
        _stop_all(app, cleanup)
        client = app.test_client()

        # Unauthorized creation fails closed.
        assert client.post(
            "/api/library/uploads/sessions",
            json={"target": "upload", "filename": "x.mp4", "total_bytes": 1000, "upload_id": str(uuid.uuid4())},
        ).status_code == 403

        # Unsupported extension / bad target fail closed.
        assert client.post(
            "/api/library/uploads/sessions",
            headers=auth,
            json={"target": "bogus", "filename": "x.mp4", "total_bytes": 1000},
        ).status_code == 400
        assert client.post(
            "/api/library/uploads/sessions",
            headers=auth,
            json={"target": "upload", "filename": "malware.exe", "total_bytes": 1000, "upload_id": str(uuid.uuid4())},
        ).status_code == 415

        # Path-traversal and malformed session IDs fail closed.
        for bad_id in ("..", "..%2Fsecret", "not-a-hex-id", "A" * 32, "0" * 31):
            assert client.get(f"/api/library/uploads/sessions/{bad_id}", headers=auth).status_code in (400, 404)
            assert client.put(
                f"/api/library/uploads/sessions/{bad_id}/chunks/0",
                headers=auth,
                data=b"abc",
            ).status_code in (400, 404)
            assert client.delete(f"/api/library/uploads/sessions/{bad_id}", headers=auth).status_code in (400, 404)

        # Valid session: test ownership, bounds, size mismatch, incomplete complete, abort.
        sess = client.post(
            "/api/library/uploads/sessions",
            headers=auth,
            json={
                "target": "upload",
                "filename": "guard.mp4",
                "total_bytes": len(payload),
                "upload_id": str(uuid.uuid4()),
            },
        )
        assert sess.status_code == 201
        sid = sess.get_json()["session_id"]

        # Another operator cannot read, upload chunks, complete, or delete someone else's session.
        assert client.get(f"/api/library/uploads/sessions/{sid}", headers=other_auth).status_code == 403
        assert client.put(
            f"/api/library/uploads/sessions/{sid}/chunks/0",
            headers=other_auth | {"Content-Type": "application/octet-stream"},
            data=payload[:CHUNK_SIZE],
        ).status_code == 403
        assert client.post(f"/api/library/uploads/sessions/{sid}/complete", headers=other_auth, json={}).status_code == 403
        assert client.delete(f"/api/library/uploads/sessions/{sid}", headers=other_auth).status_code == 403

        # Out-of-bounds chunk indices fail closed.
        assert client.put(
            f"/api/library/uploads/sessions/{sid}/chunks/3",
            headers=auth | {"Content-Type": "application/octet-stream"},
            data=b"x",
        ).status_code == 400
        assert client.put(
            f"/api/library/uploads/sessions/{sid}/chunks/-1",
            headers=auth | {"Content-Type": "application/octet-stream"},
            data=b"x",
        ).status_code in (400, 404)

        # Size mismatches (too short / too long) fail closed.
        assert client.put(
            f"/api/library/uploads/sessions/{sid}/chunks/0",
            headers=auth | {"Content-Type": "application/octet-stream"},
            data=payload[:CHUNK_SIZE - 1],
        ).status_code == 400
        assert client.put(
            f"/api/library/uploads/sessions/{sid}/chunks/0",
            headers=auth | {"Content-Type": "application/octet-stream"},
            data=b"B" * (CHUNK_SIZE + 1),
        ).status_code == 400

        # Upload only chunk 0 then attempt complete -> 400 missing chunks.
        assert client.put(
            f"/api/library/uploads/sessions/{sid}/chunks/0",
            headers=auth | {"Content-Type": "application/octet-stream"},
            data=payload[:CHUNK_SIZE],
        ).status_code == 200
        assert (staging_root / sid / "chunk-000000.part").is_file()
        assert client.post(f"/api/library/uploads/sessions/{sid}/complete", headers=auth, json={}).status_code == 400

        # Abort removes staging files and DB record.
        aborted = client.delete(f"/api/library/uploads/sessions/{sid}", headers=auth)
        assert aborted.status_code == 200
        assert not (staging_root / sid).exists()
        assert client.get(f"/api/library/uploads/sessions/{sid}", headers=auth).status_code == 404

        # Overall SHA-256 mismatch on complete fails closed and cleans up staging.
        bad_sha_sess = client.post(
            "/api/library/uploads/sessions",
            headers=auth,
            json={
                "target": "upload",
                "filename": "badsha.mp4",
                "total_bytes": len(payload),
                "upload_id": str(uuid.uuid4()),
                "sha256": "f" * 64,
            },
        ).get_json()
        bsid = bad_sha_sess["session_id"]
        _upload_all_chunks(client, auth, bsid, payload, bad_sha_sess["chunk_bytes"])
        assert client.post(f"/api/library/uploads/sessions/{bsid}/complete", headers=auth, json={}).status_code == 400
        assert not (staging_root / bsid).exists()

        # Expired session cleanup removes staging files and DB rows.
        exp_sess = client.post(
            "/api/library/uploads/sessions",
            headers=auth,
            json={
                "target": "upload",
                "filename": "stale.mp4",
                "total_bytes": len(payload),
                "upload_id": str(uuid.uuid4()),
            },
        ).get_json()
        esid = exp_sess["session_id"]
        assert client.put(
            f"/api/library/uploads/sessions/{esid}/chunks/0",
            headers=auth | {"Content-Type": "application/octet-stream"},
            data=payload[:CHUNK_SIZE],
        ).status_code == 200
        assert (staging_root / esid / "chunk-000000.part").is_file()
        with closing(sqlite3.connect(database)) as con, con:
            con.execute(
                "UPDATE library_upload_session SET expires_at=? WHERE session_id=?",
                (time.time() - 60, esid),
            )
        removed = app.extensions["cleanup_upload_sessions"]()
        assert removed == 1
        assert not (staging_root / esid).exists()


def test_browser_ui_chunked_upload_with_retry_and_cancel(tmp_path, monkeypatch):
    app, data_dir, collection, manifest, database, operator = _make_app(tmp_path, monkeypatch)
    clip = _make_multichunk_mp4(tmp_path / "browser_chunked.mp4", duration=4)
    clip_bytes = clip.read_bytes()
    clip_sha = _sha256_bytes(clip_bytes)
    staging_root = data_dir / "upload_staging"

    with ExitStack() as cleanup:
        _stop_all(app, cleanup)
        server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        cleanup.enter_context(service_worker(server))
        base = f"http://127.0.0.1:{server.server_port}"

        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            seen_sessions = []
            seen_chunks = []
            failed_once = {"chunk1": False}

            def intercept_chunk(route):
                url = route.request.url
                if route.request.method == "PUT" and "/chunks/1" in url and not failed_once["chunk1"]:
                    failed_once["chunk1"] = True
                    seen_chunks.append(("abort", url))
                    route.abort("failed")
                    return
                seen_chunks.append((route.request.method, url))
                route.continue_()

            def record_session(route):
                seen_sessions.append((route.request.method, route.request.url))
                route.continue_()

            page.route("**/api/library/uploads/sessions", record_session)
            page.route("**/api/library/uploads/sessions/*/chunks/*", intercept_chunk)
            page.add_init_script(
                f"sessionStorage.setItem('cueporchOperator', {json.dumps(operator)});"
                "window.__CUEPORCH_CHUNK_THRESHOLD__ = 32768;"
            )
            page.goto(base + "/operator/library")
            page.get_by_role("button", name="Load library").click()
            expect(page.locator("#result")).to_have_text("Library loaded.")

            page.locator("#uploadLibrary").click()
            page.locator("#libraryFiles").set_input_files(str(clip))
            expect(page.locator("#startUpload")).to_be_enabled()
            page.locator("#startUpload").click()
            expect(page.locator("#uploadStatus")).to_have_text("All files added.", timeout=30000)

            assert len(seen_sessions) >= 1
            assert failed_once["chunk1"] is True
            assert (collection / "objects" / clip_sha).read_bytes() == clip_bytes

            # Confirm staging directory is clean after completion.
            if staging_root.is_dir():
                assert list(staging_root.iterdir()) == []

            # Now verify Cancel button aborts an in-flight chunked upload and removes staging files.
            deleted_sessions = []

            def track_delete(route):
                if route.request.method == "DELETE":
                    deleted_sessions.append(route.request.url)
                route.continue_()

            def stall_chunk(route):
                if route.request.method == "PUT" and "/chunks/1" in route.request.url:
                    # Wait briefly until cancelled by the UI.
                    time.sleep(0.5)
                route.continue_()

            page.unroute("**/api/library/uploads/sessions/*/chunks/*")
            page.route("**/api/library/uploads/sessions/*", track_delete)
            page.route("**/api/library/uploads/sessions/*/chunks/*", stall_chunk)
            clip2 = _make_multichunk_mp4(tmp_path / "browser_cancel.mp4", duration=4)
            page.locator("#libraryFiles").set_input_files(str(clip2))
            page.locator("#startUpload").click()
            expect(page.locator("#cancelUpload")).to_be_visible(timeout=10000)
            page.locator("#cancelUpload").click()
            expect(page.locator("#uploadStatus")).to_have_text("Upload cancelled.", timeout=10000)
            assert len(deleted_sessions) >= 1
            if staging_root.is_dir():
                assert list(staging_root.iterdir()) == []
