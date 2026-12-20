"""Exercise invitation reminders with Chromium, loopback TLS mail, and a controlled clock."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, ExitStack
from functools import partial
import json
import os
from pathlib import Path
import secrets
from socketserver import TCPServer
import sqlite3
import ssl
import tempfile
from threading import Event, Thread
from time import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from installed_simulcast import tls_certificate
from test_team_invitation_delivery import Relay

from institution import create_app
import team_invitation_reminders as reminders


class InvitationReminders(unittest.TestCase):
    def test_automatic_invitation_reminders(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as cleanup:
            for worker in ("library_worker", "library_caption_jobs", "review_push"):
                cleanup.enter_context(patch(f"institution.{worker}.start"))
            clock = cleanup.enter_context(patch.object(reminders, "time", return_value=time()))
            # Drive the same scan as the worker using the controlled clock.
            start = cleanup.enter_context(patch.object(reminders, "start", return_value=lambda: None))
            root = Path(tmp)
            db = root / "institution.db"
            cert, key = tls_certificate(root)
            relay = cleanup.enter_context(TCPServer(("127.0.0.1", 0), Relay))
            relay.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            relay.tls.load_cert_chain(cert, key)
            relay.deliveries, relay.delivered = [], Event()
            listener = Thread(target=relay.serve_forever, daemon=True)
            listener.start()
            cleanup.callback(listener.join)
            cleanup.callback(relay.shutdown)
            origin = "https://station.example.test"
            cleanup.enter_context(patch.dict(os.environ, {
                "CUEPORCH_PUBLIC_URL": origin, "CUEPORCH_SMTP_HOST": "127.0.0.1",
                "CUEPORCH_SMTP_PORT": str(relay.server_address[1]),
                "CUEPORCH_SMTP_FROM": "crew@example.test", "CUEPORCH_SMTP_USER": "fixture",
                "CUEPORCH_SMTP_PASSWORD": "mail-credential", "SSL_CERT_FILE": str(cert),
            }))
            (root / "manifest.json").write_text(json.dumps(dict(institution="station", schema=1, works=[])))
            credential = secrets.token_urlsafe(32)
            marker = {"X-CuePorch-Team": "1"}
            operator = marker | {"Authorization": "Bearer " + credential}

            def open_app():
                app = create_app(root, db, credential, "station")
                for name, stop in app.extensions.items():
                    if name.startswith("stop_") and callable(stop):
                        cleanup.callback(stop)
                return app.test_client(), partial(reminders.deliver_due, *start.call_args.args[1:])

            request, scan = open_app()
            invites = "/api/team/invitations"
            policy = "/api/team/invitation-reminders"

            def issue(address, send=True, role="viewer"):
                response = request.post(invites, base_url=origin, headers=operator,
                                        json=dict(email=address, role=role, send_email=send))
                self.assertEqual(response.status_code, 201)
                return response.json

            def remind(row, headers=operator):
                return request.post(f"{invites}/{row['id']}/reminder", base_url=origin, headers=headers, json={})

            def claim(row, client=request):
                return client.post("/api/team/join", base_url=origin, headers=marker, json=dict(
                    invitation=urlsplit(row["path"]).fragment, name="New member",
                    password="Rehearsal passphrase",
                ))

            due = issue("due@example.test")
            manual = issue("manual@example.test", False)
            removed = issue("removed@example.test")
            original = issue("replaced@example.test")
            replacement = issue("replaced@example.test", False)
            expired = issue("expired@example.test")
            self.assertEqual(claim(issue("claimed@example.test")).status_code, 201)
            # Use an independent browser session because the prior claim signed in as a viewer.
            admin = request.application.test_client()
            self.assertEqual(claim(issue("admin@example.test", False, role="admin"), admin).status_code, 201)
            self.assertEqual(admin.put(policy, base_url=origin, headers=marker, json={"enabled": True}).status_code, 403)
            self.assertEqual(request.delete(f"{invites}/{removed['id']}", base_url=origin,
                                            headers=operator, json={}).status_code, 204)
            with closing(sqlite3.connect(db)) as con, con:
                con.execute("UPDATE team_invitation SET expires=0 WHERE id=?", (expired["id"],))
                deadline = con.execute("SELECT expires FROM team_invitation WHERE id=?", (due["id"],)).fetchone()[0]
            before = len(relay.deliveries)
            self.assertEqual(remind(manual).status_code, 409)
            self.assertEqual(remind(replacement).status_code, 409)
            for unavailable in (removed, original, expired):
                self.assertEqual(remind(unavailable).status_code, 404)
            clock.return_value = deadline - 6 * 86400
            self.assertFalse(scan())
            self.assertEqual(len(relay.deliveries), before)
            clock.return_value = deadline - 7 * 86400 + 1
            service = make_server("127.0.0.1", 0, request.application)
            runner = Thread(target=service.serve_forever, daemon=True)
            runner.start()
            cleanup.callback(service.server_close)
            cleanup.callback(runner.join)
            cleanup.callback(service.shutdown)
            with sync_playwright() as playwright, chromium(playwright) as browser:
                page = browser.new_page()
                page.goto(f"http://127.0.0.1:{service.server_port}/team/members")
                page.get_by_text("Emergency operator recovery key").click()
                page.get_by_label("Operator credential").fill(credential)
                page.get_by_role("button", name="Open team members").click()
                page.get_by_role("button", name="Send reminder to due@example.test").click()
                status = page.locator("#teamMembersStatus")
                expect(status).to_have_text("The mail relay accepted the reminder.")
                self.assertIn(due["url"], relay.deliveries[-1].get_content())
                option = page.get_by_label("Send one automatic reminder after 24 hours")
                option.check()
                page.get_by_role("button", name="Save reminder settings").click()
                expect(status).to_have_text("Reminder settings saved.")
                page.reload()
                expect(option).to_be_checked()

                # A signed-in owner can configure reminders without an operator credential.
                owner_invite = issue("owner@example.test", False, role="admin")
                owner_page = browser.new_page()
                local = f"http://127.0.0.1:{service.server_port}"
                joined = owner_page.request.post(local + "/api/team/join", headers=marker, data=dict(
                    invitation=urlsplit(owner_invite["path"]).fragment, name="Workspace owner",
                    password="Rehearsal passphrase",
                ))
                self.assertEqual(joined.status, 201)
                self.assertEqual(request.put("/api/team/owner/" + joined.json()["id"], base_url=origin,
                                             headers=operator, json={"previous": None}).status_code, 204)
                owner_page.goto(local + "/team/members")
                owner_setting = owner_page.get_by_label("Send one automatic reminder after 24 hours")
                expect(owner_setting).to_be_checked()
                owner_setting.uncheck()
                owner_page.get_by_role("button", name="Save reminder settings").click()
                expect(owner_page.locator("#teamMembersStatus")).to_have_text("Reminder settings saved.")
                owner_setting.check()
                owner_page.get_by_role("button", name="Save reminder settings").click()
                expect(owner_page.locator("#teamMembersStatus")).to_have_text("Reminder settings saved.")

            request, scan = open_app()
            clock.return_value = deadline - 6 * 86400 - 1
            self.assertFalse(scan())
            clock.return_value += 1
            before = len(relay.deliveries)
            with ThreadPoolExecutor(max_workers=2) as pool:
                self.assertEqual(sorted(pool.map(lambda _: scan(), range(2))), [False, True])
            self.assertEqual(len(relay.deliveries), before + 1)
            self.assertEqual(relay.deliveries[-1]["To"], "due@example.test")
            self.assertIn(due["url"], relay.deliveries[-1].get_content())
            self.assertNotIn(urlsplit(due["path"]).fragment.encode(), db.read_bytes())
            request, scan = open_app()
            self.assertFalse(scan())
            self.assertEqual(len(relay.deliveries), before + 1)
            self.assertEqual(remind(due).status_code, 429)
            clock.return_value += reminders.COOLDOWN
            self.assertEqual(remind(due).json["delivery"], "accepted")
            self.assertEqual(len(relay.deliveries), before + 2)
            self.assertIn(due["url"], relay.deliveries[-1].get_content())
            self.assertEqual(claim(due).status_code, 201)
            self.assertEqual(remind(due).status_code, 404)
