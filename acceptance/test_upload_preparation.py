"""Exercise preparation, release and inherited defaults through the Library uploader."""

from contextlib import ExitStack, closing
import hashlib
import json
import re
import secrets
import sqlite3
from threading import Event
import time

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from installed_versions import generate_replacement
from institution import create_app
from library_upload import prepare_screening
from test_drive_import import QuietHandler, service_worker


def test_preparation_reconciles_live_privacy_and_inherited_defaults(tmp_path, monkeypatch):
    collection = tmp_path / "collection"
    (collection / "objects").mkdir(parents=True)
    manifest = collection / "manifest.json"
    manifest.write_text(json.dumps(dict(institution="station", schema=1, works=[])), encoding="utf-8")
    database = tmp_path / "workspace.sqlite"
    operator = secrets.token_urlsafe(32)
    auth = {"Authorization": "Bearer " + operator}
    second_key = secrets.token_urlsafe(32)
    second = {"Authorization": "Bearer " + second_key}
    monkeypatch.setenv("CUEPORCH_OPERATOR_KEYS", json.dumps({"other-staff": second_key}))
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_PEERTUBE_ORIGIN", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args: None)
    monkeypatch.setattr("caption_adapter.command", lambda: (["local-caption-fixture"], {}))
    monkeypatch.setattr("caption_adapter.transcribe_caption", lambda *args, **kwargs: (
        b"WEBVTT\n\n00:00:00.100 --> 00:00:01.500\nLocal caption fixture.\n",
        b'{"engine":"fixture"}',
    ))
    converted, resume = Event(), Event()
    measured = {}

    def hold_after_real_encode(*args, **kwargs):
        result = prepare_screening(*args, **kwargs)
        if stage := kwargs.get("progress"):
            measured.update(duration=stage.get("duration"), ffmpeg=stage["path"].read_text(encoding="utf-8"))
            converted.set()
            assert resume.wait(50), "The browser did not complete its during-preparation edit."
        return result

    monkeypatch.setattr("library_upload.prepare_screening", hold_after_real_encode)
    clip = generate_replacement(tmp_path / "input.mp4", width=320)
    digest = hashlib.sha256(clip.read_bytes()).hexdigest()
    app = create_app(collection, database, operator, "station")
    client = app.test_client()
    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)

        def create_folder(name, parent=None):
            response = client.post("/api/library/folders", headers=auth,
                                   json={"name": name, "color": "#123456", "parent": parent})
            assert response.status_code == 201
            return response.json["id"]

        parent = create_folder("Programs")
        child = create_folder("Evening", parent)
        with clip.open("rb") as stream:
            seed = client.post("/api/library/uploads", headers=auth, data={
                "file": (stream, "Seed.mp4"), "upload_id": "11111111111111111111111111111111",
            })
        assert seed.status_code == 201, seed.get_data(as_text=True)
        source = seed.json["id"]
        for surface, name, values in [
            ("embed", "Embed layout", {"accent": "#903123", "show_title": True}),
            ("watch", "Video page", {"show_title": False, "show_chrome": False}),
            ("watch", "Evening theme", {"theme": "dark", "background": "#243046", "show_chrome": True}),
        ]:
            response = client.put(f"/api/library/work/{source}/appearance/{surface}", headers=auth,
                                  json=values | {"preset_name": name})
            assert response.status_code == 200, response.get_data(as_text=True)
        response = client.put(f"/api/library/folders/{parent}/privacy", headers=auth, json={"upload_metadata": {
            "page_preset": "Video page", "theme_preset": "Evening theme", "auto_caption_language": "en",
        }})
        assert response.status_code == 200
        response = client.put(f"/api/library/folders/{child}/privacy", headers=auth, json={"upload_metadata": {
            "hide_stats": True, "link_expiry_days": 7,
        }})
        assert response.status_code == 200

        server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        cleanup.enter_context(service_worker(server))
        cleanup.callback(resume.set)
        base = f"http://127.0.0.1:{server.server_port}"
        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            held = []

            def check_release_boundary(route):
                pending_work = next(item for item in json.loads(manifest.read_text())["works"] if item["title"] == "Evening news")
                resource = route.request.url.removeprefix(base)
                held.append((
                    client.get(f"/watch/work/{pending_work['id']}").status_code,
                    client.put(resource, json={"privacy": None}).status_code,
                    client.put(resource, headers=second, json={"privacy": None}).status_code,
                    client.put(resource, headers=auth, json={}).status_code,
                ))
                route.continue_()

            page.route("**/api/library/uploads/*/release", check_release_boundary)
            page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(operator)})")
            page.goto(base + "/operator/library")
            page.get_by_role("button", name="Load library").click()
            expect(page.locator("#result")).to_have_text("Library loaded.")
            page.locator("#uploadDefaults").click()
            defaults = page.get_by_role("dialog", name="Your upload defaults")
            defaults.locator("select[name=embed_preset]").select_option(label="Embed layout", timeout=7000)
            defaults.get_by_role("button", name="Save upload metadata").click()
            expect(defaults.get_by_role("status")).to_have_text("Upload metadata saved for new videos.")
            defaults.get_by_role("button", name="Close").click()

            page.get_by_role("button", name="Upload", exact=True).click()
            dialog = page.get_by_role("dialog", name="Upload files")
            dialog.get_by_label("Upload to").select_option(child)
            expect(dialog.locator("#uploadVisibility")).to_contain_text("Video default: private")
            dialog.get_by_text("Customize privacy for these videos", exact=True).click()
            dialog.get_by_label("Choose files").set_input_files({
                "name": "Evening news.mp4", "mimeType": "video/mp4", "buffer": clip.read_bytes(),
            })
            dialog.get_by_role("button", name="Upload selected files").click()
            try:
                assert converted.wait(15), "The conversion did not emit any final FFmpeg progress."
                assert measured["duration"] > 0 and "out_time_us=" in measured["ffmpeg"], measured
                expect(dialog.locator("#uploadFiles li")).to_contain_text(
                    re.compile(r"Optimizing media\.\.\. [1-9][0-9]?%"), timeout=8000,
                )
            except BaseException:
                resume.set()
                raise
            assert all(work["title"] != "Evening news" for work in json.loads(manifest.read_text())["works"])
            dialog.locator("select[name=visibility]").select_option("public")
            resume.set()
            expect(dialog.get_by_role("status")).to_have_text("All files added.", timeout=15000)
            expect(dialog.locator("#uploadFiles li")).to_contain_text("Added · public")
            assert held == [(404, 403, 404, 400)]

            works = json.loads(manifest.read_text())["works"]
            stored = next(work for work in works if work["title"] == "Evening news")
            work = stored["id"]
            assert (collection / "objects" / digest).read_bytes() == clip.read_bytes()
            assert any(item["role"] == "original" and item["sha256"] == digest for item in stored["files"])
            info = client.get(f"/api/library/work/{work}/share-link", headers=auth).json
            alias = info["alias"]["path"]
            assert info["alias"]["days"] == 7 and info["alias"]["expires"] > time.time() + 6 * 86400
            viewer = browser.new_page()
            viewer.goto(base + alias)
            assert viewer.locator("video").evaluate("async video => { video.muted=true; await video.play(); return video.videoWidth; }") == 320
            watch = client.get(f"/api/library/work/{work}/appearance/watch", headers=auth).json["settings"]
            embed = client.get(f"/api/library/work/{work}/appearance/embed", headers=auth).json["settings"]
            assert (watch["show_title"], watch["show_chrome"], watch["theme"], watch["background"]) == (False, True, "dark", "#243046")
            assert (embed["accent"], embed["show_title"]) == ("#903123", True)
            assert client.get(f"/api/viewer/likes/work/{work}").json["likes"] is None
            with closing(sqlite3.connect(database)) as con, con:
                con.execute("UPDATE library_share_alias SET expires=0 WHERE work=?", (work,))
            assert client.get(alias).status_code == 404
            assert client.get(info["watch"]).status_code == 200
            jobs_url = base + f"/api/library/work/{work}/caption-jobs"
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                jobs = page.request.get(jobs_url, headers=auth).json()["jobs"]
                if jobs and jobs[0]["state"] == "complete":
                    break
                time.sleep(0.15)
            assert jobs[0]["language"] == "en" and jobs[0]["state"] == "complete", jobs
            viewer.goto(base + info["watch"])
            track = viewer.locator('video track[srclang="en"][kind="captions"]')
            expect(track).to_have_count(1)
            cue_url = track.evaluate("(track) => track.src")
            captions = viewer.request.get(cue_url)
            assert captions.ok and b"Local caption fixture." in captions.body()

def test_future_upload_can_keep_only_decodable_viewing_copy(tmp_path, monkeypatch):
    from io import BytesIO
    from uuid import uuid4
    from media_tools import probe_video

    root = tmp_path / "library"
    (root / "objects").mkdir(parents=True)
    manifest = root / "manifest.json"
    manifest.write_text(json.dumps(dict(institution="station", schema=1, works=[])), encoding="utf8")
    clip = generate_replacement(tmp_path / "master.mp4", width=256).read_bytes()
    digest = hashlib.sha256(clip).hexdigest()
    operator = secrets.token_urlsafe(32)
    auth = {"Authorization": "Bearer " + operator}
    monkeypatch.setattr("institution.library_worker.start", lambda *args: None)
    app = create_app(root, tmp_path / "test.sqlite", operator, "station")
    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        client = app.test_client()
        uid = str(uuid4())
        def upload(identity, metadata):
            return client.post("/api/library/uploads", headers=auth, data={
                "upload_id": identity, "upload_metadata": json.dumps(metadata),
                "file": (BytesIO(clip), "master.mp4")})
        response = upload(uid, {"keep_source": False})
        assert response.status_code == 201, response.text
        item, = json.loads(manifest.read_text(encoding="utf8"))["works"]
        assert item["source_upload_sha256"] == digest
        assert not (root / "objects" / digest).exists()
        renditions = item["files"]
        assert [f["role"] for f in renditions] == ["playback"]
        assert probe_video(root / "objects" / renditions[0]["sha256"])["width"] == 256
        assert upload(uid, {"keep_source": True}).status_code == 200
        assert not (root / "objects" / digest).exists()
        assert upload(str(uuid4()), {}).status_code == 201
        assert (root / "objects" / digest).read_bytes() == clip
