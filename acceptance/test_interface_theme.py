"""Check the browser's interface preference without changing published playback."""

from contextlib import ExitStack
import json
import secrets

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from institution import create_app
from media_tools import LOCAL_FFMPEG, run_media
from test_webinar_email import service_worker


def test_theme_persists_across_navigation_and_respects_playback(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *a, **kw: None)
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text(json.dumps(dict(schema=1, institution="station", works=[])))
    operator = secrets.token_urlsafe(32)
    auth = {"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1"}
    app = create_app(root, tmp_path / "institution.sqlite", operator, "station")
    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        client = app.test_client()
        clip = tmp_path / "Station.mp4"
        converted = run_media([*LOCAL_FFMPEG, "-v", "error", "-f", "lavfi", "-i", "color=s=160x90:r=4:d=1",
                               "-c:v", "libx264", "-threads", "1", str(clip)], timeout=20)
        assert converted.returncode == 0, converted.stderr
        with clip.open("rb") as stream:
            upload = client.post("/api/library/uploads", headers=auth, data={
                "file": (stream, clip.name), "upload_id": secrets.token_hex(16),
            })
        assert upload.status_code == 201, upload.get_data(as_text=True)
        uid = upload.json["id"]
        api = f"/api/library/work/{uid}"
        assert client.put(api + "/privacy", headers=auth, json=dict(visibility="public", embed="anywhere")).status_code == 200
        assert client.put(api + "/appearance/watch", headers=auth, json=dict(
            theme="light", background="#f0debd", text="#203033", primary="#6f2835", icon="#ffffee",
        )).status_code == 200

        server = make_server("127.0.0.1", 0, app, threaded=True)
        origin = f"http://127.0.0.1:{server.server_port}"
        cleanup.enter_context(service_worker(server))
        with sync_playwright() as playwright, chromium(playwright) as browser:
            context = browser.new_context(locale="en-US")
            page = context.new_page()
            page.goto(origin + "/operator")
            toggle = page.locator("[data-interface-theme-toggle]")
            expect(toggle).to_be_visible()
            expect(toggle).to_have_text("Dark mode")
            expect(toggle).to_have_attribute("aria-pressed", "false")
            expect(page.locator("html")).to_have_css("background-color", "rgb(245, 245, 238)")
            toggle.focus()
            toggle.press("Space")
            expect(toggle).to_have_attribute("aria-pressed", "true")
            expect(toggle).to_have_text("Light mode")
            expect(toggle).to_have_css("outline-color", "rgb(255, 197, 137)")
            expect(page.locator("html")).to_have_css("background-color", "rgb(20, 33, 36)")
            expect(page.locator(".operator-navigation")).to_have_css("background-color", "rgb(30, 48, 52)")
            expect(page.get_by_role("link", name="Library", exact=True).first).to_have_css("color", "rgb(155, 223, 210)")

            page.get_by_role("link", name="Watch", exact=True).first.click()
            expect(page.get_by_role("heading", name="Watch", exact=True)).to_be_visible()
            expect(toggle).to_have_attribute("aria-pressed", "true")
            search = page.get_by_role("searchbox")
            expect(search).to_have_css("color-scheme", "dark")
            expect(search).to_have_css("color", "rgb(255, 255, 255)")
            page.reload()
            expect(toggle).to_have_attribute("aria-pressed", "true")

            playback = context.new_page()
            assert playback.goto(f"{origin}/watch/work/{uid}").ok
            expect(playback.locator("body")).to_have_css("background-color", "rgb(240, 222, 189)")
            expect(playback.locator(".archive-controls button").first).to_have_css("background-color", "rgb(111, 40, 53)")
            archive_video = playback.locator("video")
            expect(archive_video).to_have_css("filter", "none")
            assert archive_video.evaluate("async video => {video.muted = true; await video.play(); return video.videoWidth;}") == 160
            host = context.new_page()
            host.goto(origin + "/account")
            with host.expect_response(lambda response: response.request.resource_type == "media") as media:
                host.evaluate("""url => {
                    const iframe = document.createElement('iframe');
                    iframe.src = url;
                    iframe.title = 'Embedded presentation';
                    document.body.append(iframe);
                }""", f"{origin}/embed/work/{uid}")
            assert media.value.ok, f"Embedded media returned HTTP {media.value.status}"
            embed = host.frame_locator("iframe[title='Embedded presentation']")
            for surface in (playback, embed):
                expect(surface.locator("html")).to_have_css("color-scheme", "light")
                expect(surface.get_by_role("button", name="Dark mode", exact=True)).to_have_count(0)
            expect(embed.locator("video")).to_have_css("filter", "none")

            page.get_by_role("link", name="Viewer account", exact=True).click()
            expect(toggle).to_have_attribute("aria-pressed", "true")
            page.goto(origin + "/team")
            expect(toggle).to_have_attribute("aria-pressed", "true")
            expect(page.get_by_label("Team email")).to_have_css("color-scheme", "dark")
            other_tab = context.new_page()
            other_tab.goto(origin + "/account")
            other_toggle = other_tab.locator("[data-interface-theme-toggle]")
            expect(other_toggle).to_have_attribute("aria-pressed", "true")
            expect(other_toggle).to_have_text("Light mode")

            with browser.new_context(locale="fr-FR") as fresh:
                fresh_page = fresh.new_page()
                fresh_page.goto(origin + "/watch")
                expect(fresh_page.get_by_role("button", name="Mode sombre", exact=True)).to_have_attribute("aria-pressed", "false")

            toggle.click()
            expect(other_toggle).to_have_attribute("aria-pressed", "false")
            expect(other_toggle).to_have_text("Dark mode")
            other_tab.reload()
            expect(other_tab.locator("html")).to_have_css("background-color", "rgb(245, 245, 238)")
