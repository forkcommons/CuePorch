"""Exercise Reel publishing with Chromium, retained media and a simulated Meta tenant."""

from contextlib import ExitStack
from dataclasses import replace
import hashlib
import json
import secrets
import sqlite3
import subprocess
from urllib.parse import urlencode
from uuid import uuid4

from flask import Flask, Response, redirect, request
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
import facebook_upload
import instagram_publication as instagram
from institution import create_app
from test_drive_import import QuietHandler, service_worker


class UploadFixtureHandler(QuietHandler):
    def make_environ(self):
        environ = super().make_environ()
        # The provider's wire header contains an underscore, which WSGI filters.
        environ["fixture.file_size"] = self.headers.get("file_size")
        return environ


def test_selected_instagram_account_receives_reel(tmp_path, monkeypatch):
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text(json.dumps(dict(institution="station", schema=1, works=[])))
    clip = tmp_path / "Gallery reel.mp4"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                    "-i", "testsrc2=size=360x640:rate=24", "-f", "lavfi", "-i", "sine=frequency=440",
                    "-t", "4", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(clip)],
                   check=True, capture_output=True)
    video = clip.read_bytes()
    provider_app = Flask("instagram-provider-fixture")
    provider = make_server("127.0.0.1", 0, provider_app, request_handler=UploadFixtureHandler, threaded=True)
    service = make_server("127.0.0.1", 0, provider_app, request_handler=QuietHandler, threaded=True)
    origin = f"http://127.0.0.1:{provider.server_port}"
    base = f"http://127.0.0.1:{service.server_port}"
    callback = base + "/integration/oauth/instagram/callback"
    graph = origin + "/graph"
    operator = secrets.token_urlsafe(32)
    database = tmp_path / "workspace.sqlite"
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_INSTAGRAM_CLIENT_ID", "fixture-client")
    monkeypatch.setenv("CUEPORCH_INSTAGRAM_CLIENT_SECRET", "fixture-secret")
    monkeypatch.setattr(instagram, "OAUTH", replace(instagram.OAUTH, authorization_url=origin + "/authorize",
                                                   token_url=graph + "/oauth/access_token"))
    monkeypatch.setattr(facebook_upload, "GRAPH", graph)
    monkeypatch.setattr(instagram, "GRAPH", graph)
    monkeypatch.setattr(instagram, "UPLOAD", origin + "/upload")
    monkeypatch.setattr(instagram, "POLL_SECONDS", 1)
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: lambda: None)

    posts = []
    calls = []
    uploads = {}

    @provider_app.get("/authorize")
    def authorize():
        assert request.args["redirect_uri"] == callback
        assert set(request.args["scope"].split()) == set(instagram.OAUTH.scope.split())
        return redirect(callback + "?" + urlencode({"state": request.args["state"], "code": "fixture-code"}))

    @provider_app.get("/graph/oauth/access_token")
    def token():
        assert request.args["client_secret"] == "fixture-secret"
        if request.args.get("grant_type") == "fb_exchange_token":
            assert request.args["fb_exchange_token"] == "fixture-short"
            return {"access_token": "fixture-long"}
        assert request.args["code"] == "fixture-code"
        return {"access_token": "fixture-short"}

    @provider_app.get("/graph/me/accounts")
    def pages():
        assert request.headers["Authorization"] == "Bearer fixture-long"
        return {"data": [{"id": "202", "name": "Station", "access_token": "fixture-page", "tasks": ["CREATE_CONTENT"]},
                         {"id": "203", "name": "Other", "access_token": "fixture-other", "tasks": ["CREATE_CONTENT"]}]}

    @provider_app.get("/graph/<page>")
    def account_or_status(page):
        if page in ("202", "203"):
            assert request.args["fields"] == "instagram_business_account{id,username}"
            if page == "203":
                assert request.headers["Authorization"] == "Bearer fixture-other"
                return {"id": page}
            assert request.headers["Authorization"] == "Bearer fixture-page"
            return {"instagram_business_account": {"id": "301", "username": "gallery"}}
        assert request.headers["Authorization"] == "Bearer fixture-page"
        assert request.args["fields"] == "status_code"
        assert page in uploads
        calls.append(page)
        return {"status_code": "IN_PROGRESS" if calls.count(page) == 1 else "FINISHED"}

    @provider_app.post("/graph/301/media")
    def container():
        assert request.headers["Authorization"] == "Bearer fixture-page"
        assert request.form["media_type"] == "REELS" and request.form["upload_type"] == "resumable"
        assert request.form["caption"] == "Opening night"
        return {"id": str(401 + len(posts))}

    @provider_app.post("/upload/<container>")
    def upload(container):
        assert request.headers["Authorization"] == "OAuth fixture-page"
        assert request.headers["offset"] == "0"
        uploaded = request.get_data()
        assert int(request.environ["fixture.file_size"]) == len(uploaded) == len(video)
        assert hashlib.sha256(uploaded).digest() == hashlib.sha256(video).digest()
        assert container not in uploads
        uploads[container] = uploaded
        return {"success": True}

    @provider_app.post("/graph/301/media_publish")
    def publish():
        assert request.headers["Authorization"] == "Bearer fixture-page"
        container = request.form["creation_id"]
        assert calls.count(container) == 2 and container not in posts
        posts.append(container)
        if container == "402":
            return {"error": "fixture lost confirmation"}, 503
        return {"id": "501"}

    @provider_app.get("/reel")
    def reel():
        return Response(uploads["401"], mimetype="video/mp4") if "401" in posts else ("", 404)

    app = create_app(root, database, operator, "station")
    service.app = app
    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_"):
                cleanup.callback(stop)
        cleanup.enter_context(service_worker(provider))
        cleanup.enter_context(service_worker(service))
        playwright = cleanup.enter_context(sync_playwright())
        browser = cleanup.enter_context(chromium(playwright))
        page = browser.new_page()
        api = page.context.request
        auth = {"Authorization": "Bearer " + operator}
        page.goto(base + "/operator/integrations")
        page.get_by_label("Operator credential").fill(operator)
        page.get_by_role("button", name="Open integrations").click()
        page.get_by_role("button", name="Connect Instagram", exact=True).click()
        expect(page.locator("#integrationStatus")).to_have_text("Instagram is connected.")
        with sqlite3.connect(database) as con:
            encrypted, = con.execute("SELECT token FROM workspace_integration_connection WHERE provider='instagram'").fetchone()
            assert b"fixture-page" not in encrypted
        intake = api.post(base + "/api/library/uploads", headers=auth, multipart={
            "upload_id": str(uuid4()), "file": {"name": clip.name, "mimeType": "video/mp4", "buffer": video},
        })
        assert intake.ok, intake.text()
        uid = intake.json()["id"]
        endpoint = base + f"/api/library/work/{uid}/social/instagram"
        assert api.get(endpoint).status == 403
        page.goto(base + f"/operator/videos/{uid}")
        page.get_by_role("link", name="Publish to Instagram", exact=True).click()
        form = page.locator("#socialForm")
        selector = form.get_by_label("Instagram account", exact=True)
        expect(selector.locator("option")).to_have_text(["Choose an account", "@gallery"])
        assert "fixture-page" not in api.get(endpoint, headers=auth).text()
        form.get_by_label("Post text").fill("Opening night")
        consent = form.get_by_label("Publish this video as a public Reel")
        expect(consent).not_to_be_checked()
        selector.select_option("301")
        consent.check()
        form.get_by_role("button", name="Post to Instagram").click()
        expect(page.locator("#socialJobs li").first).to_contain_text("delivered", timeout=12000)
        job = api.get(endpoint, headers=auth).json()["jobs"][0]
        assert (job["remote_id"], job["privacy"], job["sent"]) == ("501", "public", len(video))
        page.set_content(f'<video muted controls src="{origin}/reel"></video>')
        assert page.locator("video").evaluate("async video => { await video.play(); return video.videoHeight; }") == 640

        page.goto(base + f"/operator/videos/{uid}/social?destination=instagram")
        expect(selector).to_be_visible()
        selector.select_option("301")
        form.get_by_label("Post text").fill("Opening night")
        consent.check()
        form.get_by_role("button", name="Post to Instagram").click()
        expect(page.locator("#socialJobs li").first).to_contain_text("unconfirmed", timeout=12000)
        assert posts == ["401", "402"]
        assert calls == ["401", "401", "402", "402"]
