"""Verify the partner-proxy contract with real HTTPS and generated media."""

from base64 import b64encode
from contextlib import ExitStack, closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from ipaddress import ip_address
import json
import re
import secrets
import sqlite3
import ssl
from threading import Event, Thread
from urllib.parse import urljoin
from uuid import UUID
from xml.etree import ElementTree as ET

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from flask import Flask, Response, request
from werkzeug.serving import make_server

from catalog import version_snapshot, video_version_key
from institution import create_app
from protected_dash_media import CENC, MPD, atom
import widevine_proxy as proxy
from test_drive_import import QuietHandler, service_worker
from test_protected_dash_media import build_fixture
from test_protected_playback import TEAM, US, CA, wait_state


def tls_fixture(root):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Local Widevine fixture")])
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


def test_widevine_proxy_contract(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_ANALYTICS_PROXIES", "127.0.0.1")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    tls, trusted = tls_fixture(tmp_path)
    upstream = Flask("partner")
    seen = []
    in_flight, release = Event(), Event()
    reply = b"\x00opaque-license\xfe"

    @upstream.post("/license")
    def license_fixture():
        body = request.get_data()
        seen.append((request.path, body, dict(request.headers)))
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

    with ExitStack() as stack:
        partner = make_server("127.0.0.1", 0, upstream, threaded=True, ssl_context=tls, request_handler=QuietHandler)
        stack.enter_context(service_worker(partner))
        monkeypatch.setenv("CUEPORCH_WIDEVINE_PROXY_URL", f"https://127.0.0.1:{partner.server_port}/license")
        app = create_app(root, database, operator, "station")
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                stack.callback(stop)
        client = app.test_client()
        privacy = {"visibility": "public", "embed": "anywhere", "domains": [], "download": True}
        with source.open("rb") as stream:
            uploaded = client.post("/api/library/uploads", headers=auth, data={
                "file": (stream, "Widevine fixture.mp4", "video/mp4"), "upload_id": secrets.token_hex(16),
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
        # Version 0 fixture data is opaque to CuePorch. A real provider supplies the full PSSH.
        system_data = b"\x12\x10" + kid.bytes
        pssh = atom(b"pssh", bytes(4) + proxy.SYSTEM.bytes + len(system_data).to_bytes(4, "big") + system_data)
        config = {"kid": str(kid), "key": content_key, "pssh": b64encode(pssh).decode(),
                  "bearer": token, "source": digest}
        assert client.put(control, headers=TEAM, json={"action": "enable", "widevine": config}).status_code == 403
        assert client.put(control, headers=auth, json={"action": "enable", "widevine": dict(config, source="wrong")}
                          ).status_code == 409
        assert client.put(control, headers=auth, json={"action": "enable", "widevine": dict(config, pssh="eA==")}
                          ).status_code == 400
        assert client.put(control, headers=auth, json={"action": "enable", "widevine": config}).status_code == 200
        wait_state(lambda: client.get(control, headers=auth).get_json(), "ready")
        assert client.put(control, headers=auth, json={"action": "rotate"}).status_code == 409
        assert client.put(control, headers=auth, json={"action": "rotate", "widevine": config}).status_code == 409
        page = client.get("/watch/work/" + work, headers=US).get_data(as_text=True)
        player = json.loads(re.search(r'<script type="application/json" id="protectedPlayback">(.*?)</script>', page, re.S)[1])
        assert player["keySystem"] == proxy.KEY_SYSTEM
        review_link = client.post(prefix + "/review-links", headers=auth,
                                  json={"name": "Widevine review", "allow_versions": True})
        assert review_link.status_code == 201
        review = review_link.get_json()["path"]
        current_review = client.get(review, headers=US)
        assert current_review.status_code == 200 and proxy.KEY_SYSTEM in current_review.get_data(as_text=True)
        historical_review = client.get(review, query_string={"version": video_version_key(previous)}, headers=US)
        assert historical_review.status_code == 503 and "Retry-After" not in historical_review.headers
        assert b"protectedPlayback" not in historical_review.data and b"/shared-video/" not in historical_review.data
        assert token not in page and content_key not in page and str(partner.server_port) not in player["license"]
        headers = US | {"X-CuePorch-Protected-Grant": player["grant"], "Content-Type": proxy.OCTETS}
        mpd = ET.fromstring(client.get(player["manifest"], headers=headers).data)
        signals = mpd.findall(f".//{{{MPD}}}ContentProtection[@schemeIdUri='urn:uuid:{proxy.SYSTEM}']/{{{CENC}}}pssh")
        assert len(signals) == 2 and all(item.text == config["pssh"] for item in signals)
        init = client.get(urljoin(player["manifest"], "init-stream0.m4s"), headers=headers, buffered=True)
        assert init.status_code == 200 and pssh in init.data
        with closing(sqlite3.connect(database)) as con:
            stored = con.execute("SELECT content_key,credential FROM library_protected_widevine").fetchone()
            assert stored[0] is None and token.encode() not in stored[1]
            assert con.execute("SELECT COUNT(*) FROM library_protected_cut").fetchone() == (0,)
        license_url = player["license"]
        binary = b"\x00opaque-challenge\xff"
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
