"""Deliver alternate audio to direct file links without widening access."""

import json
import secrets
import time
import uuid
from contextlib import ExitStack

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

import installed_editing
from browser import chromium
from installed_audio_tracks import make_media
from institution import create_app
from test_drive_import import QuietHandler, service_worker


def test_direct_links_deliver_alternate_audio(tmp_path, monkeypatch):
    """A public embeddable cut exposes each alternate track as its own MP4.

    The track is uploaded through the real Languages route, file links are
    prepared through the real API and worker, and the alternate URL is read
    back byte for byte. Removing the track or revoking the links stops the
    track URL, matching the cut and sharing boundaries of the video links.
    """
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text(
        json.dumps({"institution": "station", "schema": 1, "works": []}),
        encoding="utf-8",
    )
    db = tmp_path / "workspace.sqlite"
    operator = secrets.token_urlsafe(32)
    monkeypatch.setattr("institution.library_worker.start", lambda *a, **k: None)
    app = create_app(root, db, operator, "station")
    master = tmp_path / "fixture.mp4"
    installed_editing.fixture(master)
    dubbed = make_media(tmp_path / "dubbed.wav", 880)
    auth = {"Authorization": "Bearer " + operator}
    privacy = {"visibility": "public", "embed": "anywhere", "domains": [], "download": True}

    with ExitStack() as stack:
        for name, callback in list(app.extensions.items()):
            if name.startswith("stop_"):
                stack.callback(callback)
        client = app.test_client()

        with master.open("rb") as stream:
            upload = client.post(
                "/api/library/uploads",
                headers=auth,
                data={
                    "file": (stream, "Accessible.mp4", "video/mp4"),
                    "upload_id": uuid.uuid4().hex,
                    "privacy": json.dumps(privacy),
                },
                content_type="multipart/form-data",
            )
        assert upload.status_code in (200, 201, 202), upload.data
        uid = upload.get_json()["id"]
        put = client.put(f"/api/library/work/{uid}/privacy", headers=auth,
                         data=json.dumps(privacy), content_type="application/json")
        assert put.status_code == 200, put.data

        tracks = client.get(f"/api/library/work/{uid}/audio-tracks", headers=auth)
        assert tracks.status_code == 200, tracks.data
        version = tracks.get_json()["version"]
        with dubbed.open("rb") as stream:
            added = client.post(
                f"/api/library/work/{uid}/audio-tracks",
                headers=auth,
                data={"track": (stream, "dubbed.wav", "audio/wav"), "language": "es",
                      "kind": "dubbed", "version": version},
                content_type="multipart/form-data",
            )
        assert added.status_code == 200, added.data
        added_track = next(item for item in added.get_json()["tracks"]
                           if (item["language"], item["kind"]) == ("es", "dubbed"))
        digest, source_revision = added_track["digest"], added_track["revision"]

        state = client.get(f"/api/library/work/{uid}/file-links", headers=auth).get_json()
        assert state.get("state") == "available", state
        assert "audio" not in state

        posted = client.post(f"/api/library/work/{uid}/file-links", headers=auth,
                             data=json.dumps({"version": state["version"]}),
                             content_type="application/json")
        assert posted.status_code in (200, 202), posted.data

        ready = None
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            current = client.get(f"/api/library/work/{uid}/file-links", headers=auth).get_json()
            assert current.get("state") != "failed", current
            if current.get("state") == "ready":
                ready = current
                break
            time.sleep(0.5)
        assert ready is not None, current

        assert [(track["language"], track["kind"]) for track in ready["audio"]] == [("es", "dubbed")]
        track_links = ready["audio"][0]
        assert track_links["label"] == "es · Dubbed audio"

        played = client.get(track_links["play"])
        assert played.status_code == 200, played.status_code
        assert played.headers["Content-Type"] == "video/mp4"
        assert played.get_data() == (root / "objects" / digest).read_bytes()

        downloaded = client.get(track_links["download"])
        assert downloaded.status_code == 200, downloaded.status_code
        assert "video-es-dubbed.mp4" in downloaded.headers["Content-Disposition"]
        assert downloaded.get_data() == played.get_data()

        removed = client.delete(
            f"/api/library/work/{uid}/audio-tracks/dubbed/es", headers=auth,
            data=json.dumps({"version": version, "revision": source_revision}),
            content_type="application/json",
        )
        assert removed.status_code == 200, removed.data
        assert client.get(track_links["play"]).status_code == 404

        # A new track appears through the same prepared links without a rerender,
        # because the link follows the current cut's tracks.
        with dubbed.open("rb") as stream:
            readded = client.post(
                f"/api/library/work/{uid}/audio-tracks",
                headers=auth,
                data={"track": (stream, "described.wav", "audio/wav"), "language": "en",
                      "kind": "description", "version": version},
                content_type="multipart/form-data",
            )
        assert readded.status_code == 200, readded.data
        refreshed = client.get(f"/api/library/work/{uid}/file-links", headers=auth).get_json()
        assert [(track["language"], track["kind"]) for track in refreshed["audio"]] == [("en", "description")]
        assert client.get(refreshed["audio"][0]["play"]).status_code == 200

        revoked = client.delete(f"/api/library/work/{uid}/file-links", headers=auth,
                                data=json.dumps({"id": refreshed["id"]}), content_type="application/json")
        assert revoked.status_code == 204, revoked.data
        assert client.get(refreshed["audio"][0]["play"]).status_code == 404


def test_rebuilt_file_links_page_offers_prepared_alternate_audio(tmp_path):
    """The page built from the TypeScript source shows and serves a prepared track.

    The API-level test above proves the track URLs. This one proves the visible
    panel comes from `ui/video_file_links.ts`, so a normal `tsc` build keeps it:
    the prepared track is listed, its Play link loads media in the browser, and
    the Download link the policy permits saves the same MP4.
    """
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text(
        json.dumps({"institution": "station", "schema": 1, "works": []}),
        encoding="utf-8",
    )
    db = tmp_path / "workspace.sqlite"
    operator = secrets.token_urlsafe(32)
    app = create_app(root, db, operator, "station")
    master = tmp_path / "fixture.mp4"
    installed_editing.fixture(master)
    dubbed = make_media(tmp_path / "dubbed.wav", 880)
    auth = {"Authorization": "Bearer " + operator}
    privacy = {"visibility": "public", "embed": "anywhere", "domains": [], "download": True}

    with ExitStack() as stack:
        for name, callback in list(app.extensions.items()):
            if name.startswith("stop_"):
                stack.callback(callback)
        client = app.test_client()

        with master.open("rb") as stream:
            upload = client.post(
                "/api/library/uploads",
                headers=auth,
                data={
                    "file": (stream, "Accessible.mp4", "video/mp4"),
                    "upload_id": uuid.uuid4().hex,
                    "privacy": json.dumps(privacy),
                },
                content_type="multipart/form-data",
            )
        assert upload.status_code in (200, 201, 202), upload.data
        uid = upload.get_json()["id"]
        put = client.put(f"/api/library/work/{uid}/privacy", headers=auth,
                         data=json.dumps(privacy), content_type="application/json")
        assert put.status_code == 200, put.data

        version = client.get(f"/api/library/work/{uid}/audio-tracks", headers=auth).get_json()["version"]
        with dubbed.open("rb") as stream:
            added = client.post(
                f"/api/library/work/{uid}/audio-tracks",
                headers=auth,
                data={"track": (stream, "dubbed.wav", "audio/wav"), "language": "es",
                      "kind": "dubbed", "version": version},
                content_type="multipart/form-data",
            )
        assert added.status_code == 200, added.data

        state = client.get(f"/api/library/work/{uid}/file-links", headers=auth).get_json()
        assert state.get("state") == "available", state
        posted = client.post(f"/api/library/work/{uid}/file-links", headers=auth,
                             data=json.dumps({"version": state["version"]}),
                             content_type="application/json")
        assert posted.status_code in (200, 202), posted.data

        ready = None
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            current = client.get(f"/api/library/work/{uid}/file-links", headers=auth).get_json()
            assert current.get("state") != "failed", current
            if current.get("state") == "ready":
                ready = current
                break
            time.sleep(0.5)
        assert ready is not None, current
        track = ready["audio"][0]
        assert track["label"] == "es · Dubbed audio"

        service = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        stack.enter_context(service_worker(service))
        base = f"http://127.0.0.1:{service.server_port}"

        with sync_playwright() as playwright:
            browser = chromium(playwright)
            page = browser.new_page()
            page.goto(f"{base}/operator/videos/{uid}/file-links")
            page.get_by_label("Operator credential").fill(operator)
            page.get_by_role("button", name="Open video file links").click()

            panel = page.locator("#fileLinkAudio")
            expect(panel).to_be_visible()
            expect(panel).to_contain_text("Each track is delivered as its own MP4")

            play = panel.get_by_role("link", name="Play es · Dubbed audio MP4")
            expect(play).to_be_visible()
            href = play.get_attribute("href")
            assert href and href.endswith(f"/file-links/{ready['id']}/audio/dubbed/es"), href

            duration = page.evaluate("""async src => {
                const video = document.createElement('video');
                video.muted = true;
                const loaded = new Promise((resolve, reject) => {
                    video.addEventListener('loadedmetadata', resolve, {once: true});
                    video.addEventListener('error', reject, {once: true});
                });
                video.src = src;
                await loaded;
                return video.duration;
            }""", href)
            assert duration > 0, duration

            download = panel.get_by_role("link", name="Download es · Dubbed audio MP4")
            expect(download).to_be_visible()
            saved = page.request.get(download.get_attribute("href"))
            assert saved.status == 200, saved.status
            assert "video-es-dubbed.mp4" in saved.headers["content-disposition"]
            assert saved.headers["content-type"].startswith("video/mp4")
