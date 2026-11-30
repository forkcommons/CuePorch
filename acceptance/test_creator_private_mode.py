"""Verify account Private Mode against the real Watch, embed, team and review routes."""

from contextlib import ExitStack
from html import unescape
from http.cookies import SimpleCookie
import re
from secrets import token_urlsafe
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from institution import create_app
from media_tools import LOCAL_FFMPEG, run_media
from test_drive_import import QuietHandler, service_worker


def test_creator_private_mode_preserves_scoped_delivery(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    (tmp_path / "objects").mkdir()
    (tmp_path / "manifest.json").write_text('{"institution":"station","schema":1,"works":[]}', encoding="utf-8")
    operator = token_urlsafe(32)
    app = create_app(tmp_path, tmp_path / "station.sqlite", operator, "station")
    admin, alice, bea, visitor, reviewer = (app.test_client() for _ in range(5))
    staff = {"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1"}
    team = {"Authorization": "Bearer team-session", "X-CuePorch-Team": "1"}
    password = "Creator fixture phrase 93!"
    mode_url = "/api/team/profile/private-mode"
    show_page = {"Sec-Fetch-Dest": "iframe", "Referer": "https://station.example/player"}
    byte_range = {"Range": "bytes=0-31"}

    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        service = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        cleanup.enter_context(service_worker(service))
        base = f"http://127.0.0.1:{service.server_port}"
        alice_cookies = []

        for member, name in ((alice, "Alice"), (bea, "Bea")):
            invite = admin.post("/api/team/invitations", headers=staff,
                                json={"email": f"{name.lower()}@station.example", "role": "contributor"})
            assert invite.status_code == 201
            joined = member.post("/api/team/join", headers=team, json={
                "invitation": invite.json["path"].split("#", 1)[1], "name": name, "password": password,
            })
            assert joined.status_code == 201
            if member is alice:
                cookie = SimpleCookie(joined.headers["Set-Cookie"])
                alice_cookies = [{"name": c.key, "value": c.value, "url": base} for c in cookie.values()]
            profile = member.get("/api/team/profile", headers=team).json
            assert member.put("/api/team/profile", headers=team,
                              json=profile | {"handle": name.lower() + "-films", "visible": True}).status_code == 200
        assert visitor.get(mode_url).status_code == 401
        assert admin.get(mode_url, headers=staff).status_code == 401

        clip = tmp_path / "sample.mp4"
        prepared = run_media([*LOCAL_FFMPEG, "-v", "error", "-f", "lavfi", "-i", "color=blue:s=128x72",
                              "-t", "0.5", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(clip)], timeout=15)
        assert prepared.returncode == 0, prepared.stderr.decode(errors="replace")

        def upload(member, title):
            with clip.open("rb") as stream:
                response = member.post("/api/team/uploads", headers=team,
                                       data={"file": (stream, title + ".mp4"), "upload_id": str(uuid4())})
            assert response.status_code == 201, response.get_data(as_text=True)
            return response.json["id"]

        def privacy(work, visibility, **settings):
            response = admin.put(f"/api/library/work/{work}/privacy", headers=staff,
                                 json={"visibility": visibility, **settings})
            assert response.status_code == 200, response.get_data(as_text=True)
            return response.json

        def src(response):
            assert response.status_code == 200, response.status_code
            match = re.search(r'<video\b[^>]*\bsrc="([^"]+)"', response.get_data(as_text=True))
            assert match
            return unescape(match[1])

        def playable(client, address):
            response = client.get(address, headers=byte_range)
            assert response.status_code == 206 and b"ftyp" in response.data

        public_title, other_title = "Alice public film", "Bea public film"
        public = upload(alice, public_title)
        locked = upload(alice, "Alice password film")
        private = upload(alice, "Alice private film")
        record = upload(alice, "Council public record")
        other = upload(bea, other_title)
        public_paths = privacy(public, "public", embed="domains", domains=["station.example"])
        locked_paths = privacy(locked, "password", embed="anywhere", password=password)
        other_paths = privacy(other, "public", embed="anywhere")
        archived = admin.put(f"/api/routes/work/{record}", headers=staff, json={
            "destination": "http://localhost:8765/videos/embed/record", "description": "Council public record",
            "public_authorized": True, "public_record": True, "revision": "fixture-record",
        })
        assert archived.status_code < 300 and visitor.get(f"/watch/work/{record}").status_code == 200
        review = admin.post(f"/api/library/work/{public}/review-links", headers=staff,
                            json={"name": "Editorial review", "password": password})
        assert review.status_code == 201
        review_path = review.json["path"]
        version = admin.get(f"/api/library/work/{public}/versions", headers=staff).json[0]["key"]
        review_media = f"{review_path}/media/{version}"

        old_media = src(visitor.get(public_paths["watch"]))
        assert public_title in visitor.get("/watch").get_data(as_text=True)
        playable(visitor, old_media)
        audience = {"X-CuePorch-Viewer": "1"}
        assert bea.post("/api/viewer/signup", headers=audience, json={
            "name": "Bea", "email": "bea@viewers.invalid", "password": password,
        }).status_code == 201
        assert bea.put("/api/viewer/follow/alice-films", headers=audience, json={}).json["following"]
        assert public_title in bea.get("/watch/feed").get_data(as_text=True)
        stale_mode = alice.get(mode_url).json["revision"]
        assert alice.put(mode_url, headers=team, json={
            "enabled": True, "revision": stale_mode, "password": "wrong",
        }).status_code == 401
        assert alice.put(mode_url, headers=team, json={
            "enabled": True, "revision": "stale", "password": password,
        }).status_code == 409

        with sync_playwright() as driver, chromium(driver) as browser:
            page = browser.new_page()
            page.context.add_cookies(alice_cookies)
            page.goto(base + "/team/profile")
            page.get_by_label("Biography").fill("Unsaved profile text")
            page.get_by_role("button", name="Review Private Mode changes").click()
            expect(page.locator("#creatorPrivateModeImpact")).to_contain_text("Owned videos covered: 3. Set to Public: 1.")
            page.get_by_label("Team password").fill(password)
            page.get_by_role("button", name="Enable Private Mode", exact=True).click()
            expect(page.locator("#creatorPrivateModeStatus")).to_have_text("Private Mode is on.")
            expect(page.get_by_label("Biography")).to_have_value("Unsaved profile text")

            assert visitor.get("/creators/alice-films").status_code == 404
            assert visitor.get("/creators/bea-films").status_code == 200
            assert public_title not in bea.get("/watch/feed").get_data(as_text=True)
            catalog = visitor.get("/watch").get_data(as_text=True)
            assert public_title not in catalog and other_title in catalog and "Council public record" in catalog
            assert visitor.get(public_paths["watch"]).status_code == 404
            assert visitor.get(old_media, headers=byte_range).status_code == 404
            assert visitor.get(locked_paths["watch"]).status_code == 404
            assert visitor.get(f"/watch/work/{private}").status_code == 404
            assert visitor.get(f"/embed/work/{private}", headers=show_page).status_code == 404
            assert visitor.get(f"/watch/work/{record}").status_code == 200
            playable(visitor, src(visitor.get(other_paths["watch"])))
            assert visitor.get(public_paths["embed_url"]).status_code == 404
            assert visitor.get(public_paths["embed_url"], headers=show_page | {
                "Referer": "https://wrong.example/player",
            }).status_code == 403
            playable(visitor, src(visitor.get(public_paths["embed_url"], headers=show_page)))
            locked_page = visitor.get(locked_paths["embed_url"], headers=show_page)
            assert locked_page.status_code == 200 and 'name="password"' in locked_page.get_data(as_text=True)
            playable(visitor, src(visitor.post(locked_paths["embed_url"], headers=show_page, data={"password": password})))

            assert visitor.get(review_media, headers=byte_range).status_code == 403
            assert reviewer.post(review_path + "/unlock", data={"password": password}).status_code == 303
            playable(reviewer, review_media)
            playable(alice, f"/team/video/{public}/media")
            assert bea.get(f"/team/video/{public}/media", headers=byte_range).status_code == 404

            future = upload(alice, "Future Alice film")
            future_paths = privacy(future, "public", embed="anywhere")
            assert future_paths["visibility"] == "embed_only" and future_paths["watch"] is None
            playable(visitor, src(visitor.get(future_paths["embed_url"], headers=show_page)))

            page.get_by_role("button", name="Review Private Mode changes").click()
            expect(page.locator("#creatorPrivateModeImpact")).to_contain_text("stay unpublished")
            page.get_by_label("Team password").fill(password)
            page.get_by_role("button", name="Disable Private Mode", exact=True).click()
            expect(page.locator("#creatorPrivateModeStatus")).to_have_text("Private Mode is off.")

        assert visitor.get("/creators/alice-films").status_code == 404
        assert visitor.get(public_paths["watch"]).status_code == 404
        assert visitor.get(f"/watch/work/{future}").status_code == 404
        assert visitor.get(old_media, headers=byte_range).status_code == 404
        republished = privacy(public, "public", embed="domains", domains=["station.example"])
        playable(visitor, src(visitor.get(republished["watch"])))
        assert bea.get(mode_url).json["enabled"] is False
