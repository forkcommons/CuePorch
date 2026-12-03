"""Verify the Vimeo folder transfer through the operator and Library screens."""

import csv
import io
import json
import secrets
import sqlite3
import time
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urljoin
from urllib.request import urlopen

from flask import Flask, render_template_string
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from cueporch import checksum, work_id
from demo_source import build_server
from institution import create_app
from installed_audio_tracks import make_media
from installed_vimeo_events import check_vimeo_event_reconstruction
from test_drive_import import QuietHandler, service_worker
from test_private_live_event import hear_frequency
from vimeo_transfer import (SourceFailure, event_schedule_draft, folder_inventory,
                            group_inventory, live_event_archive_inventory,
                            resolve_archive_recordings)


class VimeoFolderInventory(unittest.TestCase):
    def test_event_options_are_strict(self):
        event = {
            "uri": "/live_events/37", "recordings": [],
            "schedule": {"start_time": "2030-01-07T10:00:00Z",
                         "end_time": "2030-01-07T10:30:00Z", "time_zone": "UTC"},
            "chat_enabled": "false", "dvr": True, "auto_cc_enabled": True,
            "auto_cc_language": {}, "has_forced_lead_capture_form": "true",
        }

        class Source:
            def pages(self, path, *, fields):
                return [event]

        inventory, _ = live_event_archive_inventory("station", Source(), "/users/10", set())
        item, = inventory
        self.assertNotIn("chat_enabled", item)
        self.assertNotIn("captions", item)
        self.assertIs(True, item["dvr_enabled"])
        self.assertEqual(["Vimeo automatic captions use an unsupported or missing language. "
                          "Set the caption language in Live Events."], item["issues"])

        event.update(chat_enabled=False, auto_cc_enabled=False)
        inventory, _ = live_event_archive_inventory("station", Source(), "/users/10", set())
        self.assertEqual(dict(enabled=False), inventory[0]["captions"])
        self.assertIs(False, inventory[0]["chat_enabled"])

    def test_group_inventory_scopes_membership_and_marks_partial_results(self):
        account = "/users/10"
        groups = [
            dict(uri="/groups/601", name=" Local Filmmakers ", privacy="public",
                 description="Public community group",
                 metadata={"connections": {"users": {"total": 12}, "videos": {"total": 3}}}),
            dict(uri="/groups/602", name="Archive Circle", privacy={"view": "members"},
                 metadata={"connections": {"users": {"total": 4}, "videos": {"total": 2}}}),
        ]
        members = {
            "/groups/601/videos": [{"uri": "/videos/72"}, {"uri": "/videos/71"},
                                     {"uri": "/videos/999"}],
            "/groups/602/videos": None,
        }
        calls = []

        class Source:
            def pages(self, path, *, fields=None, params=None):
                calls.append((path, params))
                if path == account + "/groups":
                    if params != {"filter": "moderated"}:
                        raise AssertionError(params)
                    return groups
                if members[path] is None:
                    raise SourceFailure(403)
                return members[path]
        inventory, issue = group_inventory("station", Source(), account, {"71", "72"})
        self.assertIsNone(issue)
        self.assertEqual([account + "/groups", "/groups/601/videos", "/groups/602/videos"],
                         [path for path, _ in calls])
        first, second = inventory
        self.assertEqual(("601", "/groups/601", "Local Filmmakers", "public"),
                         (first["source_id"], first["uri"], first["title"], first["source_visibility"]))
        self.assertEqual(work_id("station", "vimeo-group", "/groups/601"), first["id"])
        self.assertEqual(([work_id("station", "vimeo", "72"), work_id("station", "vimeo", "71")], ["999"]),
                         (first["members"], first["missing"]))
        self.assertEqual((12, 3, True), (first["source_member_count"], first["source_video_count"],
                                         first["membership_complete"]))
        self.assertEqual(("members", {"view": "members"}),
                         (second["source_visibility"], second["source_privacy"]))
        self.assertEqual(([], 2, False), (second["members"], second["source_video_count"],
                                          second["membership_complete"]))
        self.assertIn("HTTP 403", second["issues"][0])

        class Denied:
            def pages(self, path, *, fields=None, params=None):
                raise SourceFailure(403)
        self.assertEqual(([], "Group inventory returned HTTP 403. Check the account's group access."),
                         group_inventory("station", Denied(), account, set()))

        groups[:] = [dict(uri="/groups/601", name="One"), dict(uri="/groups/601", name="Two")]
        members["/groups/601/videos"] = []
        with self.assertRaisesRegex(ValueError, "Duplicate group identity"):
            group_inventory("station", Source(), account, set())

        groups[:] = [dict(uri="/users/10/groups/601", name="Wrong scope")]
        with self.assertRaisesRegex(ValueError, "Invalid group identity"):
            group_inventory("station", Source(), account, set())

    def test_group_inventory_reports_a_short_listing_as_incomplete(self):
        group = dict(uri="/groups/601", name="Local Filmmakers",
                     metadata={"connections": {"users": {"total": 12}, "videos": {"total": 3}}})

        class Source:
            def pages(self, path, *, fields=None, params=None):
                return [group] if path.endswith("/groups") else [{"uri": "/videos/71"}]
        inventory, _ = group_inventory("station", Source(), "/users/10", {"71"})
        item, = inventory
        self.assertFalse(item["membership_complete"])
        self.assertEqual(["71"], item["source_members"])
        self.assertIn("reported 3 group videos but the listing returned 1", item["issues"][0])

    def test_archive_only_owner_check(self):
        from io import BytesIO

        account = "/users/10"
        opened = []

        class SourceDouble:
            base = "https://api.vimeo.com"

            def open(self, url, authenticated):
                opened.append((url, authenticated))
                vid = url.rsplit("/", 1)[-1]
                if vid == "999":
                    raise SourceFailure(403)
                owner = "/users/11" if vid == "997" else account
                uri = "/videos/995" if vid == "996" else "/videos/" + vid
                return BytesIO(json.dumps(dict(uri=uri, user=dict(uri=owner))).encode())

        recordings = [dict(source_id=vid, work=None) for vid in ("998", "997", "996", "999", "71")]
        repeated = [dict(source_id=vid, work=None) for vid in ("998", "999")]
        events = [dict(recordings=recordings), dict(recordings=repeated)]
        videos, ids = [], {"71"}
        resolve_archive_recordings("station", SourceDouble(), account, events, videos, ids)
        self.assertEqual([dict(uri="/videos/998", user=dict(uri=account))], videos)
        self.assertEqual({"71", "998"}, ids)
        self.assertEqual(work_id("station", "vimeo", "998"), recordings[0]["work"])
        self.assertEqual(recordings[0], repeated[0])
        self.assertEqual(recordings[3], repeated[1])
        for rejected in recordings[1:4]:
            self.assertIsNone(rejected["work"])
            self.assertIn("issue", rejected)
        self.assertEqual([(f"https://api.vimeo.com/videos/{vid}", True)
                          for vid in ("998", "997", "996", "999")], opened)

    def test_event_schedule_draft(self):
        source = dict(start_time="2030-01-07T17:00:00Z", end_time="2030-01-07T18:00:00Z", time_zone="America/Denver")
        result = event_schedule_draft(source)
        self.assertEqual(("2030-01-07T10:00", "2030-01-07T11:00", "none"),
                         (result["start"], result["end"], result["repeat"]))
        for rrule in ("FREQ=WEEKLY;BYDAY=TU", "FREQ=YEARLY;BYDAY=TU", "FREQ=YEARLY;BYMONTH=2",
                      "FREQ=YEARLY;BYMONTHDAY=8", "FREQ=YEARLY;INTERVAL=5"):
            with self.assertRaises(ValueError):
                event_schedule_draft(dict(source, rrule=rrule))
        for rrule in ("FREQ=YEARLY", "FREQ=YEARLY;INTERVAL=2;COUNT=2",
                      "FREQ=YEARLY;BYMONTH=1;BYMONTHDAY=7"):
            yearly = event_schedule_draft(dict(source, rrule=rrule))
            self.assertEqual(("months", 12 if "INTERVAL" not in rrule else 24),
                             (yearly["repeat"], yearly["interval"]))
            self.assertEqual(2 if "COUNT" in rrule else None, yearly["count"])
        with self.assertRaises(ValueError):
            event_schedule_draft(dict(source, start_time="2030-11-03T01:30:00-07:00",
                                      end_time="2030-11-03T03:00:00-07:00"))

        transition = dict(start_time="2030-03-09T10:00:00-07:00", end_time="2030-03-09T11:00:00-07:00",
                          time_zone="America/Denver")
        for cutoff, last_date in (("20300311T155959Z", "2030-03-10"), ("20300311T160000Z", "2030-03-11")):
            result = event_schedule_draft(dict(transition, rrule=f"FREQ=DAILY;UNTIL={cutoff}"))
            self.assertEqual(last_date, result["until"])
        for malformed in ("FREQ=DAILY;COUNT=3;UNTIL=20300311T160000Z", "FREQ=DAILY;UNTIL=20300311T160000"):
            with self.assertRaises(ValueError):
                event_schedule_draft(dict(transition, rrule=malformed))

    def test_denied_folder_list_uses_complete_video_ancestry(self):
        class Denied:
            def pages(self, path):
                if path != "/users/10/projects":
                    raise AssertionError(path)
                raise SourceFailure(403)

        project = {
            "name": "Projections",
            "uri": "/users/10/projects/103",
            "metadata": {"connections": {
                "parent_folder": {"uri": "/users/10/projects/103/parent"},
                "ancestor_path": [
                    {"name": "Screenings", "uri": "/users/10/projects/102"},
                    {"name": "Archive", "uri": "/users/10/projects/100"},
                ],
            }},
        }
        videos = [
            {"uri": "/videos/71", "parent_folder": project},
            {"uri": "/videos/72", "parent_folder": {"name": "Loose", "uri": "/me/projects/999"}},
            {"uri": "/videos/73", "parent_folder": {"name": "Other", "uri": "/users/99/projects/5"}},
            {"uri": "/videos/74", "parent_folder": None},
        ]
        folders, by_video, issue = folder_inventory("station", Denied(), "/users/10", {}, videos)
        self.assertEqual(["Archive", "Archive / Screenings", "Archive / Screenings / Projections"],
                         [row["path"] for row in folders])
        self.assertEqual({"/videos/71": folders[-1], "/videos/72": None, "/videos/73": None}, by_video)
        self.assertIn("HTTP 403", issue)
        self.assertIn("could not be resolved", issue)


class VimeoFolderMigration(unittest.TestCase):
    def setUp(self):
        temp = Path(self.enterContext(TemporaryDirectory()))
        home = temp / "collection"
        self.collection = home
        (home / "objects").mkdir(parents=True)
        (home / "manifest.json").write_text(
            json.dumps(dict(institution="station", schema=1, works=[])), encoding="utf-8",
        )
        source = self.enterContext(build_server(temp / "vimeo"))
        self.source = source
        source.folder_fixture = True
        self.enterContext(service_worker(source))
        self.operator = secrets.token_urlsafe(32)
        self.auth = {"Authorization": "Bearer " + self.operator}
        self.enterContext(patch.dict("os.environ", {"CUEPORCH_PUBLIC_URL": "", "CUEPORCH_PEERTUBE_ORIGIN": ""}))
        with patch("institution.library_worker.start", return_value=lambda: None):
            app = create_app(home, temp / "workspace.sqlite", self.operator, "station",
                             simulation=f"http://127.0.0.1:{source.server_port}")
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                self.addCleanup(stop)
        server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        self.enterContext(service_worker(server))
        self.base = f"http://127.0.0.1:{server.server_port}"
        self.client = app.test_client()

    def test_team_series_exposes_private_child_to_invited_viewer(self):
        team_headers = {'X-CuePorch-Team': '1'}
        start = (datetime.now(timezone.utc) + timedelta(days=2)).replace(minute=0, second=0, microsecond=0)
        end = start + timedelta(hours=1)
        schedule = dict(timezone="UTC", repeat="none",
                        start=start.strftime("%Y-%m-%dT%H:%M"), end=end.strftime("%Y-%m-%dT%H:%M"))
        response = self.client.post("/api/live-events", headers=self.auth, json=dict(
            title="Private child", slug="private-child", visibility="private",
            type="live", latency="standard", save_replay=False, schedule=schedule))
        self.assertEqual(201, response.status_code, response.get_data(as_text=True))
        child = response.get_json()["id"]

        response = self.client.post("/api/event-series", headers=self.auth, json={})
        self.assertEqual(201, response.status_code, response.get_data(as_text=True))
        created = response.get_json()

        response = self.client.put(
            "/api/event-series/" + str(created["id"]), headers=self.auth,
            json=dict(revision=created["revision"], slug="team-series",
                      settings=dict(title="Team series", visibility="team", events=[child])))
        self.assertEqual(200, response.status_code, response.get_data(as_text=True))

        response = self.client.post(
            "/api/team/invitations", headers={**self.auth, **team_headers},
            json={"email": "viewer@example.com", "role": "viewer"},
        )
        self.assertEqual(response.status_code, 201, response.get_data(as_text=True))
        invitation = response.get_json()["path"].split("#", 1)[1]

        series_url = self.base + "/event-series/team-series"
        with sync_playwright() as playwright, chromium(playwright) as browser:
            anon = browser.new_context()
            self.assertEqual(anon.request.get(series_url).status, 404)

            team = browser.new_context()
            joined = team.request.post(self.base + "/api/team/join", headers=team_headers, data={
                "invitation": invitation, "name": "Viewer", "password": "viewer-password",
            })
            self.assertEqual(joined.status, 201, joined.text())

            series_page = team.new_page()
            self.assertEqual(series_page.goto(series_url).status, 200)
            href = series_page.locator('a:has-text("Private child")').first.get_attribute("href")
            self.assertTrue(href)
            child_url = href if href.startswith("http") else self.base + href
            self.assertEqual(anon.request.get(child_url).status, 404)

            child_page = team.new_page()
            self.assertEqual(child_page.goto(child_url).status, 200)

            logout = team.request.delete(self.base + "/api/team/session", headers=team_headers, data={})
            self.assertEqual(logout.status, 204)
            self.assertEqual(team.request.get(series_url).status, 404)
            self.assertEqual(team.request.get(child_url).status, 404)

    def test_event_series_password_gate(self):
        start = (datetime.now(timezone.utc) + timedelta(days=2)).replace(minute=0, second=0, microsecond=0)
        end = start + timedelta(hours=1)
        schedule = dict(timezone="UTC", repeat="none",
                        start=start.strftime("%Y-%m-%dT%H:%M"), end=end.strftime("%Y-%m-%dT%H:%M"))

        response = self.client.post("/api/live-events", headers=self.auth, json=dict(
            title="Locked program", slug="locked-program", visibility="password",
            type="live", latency="standard", save_replay=False, schedule=schedule,
            view_password="inner-fixture-pass"))
        self.assertEqual(201, response.status_code, response.get_data(as_text=True))
        event_id = response.get_json()["id"]

        response = self.client.post("/api/event-series", headers=self.auth, json={})
        self.assertEqual(201, response.status_code, response.get_data(as_text=True))
        draft = response.get_json()
        draft_id = draft["id"]

        series_payload = dict(
            revision=draft["revision"],
            slug="outer-password-series",
            settings=dict(
                title="Locked series",
                visibility="password",
                events=[event_id],
                localization=dict(
                    base="en",
                    translations={"fr": dict(published=True, title="Série protégée")},
                ),
            ),
            view_password="outer-series-pass",
        )
        response = self.client.put(f"/api/event-series/{draft_id}", headers=self.auth, json=series_payload)
        self.assertEqual(200, response.status_code, response.get_data(as_text=True))
        published = response.get_json()
        self.assertTrue(published.get("has_password"))
        raw = response.get_data(as_text=True)
        self.assertNotIn("outer-series-pass", raw)
        self.assertNotIn("inner-fixture-pass", raw)
        for marker in ("$argon", "$2a$", "$2b$", "$2y$", "scrypt:", "pbkdf2:"):
            self.assertNotIn(marker, raw, marker)

        with sync_playwright() as playwright, chromium(playwright) as browser:
            guest = browser.new_page()
            guest.goto(f"{self.base}/event-series/outer-password-series")
            guest.wait_for_selector('input[name="password"]')
            initial_html = guest.content()
            self.assertIn("Event password", initial_html)
            self.assertIn("Open event series", initial_html)
            self.assertNotIn("Locked program", initial_html)
            self.assertNotIn("Locked series", initial_html)

            guest.fill('input[name="password"]', "wrong-password")
            with guest.expect_navigation() as wrong_nav:
                guest.get_by_role("button", name="Open event series").click()
            self.assertEqual(403, wrong_nav.value.status)
            wrong_html = guest.content()
            self.assertNotIn("Locked program", wrong_html)
            self.assertNotIn("Locked series", wrong_html)

            guest.goto(f"{self.base}/event-series/outer-password-series")
            guest.wait_for_selector('input[name="password"]')
            guest.fill('input[name="password"]', "outer-series-pass")
            with guest.expect_navigation() as ok_nav:
                guest.get_by_role("button", name="Open event series").click()
            self.assertEqual(200, ok_nav.value.status)
            self.assertIn("Locked series", guest.content())

            with guest.expect_navigation():
                guest.get_by_role("link", name="Français", exact=True).click()
            guest.wait_for_selector("h1")
            self.assertIn("Série protégée", guest.locator("h1").inner_text())

            with guest.expect_navigation():
                guest.get_by_role("link", name="English", exact=True).click()
            guest.wait_for_selector("h1")
            self.assertIn("Locked series", guest.locator("h1").inner_text())

            with guest.expect_navigation():
                guest.get_by_role("link", name="Locked program").click()
            guest.wait_for_selector('input[name="password"]')
            child_html = guest.content()
            self.assertIn("Event password", child_html)
            self.assertIn("Unlock event", child_html)
            self.assertNotIn("Locked program", child_html)

            guest.fill('input[name="password"]', "outer-series-pass")
            with guest.expect_navigation() as child_wrong_nav:
                guest.get_by_role("button", name="Unlock event").click()
            self.assertEqual(403, child_wrong_nav.value.status)
            self.assertNotIn("Locked program", guest.content())

            guest.goto(f"{self.base}/event-series/outer-password-series")
            guest.wait_for_selector("h1")
            self.assertTrue(guest.locator("h1").is_visible())
            self.assertIn("Locked series", guest.locator("h1").inner_text())
            with guest.expect_navigation():
                guest.get_by_role("link", name="Locked program").click()
            guest.wait_for_selector('input[name="password"]')
            guest.fill('input[name="password"]', "inner-fixture-pass")
            with guest.expect_navigation() as child_ok_nav:
                guest.get_by_role("button", name="Unlock event").click()
            self.assertEqual(200, child_ok_nav.value.status)

            admin = browser.new_page()
            admin.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.operator)})")
            admin.goto(self.base + '/operator/event-series')
            admin.get_by_role("button", name="Locked series", exact=True).click()
            view_password = admin.locator('#seriesViewPassword')
            assert view_password.is_visible()
            assert view_password.input_value() == ''
            assert view_password.get_attribute('required') is None
            admin.locator('#seriesDescription').fill('rotated series description')
            with admin.expect_response(lambda r: r.request.method == 'PUT') as kept:
                admin.get_by_role("button", name="Save Event Series", exact=True).click()
            kept_response = kept.value
            assert kept_response.status == 200
            assert json.loads(kept_response.text())['has_password'] is True
            admin.wait_for_function("!document.getElementById('seriesEdit').inert")
            admin.locator('#seriesViewPassword').fill('rotated-series-pass')
            with admin.expect_response(lambda r: r.request.method == 'PUT') as kept:
                admin.get_by_role("button", name="Save Event Series", exact=True).click()
            kept_response = kept.value
            admin.wait_for_function("document.getElementById('seriesViewPassword').value === ''")
            assert kept_response.status == 200
            assert json.loads(kept_response.text())['has_password'] is True
            assert 'rotated-series-pass' not in kept_response.text()

            guest.goto(f"{self.base}/event-series/outer-password-series")
            guest.wait_for_selector('input[name="password"]')
            guest.fill('input[name="password"]', "outer-series-pass")
            with guest.expect_navigation() as stale_nav:
                guest.get_by_role("button", name="Open event series").click()
            self.assertEqual(403, stale_nav.value.status)
            self.assertNotIn("Locked series", guest.content())

            guest.goto(f"{self.base}/event-series/outer-password-series")
            guest.wait_for_selector('input[name="password"]')
            guest.fill('input[name="password"]', "rotated-series-pass")
            with guest.expect_navigation() as rotated_nav:
                guest.get_by_role("button", name="Open event series").click()
            self.assertEqual(200, rotated_nav.value.status)
            self.assertIn("Locked series", guest.content())

    def test_event_series_publication_gate(self):
        start = (datetime.now(timezone.utc) + timedelta(days=2)).replace(minute=0, second=0, microsecond=0)
        end = start + timedelta(hours=1)
        schedule = dict(timezone="UTC", repeat="none",
                        start=start.strftime("%Y-%m-%dT%H:%M"), end=end.strftime("%Y-%m-%dT%H:%M"))
        events = {}
        for visibility, title in (("public", "Public program"), ("private", "Private program")):
            response = self.client.post("/api/live-events", headers=self.auth, json=dict(
                title=title, slug=title.lower().replace(" ", "-"), visibility=visibility,
                type="live", latency="standard", save_replay=False, schedule=schedule))
            self.assertEqual(201, response.status_code, response.get_data(as_text=True))
            events[visibility] = response.get_json()["id"]

        with sync_playwright() as playwright, chromium(playwright) as browser:
            admin = browser.new_page()
            admin.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.operator)})")
            admin.goto(f"{self.base}/operator/live-events")
            admin.get_by_role("navigation", name="Production").get_by_role("link", name="Event series", exact=True).click()
            admin.click("#seriesNew")
            admin.fill("#seriesTitle", "Council program")
            admin.fill("#seriesSlug", "council-program")
            for event_id in events.values():
                admin.check(f'input[name=events][value="{event_id}"]')
            admin.click("text=Save Event Series")
            admin.wait_for_selector('#seriesStatus:has-text("Private draft saved.")')
            self.assertEqual(404, self.client.get("/event-series/council-program").status_code)

            admin.click("#seriesPreview")
            admin.wait_for_selector("#seriesPreviewLink", state="visible")
            preview = admin.get_attribute("#seriesPreviewLink", "href")
            preview_response = self.client.get(preview)
            self.assertEqual(200, preview_response.status_code)
            preview_text = preview_response.get_data(as_text=True)
            self.assertIn("Public program", preview_text)
            self.assertIn("Private program", preview_text)
            self.assertEqual(404, self.client.get(preview + "invalid").status_code)

            self.assertEqual(200, self.client.put("/api/policy/publication", headers=self.auth,
                                                   json={"required": True}).status_code)

            admin.select_option("#seriesVisibility", "public")
            admin.click("text=Save Event Series")
            admin.wait_for_selector('#seriesStatus:has-text("Waiting for publication approval.")')
            self.assertEqual(404, self.client.get("/event-series/council-program").status_code)

            actions = self.client.get("/api/actions", headers=self.auth).get_json()
            waiting = [action for action in actions if action["step"] == "publication"]
            self.assertEqual(1, len(waiting))
            action_id = waiting[0]["id"]
            self.assertEqual(204, self.client.post(
                f"/api/actions/{action_id}/decision", headers=self.auth,
                json={"decision": "approve"}).status_code)

            guest = browser.new_page()
            guest.goto(f"{self.base}/event-series/council-program")
            guest.wait_for_selector('a:has-text("View Public program")')
            guest.wait_for_selector('h1:has-text("Council program")')
            expect(guest.get_by_text("Private program", exact=True)).to_have_count(0)

    def test_event_series_upcoming_modes(self):
        now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
        start = now + timedelta(days=2)
        end = start + timedelta(hours=1)
        schedule = dict(
            timezone="UTC",
            repeat="days",
            count=3,
            start=start.strftime("%Y-%m-%dT%H:%M"),
            end=end.strftime("%Y-%m-%dT%H:%M"),
        )
        response = self.client.post(
            "/api/live-events",
            headers=self.auth,
            json=dict(
                title="Daily program",
                slug="daily-program",
                visibility="public",
                type="live",
                latency="standard",
                save_replay=False,
                schedule=schedule,
            ),
        )
        self.assertEqual(201, response.status_code, response.get_data(as_text=True))
        event_id = response.get_json()["id"]

        with sync_playwright() as playwright, chromium(playwright) as browser:
            admin = browser.new_page()
            admin.add_init_script(
                f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.operator)})"
            )
            admin.goto(f"{self.base}/operator/event-series")
            admin.click("#seriesNew")
            admin.fill("#seriesTitle", "Daily program")
            admin.fill("#seriesSlug", "program-schedule")
            admin.check(f'input[name=events][value="{event_id}"]')
            admin.select_option("#seriesVisibility", "public")
            with admin.expect_response(
                lambda r: r.request.method == "PUT"
            ) as response_info:
                admin.get_by_role("button", name="Save Event Series").click()
            self.assertEqual(200, response_info.value.status)
            admin.wait_for_function(
                "!document.querySelector('#seriesTitle').closest('form').inert"
            )

            viewer = browser.new_page()
            viewer.goto(f"{self.base}/event-series/program-schedule")
            section = viewer.locator('section[aria-labelledby="upcoming-heading"]')
            initial_links = section.get_by_role("link", name="View Daily program")
            expect(initial_links).to_have_count(3)
            time = section.locator('time').first
            expect(time).to_have_attribute('datetime', start.isoformat(timespec='milliseconds').replace('+00:00', 'Z'))
            for i in range(3):
                href = initial_links.nth(i).get_attribute("href") or ""
                self.assertIn("occurrence=", href)
                self.assertNotIn("mode", href)

            admin.select_option("#seriesUpcomingMode", "next")
            with admin.expect_response(
                lambda r: r.request.method == "PUT"
            ) as response_info:
                admin.get_by_role("button", name="Save Event Series").click()
            self.assertEqual(200, response_info.value.status)
            admin.wait_for_function(
                "!document.querySelector('#seriesUpcomingMode').closest('form').inert"
            )

            viewer.reload()
            section = viewer.locator('section[aria-labelledby="upcoming-heading"]')
            next_links = section.get_by_role("link", name="View Daily program")
            expect(next_links).to_have_count(1)
            href = next_links.first.get_attribute("href") or ""
            self.assertIn("occurrence=", href)
            self.assertNotIn("mode", href)

            admin.select_option("#seriesUpcomingMode", "grouped")
            with admin.expect_response(
                lambda r: r.request.method == "PUT"
            ) as response_info:
                admin.get_by_role("button", name="Save Event Series").click()
            self.assertEqual(200, response_info.value.status)
            admin.wait_for_function(
                "!document.querySelector('#seriesUpcomingMode').closest('form').inert"
            )

            viewer.reload()
            section = viewer.locator('section[aria-labelledby="upcoming-heading"]')
            grouped_links = section.get_by_role("link", name="View Daily program")
            expect(grouped_links).to_have_count(3)
            for i in range(3):
                href = grouped_links.nth(i).get_attribute("href") or ""
                self.assertIn("occurrence=", href)
                self.assertNotIn("mode", href)
            expect(section.locator('h3:has-text("Daily program")')).to_have_count(1)

    def test_event_series_released_replay(self):
        start = (datetime.now(timezone.utc) - timedelta(days=1)).replace(second=0, microsecond=0)
        opens = int(start.timestamp())
        end = start + timedelta(minutes=30)
        first_day, last_day = start.date().isoformat(), (start + timedelta(days=2)).date().isoformat()
        council = work_id("station", "vimeo", "71")

        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.operator)})")
            page.goto(self.base + "/operator/migration")
            page.locator("#inventory").click()
            expect(page.locator("#status")).to_have_text("inventoried", timeout=15000)
            page.locator("#transfer").click()
            expect(page.locator("#status")).to_have_text("transferred", timeout=15000)

            pub = self.client.post("/api/migration/public-catalog", headers=self.auth, json=dict(works=[council]))
            self.assertEqual(200, pub.status_code, pub.get_data(as_text=True))

            created = self.client.post(f"/api/live-events?from={first_day}&to={last_day}",
                headers=self.auth, json=dict(
                    title="Migrated replay", slug="migrated-replay", visibility="public",
                    type="live", latency="standard", save_replay=True,
                    schedule=dict(timezone="UTC", repeat="none",
                        start=start.strftime("%Y-%m-%dT%H:%M"),
                        end=end.strftime("%Y-%m-%dT%H:%M"))))
            self.assertEqual(201, created.status_code, created.get_data(as_text=True))
            event = created.get_json()
            replay_path = f"/api/live-events/{event['id']}/{opens}/imported-replay"
            choices = self.client.get(replay_path, headers=self.auth).get_json()["choices"]
            chosen = next(item for item in choices if item["work"] == council)
            attached = self.client.put(replay_path, headers=self.auth,
                                       json={"work": chosen["work"], "digest": chosen["digest"]})
            self.assertEqual(200, attached.status_code, attached.get_data(as_text=True))

            created_series = self.client.post("/api/event-series", headers=self.auth, json={})
            self.assertEqual(201, created_series.status_code, created_series.get_data(as_text=True))
            series = created_series.get_json()
            updated_series = self.client.put(f"/api/event-series/{series['id']}", headers=self.auth,
                json=dict(revision=series["revision"], slug="test-series",
                    settings=series["settings"] | dict(title="Test series", visibility="public", events=[event["id"]])))
            self.assertEqual(200, updated_series.status_code, updated_series.get_data(as_text=True))
            self.assertEqual("eligible", updated_series.get_json()["publication"])

            index = self.client.get("/event-series/test-series")
            self.assertEqual(200, index.status_code)
            self.assertNotIn(b"/event-media/", index.data)

            viewer = browser.new_page()
            viewer.goto(self.base + "/event-series/test-series")
            viewer.get_by_role("link", name="Watch Migrated replay").click()
            expect(viewer).to_have_url(self.base + f"/events/migrated-replay?occurrence={opens}")
            video = viewer.locator("#eventPlayer video")
            expect(video).to_be_visible()
            video.evaluate("async video => { video.muted = true; await video.play(); }")
            viewer.wait_for_function(
                "v => v.videoWidth === 320 && v.currentTime > 0.15", arg=video.element_handle(),
            )

            page.goto(self.base + "/operator/event-series")
            page.get_by_role("button", name="Test series", exact=True).click()
            hide_recording = page.get_by_role("checkbox", name="Hide recording: Migrated replay")
            expect(hide_recording).to_be_visible()
            expect(hide_recording).not_to_be_checked()
            hide_recording.check()
            with page.expect_response(
                lambda response: response.request.method == "PUT"
                and response.url.endswith(f"/api/event-series/{series['id']}")
            ) as response_info:
                page.get_by_role("button", name="Save Event Series").click()
            assert response_info.value.status == 200

            page.goto(self.base + "/event-series/test-series")
            expect(page.get_by_role("link", name="Watch Migrated replay")).to_have_count(0)

            viewer.goto(self.base + f"/events/migrated-replay?occurrence={opens}")
            video = viewer.locator("#eventPlayer video")
            expect(video).to_be_visible()
            video.evaluate("async video => { video.muted = true; await video.play(); }")
            viewer.wait_for_function(
                "v => v.videoWidth === 320 && v.currentTime > 0.15", arg=video.element_handle(),
            )

            page.goto(self.base + "/operator/event-series")
            page.get_by_role("button", name="Test series", exact=True).click()
            hide_recording = page.get_by_role("checkbox", name="Hide recording: Migrated replay")
            expect(hide_recording).to_be_checked()
            hide_recording.uncheck()
            with page.expect_response(
                lambda response: response.request.method == "PUT"
                and response.url.endswith(f"/api/event-series/{series['id']}")
            ) as response_info:
                page.get_by_role("button", name="Save Event Series").click()
            assert response_info.value.status == 200

            page.goto(self.base + "/event-series/test-series")
            expect(page.get_by_role("link", name="Watch Migrated replay")).to_have_count(1)

            withdrawn = self.client.delete(f"/api/live-events/{event['id']}/{opens}/delivery", headers=self.auth)
            self.assertEqual(204, withdrawn.status_code, withdrawn.get_data(as_text=True))

            viewer.goto(self.base + "/event-series/test-series")
            expect(viewer.get_by_role("link", name="Watch Migrated replay")).to_have_count(0)

    def test_bilingual_event_series_translation_preview_and_publish(self):
        create_resp = self.client.post("/api/event-series", json={}, headers=self.auth)
        self.assertEqual(create_resp.status_code, 201)
        entry = create_resp.get_json()

        update_resp = self.client.put(
            f"/api/event-series/{entry['id']}",
            json={
                "revision": entry.get("revision"),
                "slug": "bilingual-series",
                "settings": {
                    "title": "Festival program",
                    "description": "Original description",
                    "visibility": "public",
                },
            },
            headers=self.auth,
        )
        self.assertEqual(update_resp.status_code, 200)

        def is_series_put(response):
            return (
                response.request.method == "PUT"
                and f"/api/event-series/{entry['id']}" in response.url
            )

        with sync_playwright() as playwright, chromium(playwright) as browser:
            operator_context = browser.new_context()
            guest_context = browser.new_context()
            operator_context.add_init_script(
                script=f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.operator)})"
            )

            operator_page = operator_context.new_page()
            guest_page = guest_context.new_page()

            operator_page.goto(self.base + "/operator/event-series")
            operator_page.get_by_role("button", name="Festival program", exact=True).click()
            operator_page.locator("#seriesTranslationLanguage").select_option("fr")
            operator_page.locator("#translatedTitle").fill("Programme du festival")

            with operator_page.expect_response(is_series_put) as first_save_info:
                operator_page.get_by_role("button", name="Save Event Series", exact=True).click()
            self.assertEqual(first_save_info.value.status, 200)
            operator_page.wait_for_function("!document.getElementById('seriesEdit').inert")

            preview_resp = self.client.post(
                f"/api/event-series/{entry['id']}/preview",
                headers=self.auth,
            )
            self.assertEqual(preview_resp.status_code, 200)
            preview = preview_resp.get_json()["preview"]

            guest_page.goto(self.base + preview + "&lang=fr")
            expect(
                guest_page.get_by_role(
                    "heading", level=1, name="Programme du festival", exact=True
                )
            ).to_be_visible()

            guest_page.goto(self.base + "/event-series/bilingual-series?lang=fr")
            expect(
                guest_page.get_by_role(
                    "heading", level=1, name="Festival program", exact=True
                )
            ).to_be_visible()
            expect(
                guest_page.get_by_role(
                    "heading", level=1, name="Programme du festival", exact=True
                )
            ).not_to_be_visible()

            operator_page.locator("#seriesTranslationLanguage").select_option("fr")
            operator_page.locator("#translationPublished").check()
            with operator_page.expect_response(
                lambda response: is_series_put(response) and response.status == 200
            ) as publish_save_info:
                operator_page.get_by_role("button", name="Save Event Series", exact=True).click()
            self.assertEqual(publish_save_info.value.status, 200)

            guest_page.goto(self.base + "/event-series/bilingual-series")
            francais_link = guest_page.get_by_role("link", name="Français", exact=True)
            expect(francais_link).to_be_visible()
            with guest_page.expect_navigation() as french_navigation:
                francais_link.click()
            french_response = french_navigation.value
            self.assertEqual(french_response.headers.get("content-language"), "fr")

            expect(
                guest_page.get_by_role(
                    "heading", level=1, name="Programme du festival", exact=True
                )
            ).to_be_visible()
            expect(guest_page.get_by_text("Original description", exact=True)).to_be_visible()
            expect(guest_page.locator("html")).to_have_attribute("lang", "fr")
            negotiated = self.client.get(
                '/event-series/bilingual-series',
                headers={'Accept-Language': 'fr-CA, en;q=0.8'},
            )
            self.assertEqual('fr', negotiated.headers.get('Content-Language'))
            self.assertIn('Programme du festival', negotiated.get_data(as_text=True))

    def test_operator_event_series_sort_filter_grid_copy_link(self):
        for slug, title in (("gallery-night", "Gallery night"), ("community-brief", "Community brief")):
            post_data = dict(slug=slug, settings=dict(title=title, visibility='public'))
            response = self.client.post('/api/event-series', headers=self.auth, json=post_data)
            self.assertEqual(response.status_code, 201)
            entry = response.get_json()
            response = self.client.put(f"/api/event-series/{entry['id']}", headers=self.auth, json=dict(revision=entry['revision'], slug=slug, settings=dict(title=title, visibility='public')))
            self.assertEqual(response.status_code, 200)

        viewer_url = self.base+'/event-series/gallery-night'
        with sync_playwright() as playwright, chromium(playwright) as browser:
            context = browser.new_context(permissions=["clipboard-read", "clipboard-write"])
            context.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.operator)});")
            page = context.new_page()
            try:
                page.goto(self.base + '/operator/event-series')
                expect(page.locator("#seriesWorkspace")).to_be_visible()
                series_buttons = page.locator("#seriesList button")
                expect(series_buttons).to_have_count(2)

                page.select_option("#seriesSort", "title")
                titles = page.locator("#seriesList button").evaluate_all("els => els.map(el => el.textContent.trim())")
                self.assertEqual(titles, ["Community brief", "Gallery night"])

                page.fill("#seriesSearch", "GALLERY-NIGHT")
                expect(page.locator("#seriesList button")).to_have_count(1)
                expect(page.locator("#seriesList button")).to_contain_text("Gallery night")

                page.select_option("#seriesView", "grid")
                expect(page.locator("#seriesList")).to_have_css("display", "grid")
                self.assertEqual(page.locator("#seriesView").input_value(), "grid")

                page.get_by_role("button", name="Gallery night").click()
                page.get_by_role("button", name="Copy link", exact=True).click()
                expect(page.locator("#seriesStatus")).to_have_text("Link copied.")
                copied = page.evaluate("() => navigator.clipboard.readText()")
                self.assertEqual(copied, viewer_url)

                page.fill("#seriesSearch", "does-not-exist")
                expect(page.locator("#seriesList button")).to_have_count(0)
                expect(page.locator("#seriesEmpty")).to_be_visible()

                page.fill("#seriesSearch", "")
                page.select_option("#seriesView", "list")
                expect(page.locator("#seriesList button")).to_have_count(2)
                self.assertEqual(page.locator("#seriesView").input_value(), "list")
            finally:
                context.close()

    def test_event_series_builder_publication_flow(self):
        import base64
        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            page.add_init_script(
                f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.operator)})")
            page.goto(f"{self.base}/operator/event-series")
            page.click("#seriesNew")
            page.fill("#seriesTitle", "Synthetic series")
            page.fill("#seriesSlug", "synthetic-series")
            page.check("#es-block-faq")
            page.click("text=Add FAQ")
            page.get_by_label("Question").fill("What is this?")
            page.get_by_label("Answer").fill("A synthetic series.")
            for _ in range(3):
                page.get_by_role("button", name="Move FAQ up").click()
            page.check("#es-block-navigation")
            page.check("#es-block-agenda")
            page.get_by_role("button", name="Add navigation link").click()
            page.get_by_label("Link label").fill("Program information")
            page.get_by_label("Link URL").fill("https://example.org/program")
            page.check('input[name="seriesDark"]')
            png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aPw4AAAAASUVORK5CYII=")
            fixture = dict(name="fixture.png", mimeType="image/png", buffer=png)
            page.locator('input[data-series-image="logo"]').set_input_files(fixture)
            page.locator('input[data-series-image="hero_image"]').set_input_files(fixture)
            page.wait_for_selector("#seriesEdit:not([inert])")
            with page.expect_response(lambda resp: "/api/event-series/" in resp.url and resp.request.method == "PUT") as info:
                page.click("text=Save Event Series")
            resp = info.value
            self.assertEqual(200, resp.status)
            saved = resp.json()["settings"]["presentation"]
            self.assertTrue(saved["logo"] and saved["hero_image"])
            page.wait_for_selector("#seriesPreview", state="visible")
            page.wait_for_selector("#seriesEdit:not([inert])")
            page.click("#seriesPreview")
            page.wait_for_selector("#seriesPreviewLink", state="visible")
            href = page.get_attribute("#seriesPreviewLink", "href")
            mobile = browser.new_context(viewport={"width": 390, "height": 844})
            preview = mobile.new_page()
            preview.goto(self.base + href)
            expect(preview.locator("body")).to_have_attribute("data-theme", "dark")
            heads = preview.eval_on_selector_all("main h1, main h2", "els => els.slice(0, 2).map(e => e.tagName)")
            self.assertEqual(["H2", "H1"], heads)
            preview.locator("summary", has_text="What is this?").click()
            expect(preview.get_by_text("A synthetic series.")).to_be_visible()
            expect(preview.get_by_role("heading", name="Agenda")).to_be_visible()
            expect(preview.get_by_role("link", name="Program information")).to_have_attribute(
                "href", "https://example.org/program",
            )
            expect(preview.locator("img.event-series-logo")).to_have_js_property("naturalWidth", 1)
            expect(preview.locator("img.event-series-hero")).to_have_js_property("naturalWidth", 1)
            self.assertEqual(404, self.client.get("/event-series/synthetic-series").status_code)
            page.fill("#seriesDescription", "Updated synthetic series.")
            page.wait_for_selector("#seriesEdit:not([inert])")
            with page.expect_response(lambda resp: "/api/event-series/" in resp.url and resp.request.method == "PUT") as info:
                page.click("text=Save Event Series")
            resp = info.value
            self.assertEqual(200, resp.status)
            saved2 = resp.json()["settings"]["presentation"]
            self.assertTrue(saved2["logo"] and saved2["hero_image"])
            self.assertEqual((saved["logo"], saved["hero_image"]), (saved2["logo"], saved2["hero_image"]))
            page.wait_for_selector("#seriesPreview", state="visible")
            page.wait_for_selector("#seriesEdit:not([inert])")
            page.click("#seriesPreview")
            page.wait_for_selector("#seriesPreviewLink", state="visible")
            preview.goto(self.base + page.get_attribute("#seriesPreviewLink", "href"))
            expect(preview.locator("img.event-series-logo")).to_have_js_property("naturalWidth", 1)
            expect(preview.locator("img.event-series-hero")).to_have_js_property("naturalWidth", 1)
            self.assertEqual(404, self.client.get("/event-series/synthetic-series").status_code)
            mobile.close()

    def test_event_series_collection_move_flow(self):
        parent = self.client.post(
            "/api/library/folders",
            headers=self.auth,
            json=dict(name="Smoke parent collection", color="#3266aa", parent=None),
        )
        self.assertEqual(201, parent.status_code)
        parent_id = parent.get_json()["id"]

        nested = self.client.post(
            "/api/library/folders",
            headers=self.auth,
            json=dict(name="Smoke nested collection", color="#3266aa", parent=parent_id),
        )
        self.assertEqual(201, nested.status_code)
        nested_id = nested.get_json()["id"]

        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            page.add_init_script(
                f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.operator)})")
            page.goto(f"{self.base}/operator/library")
            page.get_by_role("button", name="Load library").click()
            page.get_by_role("link", name="Event series", exact=True).click()
            page.select_option("#seriesCollectionFilter", str(nested_id))
            page.click("#seriesNew")
            page.fill("#seriesTitle", "Synthetic collection series")
            page.fill("#seriesSlug", "synthetic-collection-series")
            page.select_option("#seriesVisibility", "public")
            page.wait_for_selector("#seriesEdit:not([inert])")
            with page.expect_response(
                lambda resp: "/api/event-series/" in resp.url and resp.request.method == "PUT"
            ) as info:
                page.click("text=Save Event Series")
            self.assertEqual(200, info.value.status)
            series = info.value.json()
            assert series["collection"] == nested_id
            assert series["publication"] == "eligible"
            resp = self.client.get(series["watch"])
            assert resp.status_code == 200

            page.select_option("#seriesCollectionDestination", parent_id)
            page.get_by_role("button", name="Move series").click()
            expect(page.locator("#seriesStatus")).to_have_text("Series moved.")

            item = page.locator("#seriesList").get_by_role("button", name="Synthetic collection series", exact=True)
            expect(item).to_have_count(0)
            page.select_option("#seriesCollectionFilter", parent_id)
            expect(item).to_be_visible()

            after = self.client.get(f"/api/event-series/{series['id']}", headers=self.auth).get_json()
            assert after["revision"] == series["revision"]
            assert after["publication"] == series["publication"]
            assert after["watch"] == series["watch"]
            assert after["collection"] == parent_id
            assert self.client.get(after["watch"]).status_code == 200

            unauth = self.client.put(
                f"/api/event-series/{series['id']}/collection",
                json={"folder": parent_id},
            )
            assert unauth.status_code == 403

            missing = self.client.put(
                f"/api/event-series/{series['id']}/collection",
                json={"folder": f"{parent_id}-missing"},
                headers=self.auth,
            )
            assert missing.status_code == 404

    def test_timed_video_registration(self):
        uid = work_id("station", "vimeo", "71")
        endpoint = f"/api/library/work/{uid}/registration"
        watch = f"/watch/work/{uid}"
        email = "viewer@example.test"

        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.operator)})")
            page.goto(f"{self.base}/operator/migration")
            page.locator("#inventory").click()
            expect(page.locator("#status")).to_have_text("inventoried", timeout=15000)
            page.locator("#transfer").click()
            expect(page.locator("#status")).to_have_text("transferred", timeout=30000)
            published = self.client.post("/api/migration/public-catalog", headers=self.auth, json=dict(works=[uid]))
            self.assertEqual(200, published.status_code)

            page.goto(f"{self.base}/operator/videos/{uid}/interactivity")
            editor = page.locator("#registrationEditor")
            editor.locator('input[name="enabled"]').check()
            timing = editor.locator('select[name="timing"]')
            timing.select_option("during")
            editor.locator('input[name="time_seconds"]').fill("1")
            editor.get_by_role("button", name="Save registration").click()
            expect(editor.locator("#registrationStatus")).to_have_text("Registration saved.")

            viewer = browser.new_page()
            viewer.goto(self.base + watch)
            video = viewer.locator("video")
            prompt = viewer.locator('[data-timed-registration="during"]')
            expect(prompt).to_be_hidden()
            expect(video).to_be_visible()
            video.evaluate("async video => { video.muted = true; await video.play(); }")
            expect(prompt).to_be_visible()
            self.assertTrue(video.evaluate("video => video.paused && video.videoWidth > 0 && video.currentTime >= 1"))
            prompt.locator('input[name="email"]').fill(email)
            prompt.locator('button[type="submit"]:not([formnovalidate])').click()
            expect(prompt).to_have_count(0)
            media_path = video.get_attribute("src").split("#", 1)[0]
            self.assertIn("#t=", video.get_attribute("src"))
            registrants, = self.client.get(endpoint, headers=self.auth).get_json()["registrants"]
            self.assertEqual(email, registrants["email"])

            timing.select_option("after")
            editor.get_by_role("button", name="Save registration").click()
            expect(editor.locator("#registrationStatus")).to_have_text("Registration saved.")
            self.assertEqual(404, self.client.get(media_path).status_code)
            viewer.goto(self.base + watch)
            prompt = viewer.locator('[data-timed-registration="after"]')
            expect(prompt).to_be_hidden()
            video.evaluate("async video => { video.muted = true; await video.play(); }")
            expect(prompt).to_be_visible()
            self.assertTrue(video.evaluate("video => video.ended"))
            prompt.get_by_role("button", name="Dismiss registration").click()
            expect(prompt).to_be_hidden()
            expect(video).to_be_visible()

            embed_page = browser.new_page()
            embed_page.goto(self.base + "/watch")
            embed_page.set_content(f'<iframe title="Example embed" src="{self.base}/embed/work/{uid}?loop=1"></iframe>')
            frame = embed_page.frame_locator("iframe")
            player = frame.locator("video")
            embedded_prompt = frame.locator('[data-timed-registration="after"]')
            expect(player).to_be_visible()
            expect(embedded_prompt).to_be_hidden()
            player.evaluate("async video => { video.muted = true; await video.play(); }")
            expect(embedded_prompt).to_be_visible()
            self.assertTrue(player.evaluate("video => video.ended"))
            embedded_prompt.get_by_role("button", name="Dismiss registration").click()
            expect(embedded_prompt).to_be_hidden()
            self.assertTrue(player.evaluate("video => video.loop"))

    def test_timed_video_registration_showcase(self):
        uid = work_id("station", "vimeo", "71")
        endpoint = f"/api/library/work/{uid}/registration"
        email = "viewer@example.test"

        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.operator)})")
            page.goto(f"{self.base}/operator/migration")
            page.locator("#inventory").click()
            expect(page.locator("#status")).to_have_text("inventoried", timeout=15000)
            page.locator("#transfer").click()
            expect(page.locator("#status")).to_have_text("transferred", timeout=30000)
            published = self.client.post("/api/migration/public-catalog", headers=self.auth, json=dict(works=[uid]))
            self.assertEqual(200, published.status_code)

            page.goto(f"{self.base}/operator/videos/{uid}/interactivity")
            editor = page.locator("#registrationEditor")
            editor.locator('input[name="enabled"]').check()
            timing = editor.locator('select[name="timing"]')
            timing.select_option("during")
            editor.locator('input[name="time_seconds"]').fill("1")
            editor.get_by_role("button", name="Save registration").click()
            expect(editor.locator("#registrationStatus")).to_have_text("Registration saved.")

            resp = self.client.post("/api/showcases", headers=self.auth)
            self.assertEqual(201, resp.status_code)
            created = resp.get_json()
            resp = self.client.put(f"/api/showcases/{created['id']}", headers=self.auth, json=dict(
                revision=created["revision"],
                slug=created["slug"],
                settings=created["settings"] | dict(visibility="public", layout="featured", next_video=True, loop=True, videos=[uid])
            ))
            self.assertEqual(200, resp.status_code)
            watch = f"/showcases/{created['slug']}"
            preview = self.client.post(f"/api/showcases/{created['id']}/preview", headers=self.auth)
            self.assertEqual(200, preview.status_code)
            internal = self.client.get(preview.get_json()["preview"])
            self.assertNotIn(b'id="showcaseMemberRegistration"', internal.data)

            viewer = browser.new_page()
            viewer.goto(self.base + watch)
            video = viewer.locator(".showcase-screen video")
            prompt = viewer.locator("#showcaseMemberRegistration")
            form = viewer.frame_locator("#showcaseMemberRegistration iframe")
            expect(prompt).to_be_hidden()
            video.evaluate("async video => { video.muted = true; await video.play(); }")
            expect(prompt).to_be_visible()
            self.assertTrue(video.evaluate("video => video.paused && video.currentTime >= 1 && video.videoWidth > 0"))
            member_url = prompt.locator("iframe").get_attribute("src")
            self.assertEqual(404, self.client.get(member_url).status_code)
            form.get_by_label("Email").fill(email)
            form.get_by_role("button", name="Register and watch", exact=True).click()
            expect(prompt).to_be_hidden()
            expect(video).to_have_js_property("paused", False)
            media_path = video.get_attribute("src")
            registrant, = self.client.get(endpoint, headers=self.auth).get_json()["registrants"]
            self.assertEqual(email, registrant["email"])
            with self.client.get(media_path) as response:
                self.assertEqual(200, response.status_code)

            timing.select_option("after")
            editor.get_by_role("button", name="Save registration").click()
            expect(editor.locator("#registrationStatus")).to_have_text("Registration saved.")
            self.assertEqual(404, self.client.get(media_path).status_code)
            self.assertEqual(404, self.client.get(member_url, headers={"Sec-Fetch-Dest": "iframe"}).status_code)

            saved = resp.get_json()
            grid = self.client.put(f"/api/showcases/{saved['id']}", headers=self.auth, json=dict(
                revision=saved["revision"], slug=saved["slug"],
                settings=saved["settings"] | dict(layout="grid", grid_media="players"),
            ))
            self.assertEqual(200, grid.status_code)
            viewer.goto(self.base + "/watch")
            viewer.set_content(f'<iframe title="Embedded gallery" src="{self.base}{watch}/embed"></iframe>')
            gallery = viewer.frame_locator('iframe[title="Embedded gallery"]')
            video = gallery.locator(".showcase-playlist video")
            prompt = gallery.locator("#showcaseMemberRegistration")
            form = gallery.frame_locator("#showcaseMemberRegistration iframe")
            expect(prompt).to_be_hidden()
            video.evaluate("async video => { video.muted = true; await video.play(); }")
            expect(prompt).to_be_visible()
            expect(form.get_by_label("Email")).to_be_visible()
            self.assertTrue(video.evaluate("video => video.ended && video.videoWidth > 0"))
            prompt.get_by_role("button", name="Dismiss registration").click()
            expect(prompt).to_be_hidden()
            expect(video).to_have_js_property("paused", False)

            timing.select_option("before")
            editor.get_by_role("button", name="Save registration").click()
            expect(editor.locator("#registrationStatus")).to_have_text("Registration saved.")
            reg_url = f"/api/showcases/{saved['id']}/registration"
            registration = self.client.get(reg_url, headers=self.auth).get_json()
            put_resp = self.client.put(reg_url, headers=self.auth, json=dict(
                revision=registration["revision"],
                settings=registration["settings"] | dict(enabled=True, heading="Gallery guest register"),
            ))
            self.assertEqual(put_resp.status_code, 200)
            viewer.goto(self.base + watch)
            gallery = viewer.locator(".showcase-playlist")
            expect(gallery.locator("video")).to_have_count(0)
            expect(viewer.locator("#showcaseMemberRegistration")).to_have_count(0)
            viewer.get_by_label("Email", exact=True).fill("gallery@example.com")
            viewer.get_by_role("button", name="Register and watch", exact=True).click()
            video = gallery.locator("video")
            expect(video).to_be_hidden()
            self.assertIsNone(video.get_attribute("src"))
            self.assertEqual(video.evaluate("v => v.currentSrc || v.src || ''"), "")
            expect(gallery.locator("video[src]")).to_have_count(0)
            panel = viewer.locator("#showcaseMemberRegistration")
            expect(panel).to_be_hidden()
            viewer.get_by_role("button", name="Register to watch", exact=True).click()
            expect(panel).to_be_visible()
            iframe = panel.locator("iframe")
            iframe_url = iframe.get_attribute("src")
            self.assertEqual(self.client.get(iframe_url).status_code, 404)
            frame = viewer.frame_locator("#showcaseMemberRegistration iframe")
            pending = iframe_url.split('?')[0].rsplit('/', 1)[-1]
            base_asset = f"/showcase-media/{pending}"
            for suffix in ("", "?download=1", "?poster=1", "?track=0"):
                self.assertEqual(self.client.get(base_asset + suffix).status_code, 404)
            frame.get_by_label("Email").fill("viewer@example.test")
            frame.get_by_role("button", name="Register and watch", exact=True).click()
            expect(panel).to_be_hidden()
            expect(video).to_be_visible()
            viewer.wait_for_function(
                "v => v.readyState >= 2 && v.videoWidth > 0", arg=video.element_handle())
            self.assertGreaterEqual(video.evaluate("v => v.readyState"), 2)
            self.assertGreater(video.evaluate("v => v.videoWidth"), 0)
            video.evaluate("async v => { v.muted = true; await v.play(); }")
            expect(video).to_have_js_property("paused", False)

    def test_collection_membership_recovers_after_denial_and_reconciles_local_edits(self):
        self.source.channel_fixture = True
        self.source.collection_member_ids = ["72", "71", "73"]
        denied = {"/users/10/albums/805/videos", "/channels/901/videos"}
        self.source.denied_collection_members = denied
        csv_path = "/api/migration/resources.csv"
        works = {vid: work_id("station", "vimeo", vid) for vid in ("71", "72", "73")}

        def report():
            response = self.client.get(csv_path, headers=self.auth)
            self.assertEqual(200, response.status_code)
            return {(row["resource"], row["source_id"]): row for row in csv.DictReader(io.StringIO(response.text))}

        def media_hashes():
            return {path.name: checksum(path) for path in (self.collection / "objects").iterdir() if path.is_file()}

        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.operator)})")
            page.goto(self.base + "/operator/migration")

            def transfer():
                page.locator("#inventory").click()
                expect(page.locator("#status")).to_have_text("inventoried", timeout=15000)
                page.locator("#transfer").click()
                expect(page.locator("#status")).to_have_text("transferred", timeout=15000)

            transfer()
            before = report()
            album, channel = before[("showcase", "805")], before[("channel", "901")]
            for item in (album, channel):
                self.assertEqual("inventory incomplete", item["state"])
                self.assertIn("HTTP 403", item["detail"])
            self.assertEqual(403, self.client.get(csv_path).status_code)
            album_path, channel_path = ("/api/showcases/" + item["destination_id"] for item in (album, channel))
            empty = self.client.get(album_path, headers=self.auth).json
            self.assertEqual([], empty["settings"]["videos"])
            original = self.client.get(channel_path, headers=self.auth).json
            edited = self.client.put(channel_path, headers=self.auth, json=dict(
                slug=original["slug"], revision=original["revision"],
                settings=original["settings"] | {"title": "Locally curated channel", "videos": [works["71"]]},
            ))
            self.assertEqual(200, edited.status_code, edited.text)
            hashes = media_hashes()
            denied.clear()
            transfer()

            recovered = self.client.get(album_path, headers=self.auth).json
            self.assertEqual([works[vid] for vid in ("72", "71", "73")], recovered["settings"]["videos"])
            self.assertNotEqual(empty["revision"], recovered["revision"])
            self.assertEqual(empty["id"], recovered["id"])
            self.assertEqual("private", recovered["settings"]["visibility"])
            self.assertEqual(404, self.client.get(f"/showcases/{recovered['slug']}").status_code)
            self.assertEqual(edited.json, self.client.get(channel_path, headers=self.auth).json)
            self.assertEqual(hashes, media_hashes())
            records = report()
            self.assertEqual(("mapped", works["72"]), tuple(records[("showcase video", "72")][key]
                                                            for key in ("state", "destination_id")))
            self.assertIn("Source position 1. Destination position 1.", records[("showcase video", "72")]["detail"])
            self.assertEqual("destination media unavailable", records[("showcase video", "73")]["state"])
            self.assertEqual("unmapped", records[("showcase video", "999")]["state"])
            self.assertEqual("missing from destination collection", records[("channel video", "72")]["state"])
            self.assertIn("Source position 2. Destination position 1.", records[("channel video", "71")]["detail"])
            member = records[("channel video", "71")]
            self.assertEqual(("901", channel["destination_id"], "2", "1"),
                             tuple(member[key] for key in ("source_collection_id", "destination_collection_id",
                                                           "source_position", "destination_position")))
            rows = page.locator("#showcaseInventoryRows")
            expect(rows).to_contain_text("3 of 4 source videos in destination")
            expect(rows).to_contain_text("1 of 3 source videos in destination")
            rows.get_by_role("link", name="Open showcase", exact=True).click()
            page.get_by_role("button", name="Preview saved showcase").click()
            video = page.frame_locator("#showcaseFrame").locator("video")
            self.assertEqual(320, video.evaluate("async v => { v.muted = true; await v.play(); return v.videoWidth; }"))

            page.goto(self.base + "/operator/migration")
            transfer()
            self.assertEqual(recovered, self.client.get(album_path, headers=self.auth).json)
            denied.add("/users/10/albums/805/videos")
            transfer()
            self.assertEqual("inventory incomplete", report()[("showcase", "805")]["state"])
            self.assertEqual(recovered, self.client.get(album_path, headers=self.auth).json)
            self.assertEqual(hashes, media_hashes())

    def test_group_inventory_is_visible_and_repeat_safe_without_local_groups(self):
        self.source.group_fixture = True
        self.source.denied_group_members = {"/groups/602/videos"}

        def report():
            response = self.client.get("/api/migration/resources.csv", headers=self.auth)
            self.assertEqual(200, response.status_code)
            return {(row["resource"], row["source_id"]): row
                    for row in csv.DictReader(io.StringIO(response.text))}

        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.operator)})")
            page.goto(self.base + "/operator/migration")
            page.locator("#inventory").click()
            expect(page.locator("#status")).to_have_text("inventoried", timeout=15000)
            section = page.locator("#groupInventory")
            expect(section).to_be_visible()
            expect(page.locator("#groupInventoryRows")).to_contain_text("Local Filmmakers")
            expect(page.locator("#groupInventoryRows")).to_contain_text("Sign in to Watch")
            expect(page.locator("#groupInventoryRows")).to_contain_text("Archive Circle")
            expect(page.locator("#groupInventoryRows")).to_contain_text("Video list incomplete")
            expect(page.locator("#groupInventoryRows")).to_contain_text("HTTP 403")

            preview = self.client.get("/api/migration", headers=self.auth).json
            first, second = preview["groups"]
            self.assertEqual(("601", "/groups/601", work_id("station", "vimeo-group", "/groups/601")),
                             (first["source_id"], first["uri"], first["id"]))
            self.assertEqual(([work_id("station", "vimeo", "72"), work_id("station", "vimeo", "71")], ["999"]),
                             (first["members"], first["missing"]))
            self.assertEqual((12, 3, True), (first["source_member_count"], first["source_video_count"],
                                             first["membership_complete"]))
            self.assertEqual(([], 2, False), (second["members"], second["source_video_count"],
                                              second["membership_complete"]))
            self.assertEqual(("sign in to create", "source video list incomplete"),
                             (first["recreation"]["state"], second["recreation"]["state"]))
            self.assertNotIn("fixture", json.dumps(preview))

            page.locator("#transfer").click()
            expect(page.locator("#status")).to_have_text("transferred", timeout=30000)
            rows = report()
            self.assertEqual("/groups/601", rows[("group", "601")]["source_collection_id"])
            self.assertEqual("requires private draft", rows[("group", "601")]["state"])
            self.assertIn("does not copy source members", rows[("group", "601")]["detail"])
            self.assertEqual("inventory incomplete", rows[("group", "602")]["state"])
            self.assertIn("HTTP 403", rows[("group", "602")]["detail"])
            with closing(sqlite3.connect(self.collection.parent / "workspace.sqlite")) as con:
                self.assertEqual(0, con.execute("SELECT COUNT(*) FROM audience_group").fetchone()[0])

            page.reload()
            page.locator("#inventory").click()
            expect(page.locator("#status")).to_have_text("inventoried", timeout=15000)
            repeated = self.client.get("/api/migration", headers=self.auth).json["groups"]
            self.assertEqual((first, second), tuple(repeated))

            self.source.group_denied = True
            page.locator("#inventory").click()
            expect(page.locator("#status")).to_have_text("inventoried", timeout=15000)
            expect(page.locator("#groupInventoryIssue")).to_contain_text("HTTP 403")
            expect(page.locator("#groupInventoryRows tr")).to_have_count(0)
            current = self.client.get("/api/migration", headers=self.auth).json
            self.assertIn("HTTP 403", current["group_issue"])
            self.assertEqual([], current["groups"])
            page.locator("#transfer").click()
            expect(page.locator("#status")).to_have_text("transferred", timeout=30000)
            missing = report()[("group", "")]
            self.assertEqual("inventory incomplete", missing["state"])
            self.assertIn("HTTP 403", missing["detail"])
            with closing(sqlite3.connect(self.collection.parent / "workspace.sqlite")) as con:
                self.assertEqual(0, con.execute("SELECT COUNT(*) FROM audience_group").fetchone()[0])

    def test_group_private_draft_creation_is_explicit_and_repeat_safe(self):
        self.source.group_fixture = True
        endpoint = self.base + "/api/migration/groups/601"
        json_headers = self.auth | {"Content-Type": "application/json"}
        with sync_playwright() as playwright, chromium(playwright) as browser:
            context = browser.new_context()
            signup = context.request.post(self.base + "/api/viewer/signup",
                                          headers={"X-CuePorch-Viewer": "1", "Content-Type": "application/json"},
                                          data=json.dumps({
                                              "name": "Draft owner", "email": "draft-owner@viewers.invalid",
                                              "password": "Fixture strong phrase 92!",
                                          }))
            self.assertEqual(201, signup.status, signup.text())
            page = context.new_page()
            page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.operator)})")
            page.goto(self.base + "/operator/migration")
            page.locator("#inventory").click()
            expect(page.locator("#status")).to_have_text("inventoried", timeout=15000)
            page.locator("#transfer").click()
            expect(page.locator("#status")).to_have_text("transferred", timeout=30000)

            preview = page.request.get(self.base + "/api/migration", headers=self.auth).json()
            first = next(group for group in preview["groups"] if group["source_id"] == "601")
            second = next(group for group in preview["groups"] if group["source_id"] == "602")
            self.assertEqual(("ready", "create"),
                             (first["recreation"]["state"], first["recreation"]["action"]))
            self.assertEqual("source video list incomplete", second["recreation"]["state"])

            denied = page.request.post(endpoint, headers=json_headers, data=json.dumps({}))
            self.assertEqual(400, denied.status, denied.text())
            incomplete = page.request.post(self.base + "/api/migration/groups/602",
                                           headers=json_headers,
                                           data=json.dumps({"confirm": "create-private-draft"}))
            self.assertEqual(409, incomplete.status, incomplete.text())

            create = page.get_by_role("button", name="Create private draft", exact=True)
            expect(create).to_be_visible()
            create.click()
            expect(page.locator("#groupInventoryIssue")).to_contain_text("Private draft created")
            expect(page.get_by_role("link", name="Open saved private draft", exact=True)).to_be_visible()

            preview = page.request.get(self.base + "/api/migration", headers=self.auth).json()
            first = next(group for group in preview["groups"] if group["source_id"] == "601")
            saved = first["recreation"]["destination"]
            self.assertEqual(("vimeo-group-601", "members", 2),
                             (saved["slug"], saved["access"], saved["video_count"]))
            self.assertEqual(["999"], first["recreation"]["missing"])

            with closing(sqlite3.connect(self.collection.parent / "workspace.sqlite")) as con:
                con.row_factory = sqlite3.Row
                group = con.execute("SELECT * FROM audience_group WHERE slug='vimeo-group-601'").fetchone()
                self.assertEqual(("Local Filmmakers", "members"), (group["title"], group["access"]))
                self.assertEqual(0, con.execute("SELECT COUNT(*) FROM audience_group_member").fetchone()[0])
                self.assertEqual(0, con.execute("SELECT COUNT(*) FROM audience_group_invite").fetchone()[0])
                self.assertEqual({("work", work_id("station", "vimeo", "71")),
                                  ("work", work_id("station", "vimeo", "72"))},
                                 {tuple(row) for row in con.execute(
                                     "SELECT kind,slug FROM audience_group_video")})
                revision = group["revision"]

            repeated = page.request.post(endpoint, headers=json_headers,
                                         data=json.dumps({"confirm": "create-private-draft"}))
            self.assertEqual(200, repeated.status, repeated.text())
            self.assertFalse(repeated.json()["created"])
            self.assertEqual("vimeo-group-601", repeated.json()["destination"]["slug"])
            with closing(sqlite3.connect(self.collection.parent / "workspace.sqlite")) as con:
                con.row_factory = sqlite3.Row
                unchanged = con.execute("SELECT * FROM audience_group WHERE slug='vimeo-group-601'").fetchone()
                self.assertEqual((revision, "Local Filmmakers"), (unchanged["revision"], unchanged["title"]))
                self.assertEqual(1, con.execute("SELECT COUNT(*) FROM audience_group").fetchone()[0])
                self.assertEqual(2, con.execute("SELECT COUNT(*) FROM audience_group_video").fetchone()[0])

            report = page.request.get(self.base + "/api/migration/resources.csv", headers=self.auth)
            rows = {(row["resource"], row["source_id"]): row
                    for row in csv.DictReader(io.StringIO(report.text()))}
            self.assertEqual("mapped private draft", rows[("group", "601")]["state"])
            self.assertIn("Source members, invitations and access rules were not copied",
                          rows[("group", "601")]["detail"])
            self.assertIn("999", rows[("group", "601")]["detail"])
            self.assertEqual("inventory incomplete", rows[("group", "602")]["state"])

    def test_showcase_style_migration_roundtrip(self):
        self.source.channel_fixture = True
        self.source.showcase_logo_fixture = "valid"
        self.source.showcase_style_fixture = dict(
            theme="dark", layout="player", brand_color="267ABC",
            web_brand_color=True, embed_brand_color=True, autoplay=True, loop=True,
            allow_share=False, allow_downloads=True, hide_nav=True, seo_title="Festival screenings",
            seo_allow_indexed=True, privacy=dict(view="password", password="no-copy-source-password"),
            embed=dict(html="<button>no-copy-source-html</button>"),
        )

        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.operator)})")
            page.goto(f"{self.base}/operator/migration")
            page.locator("#inventory").click()
            expect(page.locator("#status")).to_have_text("inventoried", timeout=15000)
            page.locator("#transfer").click()
            expect(page.locator("#status")).to_have_text("transferred", timeout=30000)

            response = self.client.get("/api/migration", headers=self.auth)
            self.assertNotIn("no-copy-source-password", response.get_data(as_text=True))
            self.assertNotIn("no-copy-source-html", response.get_data(as_text=True))
            self.assertNotIn("/media/vimeo-logo.png", response.get_data(as_text=True))
            snapshot = response.get_json()
            album, = snapshot["showcases"]
            channel, inaccessible = snapshot["channels"]
            self.assertEqual("901", channel["source_id"])
            self.assertEqual("/channels/901", channel["uri"])
            self.assertEqual("https://vimeo.com/channels/local-cinema", channel["source_url"])
            ordered = [work_id("station", "vimeo", source_id) for source_id in ("72", "71")]
            self.assertEqual(ordered, channel["members"])
            self.assertEqual(["999"], channel["missing"])
            self.assertEqual("https://vimeo.com/channels/902", inaccessible["source_url"])
            self.assertTrue(any("403" in issue for issue in inaccessible["issues"]))
            channel_endpoint = "/api/showcases/" + channel["target"]
            draft = self.client.get(channel_endpoint, headers=self.auth).get_json()
            self.assertEqual("private", draft["settings"]["visibility"])
            self.assertTrue(draft["settings"]["channel_listed"])
            self.assertEqual("Arts", draft["settings"]["channel_category"])
            self.assertEqual(ordered, draft["settings"]["videos"])
            self.assertEqual("local-cinema", draft["slug"])
            self.assertIsNone(draft["channel"])
            self.assertEqual(channel["source_channel_cover"]["sha256"], draft["settings"]["channel_cover"])
            self.assertEqual(channel["source_channel_header"]["sha256"], draft["settings"]["feature_image"])
            self.assertRegex(draft["settings"]["channel_cover"], r"^[0-9a-f]{64}$")
            self.assertRegex(draft["settings"]["feature_image"], r"^[0-9a-f]{64}$")
            self.assertEqual(404, self.client.get("/channels/local-cinema").status_code)
            row = page.get_by_role("row").filter(has_text="Local Cinema")
            expect(row).to_contain_text("999")
            row.get_by_role("link", name="Open channel").click()
            expect(page.locator('input[name="title"]')).to_have_value("Local Cinema")
            page.get_by_role("button", name="Preview saved showcase").click()
            preview = page.frame_locator("#showcaseFrame")
            self.assertGreater(preview.locator(".showcase-feature-image").evaluate(
                "async image => { await image.decode(); return image.naturalWidth; }"
            ), 0)
            self.assertEqual(320, preview.locator(".showcase-screen video").evaluate(
                "async v => {v.muted = true; await v.play(); return v.videoWidth;}"
            ))
            page.locator('input[name="title"]').fill("Local Cinema edited")
            page.get_by_role("button", name="Save showcase").click()
            expect(page.locator("#showcaseStatus")).to_have_text("Showcase saved.")
            page.goto(f"{self.base}/operator/migration")
            expect(page.locator("#status")).to_have_text("transferred")
            uid = album["target"]
            endpoint = f"/api/showcases/{uid}"
            gallery = self.client.get(endpoint, headers=self.auth).get_json()
            settings = gallery["settings"]
            self.assertRegex(settings["logo"], r"^[0-9a-f]{64}$")
            self.assertEqual("password", album["source_visibility"])
            self.assertEqual("private", settings["visibility"])
            self.assertFalse(settings["indexable"])
            self.assertFalse(gallery["has_password"])
            self.assertIsNone(gallery["watch"])
            self.assertFalse(settings["copy_link"])
            self.assertTrue(settings["download"])
            self.assertEqual("Festival screenings", settings["seo_title"])
            self.assertEqual(404, self.client.get(f"/showcases/{gallery['slug']}").status_code)

            page.get_by_role("link", name="Open showcase").click()
            accent = page.locator('input[name="accent"]')
            expect(accent).to_have_value("#267abc")
            expect(page.locator("#showcaseLayout")).to_have_value("featured")
            page.get_by_role("button", name="Preview saved showcase").click()
            frame_body = page.frame_locator("#showcaseFrame").locator("body.showcase-page")
            expect(frame_body).to_have_attribute("data-theme", "dark")
            expect(frame_body).to_have_attribute("data-next", "yes")
            expect(frame_body).to_have_attribute("data-loop", "yes")
            expect(frame_body).to_have_attribute("style", "--showcase-accent:#267abc")
            logo = frame_body.locator('img[alt="Publisher logo"]')
            expect(logo).to_be_visible()
            expect(logo).to_have_js_property("naturalWidth", 1)

            accent.fill("#123456")
            page.get_by_role("button", name="Save showcase").click()
            expect(page.locator("#showcaseStatus")).to_have_text("Showcase saved.")

            self.source.showcase_logo_fixture = "invalid"
            self.source.showcase_style_fixture.update(brand_color="dddddd", embed_brand_color=False)
            page.goto(f"{self.base}/operator/migration")
            page.locator("#inventory").click()
            expect(page.locator("#status")).to_have_text("inventoried", timeout=15000)
            expect(page.locator("#showcaseInventoryRows")).to_contain_text("web and embed accent preferences differ")
            page.locator("#transfer").click()
            expect(page.locator("#status")).to_have_text("transferred", timeout=30000)
            expect(page.locator("#showcaseInventoryRows")).to_contain_text("invalid_image_type")
            updated = self.client.get(endpoint, headers=self.auth).get_json()
            self.assertEqual("#123456", updated["settings"]["accent"])
            self.assertEqual(settings["logo"], updated["settings"]["logo"])
            refreshed = self.client.get("/api/migration", headers=self.auth).get_json()["channels"]
            self.assertEqual(channel["target"], refreshed[0]["target"])
            after = self.client.get(channel_endpoint, headers=self.auth).get_json()
            self.assertEqual("Local Cinema edited", after["settings"]["title"])

    def test_reconciliation_csv_export(self):
        self.source.extra_inventory_count = 101
        self.source.channel_fixture = True
        self.source.live_event_fixture = True
        endpoint = "/api/migration/reconciliation.csv"
        resources = "/api/migration/resources.csv"
        self.assertEqual(403, self.client.get(endpoint).status_code)
        self.assertEqual(409, self.client.get(endpoint, headers=self.auth).status_code)
        self.assertEqual(403, self.client.get(resources).status_code)
        self.assertEqual(409, self.client.get(resources, headers=self.auth).status_code)

        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.operator)})")
            page.goto(self.base + "/operator/migration")
            page.locator("#inventory").click()
            expect(page.locator("#status")).to_have_text("inventoried", timeout=60000)
            page.locator("#transfer").click()
            expect(page.locator("#status")).to_have_text("transferred", timeout=60000)
            page.locator("#migrationNextPage").click()
            expect(page.locator("#migrationPageNumber")).to_have_text("Page 2 of 2")

            with page.expect_download() as event:
                page.get_by_role("button", name="Download reconciliation CSV").click()
            download = event.value
            self.assertEqual("cueporch-vimeo-reconciliation.csv", download.suggested_filename)
            with Path(download.path()).open(newline="", encoding="utf8") as handle:
                reader = csv.DictReader(handle)
                rows = list(reader)
                self.assertFalse(any("url" in name or "token" in name for name in reader.fieldnames))
            with page.expect_download() as event:
                page.get_by_role("button", name="Download resource reconciliation CSV").click()
            download = event.value
            self.assertEqual("cueporch-vimeo-resources.csv", download.suggested_filename)
            with Path(download.path()).open(newline="", encoding="utf8") as handle:
                report = {(row["resource"], row["source_id"]): row for row in csv.DictReader(handle)}

        expected_ids = {"71", "72", "73", "998", *(str(source_id) for source_id in range(1000, 1101))}
        by_source_id = {row["source_id"]: row for row in rows}
        self.assertEqual(105, len(rows))
        self.assertEqual(expected_ids, set(by_source_id))
        self.assertEqual("original recovered", by_source_id["71"]["transfer_result"])
        self.assertEqual("Original does not use supported HDR", by_source_id["71"]["hdr_viewing"])
        self.assertEqual("playable", by_source_id["71"]["destination_media"])
        self.assertEqual("ready", by_source_id["71"]["public_catalog"])
        self.assertEqual("playback copy only", by_source_id["72"]["transfer_result"])
        self.assertEqual("playable", by_source_id["72"]["destination_media"])
        self.assertEqual("owner file needed", by_source_id["73"]["transfer_result"])
        self.assertEqual("missing", by_source_id["73"]["destination_media"])
        self.assertEqual("mapped", report[("folder", "/users/10/projects/102")]["state"])
        self.assertEqual("mapped", report[("showcase", "805")]["state"])
        self.assertEqual("unmapped", report[("showcase video", "999")]["state"])
        self.assertEqual("mapped", report[("channel", "901")]["state"])
        self.assertEqual("unmapped", report[("channel video", "999")]["state"])
        self.assertEqual("requires manual setup", report[("event registration", "801")]["state"])
        self.assertEqual("unmapped", report[("event recording", "999")]["state"])
        self.assertEqual(by_source_id["998"]["work_id"], report[("event recording", "998")]["destination_id"])
        self.assertIn("no-store", self.client.get(resources, headers=self.auth).headers["Cache-Control"])

    def test_vimeo_folder_migration_public_catalog(self):
        self.source.catalog_fixture = True
        public = work_id("station", "vimeo", "71")
        restricted_embed = work_id("station", "vimeo", "72")
        private = work_id("station", "vimeo", "73")
        restore = "/api/migration/public-catalog"

        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.operator)})")
            page.goto(self.base + "/operator/migration")
            page.locator("#inventory").click()
            expect(page.locator("#status")).to_have_text("inventoried", timeout=15000)
            page.locator("#transfer").click()
            expect(page.locator("#status")).to_have_text("transferred", timeout=30000)

            self.assertEqual(403, self.client.post(restore, json=dict(works=[public])).status_code)
            for uid in (public, restricted_embed, private):
                self.assertEqual(404, self.client.get(f"/watch/work/{uid}").status_code)
            expect(page.get_by_role("checkbox", name="Restore public listing for Exhibition cut", exact=True)).to_have_count(1)

            page.get_by_label("Restore public listing for Station meeting").check()
            page.locator("#migrationRestoreCatalog").click()
            expect(page.locator("#migrationCatalogStatus")).to_contain_text("1 public")
            viewer = browser.new_page()
            viewer.goto(f"{self.base}/watch/work/{public}")
            video = viewer.locator("video")
            expect(video).to_be_visible()
            video.evaluate("async video => { video.muted = true; await video.play(); }")
            viewer.wait_for_function("""() => {
                const video = document.querySelector('video');
                return video.videoWidth > 0 && video.currentTime > 0;
            }""")

            policy = self.client.put("/api/policy/catalog", headers=self.auth, json=dict(required=True))
            self.assertEqual(200, policy.status_code)
            expect(page.get_by_label("Restore public listing for Station meeting")).to_have_count(0)
            page.get_by_label("Restore public listing for Exhibition cut").check()
            page.locator("#migrationRestoreCatalog").click()
            expect(page.locator("#migrationCatalogStatus")).to_contain_text("1 pending")

            retry = self.client.post(restore, headers=self.auth, json=dict(works=[restricted_embed, private]))
            self.assertEqual(200, retry.status_code)
            self.assertEqual({restricted_embed: "pending", private: "unavailable"},
                             {item["work"]: item["state"] for item in retry.get_json()["items"]})
            for uid in (restricted_embed, private):
                self.assertEqual(404, self.client.get(f"/watch/work/{uid}").status_code)

            pending_undo = page.get_by_label("Undo public listing for Exhibition cut")
            pending_revision = pending_undo.get_attribute("data-revision")
            pending_undo.check()
            page.get_by_role("button", name="Undo selected listings").click()
            expect(page.locator("#migrationCatalogStatus")).to_contain_text("1 now private")
            canceled = self.client.get(f"/api/actions/library-share-{pending_revision}-catalog", headers=self.auth)
            self.assertEqual("superseded", canceled.json["decision"])
            expect(page.get_by_label("Restore public listing for Exhibition cut")).to_be_visible()
            page.get_by_label("Restore public listing for Exhibition cut").check()
            page.locator("#migrationRestoreCatalog").click()
            expect(page.locator("#migrationCatalogStatus")).to_contain_text("1 pending")

            actions = self.client.get("/api/actions", headers=self.auth).get_json()
            waiting, = [item for item in actions if item["step"] == "catalog"]
            self.assertEqual(restricted_embed, json.loads(waiting["payload"])["work"])
            decision = self.client.post(f"/api/actions/{waiting['id']}/decision", headers=self.auth,
                                        json=dict(decision="approve"))
            self.assertEqual(204, decision.status_code)
            self.assertEqual(200, self.client.get(f"/watch/work/{restricted_embed}").status_code)
            self.assertEqual(404, self.client.get(f"/watch/work/{private}").status_code)
            embed = f"/embed/work/{restricted_embed}"
            denied = self.client.get(embed, headers={"Sec-Fetch-Dest": "iframe", "Referer": "https://other.example/"})
            self.assertEqual(403, denied.status_code)
            allowed = self.client.get(embed, headers={"Sec-Fetch-Dest": "iframe", "Referer": "https://museum.example/"})
            self.assertEqual(200, allowed.status_code)
            self.assertIn("museum.example", allowed.headers["Content-Security-Policy"])
            wrong = dict(revisions={public: "0" * 32})
            self.assertEqual(403, self.client.delete(restore, json=wrong).status_code)
            self.assertEqual("skipped", self.client.delete(restore, headers=self.auth, json=wrong).json["items"][0]["state"])
            page.get_by_label("Undo public listing for Station meeting").check()
            page.get_by_role("button", name="Undo selected listings").click()
            expect(page.locator("#migrationCatalogStatus")).to_contain_text("1 now private")
            self.assertEqual(404, self.client.get(f"/watch/work/{public}").status_code)
            self.assertEqual(200, self.client.get(f"/watch/work/{restricted_embed}").status_code)
            mapping = self.client.get("/api/embed-map.csv", headers=self.auth)
            replaced = {row["source_id"]: row for row in csv.DictReader(io.StringIO(mapping.text))}
            self.assertEqual("", replaced["71"]["watch_url"])
            self.assertEqual("", replaced["71"]["embed_url"])

    def test_migration_isolated_workspace_placement_and_undo(self):
        source = f"http://127.0.0.1:{self.source.server_port}"
        temp = Path(self.enterContext(TemporaryDirectory()))
        home = temp / "collection"
        (home / "objects").mkdir(parents=True)
        (home / "manifest.json").write_text(
            json.dumps(dict(institution="arts", schema=1, works=[])), encoding="utf-8",
        )
        credential = secrets.token_urlsafe(32)
        arts_auth = {"Authorization": "Bearer " + credential}

        def open_arts():
            with patch("institution.library_worker.start", return_value=lambda: None):
                app = create_app(home, temp / "workspace.sqlite", credential, "arts", simulation=source)
            for name, stop in app.extensions.items():
                if name.startswith("stop_") and callable(stop):
                    self.addCleanup(stop)
            return app

        def placements(client, auth):
            folders = {row["id"]: row["name"] for row in client.get("/api/library/folders", headers=auth).json}
            return {row["id"]: folders.get(row["folder"])
                    for row in client.get("/api/library", headers=auth).json}

        def csv_by_source(page, button):
            with page.expect_download() as downloaded:
                page.get_by_role("button", name=button, exact=True).click()
            with downloaded.value.path().open(encoding="utf-8", newline="") as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual(["71", "72", "73"], sorted(row["source_id"] for row in rows))
            return {row["source_id"]: row for row in rows}

        expected_transfers = {"71": "original recovered", "72": "playback copy only", "73": "owner file needed"}
        source_sha = {}
        for source_id in ("71", "72"):
            with urlopen(f"{source}/media/{source_id}.mp4", timeout=5) as response:
                source_sha[source_id] = sha256(response.read()).hexdigest()
        old_player = source + "/fixture/legacy-player"
        player_source = {"station": old_player, "arts": old_player}
        site = Flask("organization-cutover")
        site.add_url_rule("/<name>", view_func=lambda name: render_template_string(
            '<iframe name="screen" src="{{ src }}"></iframe>', src=player_source[name]))
        publisher = make_server("127.0.0.1", 0, site, threaded=True, request_handler=QuietHandler)
        self.enterContext(service_worker(publisher))

        def verify_site(page, workspace, expected):
            page.goto(f"http://localhost:{publisher.server_port}/{workspace}")
            frame = page.frame_locator("iframe")
            video = frame.locator("video")
            expect(video).to_be_visible()
            video.evaluate("async v => {v.muted = true; await v.play();}")
            page.frame(name="screen").wait_for_function("""() => {
                const video = document.querySelector('video');
                return video.videoWidth === 320 && video.currentTime > 0;
            }""")
            self.assertEqual(expected, page.frame(name="screen").url)

        art_app = open_arts()
        art_server = make_server("127.0.0.1", 0, art_app, threaded=True, request_handler=QuietHandler)
        self.enterContext(service_worker(art_server))
        arts_base = f"http://127.0.0.1:{art_server.server_port}"
        arts = art_app.test_client()

        receipt = {}
        with sync_playwright() as playwright, chromium(playwright) as browser:
            viewer = browser.new_page()
            operators = {}
            destinations = (
                ("station", self.base, self.client, self.auth, self.operator, self.collection),
                ("arts", arts_base, arts, arts_auth, credential, home),
            )
            for workspace, origin, client, auth, operator_key, collection in destinations:
                verify_site(viewer, workspace, old_player)
                operator = operators[workspace] = browser.new_page()
                operator.goto(origin + "/operator/migration")
                operator.get_by_label("Operator credential").fill(operator_key)
                started = time.monotonic()
                operator.get_by_role("button", name="Preview transfer").click()
                expect(operator.locator("#status")).to_have_text("inventoried", timeout=15000)
                preview_seconds = time.monotonic() - started
                expect(operator.locator("#migrationSummary")).to_contain_text("3 videos")
                self.assertEqual([], client.get("/api/library", headers=auth).json)
                started = time.monotonic()
                operator.get_by_role("button", name="Transfer privately").click()
                expect(operator.locator("#status")).to_have_text("transferred", timeout=30000)
                transfer_seconds = time.monotonic() - started

                audit = csv_by_source(operator, "Download reconciliation CSV")
                self.assertEqual(expected_transfers, {key: row["transfer_result"] for key, row in audit.items()})
                identities = {key: work_id(workspace, "vimeo", key) for key in expected_transfers}
                self.assertEqual(identities, {key: row["work_id"] for key, row in audit.items()})
                manifest = json.loads((collection / "manifest.json").read_text(encoding="utf-8"))
                self.assertEqual(identities, {work["source_id"]: work["id"] for work in manifest["works"]})
                retained = {work["source_id"]: work["files"] for work in manifest["works"]}
                for source_id, role in (("71", "original"), ("72", "playback")):
                    media, = [item for item in retained[source_id] if item["role"] == role]
                    self.assertEqual(source_sha[source_id], checksum(collection / "objects" / media["sha256"]))
                private_map = csv_by_source(operator, "Download embed map")
                self.assertTrue(all(not row["embed_url"] and not row["watch_url"] for row in private_map.values()))
                self.assertEqual(404, client.get("/watch/work/" + identities["71"]).status_code)

                started = time.monotonic()
                operator.get_by_label("Restore public listing for Station meeting").check()
                operator.get_by_role("button", name="Restore selected public listings").click()
                expect(operator.locator("#migrationCatalogStatus")).to_contain_text("1 public")
                mapping = csv_by_source(operator, "Download embed map")
                embed = urljoin(origin, mapping["71"]["embed_url"])
                watch = urljoin(origin, mapping["71"]["watch_url"])
                self.assertEqual(origin + "/embed/work/" + identities["71"], embed)
                self.assertEqual(origin + "/watch/work/" + identities["71"], watch)
                self.assertEqual(private_map["71"]["old_url"], mapping["71"]["old_url"])
                self.assertTrue(all(not mapping[key]["embed_url"] and not mapping[key]["watch_url"]
                                    for key in ("72", "73")))
                self.assertEqual(404, client.get("/watch/work/" + identities["72"]).status_code)
                player_source[workspace] = embed
                verify_site(viewer, workspace, player_source[workspace])
                receipt[workspace] = dict(identities=identities, source_results=expected_transfers,
                                          source_sha256=source_sha, decoded_width=320,
                                          preview_seconds=round(preview_seconds, 3),
                                          transfer_seconds=round(transfer_seconds, 3),
                                          cutover_seconds=round(time.monotonic() - started, 3))

            station_work = receipt["station"]["identities"]["71"]
            arts_work = receipt["arts"]["identities"]["71"]
            self.assertEqual(403, arts.get("/api/migration", headers=self.auth).status_code)
            self.assertEqual(403, self.client.get("/api/migration/resources.csv", headers=arts_auth).status_code)
            self.assertEqual(404, self.client.get(f"/watch/work/{arts_work}").status_code)
            self.assertEqual(404, arts.get(f"/watch/work/{station_work}").status_code)
            self.assertEqual("Gallery edits", placements(self.client, self.auth)[station_work])
            self.assertEqual("Gallery edits", placements(arts, arts_auth)[arts_work])
            response = arts.put("/api/library/placement", headers=arts_auth, json={"works": [arts_work], "folder": None})
            self.assertEqual(204, response.status_code)

            # Replace the Arts application and reopen its database on the same viewer origin.
            art_server.app = open_arts()
            arts = art_server.app.test_client()
            self.assertIsNone(placements(arts, arts_auth)[arts_work])
            self.assertEqual("Gallery edits", placements(self.client, self.auth)[station_work])
            verify_site(viewer, "arts", player_source["arts"])
            operator = operators["arts"]
            operator.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(credential)})")
            operator.reload()
            expect(operator.locator("#status")).to_have_text("transferred", timeout=15000)
            started = time.monotonic()
            operator.get_by_label("Undo public listing for Station meeting").check()
            operator.get_by_role("button", name="Undo selected listings").click()
            expect(operator.locator("#migrationCatalogStatus")).to_contain_text("1 now private")
            self.assertEqual(404, arts.get(f"/watch/work/{arts_work}").status_code)
            withdrawn = viewer.request.get(player_source["arts"], headers={"Sec-Fetch-Dest": "iframe"})
            self.assertEqual(404, withdrawn.status)
            self.assertEqual("", csv_by_source(operator, "Download embed map")["71"]["embed_url"])
            self.assertEqual(source_sha["71"], checksum(home / "objects" / source_sha["71"]))
            player_source["arts"] = old_player
            verify_site(viewer, "arts", old_player)
            verify_site(viewer, "station", player_source["station"])
            receipt["arts"]["rollback_seconds"] = round(time.monotonic() - started, 3)
            receipt["arts"]["rollback_restored_legacy_player"] = True
            receipt["station"]["survived_arts_rollback"] = True
        print(json.dumps(receipt, sort_keys=True))

    def test_archive_vimeo_registrants_without_granting_access_or_contacting_them(self):
        self.source.live_event_fixture = True
        csv_data = (
            "Address,Registered,Given name,Attendance,Unsubscribed,Consent,Personal join link\n"
            "guest@example.test,2030-01-06T10:00:00-07:00,=1+1,Attended Live,yes,no,https://vimeo.invalid/private-token\n"
            "guest@example.test,2030-01-06T17:00:00Z,=1+1,Attended Live,no,yes,https://vimeo.invalid/private-token\n"
            "quiet@example.test,,Quiet,Did not attend,,,\n"
        ).encode()
        with sync_playwright() as playwright, chromium(playwright) as browser:
            operator = browser.new_page()
            operator.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.operator)})")
            operator.goto(self.base + "/operator/migration")
            operator.get_by_role("button", name="Preview transfer").click()
            expect(operator.locator("#status")).to_have_text("inventoried", timeout=15000)
            operator.get_by_role("button", name="Transfer privately").click()
            expect(operator.locator("#status")).to_have_text("transferred", timeout=15000)
            origin = self.client.get("/api/migration", headers=self.auth).json["live_event_archives"][0]
            query = "?from=2030-01-07&to=2030-01-26"
            saved = self.client.post("/api/live-events" + query, headers=self.auth, json=dict(
                title=origin["title"], visibility="private", type="live", latency="standard",
                schedule=origin["schedule"], vimeo_event=origin["source_id"],
            ))
            self.assertEqual(201, saved.status_code, saved.text)
            event = saved.json
            first, second = (slot["id"] for slot in event["occurrences"][:2])
            prefix = f"/api/live-events/{event['id']}"
            history = f"{prefix}/{first}/registration/vimeo-history"
            operator.goto(self.base + "/operator/live-events")
            operator.locator("#calendarFirst").fill("2030-01-07")
            operator.locator("#calendarLast").fill("2030-01-26")
            operator.get_by_role("button", name="Apply dates").click()
            operator.get_by_role("button", name="Open production for Council replay archive at 2030-01-07", exact=False).click()
            panel = operator.locator("#vimeoEventCsvSettings")
            panel.locator("summary").click()
            with operator.expect_response(lambda response: response.url.endswith(history)) as preview:
                panel.get_by_label("Attendee CSV").set_input_files(
                    {"name": "owner-export.csv", "mimeType": "text/csv", "buffer": csv_data}
                )
            self.assertEqual(200, preview.value.status, preview.value.text())
            mapping = {"email": "Address", "registered_at": "Registered", "first_name": "Given name",
                       "attendee_status": "Attendance", "email_opt_out": "Unsubscribed", "marketing_consent": "Consent"}
            for field, label in mapping.items():
                panel.locator(f'select[name="{field}"]').select_option(label=label)
            self.assertEqual(0, self.client.get(history, headers=self.auth).text.count("@example.test"))
            panel.get_by_role("button", name="Archive Vimeo registrants").click()
            expect(panel.get_by_role("status")).to_have_text("2 archived, 0 updated, 0 unchanged, 1 duplicate row combined.")
            with operator.expect_download() as exported:
                panel.get_by_role("button", name="Download occurrence history").click()
            self.assertEqual(f"vimeo-event-registration-history-{first}.csv", exported.value.suggested_filename)
            operator.goto(self.base + "/operator/migration")
            operator.get_by_role("button", name="Preview transfer").click()
            expect(operator.locator("#status")).to_have_text("inventoried", timeout=15000)
            operator.get_by_role("button", name="Transfer privately").click()
            expect(operator.locator("#status")).to_have_text("transferred", timeout=15000)

        def archive_csv(contents, revision=event["revision"]):
            return self.client.post(history, headers=self.auth, data={
                "attendees": (io.BytesIO(contents), "owner.csv"), "revision": revision,
                "mapping": json.dumps(dict(email=0, registered_at=1, first_name=2, attendee_status=3,
                                           email_opt_out=4, marketing_consent=5)),
            })

        self.assertEqual(409, archive_csv(csv_data, revision="stale").status_code)
        self.assertEqual(422, archive_csv(csv_data + b"new@example.test,invalid,New,,yes,no,\n").status_code)
        retry = archive_csv(csv_data)
        self.assertEqual(dict(added=0, updated=0, existing=2, duplicates=1), retry.json)
        header, _, permissive, _ = csv_data.splitlines()
        corrected = archive_csv(header + b"\n" + permissive.replace(b"Attended Live", b"Attended Replay") + b"\n")
        self.assertEqual(dict(added=0, updated=1, existing=0, duplicates=0), corrected.json)
        archive_response = self.client.get(history, headers=self.auth)
        self.assertEqual("private, no-store", archive_response.headers["Cache-Control"])
        registered = {row["Email"]: row for row in csv.DictReader(io.StringIO(archive_response.text))}
        guest = registered["guest@example.test"]
        self.assertEqual("'=1+1", guest["First name"])
        self.assertEqual("2030-01-06T17:00:00+00:00", guest["Registration Date (UTC)"])
        self.assertEqual(("Attended Replay", "yes", "no"),
                         (guest["Attendee status"], guest["Email opt-out"], guest["Marketing consent"]))
        self.assertEqual("", registered["quiet@example.test"]["Registration Date (UTC)"])
        self.assertEqual("Did not attend", registered["quiet@example.test"]["Attendee status"])
        self.assertNotIn("private-token", archive_response.text)
        other = self.client.get(f"{prefix}/{second}/registration/vimeo-history", headers=self.auth)
        self.assertEqual([], list(csv.DictReader(io.StringIO(other.text))))
        self.assertEqual(403, self.client.get(history).status_code)
        self.assertEqual(403, self.client.post(history, headers=self.auth | {"Origin": "https://unrelated.example"}).status_code)
        self.assertEqual(404, self.client.get(event["watch"]).status_code)
        self.assertEqual(0, self.client.get(f"{prefix}/{first}/registrants", headers=self.auth).json["total"])
        reconciliation = self.client.get("/api/migration/resources.csv", headers=self.auth).text
        archived = next(row for row in csv.DictReader(io.StringIO(reconciliation)) if row["resource"] == "event registrants")
        self.assertEqual(("archived", event["id"]), (archived["state"], archived["destination_id"]))
        self.assertIn("2 historical rows", archived["detail"])
        self.assertNotIn("@example.test", reconciliation)
        database = self.collection.parent / "workspace.sqlite"
        with closing(sqlite3.connect(database)) as con:
            for table in ("viewer_registrant", "live_attendance_link", "live_event_registrant", "live_event_mail_job"):
                self.assertEqual(0, con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], table)

    def test_vimeo_forms_load_as_private_drafts_and_use_existing_editor(self):
        self.source.live_event_fixture = True
        policy = "I agree to the council's attendance terms. " * 14
        standard = dict(email="required", heading="Vimeo registration", first_name="required",
                        privacy_url="https://council.example/privacy", fields=[
                            dict(type="checkbox", label="I accept the terms", required=True,
                                 link="https://council.example/terms"),
                            dict(type="checkbox", label="Send me screening updates", required=False),
                            dict(type="select", label="Venue", options=["Main", "Remote"], required=False),
                            dict(type="description", label="Seats are limited."),
                            dict(type="hidden", label="Campaign source", parameter="campaign", default_value="council"),
                        ])

        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.operator)})")

            def transfer():
                page.goto(self.base + "/operator/migration")
                page.locator("#inventory").click()
                expect(page.locator("#status")).to_have_text("inventoried", timeout=15000)
                page.locator("#transfer").click()
                expect(page.locator("#status")).to_have_text("transferred", timeout=15000)
                return self.client.get("/api/migration", headers=self.auth).json

            migration = transfer()
            archive = migration["live_event_archives"][0]
            saved = self.client.post("/api/live-events?from=2030-01-07&to=2030-01-26", headers=self.auth, json=dict(
                title=archive["title"], visibility="private", type="live", latency="standard",
                schedule=archive["schedule"], vimeo_event=archive["source_id"],
            ))
            self.assertEqual(201, saved.status_code, saved.text)
            saved = saved.json
            video_id = work_id("station", "vimeo", "71")
            video = f"/api/library/work/{video_id}/registration"
            showcase_id = migration["showcases"][0]["target"]
            showcase = f"/api/showcases/{showcase_id}/registration"
            event = f"/api/live-events/{saved['id']}/registration"
            for endpoint, source, enabled in (
                (video, "/videos/71", True), (showcase, "/users/10/albums/805", False)
            ):
                config = self.client.get(endpoint, headers=self.auth).json
                self.assertEqual(source, config["vimeo_source"])
                form = standard | {"enabled": enabled}
                if endpoint == video:
                    form |= {"timing": "after"}
                document = dict(version=1, source=source, form=form)
                loaded = self.client.post(endpoint, headers=self.auth, json=document)
                self.assertEqual(200, loaded.status_code, loaded.text)
                self.assertEqual("private, no-store", loaded.headers["Cache-Control"])
                self.assertIs(loaded.json["source_enabled"], enabled)
                draft = loaded.json["settings"]
                self.assertFalse(draft["enabled"])
                self.assertEqual("off", draft["last_name"])
                self.assertEqual([True, False, False, False, False], [f["required"] for f in draft["fields"]])
                self.assertEqual(("campaign", "council"),
                                 (draft["fields"][4]["parameter"], draft["fields"][4]["default_value"]))
                self.assertIsNone(self.client.get(endpoint, headers=self.auth).json["revision"])
                changed = self.client.put(endpoint, headers=self.auth, json=dict(
                    revision=config["revision"], settings=draft | {"heading": "Locally edited registration"},
                ))
                self.assertEqual(200, changed.status_code, changed.text)
                self.assertEqual(200, self.client.post(endpoint, headers=self.auth, json=document).status_code)
                self.assertEqual(changed.json, self.client.get(endpoint, headers=self.auth).json)
                self.assertEqual(403, self.client.post(endpoint, json=document).status_code)
                wrong = document | {"source": "/videos/999"}
                self.assertEqual(409, self.client.post(endpoint, headers=self.auth, json=wrong).status_code)
                unknown = form | {"fields": [dict(type="checkbox", label="Consent required?")]}
                result = self.client.post(endpoint, headers=self.auth, json=document | {"form": unknown})
                self.assertEqual(422, result.status_code, result.text)

            page.goto(self.base + "/operator/live-events")
            page.locator("#calendarFirst").fill("2030-01-07")
            page.locator("#calendarLast").fill("2030-01-26")
            page.get_by_role("button", name="Apply dates").click()
            page.get_by_role("button", name="Open production for Council replay archive at 2030-01-07", exact=False).click()
            page.locator("#configureEventRegistration").click()
            panel = page.locator("#vimeoFormDefinition")
            panel.locator("summary").click()
            with page.expect_download() as template:
                panel.get_by_role("link", name="Download definition template").click()
            owner_document = json.loads(template.value.path().read_text(encoding="utf-8"))
            self.assertEqual("/live_events/801", owner_document["source"])
            owner_document["form"] = standard | {"fields": standard["fields"] + [
                dict(type="checkbox", label=policy.strip(), required=True),
            ]}
            panel.locator("#vimeoFormFile").set_input_files(
                dict(name="owner-form.json", mimeType="application/json", buffer=json.dumps(owner_document).encode())
            )
            panel.get_by_role("button", name="Load Vimeo form draft").click()
            expect(panel.get_by_role("status")).to_contain_text("leaves Vimeo's registration setting unspecified")
            self.assertIsNone(self.client.get(event, headers=self.auth).json["revision"])
            self.assertEqual(404, self.client.get(saved["watch"]).status_code)
            page.get_by_role("button", name="Preview registration").click()
            frame = page.frame_locator("#registrationPreview")
            expect(frame.get_by_text(policy.strip())).to_be_visible()
            expect(frame.get_by_role("checkbox", name="I accept the terms")).not_to_be_checked()
            expect(frame.get_by_role("checkbox", name="I accept the terms")).to_have_attribute("required", "")
            expect(frame.get_by_role("checkbox", name="Send me screening updates")).not_to_be_checked()
            expect(frame.get_by_role("link", name="Read the terms")).to_have_attribute("href", "https://council.example/terms")
            expect(frame.get_by_role("link", name="Privacy policy")).to_have_attribute("href", "https://council.example/privacy")
            expect(frame.get_by_label("Last name")).to_have_count(0)

            page.locator('#registrationEditor input[name="enabled"]').check()
            page.get_by_role("button", name="Save registration").click()
            expect(page.locator("#registrationStatus")).to_have_text("Registration saved.")
            after = self.client.get(event, headers=self.auth).json
            self.assertTrue(after["settings"]["enabled"])
            self.assertEqual(policy.strip(), after["settings"]["fields"][-1]["label"])
            self.assertEqual([], after["registrants"])
            self.assertEqual(404, self.client.get(saved["watch"]).status_code)
            transfer()
            self.assertEqual(after, self.client.get(event, headers=self.auth).json)
            report = self.client.get("/api/migration/resources.csv", headers=self.auth)
            registration = next(row for row in csv.DictReader(io.StringIO(report.text))
                                if row["resource"] == "event registration")
            self.assertEqual(("configured locally", saved["id"]),
                             (registration["state"], registration["destination_id"]))

    def test_vimeo_event_inventory_retries_without_unavailable_registration_field(self):
        self.source.live_event_fixture = True
        self.source.event_reject_registration_field = True
        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.operator)})")
            page.goto(self.base + "/operator/migration")
            page.get_by_role("button", name="Preview transfer").click()
            expect(page.locator("#status")).to_have_text("inventoried", timeout=15000)
            source = page.locator("details").filter(has=page.get_by_text("Council replay archive", exact=False))
            source.locator("summary").click()
            expect(source).to_contain_text("Vimeo reports required registration.")
            migration = self.client.get("/api/migration", headers=self.auth).json
            self.assertEqual({"801", "802"}, {event["source_id"] for event in migration["live_event_archives"]})

    def test_vimeo_optional_event_form_is_flagged_without_enabling_or_rewriting(self):
        self.source.live_event_fixture = True
        self.source.event_optional_registration = True
        form = dict(email="required", heading="Optional registration",
                    first_name="optional", privacy_url="https://council.example/privacy",
                    fields=[dict(type="checkbox", label="Send me updates", required=False)])

        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.operator)})")
            page.goto(self.base + "/operator/migration")
            page.get_by_role("button", name="Preview transfer").click()
            expect(page.locator("#status")).to_have_text("inventoried", timeout=15000)
            source = page.locator("details").filter(has=page.get_by_text("Council replay archive", exact=False))
            source.locator("summary").click()
            expect(source).to_contain_text("Vimeo reports a registration form.")
            expect(source).not_to_contain_text("Vimeo reports required registration.")
            source.get_by_role("link", name="Set up in Live Events").click()
            self.assertFalse(page.locator('#newEventForm [name="registration"]').is_checked())
            page.goto(self.base + "/operator/migration")
            page.locator("#inventory").click()
            expect(page.locator("#status")).to_have_text("inventoried", timeout=15000)
            page.locator("#transfer").click()
            expect(page.locator("#status")).to_have_text("transferred", timeout=15000)

            migration = self.client.get("/api/migration", headers=self.auth).json
            archive = migration["live_event_archives"][0]
            saved = self.client.post("/api/live-events?from=2030-01-07&to=2030-01-26", headers=self.auth, json=dict(
                title=archive["title"], visibility="private", type="live", latency="standard",
                schedule=archive["schedule"], vimeo_event=archive["source_id"],
            ))
            self.assertEqual(201, saved.status_code, saved.text)
            saved = saved.json
            event = f"/api/live-events/{saved['id']}/registration"
            config = self.client.get(event, headers=self.auth).json
            self.assertEqual("/live_events/801", config["vimeo_source"])
            self.assertFalse(config["settings"]["enabled"])
            self.assertIsNone(config["revision"])
            self.assertEqual(404, self.client.get(saved["watch"]).status_code)

            document = dict(version=1, source="/live_events/801", form=form)
            loaded = self.client.post(event, headers=self.auth, json=document)
            self.assertEqual(200, loaded.status_code, loaded.text)
            self.assertIsNone(loaded.json["source_enabled"])
            self.assertFalse(loaded.json["settings"]["enabled"])
            self.assertEqual(["Send me updates"], [field["label"] for field in loaded.json["settings"]["fields"]])
            self.assertIsNone(self.client.get(event, headers=self.auth).json["revision"])
            report = self.client.get("/api/migration/resources.csv", headers=self.auth)
            self.assertEqual(200, report.status_code, report.text)
            registration = next(row for row in csv.DictReader(io.StringIO(report.text))
                                if row["resource"] == "event registration")
            self.assertEqual(("requires manual setup", saved["id"]),
                             (registration["state"], registration["destination_id"]))

            changed = self.client.put(event, headers=self.auth, json=dict(
                revision=config["revision"], settings=loaded.json["settings"] | {"enabled": True},
            ))
            self.assertEqual(200, changed.status_code, changed.text)
            after = self.client.get(event, headers=self.auth).json
            self.assertTrue(after["settings"]["enabled"])
            self.assertEqual(200, self.client.post(event, headers=self.auth, json=document).status_code)
            self.assertEqual(after, self.client.get(event, headers=self.auth).json)
            self.assertEqual(404, self.client.get(saved["watch"]).status_code)

            wrong = document | {"source": "/live_events/802"}
            self.assertEqual(409, self.client.post(event, headers=self.auth, json=wrong).status_code)
            unsupported = form | {"fields": [dict(type="checkbox", label="Consent without required flag")]}
            self.assertEqual(422, self.client.post(event, headers=self.auth, json=document | {"form": unsupported}).status_code)

            page.goto(self.base + "/operator/migration")
            page.locator("#inventory").click()
            expect(page.locator("#status")).to_have_text("inventoried", timeout=15000)
            page.locator("#transfer").click()
            expect(page.locator("#status")).to_have_text("transferred", timeout=15000)
            self.assertEqual(after, self.client.get(event, headers=self.auth).json)
            report = self.client.get("/api/migration/resources.csv", headers=self.auth)
            registration = next(row for row in csv.DictReader(io.StringIO(report.text))
                                if row["resource"] == "event registration")
            self.assertEqual(("configured locally", saved["id"]),
                             (registration["state"], registration["destination_id"]))

    def test_explicit_event_series_reconstructs_privately_when_all_events_map(self):
        self.source.live_event_fixture = True
        start = (datetime.now(timezone.utc) + timedelta(days=14)).replace(second=0, microsecond=0)
        self.source.event_series_schedule = dict(
            start_time=start.isoformat(), end_time=(start + timedelta(hours=1)).isoformat(),
            time_zone="UTC", rrule="FREQ=YEARLY",
        )
        intake = "/api/migration/event-series"
        event_url = "/api/live-events?from=2030-01-07&to=2030-01-26"
        series_url = "/api/event-series"
        known = dict(source_id="source-year-2030", title="Council program", description="January meetings",
                     membership_complete=True, event_ids=["802", "801"])
        unknown = dict(source_id="source-private", title="Incomplete program", membership_complete=False,
                       event_ids=["801"])
        pending = dict(source_id="source-missing", title="Unmapped private program", membership_complete=True,
                       event_ids=["999"])
        self.assertEqual(409, self.client.post(intake, headers=self.auth, json={}).status_code)

        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.operator)})")

            def transfer():
                page.goto(self.base + "/operator/migration")
                page.locator("#inventory").click()
                expect(page.locator("#status")).to_have_text("inventoried", timeout=15000)
                page.locator("#transfer").click()
                expect(page.locator("#status")).to_have_text("transferred", timeout=15000)
                return self.client.get("/api/migration", headers=self.auth).json

            migration = transfer()
            sources = {event["source_id"]: event for event in migration["live_event_archives"]}
            panel = page.locator("#migrationEventSeries")
            panel.locator("summary").click()
            with page.expect_download() as exported:
                panel.get_by_role("link", name="Download series inventory template").click()
            manifest = json.loads(exported.value.path().read_text(encoding="utf-8"))
            self.assertEqual("/users/10", manifest["account"])
            manifest["series"] = [known, unknown, pending]

            def import_series(document):
                panel.get_by_label("Event Series inventory").set_input_files(
                    dict(name="series.json", mimeType="application/json", buffer=json.dumps(document).encode())
                )
                with page.expect_response(lambda response: response.url.endswith(intake)) as result:
                    panel.get_by_role("button", name="Import Event Series inventory").click()
                self.assertEqual(200, result.value.status, result.value.text())
                return result.value.json()["series"]

            result = import_series(manifest)
            expect(panel).to_contain_text("Unmapped Vimeo event IDs 802, 801")
            states = {entry["source_id"]: entry["state"] for entry in result}
            self.assertEqual({"source-year-2030": "event mappings needed", "source-private": "source membership incomplete",
                              "source-missing": "event mappings needed"}, states)
            self.assertEqual(403, self.client.post(intake, json=manifest).status_code)
            self.assertEqual(409, self.client.post(intake, headers=self.auth,
                             json=manifest | {"account": "/users/12"}).status_code)
            self.assertEqual(422, self.client.post(intake, headers=self.auth,
                             json=manifest | {"series": [known | {"event_ids": ["801", "801"]}]}).status_code)

            # An unrelated same-title series must never become the destination.
            local = self.client.post(series_url, headers=self.auth, json={}).json
            same_title = self.client.put(f"{series_url}/{local['id']}", headers=self.auth, json=dict(
                revision=local["revision"], slug="local-council", settings=local["settings"] | {"title": known["title"]},
            ))
            self.assertEqual(200, same_title.status_code, same_title.text)

            events = {}
            annual = sources["802"]["schedule"]
            self.assertEqual((start.strftime("%Y-%m-%dT%H:%M"), "months", 12),
                             (annual["start"], annual["repeat"], annual["interval"]))
            for source_id in ("801", "802"):
                source = sources[source_id]
                saved = self.client.post(event_url, headers=self.auth, json=dict(
                    title=source["title"], visibility="private", type="live", latency="standard",
                    schedule=source["schedule"], vimeo_event=source_id,
                ))
                self.assertEqual(201, saved.status_code, saved.text)
                events[source_id] = saved.json["id"]
                series = self.client.get(series_url, headers=self.auth).json["series"]
                self.assertEqual(1 if source_id == "801" else 2, len(series))
            destination = next(entry for entry in series if entry["id"] != local["id"])
            self.assertEqual("private", destination["settings"]["visibility"])
            self.assertEqual([events["802"], events["801"]], destination["settings"]["events"])
            self.assertEqual("January meetings", destination["settings"]["description"])
            self.assertIsNone(destination["watch"])
            self.assertEqual(404, self.client.get(f"/event-series/{destination['slug']}").status_code)

            page.reload()
            panel.locator("summary").click()
            expect(panel).to_contain_text("source-year-2030 · mapped")
            expect(panel).to_contain_text("source-private · source membership incomplete")
            panel.get_by_role("link", name="Open destination series").click()
            expect(page.locator("#seriesTitle")).to_have_value(known["title"])
            page.get_by_role("button", name="Preview", exact=True).click()
            preview = page.get_by_role("link", name="Open preview").get_attribute("href")
            destination_page = browser.new_page()
            destination_page.goto(self.base + preview)
            expect(destination_page.get_by_role("heading", name=known["title"])).to_be_visible()
            expect(destination_page.get_by_text("Council public questions", exact=True).first).to_be_visible()

            item = f"{series_url}/{destination['id']}"
            changed = self.client.put(item, headers=self.auth, json=dict(
                revision=destination["revision"], slug="locally-edited-series",
                settings=destination["settings"] | {"title": "Locally edited series", "events": [events["801"]]},
            ))
            self.assertEqual(200, changed.status_code, changed.text)
            transfer()
            panel.locator("summary").click()
            result = import_series(manifest)
            saved = next(record for record in result if record["source_id"] == known["source_id"])
            self.assertEqual(("destination differs", destination["id"]), (saved["state"], saved["target"]))
            self.assertEqual(changed.json, self.client.get(item, headers=self.auth).json)
            amended = manifest | {"series": [known | {"event_ids": [], "membership_complete": False}]}
            saved = next(record for record in import_series(amended) if record["source_id"] == known["source_id"])
            self.assertEqual(("destination differs", 2), (saved["state"], saved["event_count"]))
            self.assertEqual(204, self.client.delete(item, headers=self.auth,
                             json={"revision": changed.json["revision"]}).status_code)
            result = import_series(manifest)
            saved = next(record for record in result if record["source_id"] == known["source_id"])
            self.assertEqual(("removed locally", None), (saved["state"], saved["target"]))
            report = self.client.get("/api/migration/resources.csv", headers=self.auth)
            groups = {row["source_id"]: row for row in csv.DictReader(io.StringIO(report.text))
                      if row["resource"] == "event series"}
            self.assertEqual("removed locally", groups[known["source_id"]]["state"])
            self.assertIn("999", groups[pending["source_id"]]["detail"])
            self.assertEqual([local["id"]], [series["id"] for series in self.client.get(series_url, headers=self.auth).json["series"]])

    def test_vimeo_event_cutover_reopens_saved_recurring_event(self):
        self.source.live_event_fixture = True
        endpoint = "/api/live-events"
        query = "?from=2030-01-07&to=2030-01-26"
        csv_path = "/api/migration/resources.csv"

        with sync_playwright() as playwright, chromium(playwright) as browser:
            operator = browser.new_page()
            operator.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.operator)})")
            operator.goto(self.base + "/operator/migration")
            operator.get_by_role("button", name="Preview transfer").click()
            expect(operator.locator("#status")).to_have_text("inventoried", timeout=15000)
            operator.get_by_role("button", name="Transfer privately").click()
            expect(operator.locator("#status")).to_have_text("transferred", timeout=15000)
            archive = operator.locator("details").filter(has=operator.get_by_text("Council replay archive", exact=False))
            archive.locator("summary").click()
            before = list(csv.DictReader(io.StringIO(self.client.get(csv_path, headers=self.auth).text)))
            before_event = next(row for row in before if row["resource"] == "live event" and row["source_id"] == "801")
            self.assertEqual("requires manual mapping", before_event["state"])
            self.assertEqual(403, self.client.get(csv_path).status_code)
            media_before = {path.name: checksum(path)
                            for path in (self.collection / "objects").iterdir() if path.is_file()}
            setup = archive.get_by_role("link", name="Set up in Live Events")
            href = setup.get_attribute("href")
            setup.click()
            expect(operator.locator("#eventEditorHeading")).to_have_text("New event")
            expect(operator.locator('input[name="title"]')).to_have_value("Council replay archive")
            operator.locator('input[name="title"]').fill("Locally edited council series")
            with operator.expect_request(lambda request: request.method == "POST" and request.url.endswith(endpoint)) as save:
                operator.get_by_role("button", name="Save event").click()
            expect(operator.locator("#newEventForm")).to_be_hidden()
            payload = save.value.post_data_json

            events = self.client.get(endpoint + query, headers=self.auth).json["events"]
            saved, = events
            self.assertEqual("Locally edited council series", saved["event"]["title"])
            self.assertEqual("private", saved["event"]["visibility"])
            self.assertIsNone(saved["embed"])
            self.assertEqual(404, self.client.get(saved["watch"]).status_code)
            self.assertEqual(["2030-01-07T17:00:00+00:00", "2030-01-09T17:00:00+00:00",
                              "2030-01-21T17:00:00+00:00", "2030-01-23T17:00:00+00:00"],
                             [entry["start"] for entry in saved["occurrences"]])

            duplicate = self.client.post(endpoint, headers=self.auth, json={**payload, "title": "Duplicate"})
            self.assertEqual(200, duplicate.status_code)
            self.assertEqual((saved["id"], saved["revision"]), (duplicate.json["id"], duplicate.json["revision"]))
            unavailable = self.client.post(endpoint, headers=self.auth, json={**payload, "vimeo_event": "999"})
            self.assertEqual(409, unavailable.status_code)
            self.assertEqual(403, self.client.post(endpoint, json=payload).status_code)

            operator.goto(self.base + "/operator/migration")
            expect(operator.locator("#status")).to_have_text("transferred", timeout=15000)
            archive.locator("summary").click()
            target = archive.get_by_role("link", name="Open saved event")
            expect(target).to_have_attribute("href", f"/operator/live-events?event={saved['id']}")
            target.click()
            expect(operator.locator("#eventEditorHeading")).to_have_text("Edit event")
            expect(operator.locator('input[name="title"]')).to_have_value(saved["event"]["title"])

            operator.goto(self.base + href)
            expect(operator.locator("#eventEditorHeading")).to_have_text("Edit event")
            self.source.council_archive_title = "Updated Vimeo council title"
            operator.goto(self.base + "/operator/migration")
            operator.get_by_role("button", name="Preview transfer").click()
            expect(operator.locator("#status")).to_have_text("inventoried", timeout=15000)
            revised = operator.locator("details").filter(has=operator.get_by_text("Updated Vimeo council title"))
            revised.locator("summary").click()
            expect(revised.get_by_role("link", name="Open saved event")).to_be_visible()
            operator.get_by_role("button", name="Transfer privately").click()
            expect(operator.locator("#status")).to_have_text("transferred", timeout=15000)

        after, = self.client.get(endpoint + query, headers=self.auth).json["events"]
        self.assertEqual(saved["id"], after["id"])
        self.assertEqual(saved["revision"], after["revision"])
        self.assertEqual(saved["occurrences"], after["occurrences"])
        media_after = {path.name: checksum(path)
                       for path in (self.collection / "objects").iterdir() if path.is_file()}
        self.assertEqual(media_before, media_after)
        after_rows = list(csv.DictReader(io.StringIO(self.client.get(csv_path, headers=self.auth).text)))
        event_row = next(row for row in after_rows if row["resource"] == "live event" and row["source_id"] == "801")
        self.assertEqual(("mapped", saved["id"]), (event_row["state"], event_row["destination_id"]))

    def test_live_event_recordings(self):
        self.assertEqual(403, self.client.get("/api/migration").status_code)
        self.source.live_event_fixture = True
        self.source.live_event_denied = True
        uid = work_id("station", "vimeo", "71")
        archive_uid = work_id("station", "vimeo", "998")
        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.operator)})")
            page.goto(self.base + "/operator/migration")
            preview = page.get_by_role("button", name="Preview transfer")
            preview.click()
            expect(page.locator("#status")).to_have_text("inventoried", timeout=15000)
            expect(page.locator("#liveEventInventoryIssue")).to_contain_text("HTTP 403")
            expect(page.get_by_role("cell", name="71", exact=True)).to_be_visible()

            self.source.live_event_denied = False
            preview.click()
            expect(page.locator("#status")).to_have_text("inventoried", timeout=15000)
            event = page.locator("details").filter(has=page.get_by_text("Council replay archive", exact=False))
            event.locator("summary").click()
            expect(event.locator("li").filter(has_text="Council replay")).to_contain_text("In source inventory")
            expect(event.locator("li").filter(has_text="Archive-only meeting")).to_contain_text("In source inventory")
            expect(event.get_by_text("Owner file or video access needed")).to_be_visible()
            expect(page.get_by_text("No past streams")).to_be_visible()
            snapshot = self.client.get("/api/migration", headers=self.auth).get_json()
            recordings = snapshot["live_event_archives"][0]["recordings"]
            self.assertEqual([("71", uid), ("999", None), ("998", archive_uid)],
                             [(r["source_id"], r["work"]) for r in recordings])
            self.assertEqual('2026-11-04T01:30:45.125000+00:00', recordings[0]['streamed_on'])
            for recording in recordings[1:]:
                self.assertNotIn('streamed_on', recording)
            streamed = event.locator('li').filter(has_text='Council replay').locator('time')
            expect(streamed).to_have_attribute('datetime', '2026-11-04T01:30:45.125Z')
            expect(streamed).to_have_attribute('title', '2026-11-04T01:30:45.125000+00:00')
            self.assertIn("HTTP 404", recordings[1]["issue"])
            expect(page.get_by_role("cell", name="998", exact=True)).to_be_visible()
            self.assertNotIn("fixture-ingest-key", json.dumps(snapshot))
            self.assertEqual([], self.client.get("/api/library", headers=self.auth).get_json())

            page.get_by_role("button", name="Transfer privately").click()
            expect(page.locator("#status")).to_have_text("transferred", timeout=15000)
            event.locator("summary").click()
            old_link = event.locator("li").filter(has_text="Council replay").get_by_role("link", name="Open in Library")
            expect(old_link).to_have_attribute("href", f"/operator/videos/{uid}")
            open_link = event.locator("li").filter(has_text="Archive-only meeting").get_by_role("link", name="Open in Library")
            expect(open_link).to_have_attribute("href", f"/operator/videos/{archive_uid}")
            expect(event.get_by_text("Owner file or video access needed")).to_be_visible()
            open_link.click()
            expect(page).to_have_url(f"{self.base}/operator/videos/{archive_uid}")
            expect(page.locator("#videoHeading")).to_have_text("Archive-only meeting")
            operator_preview = page.locator("#workspacePreview")
            expect(operator_preview).to_be_visible()
            operator_preview.evaluate("async video => { video.muted = true; await video.play(); }")
            page.wait_for_function("document.querySelector('#workspacePreview').videoWidth === 320")

            review = self.client.post(f"/api/library/work/{archive_uid}/review-links", headers=self.auth,
                                      json={"name": "Live event recording"})
            self.assertEqual(201, review.status_code, review.get_data(as_text=True))
            viewer = browser.new_page()
            self.assertEqual(404, viewer.request.get(self.base + f"/watch/work/{archive_uid}").status)
            viewer.goto(self.base + review.get_json()["path"])
            video = viewer.locator("#reviewTourPlayer")
            expect(video).to_be_visible()
            video.evaluate("async video => { video.muted = true; await video.play(); }")
            viewer.wait_for_function("""() => {
                const video = document.querySelector('#reviewTourPlayer');
                return video.videoWidth === 320 && video.currentTime > .2;
            }""")

    def test_migrated_recordings_play_in_recurring_event(self):
        self.source.live_event_fixture = True
        start = (datetime.now(timezone.utc) - timedelta(hours=28)).replace(second=0, microsecond=0)
        end = start + timedelta(minutes=10)
        first_day, last_day = start.date().isoformat(), (start + timedelta(days=2)).date().isoformat()
        archive = work_id("station", "vimeo", "998")
        council = work_id("station", "vimeo", "71")
        title = "Migrated recurring replay"
        with sync_playwright() as playwright, chromium(
            playwright, args=["--autoplay-policy=no-user-gesture-required"],
        ) as browser:
            producer = browser.new_page()
            producer.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.operator)})")
            producer.goto(self.base + "/operator/migration")
            producer.get_by_role("button", name="Preview transfer").click()
            expect(producer.locator("#status")).to_have_text("inventoried", timeout=15000)
            producer.get_by_role("button", name="Transfer privately").click()
            expect(producer.locator("#status")).to_have_text("transferred", timeout=15000)

            audio = f"/api/library/work/{archive}/audio-tracks"
            version = self.client.get(audio, headers=self.auth).get_json()["version"]
            companion = make_media(self.collection / "spanish-fixture.wav", 880)
            with companion.open("rb") as stream:
                uploaded = self.client.post(audio, headers=self.auth, data=dict(
                    language="es", kind="dubbed", version=version, track=(stream, companion.name),
                ))
            self.assertEqual(200, uploaded.status_code, uploaded.text)
            alternate_digest = uploaded.get_json()["tracks"][0]["digest"]

            created = self.client.post(f"/api/live-events?from={first_day}&to={last_day}", headers=self.auth, json=dict(
                title=title, slug="migrated-recurring-replay", visibility="private", type="live",
                latency="standard", save_replay=True, vimeo_event="801", schedule=dict(
                    timezone="UTC", repeat="days", interval=1, count=2,
                    start=start.strftime("%Y-%m-%dT%H:%M"), end=end.strftime("%Y-%m-%dT%H:%M")),
            ))
            self.assertEqual(201, created.status_code, created.get_data(as_text=True))
            event = created.get_json()
            first, second = [entry["id"] for entry in event["occurrences"]]
            base_path = f"/api/live-events/{event['id']}"
            first_replay = f"{base_path}/{first}/imported-replay"
            second_replay = f"{base_path}/{second}/imported-replay"
            self.assertEqual(200, self.client.put(base_path + "/playlist", headers=self.auth,
                             json=dict(enabled=True, autoplay_next=False, loop=False)).status_code)

            def replay_report():
                response = self.client.get("/api/migration/resources.csv", headers=self.auth)
                self.assertEqual(200, response.status_code, response.text)
                return {row["source_id"]: row for row in csv.DictReader(io.StringIO(response.text))
                        if row["resource"] == "event replay"}

            self.assertEqual("requires manual attachment", replay_report()["998"]["state"])
            self.assertEqual("owner file or source access needed", replay_report()["999"]["state"])
            choices = self.client.get(first_replay, headers=self.auth).get_json()["choices"]
            by_work = {item["work"]: item for item in choices}
            chosen = by_work[archive]
            producer.goto(self.base + "/operator/live-events")
            producer.locator("#calendarFirst").fill(first_day)
            producer.locator("#calendarLast").fill(last_day)
            producer.get_by_role("button", name="Apply dates").click()
            producer.get_by_role("button", name=f"Open production for {title}", exact=False).first.click()
            producer.get_by_text("Imported replay", exact=True).click()
            select = producer.get_by_label("Vimeo recording")
            expect(select).to_be_enabled()
            select.select_option(label=chosen["title"])
            producer.get_by_role("button", name="Attach replay").click()
            expect(producer.locator("#importedReplayStatus")).to_contain_text("Replay released.")
            self.assertEqual(chosen, self.client.get(first_replay, headers=self.auth).get_json()["attachment"])
            self.assertEqual(200, self.client.put(first_replay, headers=self.auth,
                             json={key: chosen[key] for key in ("work", "digest")}).status_code)
            self.assertEqual(409, self.client.put(first_replay, headers=self.auth,
                             json=dict(work=council, digest=chosen["digest"])).status_code)

            policy = self.client.put("/api/policy/replay", headers=self.auth, json=dict(required=True))
            self.assertEqual(200, policy.status_code, policy.get_data(as_text=True))
            gated = self.client.put(second_replay, headers=self.auth,
                                    json=dict(work=council, digest=by_work[council]["digest"]))
            self.assertEqual("archive_pending", gated.get_json()["state"])
            replays = replay_report()
            self.assertEqual(("attached", "801", event["id"], event["occurrences"][0]["start"]),
                             tuple(replays["998"][column] for column in
                                   ("state", "source_collection_id", "destination_collection_id",
                                    "destination_occurrence_utc")))
            self.assertEqual("pending approval", replays["71"]["state"])
            self.assertEqual(event["occurrences"][1]["start"], replays["71"]["destination_occurrence_utc"])

            actions = self.client.get("/api/actions", headers=self.auth).get_json()
            gate, = [item["id"] for item in actions if item["step"] == "replay"]

            invitation = self.client.post("/api/team/invitations", headers={**self.auth, "X-CuePorch-Team": "1"},
                                          json=dict(email="replay-viewer@example.com", role="viewer"))
            self.assertEqual(201, invitation.status_code, invitation.get_data(as_text=True))
            code = invitation.get_json()["path"].split("#", 1)[1]
            viewer = browser.new_page()
            joined = viewer.request.post(self.base + "/api/team/join", headers={"X-CuePorch-Team": "1"},
                                         data=dict(invitation=code, name="Viewer", password="viewer-password"))
            self.assertEqual(201, joined.status, joined.text())
            watch = self.base + event["watch"]
            first_watch = f"{watch}?occurrence={first}"
            self.assertEqual(404, producer.request.get(first_watch).status)
            viewer.goto(first_watch)
            expect(viewer.locator("#eventStatus")).to_have_text("Replay")
            playlist = viewer.get_by_label("Choose a broadcast")
            expect(playlist.locator("option:not([disabled])")).to_have_count(1)
            playback = viewer.locator("#eventPlayer video")
            playback.evaluate("async video => { video.muted = true; await video.play(); }")
            viewer.wait_for_function("""() => {
                const video = document.querySelector('#eventPlayer video');
                return video.videoWidth === 320 && video.currentTime > .2;
            }""")
            media = playback.evaluate("video => video.currentSrc")
            self.assertTrue(media.endswith("/replay.mp4"), media)
            ranged = viewer.request.get(media, headers={"Range": "bytes=0-31"})
            self.assertEqual(206, ranged.status)
            self.assertEqual(32, len(ranged.body()))
            self.assertIn("no-store", ranged.headers["cache-control"])
            self.assertEqual(404, producer.request.get(media).status)
            audio_choice = viewer.get_by_role("combobox", name="Audio track")
            expect(audio_choice.locator("option:checked")).to_have_text("Original audio")
            audio_choice.select_option(label="es · Dubbed audio")
            viewer.wait_for_function("digest => document.querySelector('#eventPlayer video').currentSrc.endsWith(digest + '.mp4')",
                                     arg=alternate_digest)
            hear_frequency(viewer, 880)
            alternate = playback.evaluate("video => video.currentSrc")
            self.assertEqual(404, producer.request.get(alternate).status)

            decision = self.client.post(f"/api/actions/{gate}/decision", headers=self.auth, json=dict(decision="approve"))
            self.assertEqual(204, decision.status_code, decision.get_data(as_text=True))
            expect(playlist.locator("option:not([disabled])")).to_have_count(2, timeout=15000)
            playlist.select_option(str(second))
            viewer.wait_for_function("(opens) => new URL(location.href).searchParams.get('occurrence') === opens",
                                     arg=str(second))
            expect(viewer.locator("#eventStatus")).to_have_text("Replay", timeout=15000)
            viewer.wait_for_function("""() => {
                const video = document.querySelector('#eventPlayer video');
                return video && video.currentSrc;
            }""")
            second_media = viewer.locator("#eventPlayer video").evaluate("video => video.currentSrc")
            trashed = self.client.post("/api/library/recently-deleted", headers=self.auth,
                                       json=dict(kind="work", items=[council]))
            self.assertEqual(202, trashed.status_code, trashed.get_data(as_text=True))
            self.assertEqual(404, viewer.request.get(second_media).status)
            expect(viewer.locator("#eventStatus")).to_have_text("The replay is unavailable", timeout=15000)
            expect(viewer.locator("#eventPlayer video")).to_have_count(0)

            producer.get_by_role("button", name="Withdraw this occurrence").click()
            expect(producer.locator("#eventsStatus")).to_have_text("Occurrence withdrawn.")
            self.assertEqual(404, viewer.request.get(media).status)
            self.assertEqual(404, viewer.request.get(alternate).status)
            library = self.client.get("/api/library", headers=self.auth).get_json()
            self.assertIn(archive, {item["id"] for item in library})
            replays = replay_report()
            self.assertEqual("withdrawn", replays["998"]["state"])
            self.assertEqual("attached media unavailable", replays["71"]["state"])
            producer.goto(self.base + "/operator/migration")
            panel = producer.locator("details").filter(has=producer.get_by_text("Council replay archive", exact=False))
            panel.locator("summary").click()
            expect(panel).to_contain_text("withdrawn")
            expect(panel).to_contain_text("attached media unavailable")

    def test_migrated_creator_profile_starts_private(self):
        self.source.profile_fixture = True
        self.assertEqual(403, self.client.get("/api/migration/profile").status_code)
        invitation = self.client.post("/api/team/invitations", headers={**self.auth, "X-CuePorch-Team": "1"},
                                      json=dict(email="profile-admin@example.com", role="admin"))
        self.assertEqual(201, invitation.status_code, invitation.get_data(as_text=True))
        code = invitation.get_json()["path"].split("#", 1)[1]
        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            joined = page.request.post(self.base + "/api/team/join", headers={"X-CuePorch-Team": "1"},
                                       data=dict(invitation=code, name="Existing member", password="admin-password"))
            self.assertEqual(201, joined.status, joined.text())
            page.goto(self.base + "/operator/migration")
            page.locator("#key").fill(self.operator)
            page.get_by_role("button", name="Preview transfer").click()
            expect(page.locator("#status")).to_have_text("inventoried", timeout=15000)

            result = self.client.get("/api/migration", headers=self.auth).get_json()
            self.assertIs(True, result["profile_available"])
            self.assertNotIn("source_profile", result)
            self.assertEqual(403, self.client.get("/api/migration/profile").status_code)
            draft_url = self.base + "/api/migration/profile"
            team_session = {"Authorization": "Bearer team-session"}
            profile = page.request.get(draft_url, headers=team_session)
            self.assertEqual(200, profile.status, profile.text())
            self.assertIn("no-store", profile.headers["cache-control"])
            biography = "Films and exhibitions. <em>Archive</em>"
            website = "https://gallery.example.org/films"
            expected = dict(name="Gallery Archive", bio=biography, links=[website])
            self.assertEqual(expected, profile.json())

            page.get_by_role("link", name="Set up creator profile").click()
            form = page.locator("#creatorForm")
            expect(form.locator('[name="name"]')).to_have_value("Gallery Archive")
            expect(form.locator('[name="bio"]')).to_have_value(biography)
            expect(form.locator('[name="links"]')).to_have_value(website)
            expect(form.locator('[name="handle"]')).to_have_value("")
            expect(form.locator('[name="visible"]')).not_to_be_checked()
            api = self.base + "/api/team/profile"
            self.assertEqual("", page.request.get(api).json()["revision"])
            form.locator('[name="handle"]').fill("gallery-archive")
            save = page.get_by_role("button", name="Save creator profile")
            save.click()
            expect(page.locator("#creatorStatus")).to_have_text("Creator profile saved.")
            self.assertEqual(404, self.client.get("/creators/gallery-archive").status_code)
            self.assertIs(False, page.request.get(api).json()["visible"])

            form.locator('[name="bio"]').fill("Local edits")
            save.click()
            expect(page.locator("#creatorStatus")).to_have_text("Creator profile saved.")
            page.goto(self.base + "/team/profile?fromVimeo=1")
            expect(form.locator('[name="bio"]')).to_have_value("Local edits")
            expect(page.locator("#creatorStatus")).to_have_text("Your existing creator profile was left as saved.")

    def test_vimeo_schedule_reconstruction(self):
        self.source.live_event_fixture = True
        self.source.event_unsupported_schedule = dict(
            start_time="2030-01-07T10:00:00-07:00", end_time="2030-01-07T11:00:00-07:00",
            time_zone="America/Denver", rrule="FREQ=HOURLY;INTERVAL=6")
        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.operator)})")
            page.goto(self.base + "/operator/migration")
            page.get_by_role("button", name="Preview transfer").click()
            expect(page.locator("#status")).to_have_text("inventoried", timeout=15000)
            unsupported = page.locator("details").filter(has=page.get_by_text("No past streams", exact=False))
            unsupported.locator("summary").click()
            expect(unsupported).to_contain_text("Recreate the Vimeo schedule in Live Events.")
            source = page.locator("details").filter(has=page.get_by_text("Council replay archive", exact=False))
            source.locator("summary").click()
            expect(source).to_contain_text("Vimeo reports required registration.")
            source.get_by_role("link", name="Set up in Live Events").click()
            form = page.locator("#newEventForm")
            for name, value in dict(title="Council replay archive", description="Recurring council meeting",
                                    timezone="America/Denver", start="2030-01-07T10:00", end="2030-01-07T11:00",
                                    repeat="weeks", interval="2", count="4", visibility="private", embed_mode="disabled",
                                    latency="low", method="encoder").items():
                expect(form.locator(f'[name="{name}"]')).to_have_value(value)
            expect(form.locator('[name="chat"]')).to_be_checked()
            expect(form.locator('[name="captions"]')).to_be_checked()
            expect(form.locator('[name="registration"]')).not_to_be_checked()
            expect(form.locator('[name="dvr_seconds"]')).to_have_value("0")
            expect(form.locator('[name="caption_language"]')).to_have_value("fr")
            self.assertEqual([], self.client.get("/api/live-events", headers=self.auth).get_json()["events"])
            with page.expect_response(lambda response: response.request.method == "POST"
                                      and response.url.endswith("/api/live-events")) as saved:
                form.get_by_role("button", name="Save event", exact=True).click()
            self.assertEqual(201, saved.value.status)
            calendar = self.client.get("/api/live-events?from=2030-01-01&to=2030-01-31", headers=self.auth).get_json()
            event, = calendar["events"]
            settings = event["event"]
            self.assertIs(True, settings["setup"]["chat"]["enabled"])
            self.assertEqual(dict(enabled=True, language="fr"), settings["setup"]["captions"])
            self.assertEqual(0, settings["dvr_seconds"])
            registration = self.client.get(f"/api/live-events/{event['id']}/registration", headers=self.auth).get_json()
            self.assertIs(False, registration["settings"]["enabled"])
            self.assertEqual("private", event["event"]["visibility"])
            self.assertEqual("disabled", event["event"]["embed_policy"]["mode"])
            self.assertEqual([0, 2], event["event"]["schedule"]["weekdays"])
            self.assertEqual([f"2030-01-{date}T17:00:00+00:00" for date in ("07", "09", "21", "23")],
                             [row["start"] for row in event["occurrences"]])
            self.assertIsNone(event["embed"])
            self.assertEqual(404, self.client.get(event["watch"]).status_code)

            check_vimeo_event_reconstruction(page, self.base, self.auth)

    def test_vimeo_annual_event_recovers_exact_occurrences(self):
        self.source.live_event_fixture = True
        endpoint = "/api/live-events"
        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.operator)})")
            page.goto(self.base + "/operator/migration")
            page.get_by_role("button", name="Preview transfer").click()
            expect(page.locator("#status")).to_have_text("inventoried", timeout=15000)
            source = page.locator("details").filter(has=page.get_by_text("No past streams", exact=False))
            source.locator("summary").click()
            source.get_by_role("link", name="Set up in Live Events").click()
            form = page.locator("#newEventForm")
            for name, value in dict(title="No past streams", description="Archive open house",
                                    timezone="America/Denver", start="2030-01-07T10:00",
                                    end="2030-01-07T11:00", repeat="months", interval="12",
                                    visibility="private", embed_mode="disabled").items():
                expect(form.locator(f'[name="{name}"]')).to_have_value(value)
            with page.expect_response(lambda response: response.request.method == "POST"
                                      and response.url.endswith(endpoint)) as saved:
                form.get_by_role("button", name="Save event", exact=True).click()
            self.assertEqual(201, saved.value.status, saved.value.text())
            recovered = saved.value.json()
            self.assertEqual("private", recovered["event"]["visibility"])
            self.assertIsNone(recovered["embed"])
            self.assertEqual(404, self.client.get(recovered["watch"]).status_code)
            for first, last, expected in (
                ("2030-01-01", "2030-01-31", "2030-01-07T17:00:00+00:00"),
                ("2031-01-01", "2031-01-31", "2031-01-07T17:00:00+00:00"),
            ):
                event, = self.client.get(f"{endpoint}?from={first}&to={last}",
                                         headers=self.auth).get_json()["events"]
                self.assertEqual((recovered["id"], [expected]),
                                 (event["id"], [entry["start"] for entry in event["occurrences"]]))

            page.goto(self.base + "/operator/migration")
            page.get_by_role("button", name="Preview transfer").click()
            expect(page.locator("#status")).to_have_text("inventoried", timeout=15000)
            source = page.locator("details").filter(has=page.get_by_text("No past streams", exact=False))
            source.locator("summary").click()
            expect(source.get_by_role("link", name="Open saved event")).to_have_attribute(
                "href", f"/operator/live-events?event={recovered['id']}")
            self.assertEqual([recovered["id"]],
                             [entry["id"] for entry in self.client.get(endpoint, headers=self.auth).get_json()["events"]])

    def test_preserves_folders_and_local_changes(self):
        local = self.client.post("/api/library/folders", headers=self.auth,
                                 json={"name": "Foundation archive", "color": "#6789ab"})
        self.assertEqual(201, local.status_code, local.get_data(as_text=True))
        local_id = local.get_json()["id"]
        gallery_work, archive_work, unfiled_work = (work_id("station", "vimeo", uid) for uid in ("71", "72", "73"))

        def folders():
            return {row["id"]: row for row in self.client.get("/api/library/folders", headers=self.auth).get_json()}

        def placements():
            return {row["id"]: row["folder"] for row in self.client.get("/api/library", headers=self.auth).get_json()}

        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.operator)})")
            page.goto(self.base + "/operator/migration")
            page.get_by_role("button", name="Preview transfer").click()
            expect(page.locator("#status")).to_have_text("inventoried", timeout=15000)
            expect(page.locator("#rows tr").filter(has=page.get_by_role("cell", name="71", exact=True))).to_contain_text(
                "Foundation archive / Gallery edits",
            )
            page.get_by_text("3 source folders", exact=True).click()
            expect(page.get_by_text("Foundation archive / Empty vault", exact=True)).to_be_visible()
            self.assertEqual({local_id}, set(folders()), "Preview must leave the Library as it was.")

            transfer = page.get_by_role("button", name="Transfer privately")
            transfer.click()
            expect(page.locator("#status")).to_have_text("transferred", timeout=15000)
            tree, assigned = folders(), placements()
            gallery, archive = assigned[gallery_work], assigned[archive_work]
            self.assertEqual(4, len(tree))
            self.assertNotEqual(local_id, archive)
            self.assertEqual(("Foundation archive", None), (tree[archive]["name"], tree[archive]["parent"]))
            self.assertEqual(("Gallery edits", "#445566", archive),
                             (tree[gallery]["name"], tree[gallery]["color"], tree[gallery]["parent"]))
            empty = next(row for row in tree.values() if row["name"] == "Empty vault")
            self.assertEqual(archive, empty["parent"])
            self.assertNotIn(empty["id"], assigned.values())
            self.assertIsNone(assigned[unfiled_work])

            viewer = browser.new_page()
            self.assertEqual(404, viewer.request.get(self.base + f"/watch/work/{gallery_work}").status)
            review = self.client.post(f"/api/library/work/{gallery_work}/review-links", headers=self.auth,
                                      json={"name": "Migrated gallery cut"})
            self.assertEqual(201, review.status_code, review.get_data(as_text=True))
            viewer.goto(self.base + review.get_json()["path"])
            video = viewer.locator("#reviewTourPlayer")
            expect(video).to_be_visible()
            video.evaluate("async video => { video.muted = true; await video.play(); }")
            viewer.wait_for_function("""() => {
                const video = document.querySelector('#reviewTourPlayer');
                return video.videoWidth === 320 && video.currentTime > .2;
            }""")

            moved = self.client.put("/api/library/placement", headers=self.auth,
                                    json={"works": [gallery_work], "folder": None})
            self.assertEqual(204, moved.status_code, moved.get_data(as_text=True))
            renamed = self.client.put(f"/api/library/folders/{archive}", headers=self.auth,
                                      json={"name": "Local archive", "color": "#123456", "parent": None})
            self.assertEqual(200, renamed.status_code, renamed.get_data(as_text=True))
            transfer.click()
            expect(page.locator("#status")).to_have_text("transferred", timeout=15000)
            after = folders()
            self.assertEqual(set(tree), set(after))
            self.assertEqual(("Local archive", "#123456"), (after[archive]["name"], after[archive]["color"]))
            self.assertEqual("Foundation archive", after[local_id]["name"])
            self.assertEqual(assigned | {gallery_work: None}, placements())
