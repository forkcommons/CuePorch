"""Exercise Apple projection signaling through upload and decoded Watch/Embed."""

from contextlib import ExitStack
from hashlib import sha256
from io import BytesIO
import secrets
from urllib.parse import urljoin

from flask import Flask
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from hdr_fixture import ffmpeg
from installed_panorama import detect_color, painted_master
from institution import create_app
from projected_media import inspect
from protected_dash_media import atom, atoms
from test_drive_import import QuietHandler, service_worker


ZERO = bytes(4)


def signal_video(source, extended):
    """Append Apple sample-entry boxes to the trailing moov of a real file."""
    def insert(raw, hierarchy):
        return b"".join(
            atom(kind, (insert(body, hierarchy[1:]) if len(hierarchy) > 1 else
                        body[:8] + b"".join(atom(codec, entry + extended) for codec, entry in atoms(body[8:])))
                 if kind == hierarchy[0] else body)
            for kind, body in atoms(raw)
        )

    top = list(atoms(source))
    assert top[-1][0] == b"moov"
    return insert(source, (b"moov", b"trak", b"mdia", b"minf", b"stbl", b"stsd"))


def signaling(angle, pack=None, eyes=None, optional=b""):
    projection = atom(b"proj", atom(b"prji", ZERO + angle))
    packing = atom(b"pack", atom(b"pkin", ZERO + pack)) if pack else b""
    stereo = atom(b"eyes", atom(b"stri", ZERO + bytes([eyes]))) if eyes is not None else b""
    return atom(b"vexu", projection + packing + stereo + optional)


def test_apmp_upload_watch_and_embed(tmp_path, monkeypatch):
    # These synthetic visuals expose wrong layouts: the centre is green, the
    # first side-by-side tile is red and the first over-under tile is yellow.
    painting = tmp_path / "painted.mp4"
    hevc, half = tmp_path / "mono.mp4", tmp_path / "half.mp4"
    avc, over = tmp_path / "packed.mp4", tmp_path / "over.mp4"
    painted_master(painting)
    for file, size in ((hevc, "384:192"), (half, "384:384")):
        ffmpeg("-i", painting, "-t", "2", "-vf", f"scale={size},setsar=1", "-c:v", "libx265", "-threads", "2",
               "-x265-params", "pools=1:frame-threads=1:log-level=error", "-tag:v", "hvc1", file)
    ffmpeg("-i", painting, "-t", "2", "-c", "copy", avc)
    ffmpeg("-i", painting, "-t", "2", "-vf", "scale=384:384,setsar=1", "-c:v", "libx264", "-threads", "2", over)
    mono, packed = hevc.read_bytes(), avc.read_bytes()
    # The latter two fixtures signal unsupported layouts. Their ordinary video
    # payloads let the test prove the flat fallback independently of a headset.
    fixtures = (
        (mono, signaling(b"equi"), "360-mono", "green"),
        (half.read_bytes(), signaling(b"hequ"), "180-mono", "green"),
        (packed, signaling(b"hequ", b"side", 3), "180-side-by-side", "red"),
        (over.read_bytes(), signaling(b"equi", b"over"), "360-top-bottom", "yellow"),
        (mono, signaling(b"equi", eyes=3), "multiview", None),
        (mono, signaling(b"prim", optional=atom(b"lnsc", b"")), "parametric", None),
        (mono, signaling(b"hequ", optional=atom(b"must", ZERO + b"xxxx")), "unsupported", None),
    )
    stray = tmp_path / "ordinary.mp4"
    stray.write_bytes(packed + atom(b"free", signaling(b"equi")))
    assert inspect(stray) is None
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    root = tmp_path / "library"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text('{"institution":"station","schema":1,"works":[]}', encoding="utf-8")
    operator = secrets.token_urlsafe(32)
    auth = {"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1"}
    privacy = {"visibility": "public", "embed": "anywhere", "download": False}
    with ExitStack() as stack:
        app = create_app(root, tmp_path / "workspace.sqlite", operator, "station")
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                stack.callback(stop)
        client = app.test_client()
        server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        stack.enter_context(service_worker(server))
        base = f"http://127.0.0.1:{server.server_port}"
        publisher = Flask("projected-media-publisher")

        @publisher.get("/<uuid:uid>")
        def published(uid):
            return f'<iframe title="Program" width="720" height="510" src="{base}/embed/work/{uid}"></iframe>'

        host = make_server("127.0.0.1", 0, publisher, threaded=True, request_handler=QuietHandler)
        stack.enter_context(service_worker(host))
        publisher_origin = f"http://127.0.0.1:{host.server_port}"
        with sync_playwright() as pw, chromium(pw, ["--enable-unsafe-swiftshader"]) as browser:
            viewer = browser.new_page()
            for source, atoms, mode, color in fixtures:
                media = signal_video(source, atoms)
                digest = sha256(media).hexdigest()
                upload = client.post("/api/library/uploads", headers=auth, data={
                    "file": (BytesIO(media), mode + (".mov" if mode == "180-side-by-side" else ".mp4")),
                    "upload_id": secrets.token_hex(16),
                })
                assert upload.status_code == 201, upload.text
                uid = upload.json["id"]
                work = f"/api/library/work/{uid}"
                watch, embed = f"/watch/work/{uid}", f"/embed/work/{uid}"
                assert client.get(watch).status_code == 404
                assert client.put(work + "/privacy", headers=auth, json=privacy).status_code == 200
                assert client.get(work + "/details", headers=auth).json["panorama"] == "source"
                original = next(item for item in client.get(work, headers=auth).json["files"] if item["role"] == "original")
                assert original["sha256"] == digest and (root / "objects" / digest).read_bytes() == media
                target = viewer
                if mode == "180-side-by-side":
                    assert viewer.goto(publisher_origin + "/" + uid).ok
                    target = viewer.frame_locator("iframe")
                else:
                    assert viewer.goto(base + watch).ok
                video = target.locator("video")
                assert video.evaluate("""async v => {
                    v.muted = true;
                    await v.play();
                    await new Promise(resolve => v.requestVideoFrameCallback(resolve));
                    return v.videoWidth;
                }""") == 384
                src = urljoin(base, video.get_attribute("src"))
                assert client.get(src + "?download=1").status_code == 403
                assert client.get("/objects/" + digest).status_code == 404
                if color:
                    expect(target.locator("[data-panorama]")).to_have_attribute("data-panorama", mode)
                    canvas = target.get_by_label("Panoramic view")
                    expect(canvas).to_be_visible()
                    detect_color(canvas, color)
                    if mode == "360-mono":
                        with browser.new_context(locale="fr-FR") as french:
                            french_page = french.new_page()
                            french_page.goto(base + watch)
                            french_canvas = french_page.get_by_label("Vue panoramique")
                            expect(french_canvas).to_be_visible()
                            french_page.get_by_role("button", name="Regarder à plat").focus()
                            french_page.keyboard.press("Enter")
                            expect(french_canvas).to_be_hidden()
                            french_page.get_by_role("button", name="Explorer le panorama").focus()
                            french_page.keyboard.press("Enter")
                            expect(french_canvas).to_be_visible()
                        for _ in range(12):
                            canvas.press("ArrowRight")
                        detect_color(canvas, "blue")
                        details = work + "/details"
                        saved = client.get(details, headers=auth).json
                        assert client.put(details, headers=auth, json=saved | {"panorama": "flat"}).status_code == 200
                        assert "data-panorama=" not in client.get(watch).text
                        assert client.put(details, headers=auth, json=saved).status_code == 200
                        versions = work + "/versions"
                        initial = client.get(versions, headers=auth).json[0]["key"]
                        replacement = client.post(versions, headers=auth, data={
                            "current": initial, "video": (BytesIO(packed), "replacement.mp4"),
                        })
                        assert replacement.status_code == 200, replacement.text
                        assert "data-panorama=" not in client.get(watch).text
                        restored = client.post(versions + "/restore", headers=auth,
                                               json={"current": replacement.json["current"], "restore": initial})
                        assert restored.status_code == 200, restored.text
                        assert 'data-panorama="360-mono"' in client.get(watch).text
                else:
                    expect(viewer.locator("[data-panorama]")).to_have_count(0)
                    expect(viewer.get_by_text("Showing a flat video preview.", exact=False)).to_be_visible()
                assert client.put(work + "/privacy", headers=auth,
                                  json=privacy | {"visibility": "private"}).status_code == 200
                assert client.get(src).status_code == 404
                assert client.get(embed).status_code == 404
