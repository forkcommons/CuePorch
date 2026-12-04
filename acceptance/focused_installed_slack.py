"""Test the installed Slack delivery path with a runner-local TLS receiver."""

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from uuid import uuid4

from flask import Flask, Response, request
from playwright.sync_api import sync_playwright
import psutil
import requests
from werkzeug.serving import make_server

from browser import chromium
from focused_installed_drive import digest, fixture_certificate
from installed_simulcast import tls_certificate
from test_drive_import import QuietHandler, service_worker


HOOK_PATH = "/services/T00000000/B00000000/" + "a" * 32
HOOK_HOST = "hooks.slack.com"
HOOK_URL = "https://" + HOOK_HOST + HOOK_PATH


def check_collections(api, base, operator, media, received):
    auth = {"Authorization": f"Bearer {operator}"}
    marker = {"X-CuePorch-Viewer": "1"}

    def body(response, expected):
        assert response.status == expected, (response.status, response.text())
        return response.json()

    def folder(name):
        return body(api.post(base + "/api/library/folders", headers=auth, data={
            "name": name, "color": "#75198a", "parent": None,
        }), 201)["id"]

    def upload(folder_id):
        uid = body(api.post(base + "/api/library/uploads", headers=auth, multipart={
            "folder": folder_id, "upload_id": str(uuid4()),
            "file": {"name": "Screening.mp4", "mimeType": "video/mp4", "buffer": media},
        }), 201)["id"]
        assert api.put(base + f"/api/library/work/{uid}/privacy", headers=auth, data={
            "visibility": "public", "embed": "anywhere",
        }).ok
        return uid

    watched = folder("Festival")
    outside = upload(folder("Other"))
    disabled, enabled, spanish = (upload(watched) for _ in range(3))
    settings = base + f"/api/library/folders/{watched}/slack"

    def save(topics, language="en", webhook=""):
        current = body(api.get(settings, headers=auth), 200)
        return body(api.put(settings, headers=auth | {"X-CuePorch-Slack": "1"}, data={
            "revision": current["revision"], "topics": topics, "webhook": webhook,
            "enabled": True, "recursive": False, "language": language,
        }), 200)

    save(["upload"], webhook=HOOK_URL)
    body(api.post(base + "/api/viewer/signup", headers=marker, data={
        "name": "Fixture viewer", "email": "viewer@example.invalid", "password": "Fixture password 7",
    }), 201)
    collection = body(api.post(base + "/api/viewer/collections", headers=marker, data={
        "title": "Private research reel", "description": "",
    }), 201)["id"]

    def add(work):
        assert api.put(base + f"/api/viewer/collections/{collection}/videos/work/{work}", headers=marker, data={}).ok

    add(disabled)
    assert body(api.get(settings, headers=auth), 200)["deliveries"] == []
    save(["collection"])
    add(outside)
    assert body(api.get(settings, headers=auth), 200)["deliveries"] == []
    add(enabled)
    deadline = time.monotonic() + 20
    while not received and time.monotonic() < deadline:
        time.sleep(.2)
    assert received == [{"text": f"A video was added to a collection. <{base}/team/video/{enabled}|Open in CuePorch>",
                         "unfurl_links": False, "unfurl_media": False}], received
    add(enabled)
    assert len(body(api.get(settings, headers=auth), 200)["deliveries"]) == 1
    save(["collection"], "es")
    add(spanish)
    deadline = time.monotonic() + 20
    while len(received) < 2 and time.monotonic() < deadline:
        time.sleep(.2)
    assert len(received) == 2 and received[1]["text"] == (
        f"Se añadió un video a una colección. <{base}/team/video/{spanish}|Abrir en CuePorch>"
    ), received
    return {"default_no_notice": True, "outside_folder_no_notice": True, "no_duplicate": True,
            "loopback_tls_deliveries": 2, "english_and_spanish": True, "no_actor_or_collection_detail": True}


def driver(launcher, package, report):
    assert os.getenv("GITHUB_ACTIONS") == "true", "Run only on a disposable GitHub runner"
    addresses = {item[4][0] for item in socket.getaddrinfo(HOOK_HOST, 443, type=socket.SOCK_STREAM)}
    assert addresses == {"127.0.0.1"}, f"Webhook host is not exclusively loopback: {addresses}"
    bundle = launcher.parent / "service" / "_internal" / "certifi" / "cacert.pem"
    original = bundle.read_bytes()
    with TemporaryDirectory(prefix="cueporch-slack-") as scratch:
        root = Path(scratch)
        cert, key = fixture_certificate(root, {HOOK_HOST + ":443"})
        front = root / "frontend"
        front.mkdir()
        front_cert, front_key = tls_certificate(front)
        received = []
        webhook = Flask("webhook-fixture")

        @webhook.post(HOOK_PATH)
        def deliver():
            assert "Authorization" not in request.headers
            received.append(request.get_json())
            return "ok"

        proxy = Flask("workspace-loopback-proxy")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            service_port = sock.getsockname()[1]
        backend = f"http://127.0.0.1:{service_port}"

        @proxy.route("/<path:path>", methods=["GET", "POST", "PUT", "DELETE"])
        def workspace(path):
            assert not path.startswith("desktop")
            headers = {k: v for k, v in request.headers if k.lower() not in {"content-length", "connection"}}
            with requests.Session() as session:
                session.trust_env = False
                response = session.request(request.method, backend + "/" + path, params=request.args,
                                           headers=headers, data=request.get_data(), allow_redirects=False, timeout=30)
            clean_headers = [(k, v) for k, v in response.raw.headers.items()
                             if k.lower() not in {"content-length", "transfer-encoding", "content-encoding", "connection"}]
            return Response(response.content, response.status_code, clean_headers)

        server = make_server("127.0.0.1", 0, proxy, threaded=True, request_handler=QuietHandler,
                             ssl_context=(str(front_cert), str(front_key)))
        sink = make_server("127.0.0.1", 443, webhook, threaded=True, request_handler=QuietHandler,
                           ssl_context=(str(cert), str(key)))
        origin = f"https://127.0.0.1:{server.server_port}"
        clip = root / "fixture.mp4"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                        "testsrc2=size=320x180:rate=24", "-t", "1", "-c:v", "libx264", str(clip)], check=True)
        home = root / "workspace"
        env = dict(os.environ, CUEPORCH_PUBLIC_URL=origin, CUEPORCH_DESKTOP_PORT=str(service_port))
        # The direct webhook client ignores proxy and CA environment variables. Add a fixture
        # trust anchor only in the runner's disposable install, then restore the exact file.
        try:
            bundle.write_bytes(original + b"\n" + cert.read_bytes())
            with service_worker(server), service_worker(sink):
                with subprocess.Popen([str(launcher), "--data", str(home), "--headless"], env=env) as proc:
                    shell = None
                    try:
                        marker = home / "desktop-session.json"
                        deadline = time.monotonic() + 45
                        while not marker.exists() and proc.poll() is None and time.monotonic() < deadline:
                            time.sleep(.1)
                        token = json.loads(marker.read_text(encoding="utf-8"))["url"].partition("#")[2]
                        shell = {"Authorization": "Bearer " + token}
                        requests.post(backend + "/desktop/api/setup", headers=shell, timeout=20,
                                      json={"institution": "Collection Slack proof"}).raise_for_status()
                        operator = json.loads((home / "operator.json").read_text(encoding="utf-8"))["operator"]
                        with sync_playwright() as playwright, chromium(playwright) as browser:
                            context = browser.new_context(ignore_https_errors=True)
                            result = check_collections(context.request, origin, operator, clip.read_bytes(), received)
                    finally:
                        try:
                            if shell and proc.poll() is None:
                                requests.post(backend + "/desktop/api/quit", headers=shell, timeout=10).raise_for_status()
                                proc.wait(timeout=20)
                        finally:
                            if proc.poll() is None:
                                for child in psutil.Process(proc.pid).children(recursive=True):
                                    child.terminate()
                                proc.terminate()
        finally:
            bundle.write_bytes(original)
        assert bundle.read_bytes() == original and proc.returncode == 0
    report.write_text(json.dumps(dict(result, execution="installed", private_runner_fixture_ca=True,
        installer_sha256=digest(package), launcher_sha256=digest(launcher),
        service_sha256=digest(launcher.parent / "service" / "cueporch-service.exe"),
        candidate="76dd1576ccb2a4eb427b766720e5c6d120c7ef13"), indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    driver(*(Path(value).resolve() for value in sys.argv[1:]))
