"""Exercise folder settings and delivery through a controlled Slack HTTPS endpoint."""

from contextlib import ExitStack, closing
from dataclasses import replace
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
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4

from flask import Flask, redirect, request
from playwright.sync_api import expect, sync_playwright
import requests
from werkzeug.serving import make_server

from browser import chromium
from installed_simulcast import tls_certificate
from test_drive_import import QuietHandler, service_worker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from institution import create_app
import folder_slack


class FolderSlack(unittest.TestCase):
    def test_scoped_notices_retry_and_disconnect(self):
        with ExitStack() as cleanup:
            root = Path(cleanup.enter_context(TemporaryDirectory()))
            (root / "objects").mkdir()
            (root / "manifest.json").write_text(json.dumps(dict(institution="station", schema=1, works=[])))
            clip = root / "Confidential title.mp4"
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
            slack = f"https://127.0.0.1:{delivery_server.server_port}"
            callback = base + "/integration/oauth/slack/callback"
            hook = "https://hooks.slack.com/services/T123/B456/FixtureCredential012345"
            delivered, attempts = [], []
            exchanges = []

            @remote.post("/slack")
            def notice():
                assert "Authorization" not in request.headers
                data = request.get_json()
                attempts.append(data)
                if len(attempts) == 1:
                    return "rate_limited", 429, {"Retry-After": "1"}
                delivered.append(data)
                return "ok"

            @remote.get("/oauth/authorize")
            def authorize():
                assert request.args["client_id"] == "cueporch" and request.args["scope"] == "incoming-webhook"
                assert request.args["redirect_uri"] == callback
                return redirect(callback + "?" + urlencode(dict(state=request.args["state"], code="fixture-code")))

            @remote.post("/oauth/access")
            def access():
                assert request.form["client_id"] == "cueporch" and request.form["client_secret"] == "fixture-secret"
                assert request.form["redirect_uri"] == callback and request.form["code"] == "fixture-code"
                exchanges.append(request.form["code"])
                return dict(ok=True, scope="incoming-webhook", token_type="bot", access_token="discarded-token",
                            incoming_webhook={"channel": "#festival", "url": hook})

            original_post = requests.Session.post

            def route_slack(session, address, **options):
                self.assertEqual(address, hook)
                self.assertFalse(options["allow_redirects"])
                self.assertFalse(session.trust_env)
                return original_post(session, f"https://127.0.0.1:{delivery_server.server_port}/slack",
                                     verify=str(cert), **options)

            cleanup.enter_context(patch.object(folder_slack.requests.Session, "post", route_slack))
            cleanup.enter_context(patch.object(folder_slack, "RETRY_SECONDS", (1, 1)))
            cleanup.enter_context(patch.object(folder_slack, "OAUTH", replace(
                folder_slack.OAUTH, authorization_url=slack + "/oauth/authorize", token_url=slack + "/oauth/access",
            )))
            cleanup.enter_context(patch.dict("os.environ", {
                "CUEPORCH_PUBLIC_URL": base, "CUEPORCH_SLACK_CLIENT_ID": "cueporch",
                "CUEPORCH_SLACK_CLIENT_SECRET": "fixture-secret", "REQUESTS_CA_BUNDLE": str(cert),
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
                    return result.json()["id"]

                watched, others = folder("Festival edits"), folder("Other work")
                path = base + f"/api/library/folders/{watched}/slack"
                self.assertEqual(403, api.get(path).status)
                page.goto(base + "/operator/library")
                page.locator("#key").fill(operator)
                page.get_by_role("button", name="Load library").click()
                page.get_by_role("navigation", name="Folders").get_by_role("button", name="Festival edits").click()
                page.get_by_role("button", name="Slack notifications").click()
                dialog = page.locator("#workDialog")
                dialog.get_by_label("Slack incoming webhook").fill("https://example.invalid/unsafe")
                dialog.get_by_role("button", name="Save Slack settings").click()
                expect(dialog.get_by_role("status")).to_contain_text("Enter the incoming webhook")
                dialog.get_by_label("Slack incoming webhook").fill(hook)
                dialog.get_by_role("button", name="Save Slack settings").click()
                expect(dialog.get_by_role("status")).to_have_text("Slack settings saved.")
                self.assertNotIn(hook, api.get(path, headers=auth).text())
                with closing(sqlite3.connect(database)) as connection:
                    encrypted = connection.execute("SELECT address FROM folder_slack WHERE folder=?", (watched,)).fetchone()[0]
                self.assertNotIn(hook.encode(), encrypted)

                current = api.get(path, headers=auth).json()
                started = api.post(path + "/connect", headers=auth | {"X-CuePorch-Slack": "1"},
                                   data={"revision": current["revision"], "topics": current["topics"]})
                self.assertTrue(started.ok, started.text())
                state = parse_qs(urlsplit(started.json()["authorization_url"]).query)["state"][0]
                isolated = browser.new_page(ignore_https_errors=True)
                self.assertEqual(403, isolated.request.get(callback, params={"state": state, "code": "fixture-code"}).status)
                self.assertEqual([], exchanges)
                with page.expect_request(lambda item: urlsplit(item.url).path == "/integration/oauth/slack/callback") as completed:
                    dialog.get_by_role("button", name="Choose channel in Slack").click()
                expect(dialog.get_by_role("status")).to_have_text("Slack channel connected.", timeout=15000)
                expect(dialog.get_by_text("Connected channel #festival.", exact=False)).to_be_visible()
                self.assertEqual(["fixture-code"], exchanges)
                self.assertEqual(403, page.request.get(completed.value.url).status)
                other = api.get(base + f"/api/library/folders/{others}/slack", headers=auth).json()
                self.assertIsNone(other["channel"])
                self.assertNotIn("discarded-token", api.get(path, headers=auth).text())

                upload(others)
                work = upload(watched)
                review = api.post(base + f"/api/library/work/{work}/review-links", headers=auth,
                                  data={"name": "Private notes", "allow_status": True})
                self.assertTrue(review.ok, review.text())
                review_path = review.json()["path"]
                reader = browser.new_page(ignore_https_errors=True)
                reader.goto(base + review_path)
                feedback = reader.locator("#reviewFeedback").get_attribute("data-feedback")
                self.assertTrue(reader.request.post(base + feedback,
                    data={"author": "Test reviewer", "body": "Private comment text", "seconds": 0.2}).ok)
                for _ in range(2):
                    self.assertTrue(reader.request.put(base + feedback + "/status", data={"status": "Approved"}).ok)
                def delivered_count(count):
                    deadline = monotonic() + 15
                    while len(delivered) < count and monotonic() < deadline:
                        sleep(.1)
                    labels = [entry["text"].split(" <")[0] for entry in delivered]
                    self.assertEqual(count, len(delivered), labels)

                delivered_count(3)
                self.assertEqual(4, len(attempts))
                self.assertEqual(sorted(folder_slack.TOPICS[key] for key in ("upload", "comment", "approval")),
                                 sorted(msg["text"].split(" <")[0] for msg in delivered))
                for message in delivered:
                    text = message["text"]
                    self.assertIn(f"{base}/team/video/{work}", text)
                    self.assertFalse(message["unfurl_links"] or message["unfurl_media"])
                    for private in (hook, clip.stem, review_path, "Private comment text", "Test reviewer"):
                        self.assertNotIn(private, text)
                self.assertEqual(401, reader.request.get(base + f"/team/video/{work}").status)
                expect(dialog.get_by_label("Replace webhook (optional)")).to_have_value("")

                dialog.get_by_label("Include subfolders").check()
                dialog.get_by_label("Message language").select_option("es")
                dialog.get_by_role("button", name="Save Slack settings").click()
                expect(dialog.get_by_role("status")).to_have_text("Slack settings saved.")
                child = folder("Rough cuts", watched)
                nested = upload(child)
                work_api = base + f"/api/library/work/{nested}"
                edited = api.put(work_api + "/title", headers=auth, data={"title": "Private edited title"})
                self.assertTrue(edited.ok, edited.text())
                manifest = json.loads((root / "manifest.json").read_text(encoding="utf8"))
                media = next(f["sha256"] for item in manifest["works"] if item["id"] == nested
                             for f in item["files"] if f["role"] == "playback")
                thumbnail = api.post(work_api + "/thumbnail", headers=auth, data={"media": media, "seconds": 0.2})
                self.assertTrue(thumbnail.ok, thumbnail.text())
                sharing = api.put(work_api + "/privacy", headers=auth, data={
                    "visibility": "password", "password": "fixture-archive-password", "embed": "disabled",
                    "domains": [], "download": False,
                })
                self.assertTrue(sharing.ok, sharing.text())
                self.assertEqual("password", sharing.json()["visibility"])
                showcase = api.post(base + "/api/showcases", headers=auth, data={}).json()["id"]
                gallery = api.post(base + "/api/showcases/selected-videos", headers=auth,
                                   data={"works": [nested], "showcases": [showcase]})
                self.assertTrue(gallery.ok, gallery.text())
                delivered_count(8)
                removed = api.post(base + "/api/library/recently-deleted", headers=auth, data={"kind": "work", "items": [nested]})
                self.assertEqual(202, removed.status, removed.text())
                delivered_count(9)
                messages = [post["text"].split(" <")[0] for post in delivered[3:]]
                self.assertEqual(sorted(folder_slack.LANGUAGES["es"][topic]
                                        for topic in ("upload", "edit", "edit", "privacy", "showcase", "delete")), sorted(messages))
                for event in delivered[3:8]:
                    self.assertIn(f"{base}/team/video/{nested}|Abrir en CuePorch>", event["text"])
                self.assertNotIn(nested, delivered[8]["text"])
                dialog.get_by_label("Send Slack notifications").uncheck()
                with page.expect_response(lambda response: response.url == path and response.request.method == "PUT") as saved:
                    dialog.get_by_role("button", name="Save Slack settings").click()
                self.assertTrue(saved.value.ok)
                expect(dialog.get_by_role("status")).to_have_text("Slack settings saved.")
                self.assertFalse(api.get(path, headers=auth).json()["enabled"])
                upload(child)
                dialog.get_by_role("button", name="Disconnect Slack").click()
                expect(dialog.get_by_role("status")).to_have_text("Slack disconnected.")
                self.assertEqual([], api.get(path, headers=auth).json()["deliveries"])
                upload(watched)
                with closing(sqlite3.connect(database)) as connection:
                    self.assertEqual(0, connection.execute("SELECT count(*) FROM folder_slack_notice").fetchone()[0])
                self.assertEqual(9, len(delivered))
                self.check_contributor_access(browser, base, callback, api, auth, watched, child, others)
        print("Slack browser OAuth, scoped contributor grants and revoke, 429 retry, private links,"
              " nested Spanish notices, pause, deletion and disconnect passed.")

    def check_contributor_access(self, browser, base, callback, operator, auth, parent, child, unrelated):
        team_write = {"X-CuePorch-Team": "1"}
        session_header = {"Authorization": "Bearer team-session"}
        slack_write = session_header | {"X-CuePorch-Slack": "1"}
        folders_url = base + "/api/team/slack-folders"

        def join(context, role):
            invited = operator.post(base + "/api/team/invitations", headers=auth | team_write,
                                    data={"email": role + "@example.org", "role": role})
            self.assertEqual(201, invited.status, invited.text())
            joined = context.request.post(base + "/api/team/join", headers=team_write, data={
                "invitation": urlsplit(invited.json()["path"]).fragment,
                "name": role, "password": "CuePorch team rehearsal password!",
            })
            self.assertEqual(201, joined.status, joined.text())
            return joined.json()["id"]

        def grant(account, folder, permission):
            path = f"{base}/api/team/members/{account}/folders/{folder}"
            if permission:
                changed = operator.put(path, headers=auth | team_write, data={"permission": permission})
            else:
                changed = operator.delete(path, headers=auth | team_write, data={})
            self.assertEqual(204, changed.status, changed.text())

        def settings(folder):
            return f"{base}/api/library/folders/{folder}/slack"

        def start(context, folder, revision=None):
            response = context.request.post(settings(folder) + "/connect", headers=slack_write,
                                            data={"revision": revision, "topics": ["upload"]})
            self.assertTrue(response.ok, response.text())
            return parse_qs(urlsplit(response.json()["authorization_url"]).query)["state"][0]

        with (
            browser.new_context(ignore_https_errors=True) as editor,
            browser.new_context(ignore_https_errors=True) as viewer,
            browser.new_context(ignore_https_errors=True) as manager,
            browser.new_context(ignore_https_errors=True) as group_editor,
        ):
            editor_id = join(editor, "contributor")
            viewer_id = join(viewer, "viewer")
            join(manager, "admin")
            group_editor_id = join(group_editor, "contributor_plus")
            grant(editor_id, parent, "edit")
            grant(editor_id, unrelated, "view")
            grant(viewer_id, parent, "comment")
            group = operator.post(base + "/api/team/groups", headers=auth | team_write, data={
                "name": "Other editors", "members": [group_editor_id],
                "folders": [unrelated], "edit_folders": [unrelated],
            })
            self.assertEqual(201, group.status, group.text())

            choices = editor.request.get(folders_url, headers=session_header)
            self.assertEqual(200, choices.status, choices.text())
            self.assertEqual({parent, child}, {folder["id"] for folder in choices.json()["folders"]})
            self.assertEqual(
                [unrelated], [folder["id"] for folder in
                              group_editor.request.get(folders_url, headers=session_header).json()["folders"]],
            )
            self.assertEqual(403, editor.request.get(settings(unrelated), headers=session_header).status)
            self.assertEqual(403, editor.request.get(settings(parent)).status)
            self.assertEqual(403, viewer.request.get(folders_url, headers=session_header).status)
            self.assertEqual(403, viewer.request.get(settings(parent), headers=session_header).status)
            self.assertEqual(403, group_editor.request.delete(settings(parent),
                             headers=slack_write, data={"revision": None}).status)
            self.assertTrue(manager.request.get(settings(unrelated), headers=session_header).ok)

            page = editor.new_page()
            page.goto(base + "/team")
            page.get_by_label("Folder", exact=True).select_option(value=child)
            page.get_by_role("button", name="Slack notifications").click()
            dialog = page.get_by_role("dialog", name="Slack notifications for Festival edits / Rough cuts")
            expect(dialog).to_be_visible()
            expect(dialog.get_by_role("button", name="Choose channel in Slack")).to_be_visible()
            dialog.get_by_role("button", name="Choose channel in Slack").click()
            expect(dialog.get_by_role("status")).to_have_text("Slack channel connected.", timeout=15000)
            expect(dialog.get_by_text("Connected channel #festival.", exact=False)).to_be_visible()
            self.assertEqual("/team", urlsplit(page.url).path)
            self.assertFalse(urlsplit(page.url).query)
            before = editor.request.get(settings(child), headers=session_header).json()
            self.assertEqual("#festival", before["channel"])

            admin_state = start(manager, unrelated)
            editor_state = start(editor, child, before["revision"])
            grant(editor_id, parent, None)
            denied = editor.request.get(callback, params={"state": editor_state, "code": "fixture-code"})
            self.assertEqual(403, denied.status, denied.text())
            self.assertEqual(403, editor.request.get(settings(child), headers=session_header).status)
            self.assertEqual(before["revision"], operator.get(settings(child), headers=auth).json()["revision"])
            success = manager.request.get(callback, params={"state": admin_state, "code": "fixture-code"},
                                          max_redirects=0)
            self.assertEqual(303, success.status, success.text())
            self.assertEqual("#festival", manager.request.get(settings(unrelated), headers=session_header).json()["channel"])
            page.reload()
            expect(page.get_by_label("Folder", exact=True)).not_to_be_visible()



if __name__ == "__main__":
    unittest.main()
