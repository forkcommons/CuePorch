"""Verify both commercial CENC profiles with real HTTPS and generated media."""

from base64 import b64decode, b64encode
from contextlib import ExitStack, closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import hmac
from ipaddress import ip_address
import json
import os
import re
import secrets
import sqlite3
import ssl
from struct import unpack_from
from threading import Event, Thread
from urllib.parse import urljoin
from uuid import UUID
from xml.etree import ElementTree as ET

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from flask import Flask, Response, request
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server
import pytest

from browser import chromium
from catalog import version_snapshot, video_version_key
from institution import create_app
import playready_proxy
from protected_dash_media import CENC, MPD, atom
import widevine_proxy as proxy
from test_drive_import import QuietHandler, service_worker
from test_protected_dash_media import build_fixture
from test_protected_playback import TEAM, US, CA, wait_state


PLAYREADY_TEST_CDM = """(() => {
  const challenge = new Uint8Array([0, ...Array.from('opaque-challenge', char => char.charCodeAt(0)), 255]);
  window.requestedSystems = [];
  Object.defineProperty(navigator, 'requestMediaKeySystemAccess', {value: async (system, configurations) => {
    window.requestedSystems.push(system);
    if (localStorage.getItem('cdm-unavailable')) throw new DOMException('Unavailable', 'NotSupportedError');
    if (system !== 'com.microsoft.playready.recommendation' || configurations[0].sessionTypes[0] !== 'temporary') {
      throw new Error('Unexpected protection profile');
    }
    return {createMediaKeys: async () => ({createSession: () => new class extends EventTarget {
      generateRequest(type, data) {
        window.protectedInit = [type, data.byteLength];
        this.dispatchEvent(new MediaKeyMessageEvent('message', {
          messageType: 'license-request', message: challenge.buffer,
        }));
      }
      update(reply) { window.protectedReply = Array.from(new Uint8Array(reply)); }
    }()})};
  }});
  Object.defineProperty(HTMLMediaElement.prototype, 'setMediaKeys', {value: async () => {}});
})();"""


def tls_fixture(root):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Local DRM proxy fixture")])
    now = datetime.now(timezone.utc)
    certificate = (x509.CertificateBuilder().issuer_name(name).subject_name(name)
                   .public_key(key.public_key()).serial_number(x509.random_serial_number())
                   .not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(hours=1))
                   .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]), critical=False)
                   .sign(key, hashes.SHA256()))
    cert_path, key_path = root / "fixture.pem", root / "fixture-key.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    return (str(cert_path), str(key_path)), ssl.create_default_context(cafile=str(cert_path))


@pytest.mark.parametrize("profile", ["widevine", "playready"])
def test_drm_proxy_contract(tmp_path, monkeypatch, profile):
    system = proxy if profile == "widevine" else playready_proxy
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_ANALYTICS_PROXIES", "127.0.0.1")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    tls, trusted = tls_fixture(tmp_path)
    upstream = Flask("partner")
    seen = []
    in_flight, release, deny = Event(), Event(), Event()
    reply = b"\x00opaque-license\xfe"

    @upstream.post("/license")
    def license_fixture():
        body = request.get_data()
        seen.append((request.path, body, dict(request.headers)))
        if deny.is_set():
            return Response(status=403)
        if body == b"redirect":
            return Response(status=307, headers={"Location": "/too-far"})
        if body == b"oversize":
            return Response((bytes(proxy.LICENSE_LIMIT), b"x"), mimetype=proxy.OCTETS)
        if body == b"hold":
            in_flight.set()
            release.wait(5)
        return Response(reply, mimetype=proxy.OCTETS)

    root = tmp_path / "library"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text('{"institution":"station","schema":1,"works":[]}', encoding="utf-8")
    database = tmp_path / "workspace.sqlite"
    source = tmp_path / "source.mp4"
    build_fixture(source)
    operator = secrets.token_urlsafe(32)
    token = secrets.token_urlsafe(32)
    auth = TEAM | {"Authorization": "Bearer " + operator}
    prior_key = secrets.token_bytes(16)
    with closing(sqlite3.connect(database)) as con, con:
        con.execute("""CREATE TABLE library_protected_widevine (
            generation TEXT PRIMARY KEY, kid BLOB NOT NULL UNIQUE, fingerprint BLOB NOT NULL UNIQUE,
            pssh BLOB, content_key BLOB, credential BLOB)""")
        fingerprint_key = hmac.digest(operator.encode(), b"CuePorch used Widevine keys", "sha256")
        con.execute("INSERT INTO library_protected_widevine (generation,kid,fingerprint) VALUES(?,?,?)",
                    ("retired", secrets.token_bytes(16), hmac.digest(fingerprint_key, prior_key, "sha256")))

    with ExitStack() as stack:
        partner = make_server("127.0.0.1", 0, upstream, threaded=True, ssl_context=tls, request_handler=QuietHandler)
        stack.enter_context(service_worker(partner))
        monkeypatch.setenv(f"CUEPORCH_{profile.upper()}_PROXY_URL", f"https://127.0.0.1:{partner.server_port}/license")
        app = create_app(root, database, operator, "station")
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                stack.callback(stop)
        client = app.test_client()
        privacy = {"visibility": "public", "embed": "anywhere", "domains": [], "download": True}
        with source.open("rb") as stream:
            uploaded = client.post("/api/library/uploads", headers=auth, data={
                "file": (stream, "Protected fixture.mp4", "video/mp4"), "upload_id": secrets.token_hex(16),
                "privacy": json.dumps(privacy),
            }, content_type="multipart/form-data")
        assert uploaded.status_code in (200, 201, 202)
        work = uploaded.get_json()["id"]
        prior = tmp_path / "historical.mp4"
        build_fixture(prior, color="0x2040dd")
        prior_bytes = prior.read_bytes()
        prior_digest = sha256(prior_bytes).hexdigest()
        (root / "objects" / prior_digest).write_bytes(prior_bytes)
        manifest = root / "manifest.json"
        collection = json.loads(manifest.read_text(encoding="utf-8"))
        current = collection["works"][0]
        previous = version_snapshot(current)
        previous["files"] = [dict(item, sha256=prior_digest, bytes=len(prior_bytes))
                             if item["role"] in ("original", "playback") else item for item in previous["files"]]
        current["versions_history"] = [previous]
        manifest.write_text(json.dumps(collection), encoding="utf-8")
        prefix = "/api/library/work/" + work
        control = prefix + "/protected-playback"
        assert client.put(prefix + "/privacy", headers=auth, json=privacy).status_code == 200
        assert client.put(prefix + "/regions", headers=auth, json={"mode": "allow", "areas": ["US"]}).status_code == 200
        digest = client.get(control, headers=auth).get_json()["renditionDigest"]
        assert digest and len(digest) == 64
        kid, content_key = UUID(bytes=secrets.token_bytes(16)), secrets.token_hex(16)
        config = {"kid": str(kid), "key": content_key, "bearer": token, "source": digest}
        if profile == "widevine":
            # Version 0 data is opaque to CuePorch. A real provider supplies the full PSSH.
            system_data = b"\x12\x10" + kid.bytes
            box = atom(b"pssh", bytes(4) + proxy.SYSTEM.bytes + len(system_data).to_bytes(4, "big") + system_data)
            config["pssh"] = b64encode(box).decode()
        assert client.put(control, headers=TEAM, json={"action": "enable", profile: config}).status_code == 403
        assert client.put(control, headers=auth, json={"action": "enable", profile: dict(config, source="wrong")}
                          ).status_code == 409
        assert client.put(control, headers=auth, json={"action": "enable", profile: dict(config, pssh="eA==")}
                          ).status_code == 400
        assert client.put(control, headers=auth, json={"action": "enable", profile: config, "keySystem": "clear-key"}
                          ).status_code == 400
        assert client.put(control, headers=auth, json={"action": "enable", "widevine": config, "playready": config}
                          ).status_code == 400
        assert client.put(control, headers=auth, json={"action": "enable", profile: dict(config, key=prior_key.hex())}
                          ).status_code == 409
        assert client.put(control, headers=auth, json={"action": "enable", profile: config}).status_code == 200
        wait_state(lambda: client.get(control, headers=auth).get_json(), "ready")
        assert client.put(control, headers=auth, json={"action": "rotate"}).status_code == 409
        assert client.put(control, headers=auth, json={"action": "rotate", profile: config}).status_code == 409
        page = client.get("/watch/work/" + work, headers=US).get_data(as_text=True)
        player = json.loads(re.search(r'<script type="application/json" id="protectedPlayback">(.*?)</script>', page, re.S)[1])
        assert player["keySystem"] == system.KEY_SYSTEM
        review_link = client.post(prefix + "/review-links", headers=auth,
                                  json={"name": "Protected review", "allow_versions": True})
        assert review_link.status_code == 201
        review = review_link.get_json()["path"]
        current_review = client.get(review, headers=US)
        assert current_review.status_code == 200 and system.KEY_SYSTEM in current_review.get_data(as_text=True)
        historical_review = client.get(review, query_string={"version": video_version_key(previous)}, headers=US)
        assert historical_review.status_code == 503 and "Retry-After" not in historical_review.headers
        assert b"protectedPlayback" not in historical_review.data and b"/shared-video/" not in historical_review.data
        assert token not in page and content_key not in page and str(partner.server_port) not in player["license"]
        headers = US | {"X-CuePorch-Protected-Grant": player["grant"], "Content-Type": proxy.OCTETS}
        mpd = ET.fromstring(client.get(player["manifest"], headers=headers).data)
        signals = mpd.findall(f".//{{{MPD}}}ContentProtection[@schemeIdUri='urn:uuid:{system.SYSTEM}']/{{{CENC}}}pssh")
        assert len(signals) == 2 and signals[0].text == signals[1].text
        pssh = b64decode(signals[0].text, validate=True)
        if profile == "playready":
            assert unpack_from(">I4sI16sI", pssh) == (len(pssh), b"pssh", 0, system.SYSTEM.bytes, len(pssh) - 32)
            assert unpack_from("<IHHH", pssh, 32) == (len(pssh) - 32, 1, 1, len(pssh) - 42)
            header = ET.fromstring(pssh[42:].decode("utf-16-le"))
            assert header.tag == f"{{{system.WRM_NS}}}WRMHEADER" and header.get("version") == "4.2.0.0"
            key_node, = header.findall("./*/{*}PROTECTINFO/{*}KIDS/{*}KID")
            assert key_node.attrib == {"ALGID": "AESCTR", "VALUE": b64encode(kid.bytes_le).decode()}
            assert not header.findall(".//{*}LA_URL")
            assert mpd.find(f".//{{{MPD}}}ContentProtection[@value='cenc']").get(f"{{{CENC}}}default_KID") == str(kid)
        else:
            assert signals[0].text == config["pssh"]
        init = client.get(urljoin(player["manifest"], "init-stream0.m4s"), headers=headers, buffered=True)
        assert init.status_code == 200 and pssh in init.data
        with closing(sqlite3.connect(database)) as con:
            stored = con.execute("SELECT content_key,credential,provider FROM library_protected_widevine WHERE kid=?",
                                 (kid.bytes,)).fetchone()
            assert stored[0] is None and token.encode() not in stored[1] and stored[2] == profile
            assert con.execute("SELECT provider FROM library_protected_widevine WHERE generation='retired'").fetchone() == (
                "widevine",)
            assert con.execute("SELECT COUNT(*) FROM library_protected_cut").fetchone() == (0,)
        license_url = player["license"]
        binary = b"\x00opaque-challenge\xff"
        assert client.post(license_url, headers=headers | {"Content-Type": "application/json"},
                           json={"type": "temporary", "kids": [b64encode(kid.bytes).decode()]}).status_code == 404
        assert client.post(license_url, headers=headers | CA, data=binary).status_code == 404
        assert app.test_client().post(license_url, headers=headers, data=binary).status_code == 404
        assert client.post(license_url, headers=headers, data=bytes(proxy.CHALLENGE_LIMIT + 1)).status_code == 413
        assert not seen
        assert client.post(license_url, headers=headers, data=binary).status_code == 502  # Untrusted certificate.
        assert not seen
        monkeypatch.setattr(proxy.ssl, "create_default_context", lambda: trusted)
        response = client.post(license_url + "?url=https://example.test/", headers=headers | {
            "Authorization": "Bearer viewer-controlled", "X-CuePorch-Key-ID": "viewer-controlled",
        }, data=binary)
        assert response.status_code == 200 and response.data == reply and response.cache_control.no_store
        path, received, upstream_headers = seen[-1]
        assert path == "/license" and received == binary
        assert upstream_headers["Authorization"] == "Bearer " + token
        assert upstream_headers["X-Cueporch-Key-Id"] == str(kid)
        assert "Cookie" not in upstream_headers and "X-Cueporch-Protected-Grant" not in upstream_headers
        for payload in (b"redirect", b"oversize"):
            assert client.post(license_url, headers=headers, data=payload).status_code == 502
        assert [item[1] for item in seen] == [binary, b"redirect", b"oversize"]

        if profile == "playready":
            # Chromium runs the CuePorch player and MSE. Only the PlayReady CDM is simulated.
            workspace = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
            stack.enter_context(service_worker(workspace))
            with sync_playwright() as playwright, chromium(playwright) as browser:
                page = browser.new_page(extra_http_headers=US)
                page.add_init_script(PLAYREADY_TEST_CDM)
                address = f"http://127.0.0.1:{workspace.server_port}/watch/work/{work}"
                page.goto(address)
                page.wait_for_function("Array.isArray(window.protectedReply)")
                assert page.evaluate("window.requestedSystems") == [system.KEY_SYSTEM]
                init_type, init_bytes = page.evaluate("window.protectedInit")
                assert init_type == "cenc" and init_bytes >= len(pssh)
                assert bytes(page.evaluate("window.protectedReply")) == reply
                assert seen.pop()[1] == binary
                page.evaluate("localStorage.setItem('cdm-unavailable', '1')")
                page.reload()
                expect(page.locator("#protectedPlaybackStatus")).to_contain_text("Protected playback is unavailable.")
                assert page.evaluate("window.requestedSystems") == [system.KEY_SYSTEM]
                assert page.locator("video").get_attribute("src") is None
                if os.getenv("CUEPORCH_TEST_NATIVE_PLAYREADY") == "1":
                    deny.set()
                    native = browser.new_page(extra_http_headers=US)
                    native.route("**/*", lambda route: route.continue_() if route.request.url.startswith(
                        f"http://127.0.0.1:{workspace.server_port}/") else route.abort())
                    with native.expect_response(lambda response: response.url.endswith("/license")) as denied:
                        native.goto(address)
                    assert denied.value.status == 502
                    expect(native.locator("#protectedPlaybackStatus")).to_contain_text("Protected playback is unavailable.")
                    challenge = seen.pop()[1]
                    assert challenge and challenge != binary
                    deny.clear()

        # Revocation while the HTTPS exchange is outstanding also suppresses the returned license.
        responses = []
        worker = Thread(target=lambda: responses.append(client.post(license_url, headers=headers, data=b"hold")), daemon=True)
        worker.start()
        try:
            assert in_flight.wait(5)
            assert app.test_client().put(control, headers=auth, json={"action": "withdraw"}).status_code == 200
        finally:
            release.set()
            worker.join(8)
        assert [result.status_code for result in responses] == [404]
        assert client.post(license_url, headers=headers, data=binary).status_code == 404
        assert client.get(player["manifest"], headers=headers).status_code == 404
        assert [item[1] for item in seen] == [binary, b"redirect", b"oversize", b"hold"]
