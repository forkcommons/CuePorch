"""Drive acceptance against an unmodified CuePorch process and loopback fixtures."""

import argparse
from contextlib import contextmanager
import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
import time
from urllib.parse import parse_qs, urlencode, urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from datetime import datetime, timedelta, timezone
from flask import Flask, Response, request
from playwright.sync_api import expect, sync_playwright
import psutil
import requests
from werkzeug.serving import make_server

from browser import chromium
from test_drive_import import QuietHandler, service_worker


GOOGLE = {"oauth2.googleapis.com:443", "www.googleapis.com:443"}
FILE = "/drive/v3/files/video_1"
MEETINGS = {"google-meet", "zoom", "webex"}


def fixture_certificate(root, targets):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    identity = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "CuePorch Drive test fixture")])
    now = datetime.now(timezone.utc)
    names = [x509.DNSName(host.rsplit(":", 1)[0]) for host in sorted(targets)]
    certificate = (x509.CertificateBuilder().subject_name(identity).issuer_name(identity)
                   .public_key(private_key.public_key()).serial_number(x509.random_serial_number())
                   .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(days=1))
                   .add_extension(x509.SubjectAlternativeName(names), critical=False)
                   .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
                   .sign(private_key, hashes.SHA256()))
    cert, key = root / "fixture.pem", root / "fixture.key"
    cert.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key.write_bytes(private_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                              serialization.NoEncryption()))
    return cert, key


def driver(launcher, package, report, provider):
    with TemporaryDirectory(prefix="cueporch-drive-") as scratch:
        root = Path(scratch)
        if provider == "google-drive":
            targets, name, authorize, filename, item = (
                GOOGLE, "Google Drive", "accounts.google.com", "Drive screening.mp4", "video_1",
            )
        elif provider in MEETINGS:
            from focused_meeting_fixtures import PROVIDERS
            targets, name, authorize, filename, item = PROVIDERS[provider]
        else:
            from focused_cloud_fixtures import PROVIDERS
            targets, name, authorize, filename, item = PROVIDERS[provider]
        cert, key = fixture_certificate(root, targets)
        clip = root / "fixture.mp4"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                        "-i", "testsrc2=size=320x180:rate=24", "-t", "2", "-c:v", "libx264",
                        "-movflags", "+faststart", str(clip)], check=True)
        media = clip.read_bytes()
        row = dict(id="video_1", name="Drive screening.mp4", mimeType="video/mp4", version="7",
                   size=str(len(media)), md5Checksum=hashlib.md5(media, usedforsecurity=False).hexdigest(),
                   capabilities={"canDownload": True})
        fixture = Flask("drive-fixture")
        calls = {"downloads": 0, "revoked": False, "tamper": True}

        @fixture.post("/token")
        def token():
            verifier = hashlib.sha256(request.form["code_verifier"].encode()).digest()
            assert base64.urlsafe_b64encode(verifier).decode().rstrip("=") == calls["challenge"]
            assert request.form["client_id"] == "fixture-client"
            assert request.form["client_secret"] == "fixture-secret"
            return dict(access_token="fixture-access", refresh_token="fixture-refresh", expires_in=3600,
                        token_type="Bearer", scope="https://www.googleapis.com/auth/drive.readonly")

        @fixture.post("/revoke")
        def revoke():
            assert request.form["token"] == "fixture-refresh"
            calls["revoked"] = True
            return "", 200

        @fixture.get("/drive/v3/files")
        @fixture.get(FILE)
        def files():
            assert request.headers["Authorization"] == "Bearer fixture-access"
            if request.path != FILE:
                return dict(files=[row])
            if request.args.get("alt") == "media":
                calls["downloads"] += 1
                payload = media[:-1] + bytes([media[-1] ^ 1]) if calls["tamper"] else media
                return Response(payload, mimetype="video/mp4")
            return row

        if provider in MEETINGS:
            from focused_meeting_fixtures import create_fixture
            fixture = create_fixture(provider, calls, media, filename, item)
        elif provider != "google-drive":
            from focused_cloud_fixtures import create_fixture
            fixture = create_fixture(provider, calls, media, filename, item)
        server = make_server("127.0.0.1", 0, fixture, threaded=True, request_handler=QuietHandler,
                             ssl_context=(str(cert), str(key)))

        class FixtureConnect(BaseHTTPRequestHandler):
            """Terminate only allowlisted outgoing requests on the local fixture."""

            def do_CONNECT(self):
                if self.path not in targets:
                    self.send_error(502)
                    return
                # Stream raw TLS bytes to the loopback fixture. This proxy cannot reach the internet.
                import select
                with socket.create_connection(server.server_address, timeout=5) as peer:
                    self.send_response_only(200)
                    self.end_headers()
                    peers = {self.connection: peer, peer: self.connection}
                    while ready := select.select(list(peers), [], [], 10)[0]:
                        for source in ready:
                            data = source.recv(65536)
                            if not data:
                                return
                            peers[source].sendall(data)

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), FixtureConnect) as proxy, service_worker(server):
            worker = Thread(target=proxy.serve_forever, daemon=True)
            worker.start()
            try:
                result = exercise(root, launcher, proxy.server_port, cert, calls, (provider, name, authorize, filename, item))
            finally:
                proxy.shutdown()
                worker.join()
        report.write_text(json.dumps(dict(
            result, execution=os.getenv("CUEPORCH_FOCUSED_EXECUTION", "signed-build-layout"), candidate="76dd1576ccb2a4eb427b766720e5c6d120c7ef13",
            tree="4f9a4e2da3b47762c96be1c1e7a3ada70f1f8384",
            installer_sha256=digest(package), launcher_sha256=digest(launcher),
            service_sha256=digest(launcher.parent / "service" / "cueporch-service.exe"),
        ), indent=2) + "\n", encoding="utf-8")


def exercise(root, launcher, proxy_port, cert, calls, contract, check=None):
    env = dict(CUEPORCH_PUBLIC_URL="",
               HTTPS_PROXY=f"http://127.0.0.1:{proxy_port}", HTTP_PROXY=f"http://127.0.0.1:{proxy_port}",
               NO_PROXY="127.0.0.1,localhost", REQUESTS_CA_BUNDLE=str(cert))
    prefix = "CUEPORCH_" + (contract[0] if contract else "GOOGLE_DRIVE").replace("-", "_").upper()
    env[prefix + "_CLIENT_ID"] = "fixture-client"
    env[prefix + "_CLIENT_SECRET"] = "" if contract and contract[0] == "zoom" else "fixture-secret"
    with installed_workspace(root, launcher, env) as (base, operator, _):
        return (check or browser_import)(base, operator, calls, contract)


@contextmanager
def installed_workspace(root, launcher, settings, *, port=None):
    if port is None:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
    home = root / "profile"
    base = f"http://127.0.0.1:{port}"
    env = dict(os.environ, CUEPORCH_DESKTOP_PORT=str(port)) | settings
    with subprocess.Popen([str(launcher), "--data", str(home), "--headless"], env=env) as process:
        shell = None
        try:
            marker = home / "desktop-session.json"
            deadline = time.monotonic() + 45
            while not marker.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(.1)
            if not marker.is_file():
                raise RuntimeError(f"Desktop session did not start, launcher status={process.poll()}")
            desktop = json.loads(marker.read_text(encoding="utf-8"))["url"].partition("#")[2]
            shell = {"Authorization": f"Bearer {desktop}"}
            requests.post(base + "/desktop/api/setup", headers=shell, timeout=20,
                          json={"institution": "Focused acceptance"}).raise_for_status()
            operator = json.loads((home / "operator.json").read_text(encoding="utf-8"))["operator"]
            yield base, operator, home
        finally:
            try:
                if shell and process.poll() is None:
                    requests.post(base + "/desktop/api/quit", headers=shell, timeout=10).raise_for_status()
                    process.wait(timeout=25)
            finally:
                if process.poll() is None:
                    for child in psutil.Process(process.pid).children(recursive=True):
                        child.terminate()
                    process.terminate()
    assert process.returncode == 0

def browser_import(base, operator, calls, contract):
    provider, name, authorize, filename, item = contract
    pkce = provider != "box"
    def consent(route):
        query = parse_qs(urlsplit(route.request.url).query)
        callback = query["redirect_uri"][0]
        assert callback == base + f"/integration/oauth/{provider}/callback"
        if pkce:
            assert query["code_challenge_method"] == ["S256"]
            calls["challenge"] = query["code_challenge"][0]
        location = callback + "?" + urlencode(dict(state=query["state"][0], code="fixture-code"))
        route.fulfill(status=302, headers={"Location": location})

    with sync_playwright() as playwright, chromium(playwright) as browser:
        context = browser.new_context()
        context.route(f"https://{authorize}/**", consent)
        context.route(lambda url: urlsplit(url).hostname not in {authorize, "127.0.0.1"},
                      lambda route: route.abort())
        page = context.new_page()
        page.goto(base + "/operator/integrations")
        page.get_by_label("Operator credential").fill(operator)
        page.get_by_role("button", name="Open integrations").click()
        page.get_by_role("button", name=f"Connect {name}").click()
        expect(page.locator("#integrationStatus")).to_have_text(f"{name} is connected.")
        page.get_by_role("button", name="Browse recordings" if provider in MEETINGS else "Browse videos").click()
        if provider == "google-meet":
            page.get_by_role("button", name="Open Meeting · 2026-12-03 12:00 UTC").click()
            expect(page.locator("#driveVideos").get_by_role("button")).to_have_count(1)
        choice = page.get_by_role("button", name=f"Import {filename}")
        choice.click()
        expect(page.locator("#integrationStatus")).to_contain_text("did not match")
        calls["tamper"] = False
        choice.click()
        receipt = page.locator("#driveReceipt")
        if provider in MEETINGS:
            expect(receipt).to_contain_text("(private)", timeout=30000)
        else:
            expect(receipt).to_have_text(f"Library video: {filename} (private)", timeout=30000)
        link = receipt.get_by_role("link")
        work = link.get_attribute("href").rsplit("/", 1)[-1]
        headers = {"Authorization": f"Bearer {operator}", "X-CuePorch-Integration": "1"}
        duplicate = requests.post(base + f"/api/integrations/{provider}/import", headers=headers,
                                  json={"file": item}, timeout=30)
        assert (duplicate.status_code, duplicate.json()["id"]) == (200, work)
        assert requests.get(base + f"/watch/local/{work}", timeout=5).status_code == 404
        link.click()
        preview = page.locator("#workspacePreview")
        width = preview.evaluate("async v => {v.muted=true; await v.play(); return v.videoWidth}")
        assert width == 320
        page.goto(base + "/operator/integrations")
        page.get_by_role("button", name=f"Disconnect {name}").click()
        status = "Disconnected here. You can remove CuePorch access in your Webex account." if provider == "webex" else f"{name} disconnected."
        expect(page.locator("#integrationStatus")).to_have_text(status)
        unavailable = requests.get(base + f"/api/integrations/{provider}/files", headers=headers, timeout=5)
        assert unavailable.status_code == 409, unavailable.status_code
        if provider != "webex":
            assert calls["revoked"]
        return {"provider": name, "fixture": "loopback TLS", "pkce_exchange": pkce,
                "corrupt_media_rejected": True, "import_private": True, "anonymous_denied": True,
                "retry_same_id": True, "playback_width": width, "disconnected": True,
                "provider_revoked": calls["revoked"], "cdn_bearer_withheld": calls.get("cdn_bearer_withheld")}


def digest(path):
    with path.open("rb") as content:
        return hashlib.file_digest(content, "sha256").hexdigest()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("launcher", type=Path)
    parser.add_argument("package", type=Path)
    parser.add_argument("report", type=Path)
    parser.add_argument("--provider", choices=["google-drive", "dropbox", "box", *sorted(MEETINGS)], default="google-drive")
    args = parser.parse_args()
    driver(args.launcher.resolve(), args.package.resolve(), args.report.resolve(), args.provider)
