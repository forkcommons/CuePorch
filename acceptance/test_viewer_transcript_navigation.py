"""Exercise keyboard seeking and active-line context in the Watch transcript."""

from contextlib import ExitStack
from io import BytesIO
import json
from secrets import token_hex, token_urlsafe
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from installed_audio_tracks import make_media
from institution import create_app
from test_drive_import import QuietHandler, service_worker


def test_transcript_marks_the_line_that_playback_reaches(tmp_path, monkeypatch):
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
        stack.enter_context(service_worker(service))
        base = f"http://127.0.0.1:{service.server_port}"
        client = app.test_client()
        privacy = {"visibility": "public", "embed": "anywhere", "domains": [], "download": False}
        with media.open("rb") as source:
            upload = client.post("/api/library/uploads", headers=auth, data={
                "file": (source, media.name), "upload_id": token_hex(16), "privacy": json.dumps(privacy),
            })
        assert upload.status_code == 201, upload.get_data(as_text=True)
        uid = upload.json["id"]
        work = f"/api/library/work/{uid}"
        version = client.get(work + "/languages", headers=auth).json["version"]
        content = (b"WEBVTT\n\n"
                   b"00:00:01.000 --> 00:00:02.400\nOpening the meeting\n\n"
                   b"00:00:02.500 --> 00:00:03.900\nSecond agenda item\n\n"
                   b"00:00:04.000 --> 00:00:05.900\nClosing remarks\n")
        upload = client.post(work + "/languages", headers=auth, data={
            "version": version, "language": "en", "kind": "captions",
            "track": (BytesIO(content), "cues.vtt"),
        })
        assert upload.status_code == 200, upload.get_data(as_text=True)

        playwright = stack.enter_context(sync_playwright())
        browser = stack.enter_context(chromium(playwright))
        page = browser.new_page()
        page.goto(base + f"/watch/work/{uid}")
        transcript = page.locator("[data-archive-transcript]")
        transcript.locator("summary").click()
        rows = transcript.get_by_role("listitem")
        expect(rows).to_have_count(3)
        video = page.locator("video")

        first = transcript.get_by_role("button", name="0:01")
        first.focus()
        page.keyboard.press("Enter")
        page.wait_for_function("() => document.querySelector('video').currentTime >= 1")
        expect(rows.nth(0)).to_have_attribute("aria-current", "true")
        assert first.evaluate("button => button === document.activeElement")
        expect(transcript.get_by_role("status")).to_have_text("")

        video.evaluate("video => { video.currentTime = 2.6; }")
        page.wait_for_function("() => document.querySelector('video').currentTime >= 2.5")
        expect(rows.nth(1)).to_have_attribute("aria-current", "true")
        expect(rows.nth(0)).not_to_have_attribute("aria-current", "true")

        # A visible reached line stays marked while the list is filtered.
        transcript.get_by_role("searchbox").fill("second")
        expect(rows).to_have_count(1)
        expect(rows.nth(0)).to_have_attribute("aria-current", "true")
        expect(rows.nth(0)).to_contain_text("Second agenda item")
        transcript.get_by_role("searchbox").fill("")
        expect(rows).to_have_count(3)

        # The playhead reaches the last line, which a filter can hide.
        video.evaluate("video => { video.currentTime = 4.5; }")
        page.wait_for_function("() => document.querySelector('video').currentTime >= 4.4")
        expect(rows.nth(2)).to_have_attribute("aria-current", "true")
        expect(rows.nth(2)).to_contain_text("Closing remarks")
        expect(rows.nth(1)).not_to_have_attribute("aria-current", "true")

        # Hiding the reached line leaves no line marked; clearing restores it.
        transcript.get_by_role("searchbox").fill("second")
        expect(rows).to_have_count(1)
        expect(rows.nth(0)).to_contain_text("Second agenda item")
        assert transcript.locator("li[aria-current]").count() == 0
        transcript.get_by_role("searchbox").fill("")
        expect(rows).to_have_count(3)
        expect(rows.nth(2)).to_have_attribute("aria-current", "true")
        expect(rows.nth(2)).to_contain_text("Closing remarks")

        # The Watch player keeps its no-download rule; this change adds no link.
        assert page.get_by_role("link", name="Download video").count() == 0
        assert urlsplit(page.url).path == f"/watch/work/{uid}"
