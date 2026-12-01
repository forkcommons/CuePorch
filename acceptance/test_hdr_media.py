"""Verify that a 4K HDR master survives upload and portable export."""

from contextlib import ExitStack
from hashlib import sha256
import json
import re
import secrets

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium

from export_institution import export
from institution import create_app
from hdr_fixture import assert_hevc_vui, ffmpeg, hevc_hdr_options
from media_tools import prepare_hdr_playback, prepare_screening, video_properties
from test_drive_import import QuietHandler, service_worker


def test_4k_hdr_master_and_sdr_screening(tmp_path, monkeypatch):
    source = tmp_path / "hdr10.mp4"
    # One UHD frame with four flat PQ luminance steps. The small file still
    # exercises actual UHD decoding, the color transform and chroma subsampling.
    fixture = (
        "nullsrc=s=3840x2160:r=1,format=yuv420p10le,"
        "geq=lum='if(lt(X,W/4),64,if(lt(X,W/2),350,if(lt(X,W*3/4),550,710)))':cb=512:cr=512"
    )
    mastering = "G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1)"
    ffmpeg("-loglevel", "error", "-filter_threads", 2, "-f", "lavfi", "-i", fixture, "-frames:v", 1,
           *hevc_hdr_options(mastering=mastering), source)
    assert_hevc_vui(source, "smpte2084")
    digest = sha256(source.read_bytes()).hexdigest()

    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    root = tmp_path / "library"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text('{"institution":"station","schema":1,"works":[]}', encoding="utf-8")
    database = tmp_path / "workspace.sqlite"
    operator = secrets.token_urlsafe(32)
    auth = {"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1"}
    with ExitStack() as stack:
        app = create_app(root, database, operator, "station")
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                stack.callback(stop)
        client = app.test_client()
        with source.open("rb") as stream:
            response = client.post("/api/library/uploads", headers=auth, data={
                "file": (stream, source.name), "upload_id": secrets.token_hex(16),
            }, content_type="multipart/form-data")
        assert response.status_code == 201, response.get_data(as_text=True)
        work = response.get_json()["id"]
        prefix = "/api/library/work/" + work
        link = client.post(prefix + "/review-links", headers=auth, json={"name": "HDR review"})
        assert link.status_code == 201
        review = client.get(link.get_json()["path"]).get_data(as_text=True)
        assert "Screening copy · SDR (BT.709) · 1280 × 720" in review
        assert "Original · HDR (PQ) · 3840 × 2160" in review
        details = client.get(prefix + "/details", headers=auth).get_json()
        assert details["media"]["dynamic_range"] == "HDR (PQ)"
        assert details["playback_dynamic_range"] == "SDR (BT.709)"

        portable = tmp_path / "portable"
        export(root, database, portable)

    collection = portable / "collection"
    item = json.loads((collection / "manifest.json").read_text(encoding="utf-8"))["works"][0]
    files = {file["role"]: file["sha256"] for file in item["files"]}
    assert files["original"] == digest
    master, screening, hdr_play = (collection / "objects" / files[role]
                                   for role in ("original", "playback", "hdr_playback"))
    playback = ffmpeg("-i", hdr_play, "-vf", "showinfo", "-frames:v", 1, "-f", "null", "-").stderr
    assert b"vp9 (Profile 2)" in playback and b"yuv420p10le" in playback and b"3840x2160" in playback
    assert b"bt2020nc/bt2020/smpte2084" in playback
    assert sha256(master.read_bytes()).hexdigest() == digest
    original = ffmpeg("-i", master, "-vf", "showinfo", "-frames:v", 1, "-f", "null", "-").stderr
    assert b"yuv420p10le" in original and b"3840x2160" in original and b"smpte2084" in original
    assert b"mastering display" in original.lower() and b"maxcll=1000, maxfall=400" in original.lower()

    converted = ffmpeg("-i", screening, "-vf", "showinfo", "-frames:v", 1, "-f", "rawvideo", "-pix_fmt", "gray", "-")
    assert b"yuv420p(tv, bt709" in converted.stderr and b"1280x720" in converted.stderr
    assert b"mastering display" not in converted.stderr.lower() and b"content light level" not in converted.stderr.lower()
    row = 360 * 1280
    black, shadow, highlight, peak = [converted.stdout[row + x] for x in (160, 480, 800, 1120)]
    assert black < 9 and 20 < shadow < 110 and 125 < highlight < peak < 253, (black, shadow, highlight, peak)


def test_hlg_screening_uses_sdr_color(tmp_path):
    source, output = tmp_path / "hlg.mp4", tmp_path / "screening.mp4"
    ffmpeg("-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=1",
           "-frames:v", 1, "-c:v", "libx264", "-threads", 2, "-pix_fmt", "yuv420p10le",
           "-vf", "setparams=range=limited:color_primaries=bt2020:color_trc=arib-std-b67:colorspace=bt2020nc",
           source)
    assert video_properties(source)["dynamic_range"] == "HDR (HLG)"
    prepare_screening(source, output)
    assert video_properties(output)["dynamic_range"] == "SDR (BT.709)"
    hdr = prepare_hdr_playback(source, tmp_path / "hlg.webm")
    assert hdr and video_properties(hdr)["dynamic_range"] == "HDR (HLG)"


def test_authorized_hdr_watch_and_embed_with_sdr_fallback(tmp_path, monkeypatch):
    source = tmp_path / "licensed.mp4"
    subtitle = tmp_path / "incidental.srt"
    subtitle.write_text("1\n00:00:00,000 --> 00:00:01,500\nPRIVATE_SOURCE_SUBTITLE\n", encoding="utf-8")
    ffmpeg("-loglevel", "error", "-filter_threads", "2", "-f", "lavfi", "-i",
           "testsrc2=size=320x180:rate=12,format=yuv420p10le",
           "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
           "-f", "lavfi", "-i", "sine=frequency=660:sample_rate=48000",
           "-i", subtitle, "-map", "0:v:0", "-map", "1:a:0", "-map", "2:a:0", "-map", "3:s:0",
           "-t", "3", *hevc_hdr_options(),
           "-c:a", "aac", "-c:s", "mov_text", "-metadata", "comment=PRIVATE_SOURCE_COMMENT", source)
    source_hash = sha256(source.read_bytes()).hexdigest()

    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_ANALYTICS_PROXIES", "127.0.0.1")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    root = tmp_path / "library"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text('{"institution":"station","schema":1,"works":[]}', encoding="utf-8")
    operator = secrets.token_urlsafe(32)
    auth = {"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1"}
    with ExitStack() as stack:
        app = create_app(root, tmp_path / "workspace.sqlite", operator, "station")
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                stack.callback(stop)
        client = app.test_client()
        with source.open("rb") as stream:
            uploaded = client.post("/api/library/uploads", headers=auth, data={
                "file": (stream, source.name), "upload_id": secrets.token_hex(16),
            })
        assert uploaded.status_code == 201, uploaded.text
        uid = uploaded.json["id"]
        prefix, watch, embed = f"/api/library/work/{uid}", f"/watch/work/{uid}", f"/embed/work/{uid}"
        privacy = {"visibility": "public", "embed": "anywhere", "download": False}
        assert client.put(prefix + "/privacy", headers=auth, json=privacy).status_code == 200
        details = client.get(prefix + "/details", headers=auth).json
        details["license"] = "by"
        assert client.put(prefix + "/details", headers=auth, json=details).status_code == 200
        regional = {"X-CuePorch-Region": "US"}
        assert client.put(prefix + "/regions", headers=auth, json={"mode": "allow", "areas": ["US"]}).status_code == 200
        page = client.get(watch, headers=regional).text
        hdr_url = re.search(r'data-archive-hdr="([^"]+)"', page)[1]
        sdr_url = re.search(r'src="(/shared-video/[^"]+)"', page)[1]
        assert client.get(sdr_url + "?download=1", headers=regional).status_code == 403
        assert client.get(hdr_url + "?download=1", headers=regional).status_code == 403
        assert client.get(f"/objects/{source_hash}", headers=regional).status_code == 404
        assert client.get(hdr_url, headers={"X-CuePorch-Region": "CA"}).status_code == 404
        hdr = client.get(hdr_url, headers=regional)
        assert hdr.status_code == 200 and hdr.mimetype == "video/webm"
        assert "no-store" in hdr.headers["Cache-Control"]
        assert sha256(hdr.data).hexdigest() != source_hash
        body = tmp_path / "delivered.webm"
        body.write_bytes(hdr.data)
        decoded = ffmpeg("-i", body, "-vf", "showinfo", "-frames:v", 2, "-f", "null", "-").stderr
        assert b"vp9 (Profile 2)" in decoded and b"yuv420p10le" in decoded
        assert b"bt2020nc/bt2020/smpte2084" in decoded
        assert decoded.count(b"Audio: opus") == 1
        assert b"PRIVATE_SOURCE" not in decoded and b"Subtitle:" not in decoded
        partial = client.get(hdr_url, headers=regional | {"Range": "bytes=0-127"})
        assert partial.status_code == 206 and partial.data == hdr.data[:128]

        server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        stack.enter_context(service_worker(server))
        base = f"http://127.0.0.1:{server.server_port}"
        with sync_playwright() as pw, chromium(pw) as browser:
            context = browser.new_context(extra_http_headers=regional)
            viewer = context.new_page()
            assert viewer.goto(base + watch).ok
            video = viewer.locator("video")
            select = viewer.get_by_label("Playback quality")
            expect(select).to_have_value("sdr")
            expect(video).to_have_attribute("controlslist", "nodownload")
            expect(viewer.get_by_role("link", name="Download video")).to_have_count(0)
            with viewer.expect_response(lambda res: "/shared-hdr/" in res.url and res.ok):
                select.select_option("hdr")
            expect(select).to_be_enabled()
            expect(select).to_have_value("hdr")
            assert video.evaluate("""async v => {
              v.muted = true;
              await v.play();
              await new Promise(resolve => v.requestVideoFrameCallback(resolve));
              return v.videoWidth === 320 && v.currentSrc.includes("/shared-hdr/");
            }""")
            select.select_option("sdr")
            expect(select).to_be_enabled()
            expect(video).to_have_attribute("src", re.compile("/shared-video/"))

            host = context.new_page()
            host.goto(base + "/account")
            host.evaluate("""url => {
              const iframe = document.createElement("iframe");
              iframe.title = "HDR embedded view";
              iframe.src = url;
              document.body.append(iframe);
            }""", base + embed)
            frame = host.frame_locator("iframe[title='HDR embedded view']")
            embed_quality = frame.get_by_label("Playback quality")
            expect(embed_quality).to_be_visible()
            embed_quality.select_option("hdr")
            expect(embed_quality).to_be_enabled()
            expect(embed_quality).to_have_value("hdr")
            expect(frame.locator("video")).to_have_attribute("src", re.compile("/shared-hdr/"))

            viewer.route("**/shared-hdr/**", lambda route: route.abort()
                         if route.request.method == "GET" else route.continue_())
            select.select_option("hdr")
            expect(select).to_have_value("sdr")
            expect(viewer.locator("[data-archive-hdr] [role=status]")).to_contain_text("Returning to standard playback.")
            expect(video).to_have_attribute("src", re.compile("/shared-video/"))

            assert client.put(prefix + "/appearance/watch", headers=auth, json={"quality": False}).status_code == 200
            viewer.reload()
            expect(viewer.get_by_label("Playback quality")).to_have_count(0)
            assert video.evaluate("async v => {v.muted = true; await v.play(); return v.videoWidth;}") == 320
            assert "/shared-video/" in video.evaluate("v => v.currentSrc")
            host.reload()
            host.evaluate("""url => {
              const iframe = document.createElement("iframe");
              iframe.title = "HDR embedded view";
              iframe.src = url;
              document.body.append(iframe);
            }""", base + embed)
            expect(embed_quality).to_be_visible()
            assert client.delete(prefix + "/appearance/watch", headers=auth).status_code == 200

        withdrawn = client.put(prefix + "/privacy", headers=auth,
                               json={"visibility": "private", "embed": "disabled"})
        assert withdrawn.status_code == 200
        assert client.get(hdr_url, headers=regional | {"Range": "bytes=0-127"}).status_code == 404
        assert client.get(embed, headers=regional | {"Sec-Fetch-Dest": "iframe"}).status_code == 404

        assert client.put(prefix + "/privacy", headers=auth, json=privacy).status_code == 200
        refreshed = re.search(r'data-archive-hdr="([^"]+)"', client.get(watch, headers=regional).text)[1]
        enabled = client.put(prefix + "/protected-playback", headers=auth, json={"action": "enable"})
        assert enabled.status_code in (200, 202), enabled.text
        assert client.get(refreshed, headers=regional).status_code == 404
        assert "data-archive-hdr" not in client.get(watch, headers=regional).text
