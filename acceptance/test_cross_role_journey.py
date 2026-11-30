"""Rehearse one film's path from a creator to the station, team and exhibitor."""

from contextlib import ExitStack
import csv
from http.server import ThreadingHTTPServer
from io import StringIO
import json
import secrets
from time import time
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from cueporch import checksum
from export_institution import export
from installed_editing import fixture
from installed_embed_builder import PublisherPage
from installed_team_accounts import PASSWORD, TEAM
from institution import create_app
from test_drive_import import QuietHandler
from test_exhibition import running
from test_webinar_email import wait_until


PUBLIC = {"visibility": "public", "embed": "anywhere", "domains": [], "download": False}
PRIVATE = dict(PUBLIC, visibility="private", embed="disabled")
TITLE = "Community film night"
COMMENT = "The screening cut is ready for the station."


def invite(station, member, base, headers, name, role):
    invite = station.post(base + "/api/team/invitations", headers=headers, data={
        "email": f"{name.lower()}@example.test", "role": role,
    })
    assert invite.status == 201, invite.text()
    joined = member.post(base + "/api/team/join", headers=TEAM, data={
        "invitation": invite.json()["path"].split("#")[1], "name": name, "password": PASSWORD,
    })
    assert joined.status == 201, joined.text()
    return joined.json()["id"]


def decode(video):
    assert video.evaluate("""async v => {
        v.muted = true;
        await v.play();
        await new Promise(resolve => v.requestVideoFrameCallback(resolve));
        return v.videoWidth;
    }""") == 256


def test_creator_station_team_and_exhibitor_journey(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.delenv("CUEPORCH_PEERTUBE_ORIGIN", raising=False)
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    collection = tmp_path / "collection"
    (collection / "objects").mkdir(parents=True)
    (collection / "manifest.json").write_text(
        json.dumps(dict(institution="Station", schema=1, works=[])), encoding="utf-8",
    )
    source = tmp_path / "original.mp4"
    fixture(source)
    database = tmp_path / "station.sqlite"
    operator = secrets.token_urlsafe(32)
    auth = TEAM | {"Authorization": f"Bearer {operator}"}
    app = create_app(collection, database, operator, "Station")

    with sync_playwright() as playwright, chromium(playwright) as browser, ExitStack() as stack:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                stack.callback(stop)
        base = stack.enter_context(running(make_server(
            "127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler,
        )))
        with browser.new_context() as creator, browser.new_context() as crew, browser.new_context() as audience:
            browser_origins = set()
            for context in (creator, crew, audience):
                context.on("request", lambda request: browser_origins.add(urlsplit(request.url).netloc))
            station = playwright.request.new_context()
            stack.callback(station.dispose)
            creator_id = invite(station, creator.request, base, auth, "Artist", "contributor")
            crew_id = invite(station, crew.request, base, auth, "Reviewer", "viewer")

            upload = creator.request.post(base + "/api/team/uploads", headers=TEAM, multipart={
                "file": {"name": TITLE + ".mp4", "mimeType": "video/mp4", "buffer": source.read_bytes()},
                "upload_id": str(uuid4()),
            })
            assert upload.status == 201, upload.text()
            assert upload.json()["visibility"] == "private"
            uid = upload.json()["id"]
            prefix = f"{base}/api/library/work/{uid}"
            team_video = f"{base}/team/video/{uid}"
            watch = f"{base}/watch/work/{uid}"
            creator_page = creator.new_page()
            assert creator_page.goto(team_video).status == 200
            decode(creator_page.locator("video"))
            assert crew.request.get(team_video + "/media").status == 404
            assert audience.request.get(watch).status == 404
            assert creator.request.put(prefix + "/privacy", headers=TEAM, data=PUBLIC).status == 403

            access = f"{base}/api/team/members/{crew_id}/works/{uid}"
            assert station.put(access, headers=auth, data={"permission": "view"}).status == 204
            crew_page = crew.new_page()
            assert crew_page.goto(team_video).status == 200
            decode(crew_page.locator("video"))
            assert crew.request.put(prefix + "/privacy", headers=TEAM, data=PUBLIC).status == 404
            review = station.post(prefix + "/review-links", headers=auth, data={
                "name": "Station review", "password": "Fixture review password",
            })
            assert review.status == 201, review.text()
            review_record = review.json()
            review_url = base + review_record["path"]
            crew_page.goto(review_url)
            crew_page.get_by_label("Review password").fill("Fixture review password")
            crew_page.get_by_role("button", name="Open review").click()
            decode(crew_page.locator("video"))
            crew_page.get_by_label("Name", exact=True).fill("Reviewer")
            crew_page.get_by_label("Comment", exact=True).fill(COMMENT)
            crew_page.get_by_role("button", name="Post comment", exact=True).click()
            expect(crew_page.get_by_text(COMMENT, exact=True)).to_be_visible()
            preview = station.post(prefix + "/review-links/" + review_record["id"] + "/preview", headers=auth)
            assert preview.ok, preview.text()
            version, = station.get(prefix + "/versions", headers=auth).json()
            feedback = station.get(review_url + "/feedback/" + version["key"])
            assert feedback.ok, feedback.text()
            assert [item["body"] for item in feedback.json()["comments"]] == [COMMENT]

            work, = json.loads((collection / "manifest.json").read_text(encoding="utf-8"))["works"]
            derivative = next(item for item in work["files"] if item["role"] == "playback")
            venue = ThreadingHTTPServer(("127.0.0.1", 0), PublisherPage)
            origin = stack.enter_context(running(venue))
            now = time()
            grant = station.post(base + "/api/grants", headers=auth, data={
                "work": uid, "version": derivative["sha256"], "origin": origin,
                "starts": now - 1, "ends": now + 300, "agreement": "Museum loan", "audience": "Ticket holders",
            })
            assert grant.status == 201, grant.text()
            grant_path = f"{base}/api/grants/{grant.json()['id']}"
            assert audience.request.post(grant_path + "/session").status == 403
            exhibitor = {"Authorization": f"Bearer {grant.json()['exhibitor_secret']}"}
            assert audience.request.get(prefix + "/analytics", headers=exhibitor).status == 403
            ticket = audience.request.post(grant_path + "/session", headers=exhibitor)
            assert ticket.ok, ticket.text()
            screen = base + ticket.json()["embed"]
            assert audience.request.get(screen + "/media").status == 403
            assert audience.request.get(screen, headers={"Referer": base + "/"}).status == 403
            venue.code = f'<iframe title="Museum screening" src="{screen}"></iframe>'
            public_page = audience.new_page()
            public_page.goto(origin)
            decode(public_page.frame_locator("iframe").locator("video"))

            publish = station.put(prefix + "/privacy", headers=auth, data=PUBLIC)
            assert publish.ok and publish.json()["watch"] == f"/watch/work/{uid}", publish.text()
            assert public_page.goto(watch).status == 200
            decode(public_page.locator("video"))
            public_page.wait_for_function("document.querySelector('video').ended")
            assert crew.request.get(prefix + "/analytics", headers=TEAM).status == 403
            report = prefix + "/analytics"
            wait_until(lambda: station.get(report, headers=auth).json()["totals"]["finishes"] == 1)
            downloaded = station.get(report, headers=auth, params={"format": "csv"})
            assert downloaded.ok, downloaded.text()
            row, = csv.DictReader(StringIO(downloaded.text()))
            assert row["surface"] == "watch" and row["views"] == "1"
            assert browser_origins == {urlsplit(base).netloc, urlsplit(origin).netloc}

            assert station.put(prefix + "/privacy", headers=auth, data=PRIVATE).ok
            assert station.delete(grant_path, headers=auth).status == 204
            assert station.delete(prefix + "/review-links/" + review_record["id"], headers=auth).ok
            for member_id in (creator_id, crew_id):
                removed = station.delete(f"{base}/api/team/members/{member_id}", headers=auth, data={})
                assert removed.status == 204, removed.text()
            assert creator.request.get(base + "/api/team/account").status == 401
            assert crew.request.get(team_video + "/media").status == 401
            assert crew.request.get(review_url).status == 404
            assert audience.request.get(screen + "/media", headers={"Referer": screen}).status == 403
            assert audience.request.get(watch).status == 404

            target = tmp_path / "portable"
            assert export(collection, database, target) == 1
            digests = json.loads((target / "SHA256.json").read_text(encoding="utf-8"))
            assert all(checksum(target / path) == digest for path, digest in digests.items())
            master = next(item for item in work["files"] if item["role"] == "original")
            assert digests[f"collection/objects/{master['sha256']}"] == checksum(source)
            assert f"collection/objects/{derivative['sha256']}" in digests
            rights = json.loads((target / "rights-and-routes.json").read_text(encoding="utf-8"))
            assert [(item["work"], item["revoked"]) for item in rights["screening_grants"]] == [(uid, 1)]
            assert {item["id"] for item in rights["team_member"] if item["removed"]} == {creator_id, crew_id}
