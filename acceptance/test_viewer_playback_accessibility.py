"""Verify keyboard focus and state survive viewer track selection."""

from contextlib import ExitStack
import json
from secrets import token_hex, token_urlsafe

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from installed_audio_tracks import make_media
from institution import create_app
from test_drive_import import QuietHandler, service_worker


def test_audio_track_switch_keeps_focus_captions_and_position(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    media = make_media(tmp_path / "original.mp4", 440, video=True)
    dub = make_media(tmp_path / "dub.wav", 880)
    collection = tmp_path / "collection"
    (collection / "objects").mkdir(parents=True)
    (collection / "manifest.json").write_text('{"institution":"station","schema":1,"works":[]}', encoding="utf8")
    operator = token_urlsafe(32)
    auth = {"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1"}
    app = create_app(collection, tmp_path / "station.sqlite", operator, "station")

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
            uploaded = client.post("/api/library/uploads", headers=auth, data={
                "file": (source, media.name), "upload_id": token_hex(16), "privacy": json.dumps(privacy),
            })
        assert uploaded.status_code == 201, uploaded.get_data(as_text=True)
        uid = uploaded.get_json()["id"]
        work = f"/api/library/work/{uid}"
        languages = work + "/languages"
        version = client.get(languages, headers=auth).get_json()["version"]
        captions = tmp_path / "captions.vtt"
        captions.write_bytes(b"WEBVTT\n\n00:00:00.200 --> 00:00:03.000\nAccessible caption fixture\n")
        for path, endpoint, fields in (
            (captions, languages, {"language": "en", "kind": "captions"}),
            (dub, work + "/audio-tracks", {"language": "es", "kind": "dubbed"}),
        ):
            with path.open("rb") as stream:
                response = client.post(endpoint, headers=auth,
                                       data={"version": version, "track": (stream, path.name), **fields})
            assert response.status_code in (200, 201), response.get_data(as_text=True)
        appearance = work + "/appearance/watch"
        settings = client.get(appearance, headers=auth).get_json()["settings"]
        assert client.put(appearance, headers=auth, json=settings).status_code == 200

        with sync_playwright() as playwright:
            browser = chromium(playwright)
            page = browser.new_page()
            page.goto(f"{base}/watch/work/{uid}")
            video = page.locator("video")
            expect(video).to_be_visible()
            caption_picker = page.get_by_role("combobox", name="Captions", exact=True)
            audio_picker = page.get_by_role("combobox", name="Audio track", exact=True)
            expect(caption_picker).to_be_visible()
            expect(audio_picker).to_be_visible()
            expect(audio_picker).to_have_value("original")

            caption_picker.focus()
            caption_picker.press("ArrowDown")
            expect(caption_picker).to_have_value("0")
            page.wait_for_function("document.querySelector('video').textTracks[0].mode === 'showing'")

            video.evaluate("""video => new Promise(resolve => {
                const finish = () => resolve();
                if (Math.abs(video.currentTime - 1) < .05) return finish();
                video.addEventListener('seeked', finish, {once: true});
                video.currentTime = 1;
            })""")

            audio_picker.focus()
            audio_picker.press("ArrowDown")
            expect(audio_picker).to_be_enabled()
            expect(audio_picker).to_have_value("dubbed:es")
            assert page.evaluate(
                "document.activeElement === document.querySelector('[data-archive-audio] select')"
            )
            state = video.evaluate("video => [video.currentTime, video.textTracks[0].mode, video.paused]")
            assert 0.9 <= state[0] < 2, state
            assert state[1] == "showing", state
            expect(page.locator("[data-audio-status]")).to_have_text("es · Dubbed audio selected.")
