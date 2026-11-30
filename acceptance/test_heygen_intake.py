"""Verify finished-video sync against a local HeyGen API and media origin."""

from contextlib import ExitStack, contextmanager
import json
import secrets
import sqlite3
import subprocess
from time import monotonic, sleep, time

from flask import Flask, Response, request, send_file
from playwright.sync_api import expect, sync_playwright
import requests
from werkzeug.serving import make_server

from browser import chromium
import heygen_intake
from institution import create_app
from test_drive_import import QuietHandler, service_worker


def test_heygen_finished_video_sync(tmp_path, monkeypatch, record_property):
    key, operator = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    monkeypatch.setenv("CUEPORCH_HEYGEN_API_KEY", key)
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args: None)
    monkeypatch.setattr("intake_watch.POLL_SECONDS", .3)
    (tmp_path / "objects").mkdir()
    (tmp_path / "manifest.json").write_text('{"institution":"station","schema":1,"works":[]}')
    clip = tmp_path / "synth.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=10",
                    "-t", "1", "-c:v", "libx264", "-threads", "1", "-pix_fmt", "yuv420p", str(clip)],
                   check=True, timeout=15)
    media_bytes = clip.read_bytes()

    def row(identity, title, timestamp, status="completed"):
        return {"id": identity, "title": title, "status": status, "created_at": timestamp - 10,
                "completed_at": timestamp, "video_url": f"https://files.heygen.ai/video/{identity}.mp4?signature=synthetic"}

    rows = {"old": row("old", "Historical video", int(time()) - 1000),
            "rendering": row("rendering", "Finishing later", int(time()) - 100, "processing"),
            "failed": row("failed", "Failed render", int(time()) - 50, "failed")}
    observed = dict(deny=False, tokens=[], downloads=[], details=[])
    provider = Flask("heygen-fixture")

    @provider.get("/v3/videos")
    def listing():
        assert request.headers["X-Api-Key"] == key
        if observed["deny"]:
            return Response(status=401)
        values = list(rows.values())
        start, size = int(request.args.get("token", 0)), min(int(request.args["limit"]), 2)
        observed["tokens"].append(start)
        more = start + size < len(values)
        return {"data": values[start:start + size], "has_more": more, "next_token": str(start + size) if more else None}

    @provider.get("/v3/videos/<identity>")
    def detail(identity):
        assert request.headers["X-Api-Key"] == key
        observed["details"].append(identity)
        return {"data": rows[identity]}

    @provider.get("/video/<identity>.mp4")
    def download(identity):
        assert "X-Api-Key" not in request.headers and "Authorization" not in request.headers
        assert request.args["signature"] == "synthetic"
        observed["downloads"].append(identity)
        return send_file(clip, mimetype="video/mp4")

    @contextmanager
    def station():
        app = create_app(tmp_path, tmp_path / "workspace.sqlite", operator, "station")
        server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        with ExitStack() as cleanup:
            for name, stop in app.extensions.items():
                if name.startswith("stop_") and callable(stop):
                    cleanup.callback(stop)
            cleanup.enter_context(service_worker(server))
            yield f"http://127.0.0.1:{server.server_port}"

    server = make_server("127.0.0.1", 0, provider, threaded=True, request_handler=QuietHandler)
    provider_origin = f"http://127.0.0.1:{server.server_port}"
    real_request = heygen_intake.provider_request

    def loopback(method, url, **kwargs):
        if url.startswith(heygen_intake.API):
            route = url.removeprefix("https://api.heygen.com")
        else:
            assert url.startswith("https://files.heygen.ai/video/")
            route = url.removeprefix("https://files.heygen.ai")
        return real_request(method, provider_origin + route, **kwargs)

    monkeypatch.setattr(heygen_intake, "provider_request", loopback)
    headers = {"Authorization": "Bearer " + operator, "X-CuePorch-Integration": "1"}
    watch = "/api/integrations/heygen/watch"

    def api(base, method, path, **kwargs):
        return requests.request(method, base + path, headers=headers, timeout=10, **kwargs)

    def until(base, predicate):
        deadline = monotonic() + 16
        while monotonic() < deadline:
            response = api(base, "GET", watch)
            response.raise_for_status()
            state = response.json()
            if predicate(state):
                return state
            sleep(.25)
        raise AssertionError(state)

    def imported(state):
        return {job["name"]: job["work"] for job in state["jobs"] if job["state"] == "imported"}

    with service_worker(server):
        with station() as base, sync_playwright() as pw, chromium(pw) as browser:
            folder = api(base, "POST", "/api/library/folders", json={
                "name": "Finished HeyGen renders", "color": "#38628f",
            }).json()["id"]
            assert requests.get(base + watch, timeout=10).status_code == 403
            options = dict(enabled=True, mode="new", destination=folder, visibility="unlisted", comments=False)
            assert requests.post(base + watch, json=options, timeout=10).status_code == 403
            observed["deny"] = True
            assert api(base, "POST", watch, json=options).status_code == 403
            assert api(base, "GET", watch).json()["enabled"] is False
            observed["deny"] = False
            page = browser.new_page()
            page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(operator)})")
            page.goto(base + "/operator/integrations")
            page.get_by_role("button", name="Manage HeyGen sync").click()
            page.get_by_label("Library destination").select_option(folder)
            page.get_by_label("Video visibility").select_option("unlisted")
            page.get_by_label("Allow public video comments").uncheck()
            page.get_by_role("button", name="Sync new videos").click()
            expect(page.get_by_role("status").filter(has_text="Syncing newly finished HeyGen videos.")).to_be_visible()
            checked = until(base, lambda state: state.get("checked") and 2 in observed["tokens"])
            assert checked["jobs"] == [] and 2 in observed["tokens"]
            rows["rendering"] = row("rendering", "Finishing later", int(time()) + 1)
            before = imported(until(base, lambda state: "Finishing later" in imported(state)))
            assert set(before) == {"Finishing later"}
            assert observed["downloads"] == ["rendering"]
            work = before["Finishing later"]
            privacy = api(base, "GET", f"/api/library/work/{work}/privacy")
            assert privacy.ok and privacy.json()["visibility"] == "unlisted", privacy.text
            details = api(base, "GET", f"/api/library/work/{work}/details")
            assert details.ok and details.json()["allow_public_comments"] is False, details.text
            with sqlite3.connect(tmp_path / "workspace.sqlite") as con:
                assert con.execute("SELECT folder FROM library_placement WHERE work=?", (work,)).fetchone() == (folder,)
            catalog = json.loads((tmp_path / "manifest.json").read_text())["works"]
            assert len(catalog) == 1 and catalog[0]["id"] == work
            files = [file for file in catalog[0]["files"] if file["role"] == "original"]
            assert len(files) == 1
            media_path = tmp_path / "objects" / files[0]["sha256"]
            assert media_path.read_bytes() == media_bytes
            media_info = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=width", "-of",
                                         "csv=p=0", str(media_path)], check=True, capture_output=True, text=True)
            assert media_info.stdout.strip() == "160"
            # Set All in the operator UI; the older finished item is imported without copying the first twice.
            page.get_by_role("button", name="Sync all library").click()
            state = until(base, lambda state: "Historical video" in imported(state))
            after = imported(state)
            assert after["Finishing later"] == work and set(after) == {"Finishing later", "Historical video"}
            assert observed["downloads"].count("rendering") == 1 and "failed" not in observed["details"]
            assert key not in json.dumps(state) and "signature=" not in json.dumps(state)

        with station() as restarted:
            state = api(restarted, "GET", watch).json()
            assert imported(state) == after and state["destination"] == folder
            observed["deny"] = True
            rows["next"] = row("next", "After restart", int(time()) + 1)
            until(restarted, lambda state: "did not accept" in (state.get("error") or ""))
            assert "next" not in observed["downloads"]
            observed["deny"] = False
            state = until(restarted, lambda state: "After restart" in imported(state))
            assert set(imported(state)) == set(after) | {"After restart"}
            assert observed["downloads"].count("rendering") == 1
            assert api(restarted, "POST", watch, json={"enabled": False}).json()["enabled"] is False
        record_property("heygen_source", "authenticated loopback API with pagination and unauthenticated signed MP4 transfer")
        record_property("sync_proof", "browser New and All, stable identities, privacy and comments, process restart and blocked API recovery")
