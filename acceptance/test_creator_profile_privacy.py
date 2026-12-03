"""Exercise the creator profile editor and its public privacy boundaries."""

from contextlib import ExitStack, closing
from io import BytesIO
import json
from pathlib import Path
import secrets
import sqlite3
import subprocess
from threading import Thread

from PIL import Image, PngImagePlugin
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from cueporch import checksum, dump, work_id
from export_institution import export
from institution import create_app
from test_drive_import import QuietHandler


def artwork(color):
    data = BytesIO()
    metadata = PngImagePlugin.PngInfo()
    metadata.add_text("PrivateNote", "fixture metadata to strip")
    Image.new("RGB", (48, 32), color).save(data, format="PNG", pnginfo=metadata)
    return {"name": "creator.png", "mimeType": "image/png", "buffer": data.getvalue()}


def test_private_profile_edits_public_updates_and_portable_assets(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_PEERTUBE_ORIGIN", "")
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    clip = tmp_path / "fixture.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=blue:s=128x72",
                    "-t", "0.5", "-pix_fmt", "yuv420p", str(clip)], check=True)
    digest = checksum(clip)
    clip.replace(root / "objects" / digest)
    media = dict(role="playback", format="mp4", sha256=digest, bytes=(root / "objects" / digest).stat().st_size)
    works = [
        dict(id=work_id("station", "cueporch-upload", key), provider="cueporch-upload", source_id=key,
             title=title, files=[media], library_added_at="2026-03-22T12:00:00Z")
        for key, title in (("alice-public", "Mountain festival"), ("alice-private", "Private rough cut"),
                           ("bea-public", "River portraits"))
    ]
    dump(root / "manifest.json", dict(schema=1, institution="station", works=works))
    public, private, foreign = [work["id"] for work in works]
    database = tmp_path / "workspace.sqlite"
    operator = secrets.token_urlsafe(32)
    app = create_app(root, database, operator, "station")
    admin = app.test_client()
    admin_headers = {"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1"}
    team_headers = {"X-CuePorch-Team": "1"}

    def set_visibility(uid, visibility, embed="disabled"):
        result = admin.put(f"/api/library/work/{uid}/privacy", headers=admin_headers,
                           json=dict(visibility=visibility, embed=embed))
        assert result.status_code == 200, result.get_data(as_text=True)
        assert result.json["visibility"] == visibility

    with ExitStack() as cleanup:
        for key, stop in app.extensions.items():
            if key.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        cleanup.callback(server.server_close)
        cleanup.callback(thread.join)
        cleanup.callback(server.shutdown)
        origin = f"http://127.0.0.1:{server.server_port}"
        api = origin + "/api/team/profile"
        profile = origin + "/creators/alice-films"

        def join(page, name):
            invitation = admin.post("/api/team/invitations", headers=admin_headers,
                                    json=dict(email=f"{name.lower()}@station.example", role="contributor"))
            assert invitation.status_code == 201, invitation.get_data(as_text=True)
            code = invitation.json["path"].split("#", 1)[1]
            response = page.request.post(origin + "/api/team/join", headers=team_headers,
                                         data=dict(invitation=code, name=name, password="Private fixture phrase"))
            assert response.status == 201, response.text()
            return response.json()["id"]

        with sync_playwright() as playwright, chromium(playwright) as browser:
            alice, bea, visitor = (browser.new_page() for _ in range(3))
            alice_id, bea_id = join(alice, "Alice"), join(bea, "Bea")
            with closing(sqlite3.connect(database)) as con, con:
                con.executemany("INSERT INTO team_owned_work VALUES(?,?)",
                                ((public, alice_id), (private, alice_id), (foreign, bea_id)))
            set_visibility(public, "public", "anywhere")
            set_visibility(foreign, "public")

            alice.goto(origin + "/team/profile")
            expect(alice.get_by_label("Video to describe").locator("option")).to_have_count(3)
            alice.get_by_label("Profile handle").fill("alice-films")
            alice.get_by_label("Location").fill("Boulder")
            alice.get_by_label("Profile avatar").set_input_files(artwork("purple"))
            alice.get_by_label("Cover video").select_option(public)
            for uid in (public, private):
                alice.get_by_label("Add a video").select_option(uid)
                alice.get_by_role("button", name="Add featured video").click()
            alice.get_by_label("Video to describe").select_option(public)
            alice.get_by_label("Work role").fill("Director <em>literal</em>")
            alice.get_by_label("Project type").fill("Documentary")
            alice.get_by_label("Intended use").fill("Festival screening")
            alice.get_by_label("Video to describe").select_option(private)
            alice.get_by_label("Work role").fill("Private edit details")

            def save():
                with alice.expect_response(lambda response: response.url == api and response.request.method == "PUT") as sent:
                    alice.get_by_role("button", name="Save creator profile").click()
                assert sent.value.ok, sent.value.text()
                expect(alice.locator("#creatorStatus")).to_have_text("Creator profile saved.")
                return sent.value.json()

            draft = save()
            avatar_private = origin + draft["avatar"]
            assert not draft["show_upload_dates"]
            assert visitor.request.get(profile).status == 404
            assert visitor.request.get(avatar_private).status == 401
            assert bea.request.get(avatar_private).status == 404
            logo_attempt = admin.put(f"/api/library/work/{foreign}/appearance/watch", headers=admin_headers,
                                     json={"logo": draft["avatar"].rsplit("/", 1)[1]})
            assert logo_attempt.status_code == 400
            image = alice.request.get(avatar_private)
            assert image.ok and "no-store" in image.headers["cache-control"]
            with Image.open(BytesIO(image.body())) as normalized:
                assert "PrivateNote" not in normalized.info
            malformed = alice.request.put(api, headers=team_headers, multipart={
                "settings": json.dumps(draft),
                "avatar": {"name": "not.png", "mimeType": "image/png", "buffer": b"not an image"},
            })
            assert malformed.status == 415
            assert alice.request.get(api).json()["revision"] == draft["revision"]
            bea_draft = bea.request.get(api).json()
            assert [video["id"] for video in bea_draft["videos"]] == [foreign]
            rejected = bea.request.put(api, headers=team_headers, data=bea_draft | {
                "handle": "bea-films", "work_metadata": {public: {"role": "Attempted cross-owner edit"}},
            })
            assert rejected.status == 422

            alice.get_by_label("Publish profile").check()
            save()
            visitor.goto(profile)
            cover = visitor.frame_locator("iframe.creator-cover-frame")
            video = cover.locator("video")
            expect(video).to_be_visible()
            assert video.evaluate("async v => { v.muted = true; await v.play(); return v.videoWidth; }") == 128
            media_url = video.get_attribute("src")
            assert media_url
            preferences = origin + "/api/viewer/preferences"
            marker = {"X-CuePorch-Viewer": "1"}
            assert visitor.request.post(origin + "/api/viewer/signup", headers=marker, data={
                "name": "Profile visitor", "email": "cover-viewer@example.test", "password": "Local fixture password",
            }).status == 201
            assert visitor.request.put(origin + '/api/viewer/likes/work/' + public, headers=marker, data={}).ok
            visitor.reload()
            expect(visitor.get_by_text('1 like on public videos with visible stats')).to_be_visible()
            with closing(sqlite3.connect(database)) as con, con:
                con.execute("""INSERT INTO library_video_details VALUES(?, '{"hide_stats":true}')
                    ON CONFLICT(work) DO UPDATE SET metadata=json_set(metadata,'$.hide_stats',1)""", (public,))
            visitor.reload()
            expect(visitor.get_by_text('0 likes on public videos with visible stats')).to_be_visible()
            assert visitor.request.put(preferences, headers=marker,
                                       data={"mode": "custom", "excluded": ["unrated"]}).ok
            visitor.reload()
            expect(visitor.locator("iframe.creator-cover-frame")).to_have_count(0)
            assert visitor.request.put(preferences, headers=marker, data={"mode": "all"}).ok
            set_visibility(public, "public")
            visitor.reload()
            expect(visitor.locator("iframe.creator-cover-frame")).to_have_count(0)
            expect(visitor.get_by_role("region", name="Cover video").get_by_role("link")).to_have_text("Mountain festival")
            assert visitor.request.get(origin + media_url, headers={"Range": "bytes=0-31"}).status == 404
            expect(visitor.get_by_text("Boulder", exact=True)).to_be_visible()
            expect(visitor.get_by_text("Director <em>literal</em>")).to_have_count(2)
            expect(visitor.get_by_text("Documentary", exact=True)).to_have_count(2)
            expect(visitor.get_by_text("Festival screening", exact=True)).to_have_count(2)
            assert not visitor.locator("time").count()
            assert "Private rough cut" not in visitor.content() and "Private edit details" not in visitor.content()
            assert "River portraits" not in visitor.content()
            old_avatar = origin + visitor.locator(".creator-avatar").get_attribute("src")
            assert visitor.request.get(old_avatar).status == 200

            alice.get_by_label("Location").fill("Longmont")
            alice.get_by_label("Profile avatar").set_input_files(artwork("green"))
            alice.get_by_label("Show video upload dates on my profile").check()
            revised = save()
            visitor.reload()
            expect(visitor.get_by_text("Longmont", exact=True)).to_be_visible()
            expect(visitor.locator('time[datetime="2026-03-22"]')).to_have_count(2)
            current_avatar = origin + visitor.locator(".creator-avatar").get_attribute("src")
            assert visitor.request.get(current_avatar).body() == alice.request.get(origin + revised["avatar"]).body()
            assert visitor.request.get(old_avatar).status == 404

            target = tmp_path / "export"
            assert export(root, database, target) == 3
            record = json.loads((target / "rights-and-routes.json").read_text(encoding="utf8"))
            saved, = record["creator_profile"]
            assert saved["location"] == "Longmont" and saved["show_upload_dates"] is True
            assert saved["work_metadata"][private]["role"] == "Private edit details"
            exported = target / saved["avatar_asset"]["path"]
            assert exported.read_bytes() == visitor.request.get(current_avatar).body()
            assert checksum(exported) == saved["avatar"]

            alice.get_by_label("Show video upload dates on my profile").uncheck()
            save()
            visitor.reload()
            expect(visitor.locator("time")).to_have_count(0)
            expect(visitor.get_by_text("Documentary", exact=True)).to_have_count(2)
            alice.get_by_label("Show video upload dates on my profile").check()
            save()
            set_visibility(public, "private")
            visitor.reload()
            expect(visitor.get_by_role("region", name="Cover video")).to_have_count(0)
            expect(visitor.get_by_text("Director <em>literal</em>")).to_have_count(0)
            expect(visitor.locator("time")).to_have_count(0)
            alice.get_by_label("Publish profile").uncheck()
            save()
            assert visitor.request.get(profile).status == 404
            assert visitor.request.get(current_avatar).status == 404
            alice.get_by_label("Remove saved avatar").check()
            assert save()["avatar"] is None
            assert alice.request.get(origin + revised["avatar"]).status == 404
