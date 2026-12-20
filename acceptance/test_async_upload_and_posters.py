"""Test async background upload transcoding, poster extraction, privacy, and backfill."""

from contextlib import ExitStack, closing
from io import BytesIO
import json
import secrets
import sqlite3
from threading import Event
import time
import uuid

from installed_versions import generate_replacement
from institution import create_app
import library_thumbnail
import library_upload
from media_tools import format_duration


def _make_app(tmp_path, monkeypatch):
    collection = tmp_path / "collection"
    (collection / "objects").mkdir(parents=True)
    manifest = collection / "manifest.json"
    manifest.write_text(json.dumps(dict(institution="station", schema=1, works=[])), encoding="utf8")
    database = tmp_path / "workspace.sqlite"
    operator = secrets.token_urlsafe(32)
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_PEERTUBE_ORIGIN", "")
    monkeypatch.setenv("CUEPORCH_AUTO_BACKFILL_POSTERS", "0")
    monkeypatch.setattr("institution.library_worker.start", lambda *args: None)
    app = create_app(collection, database, operator, "station")
    return app, collection, manifest, database, operator


def _stop_all(app, cleanup):
    for name, stop in app.extensions.items():
        if name.startswith("stop_") and callable(stop):
            cleanup.callback(stop)


def test_format_duration_and_async_threshold(monkeypatch):
    assert format_duration(None) is None
    assert format_duration(-1) is None
    assert format_duration(float("nan")) is None
    assert format_duration(True) is None
    assert format_duration(0) == "0:00"
    assert format_duration(5.4) == "0:05"
    assert format_duration(178) == "2:58"
    assert format_duration(1008) == "16:48"
    assert format_duration(3725) == "1:02:05"

    monkeypatch.setenv("CUEPORCH_ASYNC_UPLOAD_TRANSCODE", "1")
    monkeypatch.setenv("CUEPORCH_ASYNC_TRANSCODE_MIN_SECONDS", "120")
    monkeypatch.setenv("CUEPORCH_ASYNC_TRANSCODE_MIN_BYTES", str(15 * 1024 * 1024))
    assert not library_upload.should_transcode_async("video", 1024, 2.0, None)
    assert not library_upload.should_transcode_async("video", 1024, 71.0, None)
    assert library_upload.should_transcode_async("video", 1024, 150.0, None)
    assert library_upload.should_transcode_async("video", 16 * 1024 * 1024, 2.0, None)
    assert not library_upload.should_transcode_async("video", 16 * 1024 * 1024, 150.0, {"phase": "optimizing"})
    assert not library_upload.should_transcode_async("audio", 16 * 1024 * 1024, 150.0, None)

    monkeypatch.setenv("CUEPORCH_ASYNC_UPLOAD_TRANSCODE", "0")
    assert not library_upload.should_transcode_async("video", 100 * 1024 * 1024, 3600.0, None)


def test_sync_upload_poster_duration_and_privacy(tmp_path, monkeypatch):
    app, collection, manifest, database, operator = _make_app(tmp_path, monkeypatch)
    auth = {"Authorization": "Bearer " + operator}
    clip = generate_replacement(tmp_path / "short.mp4", width=320)
    with ExitStack() as cleanup:
        _stop_all(app, cleanup)
        client = app.test_client()
        with clip.open("rb") as stream:
            uploaded = client.post(
                "/api/library/uploads",
                headers=auth,
                data={"upload_id": str(uuid.uuid4()), "file": (stream, "Council Brief.mp4")},
            )
        assert uploaded.status_code == 201, uploaded.get_data(as_text=True)
        receipt = uploaded.get_json()
        uid = receipt["id"]
        assert receipt["transcode_status"] == "ready"
        assert receipt["duration_seconds"] is not None and receipt["duration_seconds"] > 0
        assert receipt["duration_label"] == format_duration(receipt["duration_seconds"])
        assert receipt["poster_url"] == f"/media/poster/{uid}"

        # Poster must not pollute work["files"] role lists or library_thumbnail operator-choice rows.
        stored = next(w for w in json.loads(manifest.read_text(encoding="utf8"))["works"] if w["id"] == uid)
        assert sorted(f["role"] for f in stored["files"]) == ["original", "playback"]
        assert stored.get("poster")
        with closing(sqlite3.connect(database)) as con:
            assert con.execute("SELECT object FROM library_thumbnail WHERE work=?", (uid,)).fetchone() is None

        # Private video poster must NEVER leak to anonymous callers.
        assert client.get(f"/media/poster/{uid}").status_code == 404
        staff_poster = client.get(f"/media/poster/{uid}", headers=auth)
        assert staff_poster.status_code == 200
        assert staff_poster.mimetype == "image/jpeg"
        assert staff_poster.data[:2] == b"\xff\xd8"
        assert "no-store" in (staff_poster.headers.get("Cache-Control") or "").lower()
        assert "private" in (staff_poster.headers.get("Cache-Control") or "").lower()

        # Password-protected video poster must NEVER leak to anonymous callers.
        pw = client.put(
            f"/api/library/work/{uid}/privacy",
            headers=auth,
            json={
                "visibility": "password",
                "embed": "disabled",
                "password": "test-password-1234",
            },
        )
        assert pw.status_code == 200, pw.get_data(as_text=True)
        assert client.get(f"/media/poster/{uid}").status_code == 404
        locked_html = client.get(f"/watch/work/{uid}").get_data(as_text=True)
        assert f"/media/poster/{uid}" not in locked_html

        # Public video poster & duration render cleanly on / and /watch and /media/poster/<uid>.
        pub = client.put(
            f"/api/library/work/{uid}/privacy",
            headers=auth,
            json={"visibility": "public", "embed": "anywhere"},
        )
        assert pub.status_code == 200, pub.get_data(as_text=True)
        anon_poster = client.get(f"/media/poster/{uid}")
        assert anon_poster.status_code == 200
        assert anon_poster.mimetype == "image/jpeg"
        assert anon_poster.data[:2] == b"\xff\xd8"
        assert anon_poster.headers.get("X-Content-Type-Options") == "nosniff"

        catalog_html = client.get("/watch").get_data(as_text=True)
        assert "/watch-cover/work/" in catalog_html
        assert f'<span class="watch-duration">{receipt["duration_label"]}</span>' in catalog_html

        # Library API exposes new fields cleanly.
        listing = client.get("/api/library", headers=auth).get_json()
        row = next(item for item in listing if item["id"] == uid)
        assert row["poster_url"] == f"/media/poster/{uid}"
        assert row["duration_label"] == receipt["duration_label"]
        assert row["transcode_status"] == "ready"

        # Deleted video poster returns 404 even for operators.
        with closing(sqlite3.connect(database)) as con, con:
            deletion_id = str(uuid.uuid4())
            con.execute(
                "INSERT INTO library_deletion(id, kind, item, title, actor, deleted_at, state) "
                "VALUES(?, 'work', ?, 'Council Brief', 'operator', ?, 'deleted')",
                (deletion_id, uid, time.time()),
            )
            con.execute(
                "INSERT INTO library_deleted_item(kind, item, deletion) VALUES('work', ?, ?)",
                (uid, deletion_id),
            )
        assert client.get(f"/media/poster/{uid}").status_code == 404
        assert client.get(f"/media/poster/{uid}", headers=auth).status_code == 404


def test_async_background_transcode_lifecycle_and_keep_source_false(tmp_path, monkeypatch):
    app, collection, manifest, database, operator = _make_app(tmp_path, monkeypatch)
    auth = {"Authorization": "Bearer " + operator}
    monkeypatch.setenv("CUEPORCH_ASYNC_UPLOAD_TRANSCODE", "1")
    monkeypatch.setenv("CUEPORCH_ASYNC_TRANSCODE_MIN_SECONDS", "0")
    monkeypatch.setenv("CUEPORCH_ASYNC_TRANSCODE_MIN_BYTES", "999999999")
    started, release = Event(), Event()
    real_prepare = library_upload.prepare_screening

    def gated_prepare(*args, **kwargs):
        started.set()
        assert release.wait(20), "Test did not release background transcode gate."
        return real_prepare(*args, **kwargs)

    monkeypatch.setattr("library_upload.prepare_screening", gated_prepare)
    clip = generate_replacement(tmp_path / "long_sim.mp4", width=320)
    clip_bytes = clip.read_bytes()

    with ExitStack() as cleanup:
        _stop_all(app, cleanup)
        cleanup.callback(release.set)
        client = app.test_client()

        t0 = time.monotonic()
        uploaded = client.post(
            "/api/library/uploads",
            headers=auth,
            data={
                "upload_id": str(uuid.uuid4()),
                "upload_metadata": json.dumps({"keep_source": False}),
                "file": (BytesIO(clip_bytes), "Civic Hearing.mp4"),
            },
        )
        elapsed = time.monotonic() - t0
        assert uploaded.status_code == 201, uploaded.get_data(as_text=True)
        assert elapsed < 10, f"Async upload blocked for {elapsed:.2f}s"
        receipt = uploaded.get_json()
        uid = receipt["id"]
        assert receipt["transcode_status"] == "processing"
        assert receipt["poster_url"] == f"/media/poster/{uid}"
        assert receipt["duration_seconds"] is not None and receipt["duration_seconds"] > 0

        # Background worker entered prepare_screening while HTTP response already returned.
        assert started.wait(10), "Background transcode worker did not start."
        status = client.get(f"/api/library/work/{uid}/transcode", headers=auth).get_json()
        assert status["transcode_status"] == "processing"
        # Poster is ALREADY available while transcoding is still running.
        assert client.get(f"/media/poster/{uid}", headers=auth).status_code == 200

        release.set()
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            status = client.get(f"/api/library/work/{uid}/transcode", headers=auth).get_json()
            if status["transcode_status"] == "ready":
                break
            time.sleep(0.1)
        assert status["transcode_status"] == "ready", status

        stored = next(w for w in json.loads(manifest.read_text(encoding="utf8"))["works"] if w["id"] == uid)
        assert [f["role"] for f in stored["files"]] == ["playback"]
        assert stored["transcode_status"] == "ready"
        assert not (collection / "objects" / stored["source_upload_sha256"]).exists()


def test_async_background_transcode_failure_recorded(tmp_path, monkeypatch):
    app, collection, manifest, database, operator = _make_app(tmp_path, monkeypatch)
    auth = {"Authorization": "Bearer " + operator}
    monkeypatch.setenv("CUEPORCH_ASYNC_UPLOAD_TRANSCODE", "1")
    monkeypatch.setenv("CUEPORCH_ASYNC_TRANSCODE_MIN_SECONDS", "0")

    def fail_prepare(*args, **kwargs):
        raise ValueError("synthetic encoder failure")

    monkeypatch.setattr("library_upload.prepare_screening", fail_prepare)
    clip = generate_replacement(tmp_path / "fail_sim.mp4", width=320)

    with ExitStack() as cleanup:
        _stop_all(app, cleanup)
        client = app.test_client()
        with clip.open("rb") as stream:
            uploaded = client.post(
                "/api/library/uploads",
                headers=auth,
                data={"upload_id": str(uuid.uuid4()), "file": (stream, "Broken Encode.mp4")},
            )
        assert uploaded.status_code == 201
        uid = uploaded.get_json()["id"]
        deadline = time.monotonic() + 15
        status = {}
        while time.monotonic() < deadline:
            status = client.get(f"/api/library/work/{uid}/transcode", headers=auth).get_json()
            if status["transcode_status"] == "failed":
                break
            time.sleep(0.1)
        assert status["transcode_status"] == "failed", status
        assert "synthetic encoder failure" in (status.get("error") or "")


def test_backfill_posters_and_durations_is_idempotent(tmp_path, monkeypatch):
    app, collection, manifest, database, operator = _make_app(tmp_path, monkeypatch)
    auth = {"Authorization": "Bearer " + operator}
    clip = generate_replacement(tmp_path / "legacy.mp4", width=320)

    with ExitStack() as cleanup:
        _stop_all(app, cleanup)
        client = app.test_client()
        with clip.open("rb") as stream:
            uploaded = client.post(
                "/api/library/uploads",
                headers=auth,
                data={"upload_id": str(uuid.uuid4()), "file": (stream, "Legacy Broadcast.mp4")},
            )
        assert uploaded.status_code == 201
        uid = uploaded.get_json()["id"]

        # Simulate a legacy uploaded work missing poster & duration metadata.
        data = json.loads(manifest.read_text(encoding="utf8"))
        for item in data["works"]:
            if item["id"] == uid:
                item.pop("poster", None)
                item["duration_seconds"] = None
        manifest.write_text(json.dumps(data), encoding="utf8")
        with closing(sqlite3.connect(database)) as con, con:
            con.execute("DELETE FROM library_thumbnail WHERE work=?", (uid,))
        assert client.get(f"/media/poster/{uid}", headers=auth).status_code == 404

        from contextlib import contextmanager

        @contextmanager
        def tx(write=True):
            with closing(sqlite3.connect(database, timeout=30)) as con:
                con.row_factory = sqlite3.Row
                if write:
                    with con:
                        yield con
                else:
                    yield con

        first = library_thumbnail.backfill_posters_and_durations(collection, tx)
        assert first["posters_created"] == 1 and first["durations_updated"] == 1, first
        poster_resp = client.get(f"/media/poster/{uid}", headers=auth)
        assert poster_resp.status_code == 200 and poster_resp.data[:2] == b"\xff\xd8"

        # Running again is strictly idempotent.
        second = library_thumbnail.backfill_posters_and_durations(collection, tx)
        assert second["posters_created"] == 0 and second["durations_updated"] == 0 and second["skipped"] == 1, second

        # Backfill must not overwrite an operator-selected custom thumbnail.
        custom = client.post(
            f"/api/library/work/{uid}/thumbnail",
            headers=auth,
            json={"media": json.loads(manifest.read_text(encoding="utf8"))["works"][0]["files"][0]["sha256"], "seconds": 0.5},
        )
        assert custom.status_code == 204
        with closing(sqlite3.connect(database)) as con:
            before_obj = con.execute("SELECT object FROM library_thumbnail WHERE work=?", (uid,)).fetchone()[0]
        data = json.loads(manifest.read_text(encoding="utf8"))
        for item in data["works"]:
            if item["id"] == uid:
                item.pop("poster", None)
                item["duration_seconds"] = None
        manifest.write_text(json.dumps(data), encoding="utf8")
        third = library_thumbnail.backfill_posters_and_durations(collection, tx)
        assert third["posters_created"] == 0 and third["durations_updated"] == 1, third
        with closing(sqlite3.connect(database)) as con:
            after_obj = con.execute("SELECT object FROM library_thumbnail WHERE work=?", (uid,)).fetchone()[0]
        assert after_obj == before_obj
