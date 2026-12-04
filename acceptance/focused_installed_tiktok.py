"""One exact-package TikTok advertiser transfer, with no external account or traffic."""

from hashlib import md5
import json
import os
from pathlib import Path
import select
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4

from flask import Flask, request
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from focused_installed_drive import digest, fixture_certificate, installed_workspace
from test_drive_import import QuietHandler, service_worker


TARGET = "business-api.tiktok.com:443"


def main(launcher, package, receipt):
    with TemporaryDirectory(prefix="cueporch-tiktok-") as temporary:
        root = Path(temporary)
        clip = root / "Porch arts premiere.mp4"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                        "-i", "testsrc2=size=640x360:rate=24", "-t", "5", "-c:v", "libx264",
                        "-movflags", "+faststart", str(clip)], check=True)
        media = clip.read_bytes()
        cert, key = fixture_certificate(root, {TARGET})
        fixture = Flask("fixture-tiktok")
        sent = []

        @fixture.post("/open_api/v2.0/oauth2/access_token/")
        def token():
            assert request.json == dict(app_id="cueporch", secret="fixture-secret", auth_code="fixture-code",
                                        return_advertiser_ids=True, is_long_term=True)
            return dict(code=0, data=dict(access_token="fixture-ads-token", advertiser_ids=["1001", "1002"]))

        @fixture.post("/open_api/v1.3/file/video/ad/upload/")
        def upload():
            assert request.headers["Access-Token"] == "fixture-ads-token"
            assert request.form["advertiser_id"] == "1002"
            assert request.form["upload_type"] == "UPLOAD_BY_FILE"
            assert request.form["video_signature"] == md5(media, usedforsecurity=False).hexdigest()
            assert request.files["video_file"].read() == media
            sent.append(request.form["advertiser_id"])
            return (dict(code=0, data=[dict(video_id="fixture-video-1")]) if len(sent) == 1 else
                    (dict(code=40002, message="upstream outcome ambiguous"), 503))

        sink = make_server("127.0.0.1", 0, fixture, request_handler=QuietHandler, threaded=True,
                           ssl_context=(str(cert), str(key)))

        class Connect(BaseHTTPRequestHandler):
            def do_CONNECT(self):
                if self.path != TARGET:
                    self.send_error(502)
                    return
                with socket.create_connection(sink.server_address, timeout=5) as peer:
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

        with ThreadingHTTPServer(("127.0.0.1", 0), Connect) as proxy, service_worker(sink):
            worker = Thread(target=proxy.serve_forever, daemon=True)
            worker.start()
            settings = dict(CUEPORCH_PUBLIC_URL="", CUEPORCH_TIKTOK_CLIENT_ID="cueporch",
                            CUEPORCH_TIKTOK_CLIENT_SECRET="fixture-secret", REQUESTS_CA_BUNDLE=str(cert),
                            HTTP_PROXY=f"http://127.0.0.1:{proxy.server_port}",
                            HTTPS_PROXY=f"http://127.0.0.1:{proxy.server_port}", NO_PROXY="127.0.0.1,localhost")
            try:
                with installed_workspace(root, launcher, settings) as (base, operator, _):
                    job, work = exercise(base, operator, clip, media, sent)
                with installed_workspace(root, launcher, settings) as (base, operator, _):
                    import requests
                    response = requests.get(base + f"/api/library/work/{work}/social/tiktok", timeout=10,
                                            headers={"Authorization": "Bearer " + operator})
                    response.raise_for_status()
                    outcome = response.json()["jobs"][0]
                    assert outcome["id"] == job and outcome["state"] == "unconfirmed" and len(sent) == 2
            finally:
                proxy.shutdown()
                worker.join()
    receipt.write_text(json.dumps(dict(
        execution=os.getenv("CUEPORCH_FOCUSED_EXECUTION", "signed-build-layout"),
        candidate="76dd1576ccb2a4eb427b766720e5c6d120c7ef13",
        installer_sha256=digest(package), launcher_sha256=digest(launcher),
        advertiser_selected=True, unauthorized_advertiser_rejected=True, uploaded_exact_media=True,
        automatic_and_required_approval=True, ambiguous_submission_not_repeated_after_restart=True,
        external_account_used=False,
    ), indent=2) + "\n")


def exercise(base, operator, clip, media, sent):
    auth = {"Authorization": f"Bearer {operator}"}
    with sync_playwright() as playwright, chromium(playwright) as browser:
        context = browser.new_context()

        def consent(route):
            query = parse_qs(urlsplit(route.request.url).query)
            callback = query["redirect_uri"][0]
            assert callback == base + "/integration/oauth/tiktok/callback"
            link = callback + "?" + urlencode(dict(state=query["state"][0], auth_code="fixture-code"))
            route.fulfill(status=302, headers={"Location": link})

        context.route("https://ads.tiktok.com/**", consent)
        context.route(lambda url: urlsplit(url).hostname not in {"ads.tiktok.com", "127.0.0.1"},
                      lambda route: route.abort())
        page = context.new_page()
        api = context.request
        page.goto(base + "/operator/integrations")
        page.get_by_label("Operator credential").fill(operator)
        page.get_by_role("button", name="Open integrations").click()
        page.get_by_role("button", name="Connect TikTok for Business", exact=True).click()
        expect(page.locator("#integrationStatus")).to_have_text("TikTok for Business is connected.")
        response = api.post(base + "/api/library/uploads", headers=auth, multipart={
            "upload_id": str(uuid4()), "file": {"name": clip.name, "mimeType": "video/mp4", "buffer": media},
        }, timeout=30000)
        assert response.status == 201, response.text()
        work = response.json()["id"]
        endpoint = base + f"/api/library/work/{work}/social/tiktok"
        page.goto(base + f"/operator/videos/{work}")
        page.get_by_role("link", name="Publish to TikTok for Business").click()
        form, jobs = page.locator("#socialForm"), page.locator("#socialJobs")
        current = api.get(endpoint, headers=auth).json()
        rejected = api.post(endpoint, headers=auth | {"X-CuePorch-Social": "1"}, data={
            "id": str(uuid4()), "title": clip.stem, "visibility": "private", "company": "9999", "cut": current["cut"],
        })
        assert rejected.status == 400
        form.get_by_label("Title").fill(clip.stem)
        form.get_by_label("Advertiser ID", exact=True).select_option("1002")
        form.get_by_label("Send to this Asset Library").check()
        send = form.get_by_role("button", name="Send to TikTok Ads Manager")
        send.click()
        expect(jobs).to_contain_text("Video fixture-video-1", timeout=15000)
        assert sent == ["1002"]
        assert api.put(base + "/api/policy/publication", headers=auth, data={"required": True}).ok
        send.click()
        expect(jobs).to_contain_text("waiting for publication approval")
        assert sent == ["1002"]
        job = api.get(endpoint, headers=auth).json()["jobs"][0]["id"]
        assert api.post(base + f"/api/actions/{job}/decision", headers=auth, data={"decision": "approve"}).ok
        expect(jobs).to_contain_text("unconfirmed")
        assert sent == ["1002", "1002"]
    return job, work


if __name__ == "__main__":
    main(*(Path(arg).resolve() for arg in sys.argv[1:]))
