"""Verify weekly analytics through the actual TLS SMTP relay and team preference."""

from contextlib import ExitStack, closing
from datetime import datetime, timezone
from functools import partial
import json
import re
from socketserver import TCPServer
import sqlite3
import ssl
from threading import Event, Thread
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright
import pytest
from werkzeug.serving import make_server

from browser import chromium
from installed_simulcast import tls_certificate
from institution import create_app
import mail_relay
from test_drive_import import QuietHandler, service_worker
from test_team_invitation_delivery import Relay
import weekly_analytics_email as weekly


TEAM = {"X-CuePorch-Team": "1", "Authorization": "Bearer team-session"}
PASSWORD = "Weekly reports test passphrase"
PREFERENCE = "/api/team/weekly-analytics"
ADDRESS = "reports@example.test"
MONDAY = datetime(2026, 11, 16, tzinfo=timezone.utc).timestamp()


class WeeklyRelay(Relay):
    def recipient_reply(self, command):
        recipient = command.decode().split("<")[1].split(">")[0]
        self.server.recipients.append(recipient)
        if recipient in self.server.temporary:
            return b"451 temporary relay rejection"
        return super().recipient_reply(command)


def join(app, operator, origin, address, role):
    created = app.test_client().post("/api/team/invitations", base_url=origin, json={"email": address, "role": role},
                                     headers=TEAM | {"Authorization": "Bearer " + operator})
    assert created.status_code == 201
    member = app.test_client()
    joined = member.post("/api/team/join", base_url=origin, headers=TEAM, json={
        "name": "Analytics tester", "invitation": urlsplit(created.json["path"]).fragment, "password": PASSWORD,
    })
    assert joined.status_code == 201
    return member, joined.json["id"]


def verify(member, origin, relay, address):
    path = "/api/team/email-verification"
    assert member.post(path, base_url=origin, headers=TEAM, json={}).status_code == 202
    message = relay.deliveries[-1]
    assert message["To"] == address
    code = next(line for line in message.get_content().splitlines() if re.fullmatch(r"\d{8}", line))
    assert member.put(path, base_url=origin, headers=TEAM, json={"code": code}).status_code == 200


def test_weekly_email_rights_and_durable_delivery(tmp_path, monkeypatch):
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    monkeypatch.setattr(weekly, "time", lambda: MONDAY - 86400)

    # Use the scheduler's real scan, triggered with a controlled clock.
    scans = {}

    def scheduled_scan(app, tx, mail, origin, read_works, managers):
        scans[origin] = partial(weekly.deliver_due, tx, mail, origin, read_works, managers)
        return lambda: None

    monkeypatch.setattr(weekly, "start", scheduled_scan)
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
            root.mkdir(exist_ok=True)
            (root / "objects").mkdir(exist_ok=True)
            (root / "manifest.json").write_text(
                json.dumps(dict(institution=name, schema=1, works=[])), encoding="utf-8",
            )
            origin = f"https://{name}.example.test"
            db = root / "workspace.sqlite"
            operator = f"fixture-installation-secret-for-{name}"
            monkeypatch.setenv("CUEPORCH_PUBLIC_URL", origin)
            app = create_app(root, db, operator, name)
            for label, stop in app.extensions.items():
                if label.startswith("stop_") and callable(stop):
                    stack.callback(stop)
            return app, db, origin, operator

        app, db, origin, operator = workspace("alpha")
        other, other_db, other_origin, other_op = workspace("beta")
        admin, admin_id = join(app, operator, origin, ADDRESS, "admin")
        remote, _ = join(other, other_op, other_origin, ADDRESS, "admin")
        viewer, _ = join(app, operator, origin, "viewer@example.test", "viewer")
        unsubscribed, _ = join(app, operator, origin, "optout@example.test", "admin")
        demoted, demoted_id = join(app, operator, origin, "demoted@example.test", "admin")
        temporary, _ = join(app, operator, origin, "temporary@example.test", "admin")
        crash, _ = join(app, operator, origin, "crash@example.test", "admin")

        def preference(member, enabled, site=origin, **fields):
            return member.put(PREFERENCE, base_url=site, headers=TEAM, json={"enabled": enabled, **fields})

        assert app.test_client().get(PREFERENCE, base_url=origin, headers=TEAM).status_code == 401
        assert preference(admin, True).status_code == 409
        for member, address in ((admin, ADDRESS), (viewer, "viewer@example.test"), (unsubscribed, "optout@example.test"),
                                (demoted, "demoted@example.test"), (temporary, "temporary@example.test"),
                                (crash, "crash@example.test")):
            verify(member, origin, relay, address)
        assert preference(viewer, True).status_code == 403
        assert preference(remote, True, other_origin).status_code == 409
        verify(remote, other_origin, relay, ADDRESS)
        assert preference(remote, True, other_origin).json["enabled"]

        # Exercise the browser preference in a separate real session.
        service = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        base = f"http://127.0.0.1:{service.server_port}"
        stack.enter_context(service_worker(service))
        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            assert page.request.post(base + "/api/team/session", headers=TEAM, data={
                "email": ADDRESS, "password": PASSWORD,
            }).ok
            page.goto(base + "/team/security#weekly-analytics")
            controls = page.locator("#weekly-analytics")
            expect(controls.get_by_role("status")).to_have_text("Weekly analytics email is off.")
            controls.get_by_role("checkbox").check()
            controls.get_by_role("button", name="Save email preference").click()
            expect(controls.get_by_role("status")).to_have_text("Weekly analytics email is on.")
            page.reload()
            expect(controls.get_by_role("checkbox")).to_be_checked()
        assert preference(admin, True, address="forged@example.test").json["enabled"]
        assert preference(unsubscribed, True).json["enabled"]
        assert not preference(unsubscribed, False).json["enabled"]
        assert preference(demoted, True).json["enabled"]
        assert app.test_client().put(f"/api/team/members/{demoted_id}", base_url=origin, json={"role": "viewer"},
                                     headers=TEAM | {"Authorization": "Bearer " + operator}).status_code == 204

        for database, count in ((db, 1), (other_db, 2)):
            with closing(sqlite3.connect(database)) as con, con:
                con.executemany("INSERT INTO video_analytics_session VALUES(?,?,?,'watch',?,1,1,1,2500,'[]')",
                                [(str(uuid4()), str(uuid4()), "cut", MONDAY - 60) for _ in range(count)] +
                                [(str(uuid4()), str(uuid4()), "cut", MONDAY)])
        relay.recipients.clear()
        relay.deliveries.clear()
        scan, remote_scan = scans[origin], scans[other_origin]
        assert not scan(now=MONDAY - 1)
        assert scan(now=MONDAY) and not scan(now=MONDAY)
        assert remote_scan(now=MONDAY) and not remote_scan(now=MONDAY)
        assert relay.recipients == [ADDRESS, ADDRESS]
        for message, link, count in zip(relay.deliveries, (origin, other_origin), (1, 2), strict=True):
            assert message["To"] == ADDRESS and message["Subject"] == weekly.SUBJECT
            body = message.get_content().replace("\r\n", "\n")
            assert f"Views: {count}\n" in body and "2026-11-09 through 2026-11-15 (UTC)" in body
            assert body.endswith(link + "/team/security#weekly-analytics\n")
            assert all(secret not in body for secret in (operator, other_op, "mail-credential", admin_id))

        assert preference(temporary, True).json["enabled"]
        relay.temporary.add("temporary@example.test")
        assert scan(now=MONDAY) and not scan(now=MONDAY)
        workspace("alpha")
        scan = scans[origin]
        retry = MONDAY + weekly.RETRY_SECONDS[0]
        assert not scan(now=retry - 1) and scan(now=retry)
        retry += weekly.RETRY_SECONDS[1]
        assert not scan(now=retry - 1) and scan(now=retry)
        assert not scan(now=retry + 1)
        assert relay.recipients.count("temporary@example.test") == 3

        assert preference(crash, True).json["enabled"]
        deliver = mail_relay.delivery_outcome

        def interrupt_after_relay_ack(*args):
            assert deliver(*args) == "accepted"
            raise RuntimeError("interrupted before the service persisted the SMTP outcome")

        with monkeypatch.context() as patch:
            patch.setattr(mail_relay, "delivery_outcome", interrupt_after_relay_ack)
            with pytest.raises(RuntimeError, match="interrupted"):
                scan(now=retry)
        restarted, _, _, _ = workspace("alpha")
        assert not scans[origin](now=retry + 1)
        assert relay.recipients.count("crash@example.test") == 1
        assert restarted.test_client().get(PREFERENCE, base_url=origin, headers=TEAM).status_code == 401
