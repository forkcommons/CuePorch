"""Decode standard and higher SDR playback in Watch and a third-party iframe."""

from contextlib import ExitStack
from hashlib import sha256
from http.server import ThreadingHTTPServer
import json
import re
import secrets

import pytest
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from export_institution import export
from hdr_fixture import ffmpeg
from installed_embed_builder import PublisherPage
from institution import create_app
from test_drive_import import QuietHandler, service_worker


@pytest.mark.parametrize("dimensions", [(1920, 1080), (3840, 2160)])
def test_sdr_quality_is_decoded_and_scoped(tmp_path, monkeypatch, dimensions):
    source = tmp_path / "master.mp4"
    ffmpeg("-v", "error", "-f", "lavfi", "-i", f"color=c=blue:s={dimensions[0]}x{dimensions[1]}:r=4",
           "-f", "lavfi", "-i", "sine=f=440:r=48000", "-f", "lavfi", "-i", "sine=f=550:r=48000",
           "-map", "0:v:0", "-map", "1:a:0", "-map", "2:a:0", "-t", "5", "-c:v", "libx264",
           "-preset", "ultrafast", "-threads", "2", "-c:a", "aac", "-metadata", "comment=private-master", source)
    digest = sha256(source.read_bytes()).hexdigest()
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    root = tmp_path / "library"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text(json.dumps({"institution": "Station", "schema": 1, "works": []}), encoding="utf-8")
    operator = secrets.token_urlsafe(32)
    auth = {"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1"}
    prepare = {"X-CuePorch-Quality": "1"}
    database = tmp_path / "workspace.sqlite"

    with ExitStack() as stack:
        app = create_app(root, database, operator, "Station")
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                stack.callback(stop)
        client = app.test_client()
        with source.open("rb") as stream:
            uploaded = client.post("/api/library/uploads", headers=auth,
                                   data={"file": (stream, source.name), "upload_id": secrets.token_hex(16)})
        assert uploaded.status_code == 201, uploaded.text
        uid = uploaded.json["id"]
        prefix, watch, embed = f"/api/library/work/{uid}", f"/watch/work/{uid}", f"/embed/work/{uid}"
        assert client.get(watch).status_code == 404
        privacy = {"visibility": "public", "embed": "anywhere", "download": False}
        assert client.put(prefix + "/privacy", headers=auth, json=privacy).status_code == 200
        html = client.get(watch).text
        high_url = re.search(r'data-archive-sdr="([^"]+)"', html)[1]
        assert client.get(high_url).status_code == 404
        assert client.post(high_url, headers=prepare | {"Origin": "https://unrelated.test"}, json={}).status_code == 403
        assert client.get(high_url + "?download=1").status_code == 403
        assert client.get(f"/objects/{digest}").status_code == 404

        server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        stack.enter_context(service_worker(server))
        base = f"http://127.0.0.1:{server.server_port}"
        publisher = ThreadingHTTPServer(("127.0.0.1", 0), PublisherPage)
        publisher.code = (f'<iframe id="player" title="Publisher video" src="{base}{embed}?api=1&muted=1" '
                          f'referrerpolicy="origin"></iframe><iframe id="sibling" src="{base}/account"></iframe>')
        stack.enter_context(service_worker(publisher))
        with sync_playwright() as playwright, chromium(playwright) as browser:
            viewer = browser.new_page()
            assert viewer.goto(base + watch).ok
            video = viewer.locator("video")
            quality = viewer.get_by_label("Playback quality")
            expect(video).to_have_attribute("controlslist", "nodownload")
            assert video.evaluate("""async v => {
              v.muted = true; v.currentTime = 1.25; v.playbackRate = 0.75;
              await v.play();
              await new Promise(resolve => v.requestVideoFrameCallback(resolve));
              return [v.videoWidth, v.videoHeight];
            }""") == [1280, 720]
            with viewer.expect_response(lambda r: "/shared-sdr/" in r.url and r.request.method == "POST", timeout=95_000) as prepared:
                quality.select_option("high")
            assert prepared.value.status == 204
            expect(quality).to_be_enabled(timeout=20_000)
            assert video.evaluate("""async v => {
              await new Promise(resolve => v.requestVideoFrameCallback(resolve));
              return [v.videoWidth, v.videoHeight, v.currentTime >= 1.25, v.paused, v.playbackRate];
            }""") == [*dimensions, True, False, 0.75]

            video.evaluate("v => { v.pause(); v.currentTime = 2.6; }")
            viewer.wait_for_function("!document.querySelector('video').seeking")
            quality.select_option("sdr")
            expect(quality).to_be_enabled(timeout=20_000)
            paused = video.evaluate("v => [v.videoWidth, v.paused, v.currentTime]")
            assert paused[:2] == [1280, True] and abs(paused[2] - 2.6) < 0.3
            viewer.route("**/shared-sdr/**", lambda route: route.fulfill(status=503)
                         if route.request.method == "POST" else route.continue_())
            video.evaluate("v => v.play()")
            quality.select_option("high")
            expect(viewer.locator("[data-archive-quality] [role=status]")).to_contain_text("unavailable")
            expect(quality).to_have_value("sdr")
            assert video.evaluate("v => v.videoWidth === 1280 && !v.paused")
            viewer.unroute("**/shared-sdr/**")

            host = browser.new_page()
            host.goto(f"http://127.0.0.1:{publisher.server_port}")
            frame = host.frame_locator("#player")
            embedded_quality = frame.get_by_label("Playback quality")
            host.evaluate("""async base => {
              const {Player} = await import(base + '/player.js');
              window.sdk = new Player(document.querySelector('#player'));
              window.qualities = [];
              sdk.on('qualitychange', event => qualities.push(event.quality));
              await sdk.ready();
            }""", base)
            rendition = f"{dimensions[1]}p"
            assert host.evaluate("sdk.getQualities()") == [
                {"id": "sdr", "label": "Standard (SDR)", "active": True},
                {"id": rendition, "label": f"{rendition} (SDR)", "active": False},
            ]
            assert host.evaluate("sdk.getQuality()") == "sdr"
            assert host.evaluate("sdk.setQuality('9999p').catch(error => error.name)") == "TypeError"
            assert host.evaluate("id => sdk.setQuality(id)", rendition) == rendition
            assert host.evaluate("sdk.getQuality()") == rendition
            assert host.evaluate("sdk.getQualities()")[-1]["active"] is True
            expect(embedded_quality).to_be_enabled(timeout=20_000)
            expect(embedded_quality).to_have_value("high")
            assert frame.locator("video").evaluate("""async v => {
              v.muted = true; await v.play();
              await new Promise(resolve => v.requestVideoFrameCallback(resolve));
              return [v.videoWidth, v.videoHeight];
            }""") == list(dimensions)

            host.frame_locator("#sibling").locator("body").evaluate("""() => parent.postMessage({
              channel: 'cueporch-player-v1', event: 'qualitychange', value: {quality: 'forged'},
            }, '*')""")
            embedded_quality.select_option("sdr")
            host.wait_for_function("qualities.length === 2")
            assert host.evaluate("qualities") == [rendition, "sdr"]
            frame.locator("html").evaluate("""element => {
              const fetchNow = window.fetch;
              window.fetch = (url, options) => {
                if (String(url).includes('/shared-sdr/') && options?.method === 'POST') {
                  element.dataset.waitingForQuality = 'yes';
                  return new Promise(() => {});
                }
                return fetchNow(url, options);
              };
            }""")
            host.evaluate("id => { window.oldQuality = sdk.setQuality(id).catch(error => error.name); }", rendition)
            expect(frame.locator("html")).to_have_attribute("data-waiting-for-quality", "yes")
            assert host.evaluate("id => sdk.loadVideo(id)", uid) == uid
            assert host.evaluate("oldQuality") == "AbortError"
            assert host.evaluate("sdk.getQuality()") == "sdr"
            assert host.evaluate("id => sdk.setQuality(id)", rendition) == rendition
            assert host.evaluate("id => sdk.loadVideo(id)", uid) == uid
            host.evaluate("qualities.length = 0")
            embedded_quality.select_option("high")
            host.wait_for_function("qualities.length === 1")
            assert host.evaluate("qualities") == [rendition]
            assert host.evaluate("sdk.setQuality('sdr')") == "sdr"
            assert host.evaluate("sdk.getQuality()") == "sdr"
            assert host.evaluate("id => sdk.setQuality(id)", rendition) == rendition

            assert client.put(prefix + "/appearance/watch", headers=auth, json={"quality": False}).status_code == 200
            viewer.reload()
            expect(quality).to_have_count(0)
            expect(embedded_quality).to_be_visible()
            assert client.get(high_url).status_code == 404
            retained_url = frame.locator("video").evaluate("v => new URL(v.currentSrc).pathname")
            assert client.put(prefix + "/appearance/embed", headers=auth, json={"quality": False}).status_code == 200
            assert host.evaluate("sdk.getQuality().catch(error => error.name)") == "NotAllowedError"
            assert host.evaluate("id => sdk.setQuality(id).catch(error => error.name)", rendition) == "NotAllowedError"
            assert host.evaluate("id => sdk.loadVideo(id)", uid) == uid
            expect(embedded_quality).to_have_count(0)
            assert host.evaluate("sdk.getQualities()") == []
            assert host.evaluate("id => sdk.setQuality(id).catch(error => error.name)", rendition) == "NotSupportedError"
            assert client.delete(prefix + "/appearance/embed", headers=auth).status_code == 200
            assert host.evaluate("id => sdk.loadVideo(id)", uid) == uid
            assert client.put(prefix + "/privacy", headers=auth,
                              json={"visibility": "private", "embed": "disabled"}).status_code == 200
            assert host.evaluate("sdk.getQualities().catch(error => error.name)") == "NotAllowedError"
            assert host.evaluate("id => sdk.setQuality(id).catch(error => error.name)", rendition) == "NotAllowedError"
            assert client.put(prefix + "/privacy", headers=auth, json=privacy).status_code == 200
            assert host.evaluate("id => sdk.loadVideo(id).catch(error => error.name)", uid) == "PrivacyError"
            host.reload()
            embedded_quality.select_option("high")
            expect(embedded_quality).to_be_enabled(timeout=20_000)
            retained_url = frame.locator("video").evaluate("v => new URL(v.currentSrc).pathname")

        partial = client.get(retained_url, headers={"Range": "bytes=0-127"})
        assert partial.status_code == 206 and "no-store" in partial.headers["Cache-Control"]
        body = client.get(retained_url)
        assert body.status_code == 200 and body.mimetype == "video/mp4"
        assert sha256(body.data).hexdigest() != digest
        delivered = tmp_path / "delivered.mp4"
        delivered.write_bytes(body.data)
        decoded = ffmpeg("-i", delivered, "-map", "0:v:0", "-frames:v", "1", "-f", "null", "-").stderr
        assert decoded.count(b"Audio: aac") == 1 and b"private-master" not in decoded
        assert f"{dimensions[0]}x{dimensions[1]}".encode() in decoded
        assert client.get(retained_url + "?download=1").status_code == 403
        assert client.put(prefix + "/privacy", headers=auth,
                          json={"visibility": "private", "embed": "disabled"}).status_code == 200
        assert client.get(retained_url, headers={"Range": "bytes=0-127"}).status_code == 404
        assert client.post(retained_url, headers=prepare, json={}).status_code == 404
        archived = tmp_path / "portable"
        export(root, database, archived)
        assert not list(archived.rglob(".render-sdr-quality"))
        assert sha256((archived / "collection" / "objects" / digest).read_bytes()).hexdigest() == digest
