"""Exercise presentation settings and signed transcript access on real player routes."""

from contextlib import ExitStack
from http.server import ThreadingHTTPServer
from io import BytesIO
import json
import re
from secrets import token_hex, token_urlsafe
import sqlite3
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from installed_audio_tracks import make_media
from installed_embed_builder import PublisherPage
from institution import create_app
from test_drive_import import QuietHandler, service_worker


def test_publisher_controls_keep_surface_and_media_rights_independent(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    media = make_media(tmp_path / "public.mp4", 440, video=True)
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text('{"institution":"station","schema":1,"works":[]}')
    database = tmp_path / "station.sqlite"
    token = token_urlsafe(32)
    auth = {"Authorization": "Bearer " + token}
    app = create_app(root, database, token, "station")
    with ExitStack() as stack:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                stack.callback(stop)
        service = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        publisher = ThreadingHTTPServer(("127.0.0.1", 0), PublisherPage)
        for server in service, publisher:
            stack.enter_context(service_worker(server))
        base = f"http://127.0.0.1:{service.server_port}"
        site = f"http://127.0.0.1:{publisher.server_port}"
        client = app.test_client()
        privacy = {"visibility": "public", "embed": "anywhere", "domains": [], "download": True}
        with media.open("rb") as source:
            upload = client.post("/api/library/uploads", headers=auth, data={
                "file": (source, media.name), "upload_id": token_hex(16), "privacy": json.dumps(privacy),
            })
        assert upload.status_code == 201, upload.get_data(as_text=True)
        uid = upload.json["id"]
        work = f"/api/library/work/{uid}"
        version = client.get(work + "/languages", headers=auth).json["version"]
        for language, text in (("en", b"<b>Trustee</b> meeting"), ("es", b"Cue en castellano")):
            content = b"WEBVTT\n\n00:00:01.100 --> 00:00:01.800\n" + text + b"\n"
            upload = client.post(work + "/languages", headers=auth, data={
                "version": version, "language": language, "kind": "captions",
                "track": (BytesIO(content), "test.vtt"),
            })
            assert upload.status_code == 200, upload.get_data(as_text=True)

        # Actual records from the old schema did not carry the new switches.
        with sqlite3.connect(database) as db:
            db.execute("INSERT INTO video_appearance_preset VALUES(?,?,?)",
                       ("embed", "Old embed", json.dumps({"logo": None, "remote_playback": False, "volume": False})))
        old = client.get(work + "/appearance/embed", headers=auth).json["presets"][0]["settings"]
        assert old["remote_playback"] is old["airplay"] is old["chromecast"] is old["volume"] is False
        assert old["quality"] is old["transcript"] is True
        assert client.put(work + "/appearance/embed", headers=auth, json={"quality": "false"}).status_code == 400

        playwright = stack.enter_context(sync_playwright())
        browser = stack.enter_context(chromium(playwright))
        editor = browser.new_page()
        editor.goto(f"{base}/operator/videos/{uid}/appearance")
        editor.locator("#appearanceKey").fill(token)
        editor.locator("#identify [type=submit]").click()
        expect(editor.locator("#appearanceEditor")).to_be_visible()
        editor.get_by_label("Like", exact=True).uncheck()
        editor.get_by_label("Download", exact=True).uncheck()
        editor.get_by_label("Show the selected language in the captions label").check()
        with editor.expect_response(lambda response: response.url.endswith("/appearance/watch")
                                    and response.request.method == "PUT") as saved:
            editor.get_by_role("button", name="Save appearance").click()
        assert saved.value.request.post_data_json["like"] is False
        assert saved.value.json()["settings"]["like"] is False
        expect(editor.locator("#appearanceMessage")).to_have_text("Appearance saved.")
        publisher.code = f'<iframe src="{base}/embed/work/{uid}"></iframe>'
        editor.get_by_label("Player surface").select_option("embed")
        editor.get_by_label("Saved preset").select_option("Old embed")
        expect(editor.get_by_label("Volume", exact=True)).not_to_be_checked()
        editor.get_by_label("Transcript", exact=True).uncheck()
        editor.get_by_label("Share link", exact=True).uncheck()
        editor.get_by_role("button", name="Save appearance").click()
        expect(editor.locator("#appearanceMessage")).to_have_text("Appearance saved.")

        page = browser.new_page()
        page.goto(base + f"/watch/work/{uid}")
        expect(page.locator("[data-like-toggle]")).to_have_count(0)
        expect(page.get_by_role("button", name="Add to collection")).to_be_visible()
        expect(page.get_by_role("link", name="Download video")).to_have_count(0)
        page.get_by_role("button", name="Share video", exact=True).click()
        expect(page.get_by_label("Video link")).to_have_value(base + f"/watch/work/{uid}")
        dialog = page.get_by_role("dialog")
        expect(dialog).to_be_visible()
        for name in ("Email", "Bluesky", "Threads", "Pinterest", "Reddit", "WhatsApp", "Text message"):
            expect(dialog.get_by_role("link", name=name, exact=True)).to_be_visible()
        assert "bsky.app/intent/compose" in dialog.get_by_role("link", name="Bluesky").get_attribute("href")
        page.get_by_role("button", name="Copy link").click()
        expect(page.get_by_role("dialog").get_by_role("status")).to_have_text(
            re.compile("Copied|Selected"))
        page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()
        watch_video = page.locator("video")
        watch_video_url = watch_video.get_attribute("src")
        assert client.get(watch_video_url + "?download=1", headers={"Range": "bytes=0-63"}).status_code == 206
        page.get_by_role("combobox", name="Captions").select_option("0")
        expect(page.get_by_role("combobox", name="Captions · English")).to_be_visible()
        transcript = page.locator("[data-archive-transcript]")
        transcript.locator("summary").click()
        expect(transcript.locator("ol")).to_contain_text("Trustee meeting")
        transcript.get_by_role("button", name="0:01").click()
        assert watch_video.evaluate("v => v.currentTime") == 1.1
        transcript.get_by_label("Transcript language").select_option(label="es")
        expect(transcript.locator("ol")).to_contain_text("Cue en castellano")
        transcript.get_by_role("searchbox").fill("trustee")
        expect(transcript.get_by_role("status")).to_have_text("No matching transcript lines.")
        transcript_url = transcript.locator("select").input_value()

        page.goto(site)
        frame = page.frame_locator("iframe")
        expect(frame.locator("[data-archive-transcript]")).to_have_count(0)
        expect(frame.get_by_text("Share video", exact=True)).to_have_count(0)
        expect(frame.get_by_text("Embed video", exact=True)).to_be_visible()
        expect(frame.get_by_role("link", name="Download video")).to_be_visible()
        assert frame.locator("video").evaluate("async v => {await v.play(); return v.videoWidth;}") == 256

        watch_style = work + "/appearance/watch"
        settings = client.get(watch_style, headers=auth).json["settings"]
        assert client.put(watch_style, headers=auth, json=settings | {"hide_engagement": True}).status_code == 200
        page.goto(base + f"/watch/work/{uid}")
        expect(page.locator("[data-save-toggle], [data-collect-open], [data-archive-transcript]")).to_have_count(0)
        expect(page.get_by_text("Share video", exact=True)).to_have_count(0)
        expect(page.get_by_role("button", name="Play", exact=True)).to_be_visible()
        page.goto(site)
        expect(frame.get_by_text("Embed video", exact=True)).to_be_visible()

        restricted = privacy | {"embed": "domains", "domains": [urlsplit(site).netloc], "download": False}
        assert client.put(work + "/privacy", headers=auth, json=restricted).status_code == 200
        page.reload()
        expect(frame.get_by_text("Embed video", exact=True)).to_have_count(0)
        assert client.get(f"/embed/work/{uid}", headers={
            "Sec-Fetch-Dest": "iframe", "Referer": "https://elsewhere.example.invalid",
        }).status_code == 403
        assert client.get(transcript_url).status_code == 404
        assert client.get(watch_video_url + "?download=1").status_code == 404
