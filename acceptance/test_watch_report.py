"""Report a public video from its watch page and follow the case as the operator."""

from contextlib import ExitStack
import json
import secrets

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from institution import create_app
from media_tools import LOCAL_FFMPEG, run_media
from test_webinar_email import service_worker


def watch_report_page(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *a, **kw: None)
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text(json.dumps(dict(schema=1, institution="station", works=[])))
    operator = secrets.token_urlsafe(32)
    auth = {"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1"}
    app = create_app(root, tmp_path / "institution.sqlite", operator, "station")
    client = app.test_client()
    clip = tmp_path / "Report.mp4"
    converted = run_media([*LOCAL_FFMPEG, "-v", "error", "-f", "lavfi", "-i", "color=s=160x90:r=4:d=1",
                           "-c:v", "libx264", "-threads", "1", str(clip)], timeout=20)
    assert converted.returncode == 0, converted.stderr
    with clip.open("rb") as stream:
        upload = client.post("/api/library/uploads", headers=auth, data={
            "file": (stream, clip.name), "upload_id": secrets.token_hex(16),
        })
    assert upload.status_code == 201, upload.get_data(as_text=True)
    uid = upload.json["id"]
    privacy = client.put(f"/api/library/work/{uid}/privacy", headers=auth,
                         json=dict(visibility="public", embed="anywhere"))
    assert privacy.status_code == 200, privacy.get_data(as_text=True)
    return app, client, auth, uid


def test_public_watch_report_opens_a_case_the_operator_can_read(tmp_path, monkeypatch):
    app, client, auth, uid = watch_report_page(tmp_path, monkeypatch)
    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        server = make_server("127.0.0.1", 0, app, threaded=True)
        origin = f"http://127.0.0.1:{server.server_port}"
        cleanup.enter_context(service_worker(server))
        with sync_playwright() as playwright, chromium(playwright) as browser:
            context = browser.new_context(locale="en-US", permissions=["clipboard-read", "clipboard-write"])
            page = context.new_page()
            assert page.goto(f"{origin}/watch/work/{uid}").ok

            control = page.locator("[data-watch-report]")
            expect(control).to_have_attribute("data-watch-report", uid)
            summary = control.locator("summary")
            expect(summary).to_have_text("Report video")
            summary.focus()
            summary.press("Enter")
            expect(control).to_be_visible()
            details = control.locator("textarea[name=details]")
            expect(details).to_be_visible()
            send = control.get_by_role("button", name="Send report", exact=True)
            expect(send).to_be_disabled()
            details.fill("   ")
            expect(send).to_be_disabled()
            details.fill("The copy of this film is not cleared for public screening.")
            expect(send).to_be_enabled()
            send.click()

            receipt = control.locator("[data-watch-report-receipt]")
            expect(receipt).to_be_visible()
            expect(control.locator("[data-watch-report-form]")).to_be_hidden()
            case = control.locator("[data-watch-report-case]").inner_text()
            key = control.locator("[data-watch-report-key]").inner_text()
            assert case and key and case != key
            expect(receipt).to_contain_text("Report received.")
            expect(receipt).to_contain_text("Private case key")

            control.get_by_role("button", name="Copy case details", exact=True).click()
            expect(control.locator("[data-watch-report-status]")).to_have_text("Case details copied.")
            assert page.evaluate("navigator.clipboard.readText()") == f"Case {case} · Key {key}"

        inbox = client.get("/api/cases", headers=auth)
        assert inbox.status_code == 200, inbox.get_data(as_text=True)
        assert {"id": case, "work": uid} in inbox.json
        opened = client.get(f"/api/cases/{case}", headers={"Authorization": "Bearer " + key})
        assert opened.status_code == 200, opened.get_data(as_text=True)
        notice = [event for event in opened.json["events"] if event["kind"] == "notice"]
        assert notice and notice[-1]["actor"] == "reporter"
        assert notice[-1]["details"] == "The copy of this film is not cleared for public screening."
        assert client.get(f"/api/cases/{case}").status_code == 403

        embed = client.get(f"/embed/work/{uid}").get_data(as_text=True)
        assert "data-watch-report" not in embed and "Report video" not in embed

        assert client.post(f"/api/works/{uid}/complaints", json={"details": "  "}).status_code == 400

        french = client.get(f"/watch/work/{uid}", headers={"Accept-Language": "fr"}).get_data(as_text=True)
        assert "Signaler la vidéo" in french and "Envoyer le signalement" in french

        assert client.put(f"/api/library/work/{uid}/privacy", headers=auth,
                          json=dict(visibility="private", embed="disabled")).status_code == 200
        private = client.get(f"/watch/work/{uid}").get_data(as_text=True)
        assert "data-watch-report" not in private
