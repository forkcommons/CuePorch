"""Scan core CuePorch surfaces with axe-core WCAG 2.2 AA rules."""

from contextlib import ExitStack
import json
import secrets

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from axe_accessibility import scan, summary
from browser import chromium
from institution import create_app
from media_tools import LOCAL_FFMPEG, run_media
from test_drive_import import QuietHandler, service_worker


PUBLIC = {"visibility": "public", "embed": "anywhere", "domains": [], "download": False}


def build_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.delenv("CUEPORCH_PEERTUBE_ORIGIN", raising=False)
    monkeypatch.setattr("institution.library_worker.start", lambda *a, **kw: None)
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text(
        json.dumps(dict(schema=1, institution="Station", works=[])), encoding="utf-8"
    )
    operator = secrets.token_urlsafe(32)
    auth = {"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1"}
    app = create_app(root, tmp_path / "institution.sqlite", operator, "Station")
    return app, root, operator, auth


def upload_public_video(client, auth, tmp_path):
    clip = tmp_path / "Station.mp4"
    converted = run_media([*LOCAL_FFMPEG, "-v", "error", "-f", "lavfi",
                           "-i", "color=s=160x90:r=4:d=1", "-c:v", "libx264", "-threads", "1",
                           str(clip)], timeout=20)
    assert converted.returncode == 0, converted.stderr
    with clip.open("rb") as stream:
        upload = client.post("/api/library/uploads", headers=auth, data={
            "file": (stream, clip.name), "upload_id": secrets.token_hex(16),
        })
    assert upload.status_code == 201, upload.get_data(as_text=True)
    uid = upload.get_json()["id"]
    assert client.put(f"/api/library/work/{uid}/privacy", headers=auth,
                      json=PUBLIC).status_code == 200
    return uid


def set_dark_appearance(client, auth, uid, surface):
    endpoint = f"/api/library/work/{uid}/appearance/{surface}"
    settings = client.get(endpoint, headers=auth).get_json()["settings"]
    dark = settings | {
        "theme": "dark", "background": "#101d20", "text": "#e7efef",
        "primary": "#164e5a", "accent": "#a44913", "icon": "#ffffff",
    }
    response = client.put(endpoint, headers=auth, json=dark)
    assert response.status_code == 200, response.get_data(as_text=True)
    return dark


def test_core_surfaces_pass_axe_wcag_22_aa(tmp_path, monkeypatch):
    app, root, operator, auth = build_workspace(tmp_path, monkeypatch)
    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        client = app.test_client()
        uid = upload_public_video(client, auth, tmp_path)
        review = client.post(
            f"/api/library/work/{uid}/review-links", headers=auth,
            json={"name": "Accessibility review"},
        )
        assert review.status_code == 201, review.get_data(as_text=True)
        review_path = review.get_json()["path"]
        server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        base = f"http://127.0.0.1:{server.server_port}"
        cleanup.enter_context(service_worker(server))
        with sync_playwright() as playwright, chromium(playwright) as browser:
            context = browser.new_context(locale="en-US")
            results = []

            operator_page = context.new_page()
            operator_page.add_init_script(
                f"sessionStorage.setItem('cueporchOperator', {json.dumps(operator)})"
            )
            for path, label in (
                ("/operator", "operator console"),
                ("/operator/library", "operator library"),
                (f"/operator/videos/{uid}", "operator video details"),
                ("/operator/migration", "Vimeo migration screen"),
            ):
                assert operator_page.goto(base + path).ok, path
                operator_page.wait_for_load_state("load")
                results.append(scan(operator_page, label))

            dark_page = context.new_page()
            dark_page.add_init_script(
                f"sessionStorage.setItem('cueporchOperator', {json.dumps(operator)});"
                "localStorage.setItem('cueporch.interface-theme', 'dark');"
            )
            for path, label in (
                ("/operator", "operator console (dark interface theme)"),
                ("/operator/migration", "Vimeo migration screen (dark interface theme)"),
            ):
                assert dark_page.goto(base + path).ok, path
                dark_page.wait_for_function(
                    "document.documentElement.dataset.interfaceTheme === 'dark'"
                )
                results.append(scan(dark_page, label))

            review_page = context.new_page()
            assert review_page.goto(base + review_path).ok
            review_page.wait_for_load_state("load")
            expect(review_page.locator("h1")).to_be_visible()
            results.append(scan(review_page, "review page"))

            watch_page = context.new_page()
            assert watch_page.goto(f"{base}/watch/work/{uid}").ok
            expect(watch_page.locator("video")).to_be_visible()
            watch_page.wait_for_load_state("load")
            results.append(scan(watch_page, "viewer watch page"))

            catalog_page = context.new_page()
            assert catalog_page.goto(f"{base}/watch").ok
            catalog_page.wait_for_load_state("load")
            results.append(scan(catalog_page, "public catalog"))

            embed_host = context.new_page()
            embed_host.goto(base + "/account")
            embed_host.evaluate(
                """url => {
                    const iframe = document.createElement('iframe');
                    iframe.title = 'Embedded presentation';
                    iframe.src = url;
                    document.body.append(iframe);
                }""",
                f"{base}/embed/work/{uid}",
            )
            frame = embed_host.wait_for_selector("iframe[title='Embedded presentation']").content_frame()
            frame.wait_for_selector("video")
            frame.wait_for_load_state("load")
            results.append(scan(frame, "embed player"))

            set_dark_appearance(client, auth, uid, "watch")
            set_dark_appearance(client, auth, uid, "embed")
            assert watch_page.goto(f"{base}/watch/work/{uid}").ok
            expect(watch_page.locator("body.themed-video-page")).to_have_attribute(
                "data-theme", "dark"
            )
            watch_page.wait_for_load_state("load")
            results.append(scan(watch_page, "viewer watch page (dark appearance)"))

            assert embed_host.evaluate(
                """url => {
                    const iframe = document.querySelector("iframe[title='Embedded presentation']");
                    iframe.src = url + "?refresh=dark";
                    return true;
                }""",
                f"{base}/embed/work/{uid}",
            )
            frame = embed_host.wait_for_selector("iframe[title='Embedded presentation']").content_frame()
            frame.wait_for_selector("body.themed-video-page[data-theme='dark']")
            frame.wait_for_load_state("load")
            results.append(scan(frame, "embed player (dark appearance)"))

            report = summary(results)
            assert all(not item["violations"] for item in report), report
