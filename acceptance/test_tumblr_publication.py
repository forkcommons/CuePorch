"""Exercise the connected blog handoff against a local Tumblr API fixture."""

from contextlib import ExitStack
from dataclasses import replace
import json
import secrets
import subprocess
from threading import Event
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4

from flask import Flask, redirect, request
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from institution import create_app
from test_drive_import import QuietHandler, service_worker
import tumblr_publication as tumblr


def test_connected_blog_receives_selected_cut(tmp_path):
    remote = Flask("tumblr-fixture")
    received = Event()
    clip = tmp_path / "screening.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=160x90:rate=12", "-t", "1", "-c:v", "libx264", str(clip)], check=True)
    video = clip.read_bytes()
    @remote.get("/authorize")
    def authorize():
        assert set(request.args["scope"].split()) == {"basic", "write", "offline_access"}
        return redirect(request.args["redirect_uri"] + "?" + urlencode({"state": request.args["state"], "code": "granted"}))

    @remote.post("/token")
    def exchange():
        assert request.form["code"] == "granted" and request.form["client_secret"] == "fixture-secret"
        return dict(access_token="fixture-access", refresh_token="fixture-refresh", expires_in=3600,
                    scope="basic write offline_access", token_type="bearer")

    @remote.get("/v2/user/info")
    def identity():
        assert request.headers["Authorization"] == "Bearer fixture-access"
        return {"response": {"user": {"blogs": [{"name": "porch", "admin": True}, {"name": "other", "admin": False}]}}}

    @remote.post("/v2/blog/porch/posts")
    def publish():
        assert request.headers["Authorization"] == "Bearer fixture-access"
        blocks = json.loads(request.form["json"])["content"]
        assert blocks[1]["media"] == {"type": "video/mp4", "identifier": "clip", "width": 160, "height": 90}
        assert request.files["clip"].read() == video
        received.set()
        return {"response": {"id_string": "998877665544332211"}}, 201

    with ExitStack() as stack:
        provider = make_server("127.0.0.1", 0, remote, request_handler=QuietHandler, threaded=True)
        stack.enter_context(service_worker(provider))
        remote_url = f"http://127.0.0.1:{provider.server_port}"
        stack.enter_context(patch.multiple(tumblr, API=remote_url + "/v2",
            OAUTH=replace(tumblr.OAUTH, authorization_url=remote_url + "/authorize", token_url=remote_url + "/token")))
        stack.enter_context(patch.dict("os.environ", {"CUEPORCH_PUBLIC_URL": "",
            "CUEPORCH_TUMBLR_CLIENT_ID": "cueporch", "CUEPORCH_TUMBLR_CLIENT_SECRET": "fixture-secret"}))
        operator = secrets.token_urlsafe(32)
        (tmp_path / "objects").mkdir()
        (tmp_path / "manifest.json").write_text(json.dumps(dict(institution="station", schema=1, works=[])))
        with patch("institution.library_worker.start", return_value=lambda: None):
            app = create_app(tmp_path, tmp_path / "workspace.sqlite", operator, "station")
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                stack.callback(stop)
        service = make_server("127.0.0.1", 0, app, request_handler=QuietHandler, threaded=True)
        stack.enter_context(service_worker(service))
        base = f"http://127.0.0.1:{service.server_port}"
        with sync_playwright() as pw, chromium(pw) as browser:
            page = browser.new_page()
            page.goto(base + "/operator/integrations")
            page.get_by_label("Operator credential").fill(operator)
            page.get_by_role("button", name="Open integrations").click()
            page.get_by_role("button", name="Connect Tumblr", exact=True).click()
            expect(page.locator("#integrationStatus")).to_have_text("Tumblr is connected.")
            work = page.request.post(base + "/api/library/uploads", headers={"Authorization": "Bearer " + operator},
                multipart={"upload_id": str(uuid4()), "file": {"name": clip.name, "mimeType": "video/mp4", "buffer": video}})
            assert work.status == 201, work.text()
            page.goto(base + "/operator/videos/" + work.json()["id"])
            page.get_by_role("link", name="Publish to Tumblr").click()
            picker = page.get_by_label("Tumblr blog", exact=True)
            expect(picker.locator("option")).to_have_count(2)
            picker.select_option("porch")
            page.get_by_label("Publish this video on the selected Tumblr blog").check()
            page.get_by_role("button", name="Post to Tumblr").click()
            assert received.wait(12)
            expect(page.get_by_role("link", name="Open on Tumblr")).to_have_attribute(
                "href", "https://www.tumblr.com/porch/998877665544332211", timeout=15000)
