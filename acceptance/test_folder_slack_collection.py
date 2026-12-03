"""Send a folder's opted-in Slack notice when a video is added to a collection."""

from contextlib import ExitStack, closing
import json
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest
from unittest.mock import patch
from uuid import uuid4

from flask import Flask, request
from playwright.sync_api import expect, sync_playwright
import requests
from werkzeug.serving import make_server

from browser import chromium
from installed_simulcast import tls_certificate
from test_drive_import import QuietHandler, service_worker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from institution import create_app
import folder_slack


class FolderSlackCollection(unittest.TestCase):
    def test_collection_notice_is_opt_in_scoped_and_anonymous(self):
        with ExitStack() as cleanup:
            root = Path(cleanup.enter_context(TemporaryDirectory()))
            (root / "objects").mkdir()
            (root / "manifest.json").write_text(json.dumps(dict(institution="station", schema=1, works=[])))
            clip = root / "Audience clip.mp4"
            subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                            "-i", "testsrc2=size=320x180:rate=24", "-t", "1", "-c:v", "libx264",
                            "-movflags", "+faststart", str(clip)], check=True, capture_output=True)
            cert, key = tls_certificate(root)
            remote = Flask("slack-fixture")
            delivery_server = make_server("127.0.0.1", 0, remote, request_handler=QuietHandler, threaded=True,
                                          ssl_context=(str(cert), str(key)))
            service = make_server("127.0.0.1", 0, remote, request_handler=QuietHandler, threaded=True,
                                  ssl_context=(str(cert), str(key)))
            base = f"https://127.0.0.1:{service.server_port}"
            delivered = []

            @remote.post("/slack")
            def notice():
                assert "Authorization" not in request.headers
                delivered.append(request.get_json())
                return "ok"

            original_post = requests.Session.post
            hook = "https://hooks.slack.com/services/T00000000/B00000000/" + "a" * 32

            def route_slack(session, address, **options):
                self.assertEqual(address, hook)
                self.assertFalse(session.trust_env)
                return original_post(session, f"https://127.0.0.1:{delivery_server.server_port}/slack",
                                     verify=str(cert), **options)

            cleanup.enter_context(patch.object(folder_slack.requests.Session, "post", route_slack))
            cleanup.enter_context(patch.dict("os.environ", {
                "CUEPORCH_PUBLIC_URL": base, "REQUESTS_CA_BUNDLE": str(cert),
            }))
            operator = secrets.token_urlsafe(32)
            database = root / "workspace.sqlite"
            with patch("institution.library_worker.start", return_value=lambda: None):
                app = create_app(root, database, operator, "station")
            for name, stop in app.extensions.items():
                if name.startswith("stop_"):
                    cleanup.callback(stop)
            service.app = app
            cleanup.enter_context(service_worker(service))
            cleanup.enter_context(service_worker(delivery_server))
            with sync_playwright() as playwright, chromium(playwright) as browser:
                page = browser.new_page(ignore_https_errors=True)
                api = page.context.request
                auth = {"Authorization": "Bearer " + operator}

                def folder(name, parent=None):
                    result = api.post(base + "/api/library/folders", headers=auth,
                                      data=dict(name=name, parent=parent, color="#75198a"))
                    self.assertEqual(201, result.status)
                    return result.json()["id"]

                def upload(destination):
                    result = api.post(base + "/api/library/uploads", headers=auth, multipart={
                        "folder": destination, "upload_id": str(uuid4()),
                        "file": {"name": clip.name, "mimeType": "video/mp4", "buffer": clip.read_bytes()},
                    }, timeout=30000)
                    self.assertEqual(201, result.status, result.text())
                    uid = result.json()["id"]
                    shared = api.put(base + f"/api/library/work/{uid}/privacy", headers=auth,
                                     data={"visibility": "public", "embed": "anywhere"})
                    self.assertTrue(shared.ok, shared.text())
                    return uid

                def notices(count):
                    deadline = monotonic() + 20
                    while len(delivered) < count and monotonic() < deadline:
                        sleep(.1)
                    return delivered

                watched, others = folder("Festival edits"), folder("Other work")
                outside = folder("Rough cuts", watched)
                public, stranger, nested, later = upload(watched), upload(others), upload(outside), upload(watched)
                enabled = upload(watched)
                path = base + f"/api/library/folders/{watched}/slack"
                page.goto(base + "/operator/library")
                page.locator("#key").fill(operator)
                page.get_by_role("button", name="Load library").click()
                page.get_by_role("navigation", name="Folders").get_by_role("button", name="Festival edits").click()
                page.get_by_role("button", name="Slack notifications").click()
                dialog = page.locator("#workDialog")
                dialog.get_by_label("Slack incoming webhook").fill(hook)
                collection = dialog.get_by_label("Additions to collections")
                expect(collection).to_be_checked()
                collection.uncheck()
                dialog.get_by_role("button", name="Save Slack settings").click()
                expect(dialog.get_by_role("status")).to_have_text("Slack settings saved.")
                self.assertEqual(sorted(["upload", "comment", "approval", "edit", "privacy", "showcase"]),
                                 api.get(path, headers=auth).json()["topics"])

                viewer_marker = {"X-CuePorch-Viewer": "1"}
                signup = api.post(base + "/api/viewer/signup", headers=viewer_marker, data={
                    "name": "Collection viewer", "email": "collection-viewer@example.invalid",
                    "password": "An independent collection password 7",
                })
                self.assertEqual(201, signup.status, signup.text())
                saved = api.post(base + "/api/viewer/collections", headers=viewer_marker,
                                 data={"title": "Private research reel", "description": ""})
                self.assertEqual(201, saved.status, saved.text())
                add = base + f"/api/viewer/collections/{saved.json()['id']}/videos/work/"

                self.assertTrue(api.put(add + public, headers=viewer_marker, data={}).ok)
                expect(dialog.get_by_role("status")).to_have_text("Slack settings saved.")
                notices(0)
                sleep(2)
                self.assertEqual([], delivered, "A saved folder must not post until its collection topic is enabled.")

                dialog.get_by_label("Additions to collections").check()
                dialog.get_by_role("button", name="Save Slack settings").click()
                expect(dialog.get_by_role("status")).to_have_text("Slack settings saved.")
                self.assertIn("collection", api.get(path, headers=auth).json()["topics"])

                self.assertTrue(api.put(add + stranger, headers=viewer_marker, data={}).ok)
                self.assertTrue(api.put(add + nested, headers=viewer_marker, data={}).ok)
                sleep(2)
                self.assertEqual([], delivered, "Only the configured folder's own videos may post.")

                self.assertTrue(api.put(add + enabled, headers=viewer_marker, data={}).ok)
                self.assertEqual(1, len(notices(1)))
                message = delivered[0]
                self.assertEqual(folder_slack.TOPICS["collection"] + f" <{base}/team/video/{enabled}|"
                                 f"{folder_slack.LANGUAGES['en']['open']}>", message["text"])
                self.assertFalse(message["unfurl_links"] or message["unfurl_media"])
                for private in (hook, "Collection viewer", "collection-viewer@example.invalid",
                                "Private research reel", "An independent collection password 7"):
                    self.assertNotIn(private, message["text"])

                self.assertTrue(api.put(add + enabled, headers=viewer_marker, data={}).ok)
                sleep(2)
                self.assertEqual(1, len(delivered), "Re-adding a saved video must not post twice.")

                dialog.get_by_label("Message language").select_option("es")
                dialog.get_by_role("button", name="Save Slack settings").click()
                expect(dialog.get_by_role("status")).to_have_text("Slack settings saved.")
                self.assertTrue(api.put(add + later, headers=viewer_marker, data={}).ok)
                self.assertEqual(2, len(notices(2)))
                self.assertTrue(delivered[1]["text"].startswith(folder_slack.LANGUAGES["es"]["collection"] + " <"))
                expect(dialog.get_by_text("Additions to collections · delivered")).to_be_visible()

                with closing(sqlite3.connect(database)) as connection:
                    stored = connection.execute("SELECT topic,state FROM folder_slack_notice ORDER BY id").fetchall()
                self.assertEqual([("collection", "delivered")] * 2, stored)
        print("Collection Slack notices are opt-in, folder-scoped, anonymous, deduplicated and localized.")
