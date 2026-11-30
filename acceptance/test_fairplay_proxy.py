"""Exercise authorized CBCS packaging and a controlled FairPlay SPC/CKC relay."""

from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
from threading import Thread
from time import monotonic, sleep
from urllib.parse import urljoin
from uuid import uuid4

from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding
from flask import Flask, Response, request
from playwright.sync_api import expect, sync_playwright
import pytest
from werkzeug.serving import make_server

from drm_tls import tls_fixture
from browser import chromium
import fairplay_proxy
from institution import create_app
from media_tools import LOCAL_FFMPEG, run_media
import widevine_proxy


PACKAGER = os.getenv("CUEPORCH_TEST_FAIRPLAY_PACKAGER")
TEAM = {"X-CuePorch-Team": "1"}
US = {"X-CuePorch-Region": "US"}

TEST_CDM = """(() => {
  window.systems = [];
  const available = localStorage.getItem('test-fps') !== 'unsupported';
  HTMLMediaElement.prototype.canPlayType = () => 'maybe';
  HTMLMediaElement.prototype.setMediaKeys = async () => {};
  Object.defineProperty(navigator, 'requestMediaKeySystemAccess', {value: async (system, configs) => {
    window.systems.push(system);
    if (!available || system !== 'com.apple.fps') throw new DOMException('Unavailable', 'NotSupportedError');
    if (configs[0].initDataTypes[0] !== 'skd' || configs[0].sessionTypes[0] !== 'temporary') throw new Error();
    return {createMediaKeys: async () => ({
      setServerCertificate: async cert => { window.cert = [...new Uint8Array(cert)]; return true; },
      createSession: () => new class extends EventTarget {
        generateRequest(type, data) {
          if (type !== 'skd' || !data.byteLength) throw new Error();
          const body = Uint8Array.from([0, ...new TextEncoder().encode('local-test-spc'), 255]);
          this.dispatchEvent(new MediaKeyMessageEvent('message', {messageType: 'license-request', message: body.buffer}));
        }
        update(reply) { window.ckc = [...new Uint8Array(reply)]; }
      }(),
    })};
  }});
  // Chromium has no native FairPlay HLS pipeline. Simulate that pipeline's
  // encrypted event only after actually fetching the authorized HLS URL.
  Object.defineProperty(HTMLMediaElement.prototype, 'src', {set: async function (url) {
    window.hls = url;
    const response = await fetch(url);
    if (response.ok) this.dispatchEvent(new MediaEncryptedEvent('encrypted', {
      initDataType: 'skd', initData: new TextEncoder().encode('skd://local-fixture').buffer,
    }));
  }});
})();"""


@pytest.mark.skipif(not PACKAGER, reason="requires opt-in local Shaka Packager")
def test_fairplay_packaging_and_license_relay(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_ANALYTICS_PROXIES", "127.0.0.1")
    monkeypatch.setenv("CUEPORCH_FAIRPLAY_PACKAGER", PACKAGER)
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    tls, trusted = tls_fixture(tmp_path)
    application_der = x509.load_pem_x509_certificate(Path(tls[0]).read_bytes()).public_bytes(Encoding.DER)
    cert = tmp_path / "application.der"
    cert.write_bytes(application_der)
    monkeypatch.setenv("CUEPORCH_FAIRPLAY_CERTIFICATE", str(cert))
    monkeypatch.setattr(widevine_proxy.ssl, "create_default_context", lambda: trusted)
    upstream = Flask("synthetic-fps-license")
    seen = []
    spc, ckc = b"\0local-test-spc\xff", b"\0local-test-ckc\xff"

    @upstream.post("/license")
    def license_fixture():
        body = request.get_data()
        seen.append((body, {name.lower(): value for name, value in request.headers.items()}))
        if body != spc:
            return Response(status=403)
        return Response(ckc, mimetype=widevine_proxy.OCTETS)

    source = tmp_path / "source.mp4"
    result = run_media([*LOCAL_FFMPEG, "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=160x96:r=12:d=5",
                        "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000:d=5",
                        "-c:v", "libx264", "-threads", "2", "-pix_fmt", "yuv420p", "-c:a", "aac", str(source)],
                       timeout=20)
    assert result.returncode == 0
    root = tmp_path / "library"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text('{"institution":"station","schema":1,"works":[]}', encoding="utf8")
    db = tmp_path / "workspace.sqlite"
    operator = secrets.token_urlsafe(32)
    auth = TEAM | {"Authorization": "Bearer " + operator}
    kid, key, bearer = uuid4(), secrets.token_hex(16), secrets.token_urlsafe(32)
    privacy = {"visibility": "public", "embed": "anywhere", "domains": [], "download": True}
    with ExitStack() as stack:
        service = stack.enter_context(make_server("127.0.0.1", 0, upstream, threaded=True, ssl_context=tls))
        worker = Thread(target=service.serve_forever, daemon=True)
        worker.start()
        stack.callback(worker.join, 5)
        stack.callback(service.shutdown)
        monkeypatch.setenv("CUEPORCH_FAIRPLAY_PROXY_URL", f"https://127.0.0.1:{service.server_port}/license")
        app = create_app(root, db, operator, "station")
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                stack.callback(stop)
        client = app.test_client()
        with source.open("rb") as stream:
            uploaded = client.post("/api/library/uploads", headers=auth, data={
                "file": (stream, source.name), "upload_id": secrets.token_hex(16), "privacy": json.dumps(privacy),
            }, content_type="multipart/form-data")
        assert uploaded.status_code in (200, 201, 202)
        work = uploaded.json["id"]
        prefix = f"/api/library/work/{work}"
        assert client.put(prefix + "/privacy", headers=auth, json=privacy).status_code == 200
        assert client.put(prefix + "/regions", headers=auth, json={"mode": "allow", "areas": ["US"]}).status_code == 200
        control = prefix + "/protected-playback"
        digest = client.get(control, headers=auth).json["renditionDigest"]
        provision = dict(action="enable", fairplay=dict(source=digest, kid=str(kid), key=key, bearer=bearer))
        assert client.put(control, headers=TEAM, json=provision).status_code == 403
        assert client.put(control, headers=auth, json=provision).status_code == 200
        until = monotonic() + 30
        while monotonic() < until:
            state = client.get(control, headers=auth).json
            if state["state"] in ("ready", "failed"):
                break
            sleep(.1)
        assert state["state"] == "ready", state
        assert client.put(control, headers=auth, json={"action": "rotate"}).status_code == 409

        watch = client.get("/watch/work/" + work, headers=US).get_data(as_text=True)
        player = json.loads(re.search(r'<script type="application/json" id="protectedPlayback">(.*?)</script>', watch, re.S)[1])
        assert player["keySystem"] == fairplay_proxy.KEY_SYSTEM
        assert key not in watch and bearer not in watch and "/shared-video/" not in watch
        master = client.get(player["manifest"], headers=US)
        assert master.status_code == 200 and master.mimetype == "application/vnd.apple.mpegurl"
        assert master.cache_control.no_store
        sent = len(master.data)
        assert app.test_client().get(player["manifest"], headers=US).status_code == 404
        assert client.get(player["manifest"], headers={"X-CuePorch-Region": "CA"}).status_code == 404
        assert client.get(urljoin(player["manifest"], "dash.mpd"), headers=US).status_code == 404
        for track in ("video", "audio"):
            playlist = client.get(urljoin(player["manifest"], track + ".m3u8"), headers=US)
            assert playlist.status_code == 200
            assert f'URI="skd://{kid}"'.encode() in playlist.data and b"METHOD=SAMPLE-AES" in playlist.data
            fragment, = re.findall(rb"(?m)^" + track.encode() + rb"-1\.m4s$", playlist.data)
            init_path = urljoin(player["manifest"], track + "-init.mp4")
            init = client.get(init_path, headers=US).data
            assert b"cbcs" in init and b"tenc" in init
            segment_path = urljoin(player["manifest"], fragment.decode())
            segment = client.get(segment_path, headers=US).data
            assert key.encode() not in init + segment and bytes.fromhex(key) not in init + segment
            response = client.get(segment_path, headers=US | {"Range": "bytes=0-15"})
            assert response.status_code == 206 and response.data == segment[:16]
            sent += len(playlist.data) + len(init) + len(segment) + len(response.data)
            assert client.head(segment_path, headers=US | {"Range": "bytes=0-15"}).status_code == 206
            assert client.get(segment_path, headers=US | {"Range": "bytes=999999999-"}).status_code == 416
            encoded, decoded = tmp_path / f"{track}-cipher.mp4", tmp_path / f"{track}-decoded.mp4"
            encoded.write_bytes(init + segment)
            flags = f"--enable_raw_key_decryption\n--keys=label=FPS:key_id={kid.hex}:key={key}\n"
            unwrapped = run_media([PACKAGER, "--flagfile=/dev/stdin",
                                   f"in={encoded},stream={track},output={decoded}"],
                                  input_bytes=flags.encode(), timeout=10)
            assert unwrapped.returncode == 0
            fmt = ["-frames:v", "1", "-pix_fmt", "rgb24", "-f", "rawvideo"] if track == "video" else (
                ["-t", "0.25", "-f", "s16le"])
            rendered = run_media([*LOCAL_FFMPEG, "-v", "error", "-i", str(decoded), *fmt, "-"], timeout=10)
            assert rendered.returncode == 0
            if track == "video":
                red, green, blue = rendered.stdout[:3]
                assert red > 230 and green < 16 and blue < 16
            else:
                assert len(rendered.stdout) >= 12000 and any(rendered.stdout)

        headers = US | {"X-CuePorch-Protected-Grant": player["grant"], "Content-Type": widevine_proxy.OCTETS}
        assert app.test_client().get(player["certificate"], headers=headers).status_code == 404
        assert client.get(player["certificate"], headers=headers).data == application_der
        assert client.post(player["license"], headers=headers | {"Origin": "https://other.example"}, data=spc).status_code == 403
        assert not seen
        result = client.post(player["license"], headers=headers | {"Authorization": "Bearer viewer"}, data=spc)
        assert result.status_code == 200 and result.data == ckc
        assert seen[0][0] == spc and seen[0][1]["authorization"] == f"Bearer {bearer}"
        assert seen[0][1]["x-cueporch-key-id"] == str(kid) and "cookie" not in seen[0][1]
        assert client.post(player["license"], headers=headers, data=b"denied").status_code == 502
        bandwidth = client.post("/api/analytics/bandwidth-report", headers=auth, json={"videos": [work]})
        assert bandwidth.status_code == 200
        assert bandwidth.json["totals"]["vod_bytes"] == sent > 0
        workspace = stack.enter_context(make_server("127.0.0.1", 0, app, threaded=True))
        workspace_worker = Thread(target=workspace.serve_forever, daemon=True)
        workspace_worker.start()
        stack.callback(workspace_worker.join, 5)
        stack.callback(workspace.shutdown)
        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page(extra_http_headers=US)
            responses = []
            page.on("response", lambda response: responses.append((response.url.rsplit("/", 1)[-1], response.status)))
            page.add_init_script(TEST_CDM)
            page.goto(f"http://127.0.0.1:{workspace.server_port}/watch/work/{work}")
            page.wait_for_function("""Array.isArray(window.ckc) ||
                document.querySelector('#protectedPlaybackStatus')?.textContent.includes('unavailable')""", timeout=8000)
            assert page.evaluate("Array.isArray(window.ckc)"), responses
            assert bytes(page.evaluate("window.ckc")) == ckc
            assert bytes(page.evaluate("window.cert")) == application_der
            assert page.evaluate("window.systems") == [fairplay_proxy.KEY_SYSTEM]
            assert page.evaluate("window.hls").endswith("/master.m3u8")
            assert seen.pop()[0] == spc
            page.evaluate("localStorage.setItem('test-fps', 'unsupported')")
            page.reload()
            expect(page.locator("#protectedPlaybackStatus")).to_contain_text("Protected playback is unavailable.")
            assert page.evaluate("window.systems") == [fairplay_proxy.KEY_SYSTEM]
            assert page.evaluate("window.hls") is None
        with closing(sqlite3.connect(db)) as con:
            row = con.execute("SELECT content_key,credential,provider FROM library_protected_widevine").fetchone()
            assert row[0] is None and bearer.encode() not in row[1] and row[2] == "fairplay"
        assert client.put(control, headers=auth, json={"action": "withdraw"}).status_code == 200
        assert client.get(player["manifest"], headers=US).status_code == 404
        assert client.get(player["certificate"], headers=headers).status_code == 404
        assert client.post(player["license"], headers=headers, data=spc).status_code == 404
        assert len(seen) == 2
