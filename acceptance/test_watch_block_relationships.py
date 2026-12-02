"""Exercise creator blocks across a real viewer Feed and community groups."""

from contextlib import ExitStack
from html import unescape
import re
from secrets import token_urlsafe
from uuid import uuid4

from institution import create_app
from media_tools import LOCAL_FFMPEG, run_media


def test_creator_block_preserves_public_viewing_and_applies_to_group_albums(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    (tmp_path / "objects").mkdir()
    (tmp_path / "manifest.json").write_text('{"institution":"station","schema":1,"works":[]}', encoding="utf-8")
    operator = token_urlsafe(32)
    app = create_app(tmp_path, tmp_path / "station.sqlite", operator, "station")
    admin, publisher, viewer, anonymous = (app.test_client() for _ in range(4))
    team = {"X-CuePorch-Team": "1", "Authorization": "Bearer team-session"}
    audience = {"X-CuePorch-Viewer": "1"}
    staff = team | {"Authorization": "Bearer " + operator}
    handle, title = "local-films", "Public trail film"

    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        invite = admin.post("/api/team/invitations", headers=staff,
                            json={"email": "creator@example.invalid", "role": "contributor"})
        assert invite.status_code == 201
        code = invite.json["path"].split("#", 1)[1]
        response = publisher.post("/api/team/join", headers=team,
                                  json={"invitation": code, "name": "Creator", "password": "Fixture strong phrase 92!"})
        assert response.status_code == 201
        for client, name in ((publisher, "Creator"), (viewer, "Target viewer")):
            response = client.post("/api/viewer/signup", headers=audience, json={
                "name": name, "email": f"{name.lower().replace(' ', '-')}@viewers.invalid",
                "password": "Fixture strong phrase 92!",
            })
            assert response.status_code == 201

        profile = publisher.get("/api/team/profile", headers=team).json
        assert publisher.put("/api/team/profile", headers=team,
                             json=profile | {"handle": handle, "visible": True}).status_code == 200
        clip = tmp_path / "sample.mp4"
        generated = run_media([*LOCAL_FFMPEG, "-v", "error", "-f", "lavfi", "-i", "color=blue:s=128x72",
                               "-t", "0.5", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(clip)], timeout=15)
        assert generated.returncode == 0, generated.stderr.decode(errors="replace")
        with clip.open("rb") as stream:
            upload = publisher.post("/api/team/uploads", headers=team,
                                    data={"file": (stream, title + ".mp4"), "upload_id": str(uuid4())})
        assert upload.status_code == 201, upload.get_data(as_text=True)
        work = upload.json["id"]
        privacy = admin.put(f"/api/library/work/{work}/privacy", headers=staff,
                            json={"visibility": "public", "embed": "anywhere", "domains": [], "download": False})
        assert privacy.status_code == 200

        watch = f"/watch/work/{work}"
        public_html = anonymous.get(watch).get_data(as_text=True)
        assert f'data-follow-creator="{handle}"' in public_html
        assert f'href="/account?next={watch}"' in public_html
        appearance_url = f"/api/library/work/{work}/appearance/watch"
        appearance = admin.get(appearance_url, headers=staff).json["settings"]
        assert admin.put(appearance_url, headers=staff, json=appearance | {"hide_engagement": True}).status_code == 200
        assert b"data-follow-creator" not in viewer.get(watch).data
        assert admin.put(appearance_url, headers=staff, json=appearance).status_code == 200

        preference_url = "/api/viewer/preferences"
        old_preferences = {"mode": "all", "autoplay": True}
        assert viewer.put(preference_url, headers=audience, json=old_preferences).json["autoplay"] is True

        def player_markup(client, path=watch, headers=None):
            return re.search(rb"<video\b[^>]*>", client.get(path, headers=headers).data)[0]

        assert b" muted" in player_markup(viewer)
        assert b" muted" not in player_markup(anonymous)
        for muted in (False, True):
            saved = viewer.put(preference_url, headers=audience, json={"mode": "all", "muted": muted}).json
            assert saved["muted"] is muted and saved["autoplay"] is True
            assert (b" muted" in player_markup(viewer)) is muted
        embed = f"/embed/work/{work}"
        assert b" muted" not in player_markup(viewer, embed, {"Sec-Fetch-Dest": "iframe"})
        assert viewer.put(preference_url, headers=audience, json={"mode": "all", "muted": "false"}).status_code == 400
        assert "muted" not in viewer.put(preference_url, headers=audience, json={"mode": "all", "muted": None}).json
        assert b" muted" in player_markup(viewer)
        custom = {"mode": "custom", "excluded": ["unrated"]}
        assert viewer.put(preference_url, headers=audience, json=custom).status_code == 200
        assert b"data-follow-creator" not in viewer.get(watch).data
        assert b"data-follow-creator" in viewer.get(watch + "?show_content=1").data
        assert viewer.put(preference_url, headers=audience, json={"mode": "all"}).status_code == 200

        follow = f"/api/viewer/follow/{handle}"
        assert viewer.put(follow, headers=audience, json={}).json["following"]
        assert title in viewer.get("/watch/feed").get_data(as_text=True)
        assert title not in publisher.get("/watch/feed").get_data(as_text=True)
        block_list = publisher.get("/api/team/profile/blocks", headers=team).json["items"]
        target = next(item["id"] for item in block_list if item["name"] == "Target viewer")
        block = f"/api/team/profile/blocks/{target}"

        def group(owner, slug):
            created = owner.post("/api/viewer/groups", headers=audience,
                                 json={"slug": slug, "title": slug, "description": "", "access": "public"})
            assert created.status_code == 201
            return "/api/viewer/groups/" + slug, created.json

        own_path, own_group = group(viewer, "target-group")
        other_path, other_group = group(publisher, "community-program")
        assert viewer.put(other_path + "/membership", headers=audience, json={}).status_code == 204
        assert publisher.put(other_path + f"/moderators/{target}", headers=audience,
                             json={"enabled": True, "revision": other_group["revision"]}).status_code == 204
        video = f"/videos/work/{work}"
        album = {"title": "Festival program", "sort": "manual", "items": [["work", work]]}
        assert publisher.put(other_path + video, headers=audience, json={}).status_code == 204
        assert viewer.put(own_path + video, headers=audience, json={}).status_code == 204
        saved = viewer.post(own_path + "/albums", headers=audience, json=album)
        assert saved.status_code == 201
        own_album = saved.json
        existing = publisher.post(other_path + "/albums", headers=audience, json=album)
        assert existing.status_code == 201
        empty = viewer.post(other_path + "/albums", headers=audience, json=album | {"items": []})
        assert empty.status_code == 201
        assert viewer.put("/api/viewer/feed/group", headers=audience,
                          json={"name": own_group["slug"]}).json["following"]

        assert publisher.put(block, headers=team, json={}).json == {"blocked": True}
        assert viewer.put(follow, headers=audience, json={}).status_code == 403
        assert viewer.get(follow).json["following"] is False
        assert viewer.get(follow).json["can_follow"] is False
        assert viewer.put(f"/api/viewer/feed/creator/{handle}", headers=audience,
                          json={"videos": True, "appearances": True, "likes": True}).status_code == 409
        assert title not in viewer.get("/watch/feed").get_data(as_text=True)
        assert viewer.put(own_path + video, headers=audience, json={}).status_code == 403
        assert title not in viewer.get(own_group["url"]).get_data(as_text=True)
        assert title in anonymous.get(other_group["url"]).get_data(as_text=True)
        public_page = viewer.get(f"/watch/work/{work}")
        media = re.search(r'<video\b[^>]*\bsrc="([^"]+)"', public_page.get_data(as_text=True))
        assert public_page.status_code == 200 and media
        segment = viewer.get(unescape(media[1]), headers={"Range": "bytes=0-31"})
        assert segment.status_code == 206 and b"ftyp" in segment.data

        # A block must also apply when a moderator tries to add an existing program video to an album.
        assert viewer.post(other_path + "/albums", headers=audience, json=album).status_code == 403
        assert viewer.put(other_path + "/albums/" + empty.json["id"], headers=audience,
                          json=album | {"revision": empty.json["revision"]}).status_code == 403
        assert f'value="work/{work}"' not in viewer.get(other_group["url"]).get_data(as_text=True)
        assert publisher.post(other_path + "/albums", headers=audience, json=album).status_code == 201
        previous = existing.json
        assert viewer.put(other_path + "/albums/" + previous["id"], headers=audience,
                          json=album | {"title": "Renamed program", "revision": previous["revision"]}).status_code == 200

        assert publisher.delete(block, headers=team, json={}).json == {"blocked": False}
        assert viewer.get(follow).json["following"] is False
        assert viewer.put(own_path + video, headers=audience, json={}).status_code == 204
        html = viewer.get(own_group["url"]).get_data(as_text=True)
        assert title in html
        assert "This album has no videos." in html
        assert viewer.put(own_path + "/albums/" + own_album["id"], headers=audience,
                          json=album | {"revision": own_album["revision"]}).status_code == 409
        assert viewer.put(follow, headers=audience, json={}).json["following"]
        assert viewer.delete("/api/viewer/feed/group", headers=audience,
                             json={"name": own_group["slug"]}).json["following"] is False
        assert title in viewer.get("/watch/feed").get_data(as_text=True)
