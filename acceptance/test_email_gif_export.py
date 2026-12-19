"""Acceptance coverage for email-safe GIF export, permissions, and fallback UI."""

import io
import json
import re
import secrets
import subprocess
from contextlib import ExitStack, contextmanager
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from uuid import uuid4

from PIL import Image
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

import institution
import library_editing
from browser import chromium
from institution import create_app
from test_drive_import import QuietHandler, service_worker


INSTITUTION = "station"
PUBLIC = {"visibility": "public", "embed": "anywhere", "domains": [], "download": False}
TEAM = {"Authorization": "Bearer team-session", "X-CuePorch-Team": "1"}
PASSWORD = "Email GIF fixture password 2026!"
TINY_GIF = (
    b"GIF89a"
    b"\x01\x00\x01\x00"
    b"\x80\x00\x00"
    b"\x00\x00\x00"
    b"\xff\xff\xff"
    b"\x21\xf9\x04\x00\x0a\x00\x00\x00"
    b"\x2c\x00\x00\x00\x00\x01\x00\x01\x00\x00"
    b"\x02\x02\x44\x01\x00"
    b"\x21\xf9\x04\x00\x0a\x00\x00\x00"
    b"\x2c\x00\x00\x00\x00\x01\x00\x01\x00\x00"
    b"\x02\x02\x4c\x01\x00"
    b"\x3b"
)


@contextmanager
def _app(tmp_path, monkeypatch):
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text(
        json.dumps({"schema": 1, "institution": INSTITUTION, "works": []}),
        encoding="utf-8",
    )
    database = tmp_path / "workspace.sqlite"
    operator = secrets.token_urlsafe(32)
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_PEERTUBE_ORIGIN", "")
    monkeypatch.setattr(institution.library_worker, "start", lambda *a, **k: None)
    app = create_app(root, database, operator, INSTITUTION)
    with ExitStack() as cleanup:
        for name, stop in list(app.extensions.items()):
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        yield {
            "app": app,
            "client": app.test_client(),
            "root": root,
            "operator": operator,
            "auth": {"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1"},
        }


def _video(path, width, height, seconds):
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi",
        "-i", f"testsrc2=size={width}x{height}:rate=24:duration={seconds}",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        str(path),
    ], check=True, timeout=60)
    return path.read_bytes()


def _upload(client, auth, clip, title="Email preview clip"):
    response = client.post("/api/library/uploads", headers=auth, data={
        "file": (io.BytesIO(clip), title + ".mp4"),
        "upload_id": str(uuid4()),
        "privacy": json.dumps(PUBLIC),
    })
    assert response.status_code == 201, response.get_data(as_text=True)
    return response.json["id"]


def _member(app, operator_client, auth, name, role):
    invite = operator_client.post("/api/team/invitations", headers=auth, json={
        "email": f"{name.lower()}@fixture.test", "role": role, "send_email": False,
    })
    assert invite.status_code == 201, invite.get_data(as_text=True)
    client = app.test_client()
    joined = client.post("/api/team/join", headers=TEAM, json={
        "invitation": urlsplit(invite.json["path"]).fragment,
        "name": name, "password": PASSWORD,
    })
    assert joined.status_code == 201, joined.get_data(as_text=True)
    return client


def _gif_metrics(data):
    assert data[:6] == b"GIF89a"
    with Image.open(io.BytesIO(data)) as image:
        frames = image.n_frames
        width, height = image.size
        delays = []
        for index in range(frames):
            image.seek(index)
            delays.append(int(image.info.get("duration", 0)))
            image.load()
    return dict(width=width, height=height, frames=frames, duration_ms=sum(delays))


def test_email_gif_generation_bounds_and_guards(tmp_path, monkeypatch):
    clip = _video(tmp_path / "portrait.mp4", 360, 720, 7)
    with _app(tmp_path, monkeypatch) as env:
        client, auth, app = env["client"], env["auth"], env["app"]
        uid = _upload(client, auth, clip, "Portrait clip")
        source = client.get(f"/api/library/work/{uid}/editing", headers=auth)
        assert source.status_code == 200, source.get_data(as_text=True)
        editing = source.json
        version = editing["version"]
        assert 6900 <= editing["duration"] <= 7100

        def create(start, end, version_value=version):
            return client.post(
                f"/api/library/work/{uid}/editing/email-gif",
                headers=auth,
                json={"version": version_value, "start": start, "end": end},
            )

        created = create(0, 6000)
        assert created.status_code == 200, created.get_data(as_text=True)
        gif = created.json
        assert gif["path"] == f"/email-preview/{uid}/gif/{gif['id']}"

        anonymous = app.test_client()
        preview = anonymous.get(gif["path"])
        assert preview.status_code == 200
        assert len(preview.data) <= 8 * 1024 * 1024
        metrics = _gif_metrics(preview.data)
        assert metrics["width"] <= 480 and metrics["height"] <= 480
        assert metrics["height"] > metrics["width"] and metrics["height"] >= 470
        assert metrics["frames"] >= 2
        assert 5000 <= metrics["duration_ms"] <= 6500
        fps = metrics["frames"] * 1000 / metrics["duration_ms"]
        assert 8 <= fps <= 14

        too_long = create(0, 6001)
        assert too_long.status_code == 422
        assert "six seconds" in too_long.get_data(as_text=True)
        too_short = create(0, 99)
        assert too_short.status_code == 422
        assert "0.1 seconds" in too_short.get_data(as_text=True)
        stale = create(0, 500, version_value="stale")
        assert stale.status_code == 409
        assert len(client.get(f"/api/library/work/{uid}/email-gifs", headers=auth).json["gifs"]) == 1

        with monkeypatch.context() as patch:
            patch.setattr(
                library_editing,
                "make_gif",
                lambda source, target, start, end: target.write_bytes(TINY_GIF),
            )
            for start in (100, 200, 300):
                response = create(start, start + 200)
                assert response.status_code == 200, response.get_data(as_text=True)
            full = create(400, 600)
            assert full.status_code == 409
            assert "Remove a saved GIF" in full.get_data(as_text=True)
            patch.setattr(library_editing, "EMAIL_GIF_MAX_BYTES", len(TINY_GIF) - 1)
            oversized = create(400, 600)
            assert oversized.status_code == 422
            assert "too large" in oversized.get_data(as_text=True)

        assert len(client.get(f"/api/library/work/{uid}/email-gifs", headers=auth).json["gifs"]) == 4
        deleted = client.delete(f"/api/library/work/{uid}/email-gifs/{gif['id']}", headers=auth)
        assert deleted.status_code == 204
        with monkeypatch.context() as patch:
            patch.setattr(
                library_editing,
                "make_gif",
                lambda source, target, start, end: target.write_bytes(TINY_GIF),
            )
            replacement = create(400, 600)
            assert replacement.status_code == 200, replacement.get_data(as_text=True)


def test_email_gif_permissions_and_privacy_enforcement(tmp_path, monkeypatch):
    clip = _video(tmp_path / "clip.mp4", 320, 180, 2)
    with _app(tmp_path, monkeypatch) as env:
        client, auth, app = env["client"], env["auth"], env["app"]
        uid = _upload(client, auth, clip, "Privacy clip")
        editing = client.get(f"/api/library/work/{uid}/editing", headers=auth).json
        created = client.post(
            f"/api/library/work/{uid}/editing/email-gif",
            headers=auth,
            json={"version": editing["version"], "start": 100, "end": 900},
        )
        assert created.status_code == 200, created.get_data(as_text=True)
        gif = created.json
        thumbnail = client.post(
            f"/api/library/work/{uid}/thumbnail",
            headers=auth,
            json={"media": editing["preview"], "seconds": 0.25},
        )
        assert thumbnail.status_code == 204, thumbnail.get_data(as_text=True)

        viewer = _member(app, client, auth, "Viewer", "viewer")
        contributor = _member(app, client, auth, "Contributor", "contributor")
        admin = _member(app, client, auth, "Administrator", "admin")
        anonymous = app.test_client()
        endpoint = f"/api/library/work/{uid}/email-gifs"
        assert anonymous.get(endpoint).status_code == 403
        assert viewer.get(endpoint, headers=TEAM).status_code in (403, 404)
        assert contributor.get(endpoint, headers=TEAM).status_code in (403, 404)
        payload = {"version": editing["version"], "start": 0, "end": 500}
        edit_endpoint = f"/api/library/work/{uid}/editing/email-gif"
        assert anonymous.post(edit_endpoint, json=payload).status_code == 403
        assert viewer.post(edit_endpoint, headers=TEAM, json=payload).status_code in (403, 404)
        assert contributor.post(edit_endpoint, headers=TEAM, json=payload).status_code in (403, 404)
        assert viewer.delete(f"{endpoint}/{gif['id']}", headers=TEAM).status_code in (403, 404)
        assert contributor.delete(f"{endpoint}/{gif['id']}", headers=TEAM).status_code in (403, 404)
        allowed = admin.get(endpoint, headers=TEAM)
        assert allowed.status_code == 200 and len(allowed.json["gifs"]) == 1

        gif_path = gif["path"]
        poster_path = f"/email-preview/{uid}/poster"

        def assert_public_preview():
            response = anonymous.get(gif_path)
            assert response.status_code == 200
            assert response.mimetype == "image/gif"
            assert response.data[:6] == b"GIF89a"
            assert "no-store" in (response.headers.get("Cache-Control") or "").lower()
            assert response.headers.get("X-Content-Type-Options") == "nosniff"
            head = anonymous.head(gif_path)
            assert head.status_code == 200 and head.data == b""
            assert "no-store" in (head.headers.get("Cache-Control") or "").lower()
            download = anonymous.get(gif_path + "?download=1")
            assert download.status_code == 200 and download.data == response.data
            disposition = download.headers.get("Content-Disposition") or ""
            assert disposition.lower().startswith("attachment")
            assert "cueporch-email-preview.gif" in disposition
            inline = anonymous.get(gif_path + "?download=0")
            assert inline.status_code == 200
            assert "attachment" not in (inline.headers.get("Content-Disposition") or "").lower()
            poster = anonymous.get(poster_path)
            assert poster.status_code == 200 and poster.mimetype.startswith("image/")
            assert "no-store" in (poster.headers.get("Cache-Control") or "").lower()
            poster_head = anonymous.head(poster_path)
            assert poster_head.status_code == 200 and poster_head.data == b""
            assert "no-store" in (poster_head.headers.get("Cache-Control") or "").lower()

        assert_public_preview()
        for settings in (
            {"visibility": "unlisted", "embed": "anywhere"},
            {"visibility": "public", "embed": "domains", "domains": ["example.org"]},
            {"visibility": "private", "embed": "disabled"},
        ):
            changed = client.put(
                f"/api/library/work/{uid}/privacy", headers=auth, json=settings
            )
            assert changed.status_code == 200, changed.get_data(as_text=True)
            assert anonymous.get(gif_path).status_code == 404
            assert anonymous.get(gif_path + "?download=1").status_code == 404
            assert anonymous.get(poster_path).status_code == 404

        restored = client.put(
            f"/api/library/work/{uid}/privacy", headers=auth, json=PUBLIC
        )
        assert restored.status_code == 200, restored.get_data(as_text=True)
        assert_public_preview()
        removed = client.post(
            "/api/library/recently-deleted",
            headers=auth,
            json={"kind": "work", "items": [uid]},
        )
        assert removed.status_code == 202 and removed.json == {"queued": 1}
        assert anonymous.get(gif_path).status_code == 404
        assert anonymous.get(poster_path).status_code == 404


def test_email_gif_details_ui_copy_download_safety_and_fallback(tmp_path, monkeypatch):
    clip = _video(tmp_path / "details.mp4", 320, 180, 3)
    with _app(tmp_path, monkeypatch) as env:
        client, auth, app, operator = (
            env["client"], env["auth"], env["app"], env["operator"]
        )
        uid = _upload(client, auth, clip, "Unsafe title")
        server = make_server(
            "127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler
        )
        base = f"http://127.0.0.1:{server.server_port}"
        with service_worker(server), sync_playwright() as pw, chromium(pw) as browser:
            page = browser.new_page(permissions=["clipboard-read", "clipboard-write"])
            page.set_default_timeout(10_000)
            page.add_init_script(
                "sessionStorage.setItem('cueporchOperator', %s)" % json.dumps(operator)
            )
            page.goto(f"{base}/operator/videos/{uid}/editing")
            expect(page.locator("#videoEditor")).to_be_visible()
            page.locator("#trimStart").fill("0.200")
            page.locator("#trimEnd").fill("1.200")
            page.get_by_role("button", name="Save GIF for email").click()
            expect(page.locator("#editStatus")).to_have_text(
                "GIF saved for email.", timeout=30_000
            )
            expect(page.locator("#emailGifList li")).to_have_count(1)

            gifs = client.get(
                f"/api/library/work/{uid}/email-gifs", headers=auth
            ).json["gifs"]
            assert len(gifs) == 1
            gid = gifs[0]["id"]
            gif_url = base + gifs[0]["path"]
            editing = client.get(
                f"/api/library/work/{uid}/editing", headers=auth
            ).json
            thumbnail = client.post(
                f"/api/library/work/{uid}/thumbnail",
                headers=auth,
                json={"media": editing["preview"], "seconds": 0.25},
            )
            assert thumbnail.status_code == 204, thumbnail.get_data(as_text=True)
            malicious_title = (
                'Watch <img src=x onerror="window.__xss=1"> '
                '<script>window.__xss=2</script> & "Quotes" \'single\''
            )
            renamed = client.put(
                f"/api/library/work/{uid}/title",
                headers=auth,
                json={"title": malicious_title},
            )
            assert renamed.status_code == 204, renamed.get_data(as_text=True)
            share = client.get(
                f"/api/library/work/{uid}/share-link", headers=auth
            ).json
            watch_url = urljoin(base + "/", share["watch"])

            page.goto(f"{base}/operator/videos/{uid}")
            expect(page.locator("#videoHeading")).to_have_text(malicious_title)
            expect(page.locator("#emailEmbed")).to_be_visible()
            expect(page.locator("#emailGifEditor")).to_have_attribute(
                "href", f"/operator/videos/{uid}/editing"
            )
            page.locator("#emailEmbed summary").click()
            expect(page.locator(f"#emailGif option[value='{gid}']")).to_have_count(1)
            expect(page.locator("#copyEmailEmbed")).to_be_enabled()
            initial_html = page.locator("#emailEmbedHtml").input_value()
            assert watch_url in initial_html or f"/watch/work/{uid}" in initial_html

            page.locator("#emailGif").select_option(gid)
            expect(page.locator("#emailGifActions")).to_be_visible()
            expect(page.locator("#emailGifLink")).to_have_value(gif_url)
            expect(page.locator("#emailGifDownload")).to_have_attribute(
                "href", gif_url + "?download=1"
            )
            expect(page.locator("#emailEmbedStatus")).to_contain_text(
                "Animated preview is public only while this video remains public."
            )
            safe_dest = (
                "https://campaign.example.invalid/watch?utm_source=email&"
                "note=%22%3E%3Cscript%3Ewindow.__xss%3D1%3C%2Fscript%3E"
            )
            page.locator("#emailDestination").fill(safe_dest)
            page.locator("#emailDestination").dispatch_event("input")
            expect(page.locator("#emailEmbedHtml")).to_have_value(
                re.compile(re.escape(f'src="{gif_url}"'))
            )
            html = page.locator("#emailEmbedHtml").input_value()
            assert f'href="{safe_dest.replace("&", "&amp;")}"' in html
            assert "&lt;img src=x onerror=" in html
            assert "&lt;script&gt;window.__xss=2&lt;/script&gt;" in html
            assert "&amp;" in html
            assert '<img src=x onerror="window.__xss=1">' not in html
            assert "<script>" not in html
            assert "<img src=x" not in html

            snippet = browser.new_page()
            try:
                snippet.set_content(html)
                assert snippet.locator("script").count() == 0
                assert snippet.locator("[onerror], [onload], [onclick]").count() == 0
                assert snippet.locator("img").count() == 1
                assert snippet.locator("img").get_attribute("src") == gif_url
                assert snippet.locator("img").get_attribute("alt") == (
                    malicious_title + " video preview"
                )
                anchors = snippet.locator("a")
                assert anchors.count() == 2
                assert anchors.nth(0).get_attribute("href") == safe_dest
                assert anchors.nth(1).get_attribute("href") == safe_dest
                assert anchors.nth(0).text_content() == "Watch " + malicious_title
                assert snippet.evaluate("window.__xss") is None
            finally:
                snippet.close()

            blocked = browser.new_page()
            try:
                blocked.route(
                    "**/*",
                    lambda route: route.abort()
                    if route.request.resource_type == "image"
                    else route.continue_(),
                )
                blocked.set_content(html)
                link = blocked.get_by_role("link", name=re.compile(r"^Watch ")).first
                expect(link).to_be_visible()
                expect(link).to_have_attribute("href", safe_dest)
                assert blocked.locator("script").count() == 0
            finally:
                blocked.close()

            page.locator("#copyEmailEmbed").click()
            expect(page.locator("#emailEmbedStatus")).to_have_text("Email HTML copied.")
            assert page.evaluate("navigator.clipboard.readText()") == html
            page.locator("#copyEmailGifLink").click()
            expect(page.locator("#emailEmbedStatus")).to_have_text("GIF link copied.")
            assert page.evaluate("navigator.clipboard.readText()") == gif_url
            with page.expect_download() as downloaded:
                page.locator("#emailGifDownload").click()
            assert downloaded.value.suggested_filename == "cueporch-email-preview.gif"
            assert Path(downloaded.value.path()).read_bytes()[:6] == b"GIF89a"

            for invalid in (
                "javascript:alert(1)",
                "https://user:pass@example.invalid/watch",
                "http://example.invalid/watch",
            ):
                page.locator("#emailDestination").fill(invalid)
                page.locator("#emailDestination").dispatch_event("input")
                expect(page.locator("#emailEmbedHtml")).to_have_value("")
                expect(page.locator("#copyEmailEmbed")).to_be_disabled()
                expect(page.locator("#emailEmbedStatus")).to_contain_text("valid HTTPS")
            page.locator("#emailDestination").fill(safe_dest)
            page.locator("#emailDestination").dispatch_event("input")
            expect(page.locator("#copyEmailEmbed")).to_be_enabled()

            def fail_gif_head(route):
                if route.request.method == "HEAD":
                    route.fulfill(status=404, body="")
                else:
                    route.continue_()

            page.route("**/email-preview/*/gif/*", fail_gif_head)
            page.locator("#emailGif").select_option("")
            expect(page.locator("#emailGifActions")).to_be_hidden()
            page.locator("#emailGif").select_option(gid)
            expect(page.locator("#emailEmbedStatus")).to_contain_text(
                "That animated preview is unavailable"
            )
            expect(page.locator("#emailGifActions")).to_be_hidden()
            expect(page.locator("#emailGifLink")).to_have_value("")
            expect(page.locator("#emailIncludePoster")).to_be_enabled()
            assert "<img" not in page.locator("#emailEmbedHtml").input_value()
            page.locator("#emailIncludePoster").check()
            expect(page.locator("#emailEmbedHtml")).to_have_value(re.compile(r"<img\s"))
            expect(page.locator("#emailEmbedHtml")).to_have_value(
                re.compile(re.escape(f"/email-preview/{uid}/poster"))
            )
            expect(page.locator("#emailEmbedStatus")).to_contain_text(
                "Public thumbnail is available only while this video remains public."
            )
            page.unroute("**/email-preview/*/gif/*", fail_gif_head)

            changed = client.put(
                f"/api/library/work/{uid}/privacy",
                headers=auth,
                json={"visibility": "unlisted", "embed": "anywhere"},
            )
            assert changed.status_code == 200, changed.get_data(as_text=True)
            share = client.get(
                f"/api/library/work/{uid}/share-link", headers=auth
            ).json
            unlisted_watch = urljoin(base + "/", share["watch"])
            assert unlisted_watch.startswith(f"{base}/watch/work/{uid}?key=")
            page.reload()
            expect(page.locator("#emailEmbed")).to_be_visible()
            page.locator("#emailEmbed summary").click()
            expect(page.locator("#emailEmbedStatus")).to_contain_text(
                "No public thumbnail is available. Email HTML includes a text link only."
            )
            expect(page.locator("#emailGifActions")).to_be_hidden()
            expect(page.locator("#emailIncludePoster")).to_be_disabled()
            fallback_html = page.locator("#emailEmbedHtml").input_value()
            assert f'href="{unlisted_watch}"' in fallback_html
            assert "<img" not in fallback_html
