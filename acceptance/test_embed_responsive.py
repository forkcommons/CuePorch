"""Check that an embedded work fills a 16:9 iframe at two frame sizes."""

from contextlib import ExitStack
from http.server import ThreadingHTTPServer
import json
import secrets

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from installed_embed_builder import PublisherPage
from installed_versions import generate_replacement
from institution import create_app
from test_drive_import import QuietHandler, service_worker


def test_embed_player_fills_16_by_9_frames(tmp_path, monkeypatch):
    collection = tmp_path / "collection"
    (collection / "objects").mkdir(parents=True)
    (collection / "manifest.json").write_text(
        json.dumps(dict(institution="station", schema=1, works=[])), encoding="utf-8")
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_PEERTUBE_ORIGIN", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    operator = secrets.token_urlsafe(32)
    auth = {"Authorization": "Bearer " + operator}
    clip = generate_replacement(tmp_path / "input.mp4", width=256)
    app = create_app(collection, tmp_path / "workspace.sqlite", operator, "station")
    client = app.test_client()
    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)

        def upload(title):
            with clip.open("rb") as source:
                response = client.post("/api/library/uploads", headers=auth, data={
                    "file": (source, title + ".mp4"), "upload_id": secrets.token_hex(16),
                    "privacy": json.dumps({"visibility": "public", "embed": "anywhere",
                                           "domains": [], "download": False}),
                })
            assert response.status_code == 201, response.get_data(as_text=True)
            return response.json["id"]

        plain = upload("Plain embed")
        themed = upload("Themed embed")
        response = client.put(f"/api/library/work/{themed}/appearance/embed", headers=auth,
                              json={"preset_name": "Plain embed", "show_title": False})
        assert response.status_code == 200, response.get_data(as_text=True)

        server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        publisher = ThreadingHTTPServer(("127.0.0.1", 0), PublisherPage)
        cleanup.enter_context(service_worker(server))
        cleanup.enter_context(service_worker(publisher))
        base = f"http://127.0.0.1:{server.server_port}"
        site = f"http://127.0.0.1:{publisher.server_port}"
        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            measure = """video => {
                const box = video.getBoundingClientRect(), root = document.documentElement;
                return {width: box.width, height: box.height, left: box.left, top: box.top,
                        viewportWidth: root.clientWidth, viewportHeight: root.clientHeight,
                        scrollWidth: root.scrollWidth};
            }"""
            resize = """async ([width, height]) => {
                const frame = document.getElementById('frame');
                frame.width = width;
                frame.height = height;
                await new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)));
            }"""
            for name, uid in (("plain", plain), ("appearance", themed)):
                publisher.code = (f'<iframe id="frame" src="{base}/embed/work/{uid}" width="480" '
                                  'height="270" style="border:0;display:block"></iframe>')
                page.goto(site + "/")
                frame = page.frame_locator("#frame")
                expect(frame.locator("video")).to_have_count(1)
                for width, height in ((480, 270), (960, 540)):
                    page.evaluate(resize, [width, height])
                    box = frame.locator("video").evaluate(measure)
                    assert (box["viewportWidth"], box["viewportHeight"]) == (width, height), (name, box)
                    assert (box["left"], box["top"]) == (0, 0), (name, box)
                    assert abs(box["width"] / box["height"] - 16 / 9) < 0.001, (name, box)
                    assert abs(box["width"] - width) <= 1 and abs(box["height"] - height) <= 1, (name, box)
                    assert box["scrollWidth"] == width, (name, box)
