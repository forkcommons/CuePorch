"""Exercise account notice subscriptions and delivery through a local TLS relay."""

from contextlib import ExitStack, closing
from datetime import datetime, timedelta, timezone
from functools import partial
import json
import re
from socketserver import TCPServer
import sqlite3
import ssl
from threading import Event, Thread
from time import time
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

import account_notices as notices
from browser import chromium
from event_capture import Studio
from installed_audio_tracks import make_media
from installed_simulcast import tls_certificate
from institution import create_app
from test_drive_import import QuietHandler, service_worker
from test_weekly_analytics_email import PASSWORD, TEAM, WeeklyRelay, join, verify


def test_notification_preferences_delivery_and_current_rights(tmp_path, monkeypatch):
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    monkeypatch.setenv("CUEPORCH_MAX_LIVE_INPUTS", "1")
    scans = {}

    def schedule(app, tx, origin, public_listing):
        scans[origin] = partial(notices.deliver_due, tx, notices.mail_relay.configured(origin), origin, public_listing)
        return lambda: None

    monkeypatch.setattr(notices, "start", schedule)
    cert, key = tls_certificate(tmp_path)
    with ExitStack() as stack:
        relay = stack.enter_context(TCPServer(("127.0.0.1", 0), WeeklyRelay))
        relay.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        relay.tls.load_cert_chain(cert, key)
        relay.recipients, relay.temporary = [], set()
        relay.deliveries, relay.delivered = [], Event()
        listener = Thread(target=relay.serve_forever, daemon=True)
        listener.start()
        stack.callback(listener.join, 5)
        stack.callback(relay.shutdown)
        for name, value in {
            "CUEPORCH_SMTP_HOST": "127.0.0.1", "CUEPORCH_SMTP_PORT": str(relay.server_address[1]),
            "CUEPORCH_SMTP_FROM": "station@example.test", "CUEPORCH_SMTP_USER": "fixture",
            "CUEPORCH_SMTP_PASSWORD": "mail-credential", "SSL_CERT_FILE": str(cert),
        }.items():
            monkeypatch.setenv(name, value)

        def workspace(name):
            root = tmp_path / name
            (root / "objects").mkdir(parents=True, exist_ok=True)
            manifest = root / "manifest.json"
            if not manifest.exists():
                manifest.write_text(json.dumps(dict(institution=name, schema=1, works=[])), encoding="utf8")
            origin = f"https://{name}.example.test"
            database = root / "workspace.sqlite"
            operator = f"fixture-installation-secret-for-{name}"
            monkeypatch.setenv("CUEPORCH_PUBLIC_URL", origin)
            app = create_app(root, database, operator, name)
            for label, stop in app.extensions.items():
                if label.startswith("stop_") and callable(stop):
                    stack.callback(stop)
            return app, database, origin, operator

        app, database, origin, operator = workspace("alpha")
        other, _, other_origin, other_operator = workspace("beta")
        author_address, manager_address = "author@example.test", "manager@example.test"
        author, author_id = join(app, operator, origin, author_address, "contributor")
        manager, _ = join(app, operator, origin, manager_address, "admin")
        other_member, _ = join(other, other_operator, other_origin, author_address, "contributor")
        outsider, _ = join(app, operator, origin, "outsider@example.test", "contributor")
        marker = {"X-CuePorch-Viewer": "1"}
        viewer = app.test_client()
        assert viewer.post("/api/viewer/signup", base_url=origin, headers=marker, json={
            "name": "Test viewer", "email": author_address, "password": PASSWORD,
        }).status_code == 201
        viewer_email = "/api/viewer/email-verification"
        assert viewer.post(viewer_email, base_url=origin, headers=marker, json={}).status_code == 202
        code = next(line for line in relay.deliveries[-1].get_content().splitlines() if re.fullmatch(r"\d{8}", line))
        assert viewer.put(viewer_email, base_url=origin, headers=marker, json={"code": code}).status_code == 200

        preference = "/api/team/notification-email"
        def choose(member, site=origin, **enabled):
            return member.put(preference, base_url=site, headers=TEAM, json={"enabled": enabled})

        assert app.test_client().get(preference, base_url=origin, headers=TEAM).status_code == 401
        assert choose(author, uploads=True).status_code == 409
        verify(author, origin, relay, author_address)
        verify(manager, origin, relay, manager_address)
        verify(other_member, other_origin, relay, author_address)
        verify(outsider, origin, relay, "outsider@example.test")
        assert choose(author, live_limits=True).status_code == 403
        assert choose(manager, live_limits=True).status_code == 200
        assert choose(other_member, other_origin, announcements=True, uploads=True, public_activity=True).status_code == 200
        assert choose(outsider, uploads=True, public_activity=True).status_code == 200
        assert viewer.put("/api/viewer/notification-email", base_url=origin, headers=marker,
                          json={"enabled": {"announcements": True}}).status_code == 200

        service = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        stack.enter_context(service_worker(service))
        base = f"http://127.0.0.1:{service.server_port}"
        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            assert page.request.post(base + "/api/team/session", headers=TEAM, data={
                "email": author_address, "password": PASSWORD,
            }).ok
            page.goto(base + "/team/security#notification-email")
            panel = page.locator("#notification-email")
            expect(panel).to_be_visible()
            for label in ("My completed video uploads", "Likes and published comments on my public videos",
                          "Released workspace announcements"):
                panel.get_by_label(label).check()
            expect(panel.get_by_label("Workspace live input limit")).to_be_hidden()
            panel.get_by_role("button", name="Save notification preferences").click()
            expect(panel.get_by_role("status")).to_have_text("Notification preferences saved.")
            page.reload()
            expect(panel.get_by_label("My completed video uploads")).to_be_checked()

        relay.deliveries.clear()
        relay.recipients.clear()
        operator_headers = TEAM | {"Authorization": "Bearer " + operator}
        operator_client = app.test_client()
        scan = scans[origin]

        def flush(now=None):
            for index in range(12):
                if not scan(now=now):
                    return index
            raise AssertionError("Mail queue did not drain")

        media = make_media(tmp_path / "upload.mp4", 440, video=True)
        identity = str(uuid4())
        for expected in (201, 200):
            with media.open("rb") as stream:
                receipt = author.post("/api/team/uploads", base_url=origin, headers=TEAM, data={
                    "upload_id": identity, "file": (stream, "private-title.mp4"),
                })
            assert receipt.status_code == expected, receipt.get_data(as_text=True)
        work = receipt.json["id"]
        assert flush() == 1
        assert [(message["To"], message["Subject"]) for message in relay.deliveries] == [
            (author_address, notices.SUBJECTS["uploads"]),
        ]

        privacy = dict(visibility="public", embed="anywhere", domains=[], download=False)
        work_privacy = f"/api/library/work/{work}/privacy"
        assert operator_client.put(work_privacy, headers=operator_headers, json=privacy).status_code == 200
        comment = f"/api/viewer/comments/work/{work}"
        body = {"body": "Example comment text absent from email"}
        posted = viewer.post(comment, base_url=origin, headers=marker, json=body)
        assert posted.status_code == 201 and posted.json["status"] == "eligible"
        assert flush() == 1 and relay.deliveries[-1]["Subject"] == notices.SUBJECTS["public_activity"]
        assert operator_client.put("/api/policy/public_comments", headers=operator_headers,
                                   json={"required": True}).status_code == 200
        held = viewer.post(comment, base_url=origin, headers=marker, json=body)
        assert held.status_code == 201 and held.json["status"] == "waiting"
        assert flush() == 0
        with closing(sqlite3.connect(database)) as db:
            action = db.execute("SELECT id FROM action WHERE step='public_comments' AND status='waiting'").fetchone()[0]
        assert operator_client.post(f"/api/actions/{action}/decision", headers=operator_headers,
                                    json={"decision": "approve"}).status_code == 204
        assert flush() == 1 and relay.deliveries[-1]["Subject"] == notices.SUBJECTS["public_activity"]
        like = f"/api/viewer/likes/work/{work}"
        assert viewer.put(like, base_url=origin, headers=marker, json={}).status_code == 200
        assert flush() == 1 and relay.deliveries[-1]["Subject"] == notices.SUBJECTS["public_activity"]
        assert viewer.delete(like, base_url=origin, headers=marker, json={}).status_code == 200
        assert viewer.put(like, base_url=origin, headers=marker, json={}).status_code == 200
        assert flush() == 0
        assert operator_client.put("/api/policy/public_comments", headers=operator_headers,
                                   json={"required": False}).status_code == 200
        posted = viewer.post(comment, base_url=origin, headers=marker, json=body)
        assert posted.status_code == 201 and posted.json["status"] == "eligible"
        prior_count = len(relay.deliveries)
        assert operator_client.put(work_privacy, headers=operator_headers,
                                   json=privacy | {"visibility": "private", "embed": "disabled"}).status_code == 200
        assert flush() == 1 and len(relay.deliveries) == prior_count

        def event(slug):
            now = datetime.now(timezone.utc)
            start = (now - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M")
            end = (now + timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M")
            response = operator_client.post("/api/live-events", headers=operator_headers, json={
                "title": "Private rehearsal", "slug": slug, "visibility": "private", "type": "live",
                "latency": "standard", "save_replay": True,
                "schedule": {"timezone": "UTC", "repeat": "none", "start": start, "end": end},
            })
            assert response.status_code == 201
            return response.json["id"], int(datetime.fromisoformat(start).replace(tzinfo=timezone.utc).timestamp())

        occupying = event("first-input")
        second, opens = event("second-input")
        studio = Studio(database, scan.args[0])
        with studio.reserve(*occupying):
            for _ in range(2):
                failure = operator_client.post(f"/api/live-events/{second}/{opens}/browser", headers=operator_headers)
                assert failure.status_code == 409 and "live input limit" in failure.get_data(as_text=True)
        assert flush() == 1
        assert relay.deliveries[-1]["To"] == manager_address
        assert relay.deliveries[-1]["Subject"] == notices.SUBJECTS["live_limits"]

        announce = {"slug": "new-workspace-feature", "title": "Workspace example", "description": "An announcement",
                    "date": "2026-11-30", "state": "draft", "area": "Workspace", "category": "Improvement"}
        created = operator_client.post("/api/team/updates", headers=operator_headers, json=announce)
        assert created.status_code == 201
        assert flush() == 0
        edit = "/api/team/updates/" + announce["slug"]
        released = operator_client.put(edit, headers=operator_headers,
                                       json=announce | {"state": "released", "revision": created.json["revision"]})
        assert released.status_code == 200
        assert choose(author, announcements=False).status_code == 200
        assert choose(author, announcements=True).status_code == 200
        relay.temporary.add(author_address)
        now = time()
        assert flush(now) == 1
        workspace("alpha")
        scan = scans[origin]
        assert flush(now + notices.RETRY_SECONDS[0] - 1) == 0
        relay.temporary.clear()
        assert flush(now + notices.RETRY_SECONDS[0]) == 1
        announcement = relay.deliveries[-1]
        assert announcement["To"] == author_address and announcement["Subject"] == notices.SUBJECTS["announcements"]
        assert "/account/security#notification-email" in announcement.get_content()
        assert not scans[other_origin]()
        assert not any(secret in message.get_content() for message in relay.deliveries for secret in (
            operator, other_operator, "mail-credential", author_address, manager_address, work,
            "private-title", "Private rehearsal", body["body"], "beta.example.test",
        ))
        with media.open("rb") as stream:
            queued = author.post("/api/team/uploads", base_url=origin, headers=TEAM, data={
                "upload_id": str(uuid4()), "file": (stream, "last-video.mp4"),
            })
        assert queued.status_code == 201
        assert operator_client.put(f"/api/team/members/{author_id}", headers=operator_headers,
                                   json={"role": "viewer"}).status_code == 204
        prior_count = len(relay.deliveries)
        assert flush() == 1 and len(relay.deliveries) == prior_count
