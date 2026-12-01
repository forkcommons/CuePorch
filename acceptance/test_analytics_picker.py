import csv
from datetime import datetime, timedelta, timezone
import io
import json
import re
import secrets
import sqlite3
import unittest
import uuid
from contextlib import closing
from html import unescape
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest.mock import patch

from flask import Response, request, send_file
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from catalog import video_version_key
from installed_versions import generate_replacement
from institution import create_app
from library_analytics import record
from test_drive_import import QuietHandler, service_worker


class AnalyticsPicker(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        (self.root / "objects").mkdir()

        self.manifest = self.root / "manifest.json"
        self.manifest.write_text(
            json.dumps({"institution": "station", "schema": 1, "works": []}),
            encoding="utf-8",
        )

        self.db = self.root / "workspace.sqlite"
        self.operator = secrets.token_urlsafe(32)
        self.auth = {"Authorization": f"Bearer {self.operator}"}

        self.enterContext(
            patch.dict(
                "os.environ",
                {
                    "CUEPORCH_PUBLIC_URL": "",
                    "CUEPORCH_PEERTUBE_ORIGIN": "",
                },
            )
        )
        with patch("institution.library_worker.start", return_value=lambda: None):
            self.app = create_app(self.root, self.db, self.operator, "station")
        for name, stop in self.app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                self.addCleanup(stop)

        self.client = self.app.test_client()

        self.ids = [str(uuid.UUID(int=i + 1)) for i in range(10002)]

        # Catalog metadata is enough to exercise the picker at scale.
        works = [
            {"id": wid, "title": f"Fixture {i:05d}"}
            for i, wid in enumerate(self.ids)
        ]
        self.manifest.write_text(
            json.dumps(
                {"institution": "station", "schema": 1, "works": works}
            ),
            encoding="utf-8",
        )
        now = datetime.now(timezone.utc).timestamp()
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute(
                "INSERT INTO library_folder (id, parent, name, color) VALUES (?, ?, ?, ?)",
                ("fixture-parent", None, "Festival archive", "#3266aa"),
            )
            con.executemany(
                "INSERT INTO library_folder (id, parent, name, color) VALUES (?, ?, ?, ?)",
                [
                    ("fixture-child", "fixture-parent", "Screenings", "#3266aa"),
                    ("fixture-overflow", "fixture-parent", "Extras", "#3266aa"),
                ],
            )
            con.executemany(
                "INSERT INTO library_placement (work, folder) VALUES (?, ?)",
                [(work, "fixture-child") for work in self.ids[:10000]]
                + [(work, "fixture-overflow") for work in self.ids[10000:]],
            )
            con.executemany(
                "INSERT INTO video_analytics_session "
                "(id, work, version, surface, created, sequence, played, completed, watched, intervals) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        "fixture-session-1",
                        self.ids[9999],
                        "fixture-cut",
                        "watch",
                        now,
                        1,
                        1,
                        0,
                        1500,
                        "[[0,1500]]",
                    ),
                    (
                        "fixture-session-2",
                        self.ids[10000],
                        "fixture-cut",
                        "watch",
                        now,
                        1,
                        1,
                        0,
                        1500,
                        "[[0,1500]]",
                    ),
                ],
            )

    def test_date_report_utc_buckets_and_csv(self):
        wid = self.ids[0]
        sessions = [
            (9001, datetime(2025, 12, 28, 12, tzinfo=timezone.utc).timestamp(), 0),
            (9002, datetime(2025, 12, 29, 12, tzinfo=timezone.utc).timestamp(), 1),
            (9003, datetime(2025, 12, 29, 13, tzinfo=timezone.utc).timestamp(), 2),
            (9004, datetime(2026, 1, 1, 12, tzinfo=timezone.utc).timestamp(), 3),
        ]
        with closing(sqlite3.connect(self.db)) as conn:
            conn.executemany(
                "INSERT INTO video_analytics_session VALUES(?,?,?,?,?,?,?,?,?,?)",
                [(sid, wid, "fixture-cut", "watch", ts, seq, 1, 1, 1000, "[]") for sid, ts, seq in sessions],
            )
            conn.executemany(
                "INSERT INTO video_analytics_viewer VALUES(?,?)",
                [(sid, f"v-{sid}") for sid, _, _ in sessions],
            )
            conn.commit()
        expected = {
            "day": [("2025-12-28", 1), ("2025-12-29", 2), ("2026-01-01", 1)],
            "week": [("2025-12-22", 1), ("2025-12-29", 3)],
            "month": [("2025-12-01", 3), ("2026-01-01", 1)],
            "year": [("2025-01-01", 3), ("2026-01-01", 1)],
        }
        for period, buckets in expected.items():
            opts = {"from": "2025-12-28", "to": "2026-01-01", "period": period, "videos": [wid]}
            result = self.client.post("/api/analytics/date-report", headers=self.auth, json=opts).get_json()
            self.assertEqual(buckets, [(r["category"], r["views"]) for r in result["rows"]])
            totals = result["totals"]
            self.assertEqual((4, 4, 4, 4, 1), tuple(totals[k] for k in ("views", "impressions", "unique_viewers", "watched_seconds", "average_watched_seconds")))
            text = self.client.post("/api/analytics/date-report?format=csv", headers=self.auth, json=opts).get_data(as_text=True)
            csv_rows = list(csv.DictReader(io.StringIO(text)))
            self.assertEqual(buckets, [(r["date"], int(r["views"])) for r in csv_rows])

    def test_engagement_counts_replayed_passages_and_skips_seek_gaps(self):
        work = {"id": self.ids[0], "title": "Repeat", "duration_seconds": 8, "files": []}
        self.manifest.write_text(
            json.dumps({"institution": "station", "schema": 1, "works": [work]}), encoding="utf-8",
        )
        media = generate_replacement(self.root / "retention.mp4", width=320, seconds=8)

        @self.app.get("/fixture-media")
        def fixture_media():
            return send_file(media, conditional=True)

        @self.app.get("/fixture-player")
        def fixture_player():
            return Response(
                '<video data-analytics="/fixture-observe" src="/fixture-media" muted></video>'
                '<script src="/static/ui/playback_analytics.js" type="module"></script>',
                mimetype="text/html",
            )

        @self.app.post("/fixture-observe")
        def fixture_observe():
            with closing(sqlite3.connect(self.db)) as connection, connection:
                record(connection, work, "repeat-session", "watch", request.get_json())
            return "", 204

        server = make_server("127.0.0.1", 0, self.app, threaded=True, request_handler=QuietHandler)
        self.enterContext(service_worker(server))
        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()

            def observation(response, *, finished):
                return (
                    response.url.endswith("/fixture-observe")
                    and response.request.method == "POST"
                    and response.request.post_data_json["completed"] == finished
                    and response.request.post_data_json["watched"] > 0
                )

            page.goto(f"http://127.0.0.1:{server.server_port}/fixture-player")
            video = page.locator("video")
            page.wait_for_function("document.querySelector('video').videoWidth === 320", timeout=5000)

            def seek(seconds):
                video.evaluate("""(video, seconds) => new Promise(resolve => {
                    video.addEventListener("seeked", resolve, {once: true});
                    video.currentTime = seconds;
                })""", seconds)

            def play_and_pause():
                video.evaluate("video => video.play()")
                page.wait_for_function("document.querySelector('video').currentTime >= 2.5", timeout=5000)
                with page.expect_response(lambda response: observation(response, finished=False)) as response:
                    video.evaluate("video => video.pause()")
                self.assertEqual(204, response.value.status)

            play_and_pause()
            seek(1)
            play_and_pause()
            seek(5.5)
            with page.expect_response(lambda response: observation(response, finished=True)) as response:
                video.evaluate("video => video.play()")
            self.assertEqual(204, response.value.status)
            self.assertTrue(video.evaluate("video => video.ended"))

        response = self.client.post("/api/analytics/engagement-report", headers=self.auth, json={"videos": [work["id"]]})
        self.assertEqual(200, response.status_code)
        result = response.get_json()
        totals = result["totals"]
        self.assertEqual((1, 1, 1), (totals["views"], totals["measured"], totals["finishes"]))
        self.assertEqual((2, 0, 1), tuple(totals["points"][str(point)] for point in (25, 50, 100)))
        self.assertEqual((2, 0, 1), tuple(result["retention"][point] for point in (25, 50, 100)))

    def test_managed_folder_analytics_and_revocation(self):
        self.manifest.write_text(json.dumps({"institution": "station", "schema": 1, "works": []}), encoding="utf-8")
        clip = generate_replacement(self.root / "folder.mp4", width=320)

        def folder(name, parent=None):
            response = self.client.post("/api/library/folders", headers=self.auth,
                                        json={"name": name, "color": "#3266aa", "parent": parent})
            self.assertEqual(201, response.status_code, response.get_data(as_text=True))
            return response.json["id"]

        def upload(name, target):
            with clip.open("rb") as stream:
                response = self.client.post("/api/library/uploads", headers=self.auth,
                                            data={"file": (stream, name), "upload_id": uuid.uuid4().hex})
            self.assertEqual(201, response.status_code, response.get_data(as_text=True))
            work = response.json["id"]
            placed = self.client.put("/api/library/placement", headers=self.auth, json={"works": [work], "folder": target})
            self.assertEqual(204, placed.status_code)
            return work

        first, second = folder("First Archive"), folder("Second Archive")
        child = folder("Screenings", first)
        a, b = upload("First video.mp4", child), upload("Second video.mp4", second)
        now = datetime.now(timezone.utc).timestamp()
        with closing(sqlite3.connect(self.db)) as con, con:
            con.executemany("INSERT INTO video_analytics_session VALUES(?,?,?,?,?,?,?,?,?,?)", [
                ("a-1", a, "cut", "watch", now, 1, 1, 0, 1100, "[[0,1100]]"),
                ("a-2", a, "cut", "watch", now, 1, 1, 0, 1200, "[[0,1200]]"),
                ("b-1", b, "cut", "watch", now, 1, 1, 0, 1300, "[[0,1300]]"),
            ])

        team = {"X-CuePorch-Team": "1"}
        admin = self.auth | team
        browser_report = "/team/folders/{}/analytics"
        api = "/api/team/folders/{}/analytics"
        marker = {"Authorization": "Bearer team-session"}
        server = make_server("127.0.0.1", 0, self.app, threaded=True, request_handler=QuietHandler)
        self.enterContext(service_worker(server))
        base = f"http://127.0.0.1:{server.server_port}"

        def invite(viewer, name, role="contributor"):
            response = self.client.post("/api/team/invitations", headers=admin,
                                        json={"email": name + "@example.test", "role": role})
            assert response.status_code == 201
            joined = viewer.request.post(base + "/api/team/join", headers=team, data={
                "invitation": response.json["path"].split("#", 1)[1],
                "name": name, "password": "fixture-long-password",
            })
            assert joined.status == 201, joined.text()
            return joined.json()["id"]

        def grant(member, target, permission):
            path = f"/api/team/members/{member}/folders/{target}"
            return self.client.put(path, headers=admin, json={"permission": permission}).status_code

        with sync_playwright() as playwright, chromium(playwright) as browser:
            first_user, second_user, viewer = [browser.new_context() for _ in range(3)]
            first_id, second_id = invite(first_user, "first"), invite(second_user, "second")
            viewer_id = invite(viewer, "viewer", "viewer")
            assert grant(first_id, first, "manage") == 204
            assert grant(first_id, second, "edit") == 204
            assert grant(viewer_id, first, "manage") == 400
            group = self.client.post("/api/team/groups", headers=admin, json={
                "name": "Second staff", "members": [second_id, viewer_id], "folders": [second],
                "manage_folders": [second],
            })
            assert group.status_code == 201, group.get_data(as_text=True)
            assert viewer.request.get(base + browser_report.format(second)).status == 404
            assert first_user.request.get(base + f"/api/team/video/{a}/analytics", headers=marker).status == 200
            assert first_user.request.get(base + f"/api/team/video/{b}/analytics", headers=marker).status == 404
            assert second_user.request.get(base + f"/api/team/video/{b}/analytics", headers=marker).status == 200
            assert second_user.request.get(base + browser_report.format(first)).status == 404
            assert first_user.request.get(base + api.format(second) + "/videos").status == 404
            assert first_user.request.post(base + "/api/analytics/video-report", data={}).status == 403

            page = first_user.new_page()
            page.goto(base + "/team")
            first_link = page.get_by_role("link", name="First Archive analytics", exact=True)
            expect(first_link).to_be_visible()
            expect(page.get_by_role("link", name="Second Archive analytics")).to_have_count(0)
            page.get_by_role("button", name="Create subfolder · First Archive", exact=True).click()
            dialog = page.get_by_role("dialog", name="Create subfolder · First Archive")
            dialog.get_by_label("Name").fill("Empty folder")
            dialog.get_by_role("button", name="Save folder").click()
            empty_link = page.get_by_role("link", name="First Archive / Empty folder analytics")
            expect(empty_link).to_be_visible()
            empty_path = empty_link.get_attribute("href")
            empty_report = first_user.request.post(base + "/api" + empty_path + "/video-report", data={})
            assert empty_report.status == 200, empty_report.text()
            assert empty_report.json()["totals"]["views"] == 0
            forbidden_creation = first_user.request.post(base + f"/api/team/folders/{second}/subfolders",
                headers=team, data={"name": "Foreign", "color": "#123456"})
            assert forbidden_creation.status == 404
            first_link.click()
            expect(page.locator("#reportRows")).to_contain_text("First video")
            expect(page.locator("#reportRows")).not_to_contain_text("Second video")
            expect(page.locator("#reportKey")).to_be_hidden()
            with page.expect_download() as download:
                page.get_by_role("button", name="Download CSV").click()
            rows = list(csv.DictReader(io.StringIO(download.value.path().read_text(encoding="utf-8"))))
            assert [(row["video_id"], row["views"]) for row in rows] == [(a, "2")]
            assert first_user.request.post(base + api.format(first) + "/device-report", data={"videos": [b]}).status == 404
            assert first_user.request.post(base + api.format(first) + "/video-report",
                                           data={"compare": [[b, ""]]}).status == 422
            assert first_user.request.post(base + api.format(first) + "/bandwidth-report", data={}).status == 404
            second_report = second_user.request.post(base + api.format(second) + "/date-report", data={})
            assert second_report.json()["totals"]["views"] == 1

            empty_id = empty_path.split("/")[-2]
            move_url = base + "/api/team/folders/placement"
            delete_url = base + "/api/team/folders/recently-deleted"
            writer = team | marker
            assert first_user.request.put(move_url, headers=writer, data={"works": [a], "folder": second}).status == 404
            assert first_user.request.put(move_url, headers=writer, data={"works": [b], "folder": first}).status == 404
            assert first_user.request.post(delete_url, headers=writer, data={"kind": "work", "items": [b]}).status == 404
            assert first_user.request.post(delete_url, headers=writer, data={"kind": "folder", "items": [first]}).status == 404

            page.goto(base + "/team")
            page.get_by_role("button", name="Edit folder · First Archive / Empty folder", exact=True).click()
            dialog = page.get_by_role("dialog", name="Edit folder · First Archive / Empty folder")
            dialog.get_by_label("Name").fill("Overflow")
            dialog.get_by_role("button", name="Save folder").click()
            expect(page.get_by_role("link", name="First Archive / Overflow analytics")).to_be_visible()
            video = page.locator("#teamVideos li").filter(has_text="First video")
            video.get_by_role("combobox").select_option(empty_id)
            video.get_by_role("button", name="Move video", exact=True).click()
            expect(video.get_by_role("combobox").locator(f"option[value='{empty_id}']")).to_have_count(0)
            child_report = first_user.request.post(base + api.format(child) + "/video-report", data={})
            assert child_report.json()["totals"]["views"] == 0
            overflow = first_user.request.post(base + api.format(empty_id) + "/video-report", data={})
            assert overflow.json()["totals"]["views"] == 2
            video.get_by_role("combobox").select_option(child)
            video.get_by_role("button", name="Move video", exact=True).click()
            expect(video.get_by_role("combobox").locator(f"option[value='{child}']")).to_have_count(0)

            page.once("dialog", lambda confirmation: confirmation.accept())
            page.get_by_role("button", name="Delete subfolder · First Archive / Overflow", exact=True).click()
            expect(page.get_by_role("link", name="First Archive / Overflow analytics")).to_have_count(0)
            assert first_user.request.get(base + browser_report.format(empty_id)).status == 404
            first_link.click()
            expect(page.locator("#reportRows")).to_contain_text("First video")
            assert grant(first_id, first, "edit") == 204
            assert first_user.request.get(base + f"/team/video/{a}").status == 200
            assert first_user.request.get(base + f"/api/team/video/{a}/analytics", headers=marker).status == 404
            assert first_user.request.get(base + api.format(child) + "/videos").status == 404
            page.get_by_role("button", name="Apply filters").click()
            expect(page.locator("#reportStatus")).to_contain_text("no longer have access")
            expect(page.locator("#analyticsDashboard")).to_be_hidden()
            assert self.client.delete(f"/api/team/members/{first_id}/folders/{first}", headers=admin,
                                      json={}).status_code == 204
            assert first_user.request.get(base + f"/team/video/{a}").status == 404
            assert second_user.request.post(delete_url, headers=writer, data={"kind": "work", "items": [b]}).status == 202
            assert second_user.request.get(base + f"/team/video/{b}").status == 404
            assert second_user.request.post(base + api.format(second) + "/video-report",
                                            data={}).json()["totals"]["views"] == 0
            group_path = "/api/team/groups/" + group.json["id"]
            assert self.client.delete(group_path, headers=admin,
                                      json={"revision": group.json["revision"]}).status_code == 204
            assert second_user.request.get(base + browser_report.format(second)).status == 404


    def test_team_analytics_reports(self):
        now = datetime.now(timezone.utc).timestamp()
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executemany(
                "INSERT INTO team_member (id,email,name,role,password_hash,joined,removed) VALUES (?,?,?,?,?,?,?)",
                [
                    ("alice", "a@example.test", "Alice", "viewer", "test", now, None),
                    ("bob", "b@example.test", "Bob", "viewer", "test", now, now),
                ],
            )
            conn.execute('INSERT INTO team_analytics_setting VALUES(1, "fixture-cycle")')
            for sid, watched, interval in (
                ("a1", 6000, [0, 6000]),
                ("a2", 7000, [3000, 10000]),
                ("b1", 10000, [0, 10000]),
            ):
                conn.execute(
                    "INSERT INTO video_analytics_session (id,work,version,surface,created,sequence,played,completed,watched,intervals) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (sid, self.ids[0], "cut", "watch", now, 1, 1, 0, watched, json.dumps([interval])),
                )
            conn.executemany(
                "INSERT INTO team_analytics_view (session,member,duration_ms) VALUES (?,?,?)",
                [("a1", "alice", 10000), ("a2", "alice", 10000), ("b1", "bob", 10000)],
            )

        member_report = self.client.get("/api/team/analytics?group=member", headers=self.auth)
        self.assertEqual(200, member_report.status_code)
        members = {row["id"]: row for row in member_report.get_json()["summary"]}
        alice = members["alice"]
        assert alice["net_seconds"] == 10
        self.assertAlmostEqual(.65, alice["avg_watched_fraction"])
        assert alice["completions"] == 0
        bob = members["bob"]
        assert bob["removed"] == now
        assert bob["completions"] == 1

        videos = self.client.get("/api/team/analytics?group=video", headers=self.auth).get_json()["summary"]
        assert len(videos) == 1
        assert videos[0]["viewers"] == 2
        assert videos[0]["net_seconds"] == 20
        assert videos[0]["views"] == 3

        pair = self.client.get("/api/team/analytics?member=alice", headers=self.auth).get_json()["rows"]
        self.assertEqual(1, len(pair))
        self.assertEqual(13, pair[0]["watched_seconds"])

        server = make_server("127.0.0.1", 0, self.app, threaded=True, request_handler=QuietHandler)
        self.enterContext(service_worker(server))
        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.operator)})")
            page.set_viewport_size({"width": 1280, "height": 900})
            page.goto(f"http://127.0.0.1:{server.server_port}/team/analytics")
            rows = page.locator("#teamAnalyticsRows tr")
            page.locator("#teamAnalyticsGroup").select_option("video")
            expect(rows).to_have_count(1)
            expect(rows).to_contain_text("Fixture 00000")
            expect(page.locator("#teamAnalyticsTotals")).to_contain_text("3")
            page.locator("#teamAnalyticsGroup").select_option("member")
            expect(rows).to_have_count(2)
            expect(rows.get_by_role("button", name="Alice", exact=True)).to_be_visible()
            expect(rows.get_by_role("button", name="Bob (removed)", exact=True)).to_be_visible()
            expect(page.locator("#teamAnalyticsTotals")).to_contain_text("3")
            page.locator("#teamAnalyticsRows").get_by_role("button", name="Alice").click()
            expect(rows).to_have_count(1)
            expect(rows).to_contain_text("Fixture 00000")
            expect(rows).to_contain_text("100%")
            with page.expect_download() as dl:
                page.get_by_role("button", name="Download CSV").click()
            reader = csv.DictReader(io.StringIO(dl.value.path().read_text(encoding="utf-8")))
            assert reader.fieldnames and "Email" in reader.fieldnames
            detail = list(reader)
            self.assertEqual(1, len(detail))
            self.assertEqual("a@example.test", detail[0]["Email"])
            self.assertEqual("100.00%", detail[0]["Net percent completed"])

    def test_team_analytics_excludes_deleted_and_expired_views(self):
        current = datetime.now(timezone.utc)
        expired = current - timedelta(days=366 * 5 + 1)
        now, stale = current.timestamp(), expired.timestamp()
        member, ok, gone = "m1", self.ids[0], self.ids[1]
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("INSERT INTO team_member VALUES(?,?,?,?,?,?,?)",
                         (member, "a@b.c", "A", "member", "x", now, None))
            conn.execute('INSERT INTO team_analytics_setting VALUES(1,"a")')
            conn.executemany(
                "INSERT INTO video_analytics_session VALUES(?,?,?,?,?,?,?,?,?,?)",
                [("s1", ok, 1, "watch", now - 100, 1, 1, 0, 95000, "[[0,95000]]"),
                 ("s2", ok, 2, "watch", now - 200, 1, 1, 1, 96000, "[[0,96000]]"),
                 ("s3", ok, 3, "watch", stale, 1, 1, 1, 100000, "[[0,100000]]"),
                 ("s4", gone, 1, "watch", now - 50, 1, 1, 1, 100000, "[[0,100000]]")])
            conn.executemany("INSERT INTO team_analytics_view VALUES(?,?,?)",
                             [("s1", member, 100000), ("s2", member, 100000),
                              ("s3", member, 100000), ("s4", member, 100000)])
            conn.execute("INSERT INTO library_deletion VALUES(?,?,?,?,?,?,?,?,?)",
                         ("d1", "work", gone, "T", "actor", now, "done", None, now))
            conn.execute("INSERT INTO library_deleted_item VALUES(?,?,?)",
                         ("work", gone, "d1"))
        r = self.client.get(f"/api/team/analytics?group=video&from={expired.date().isoformat()}", headers=self.auth)
        assert r.status_code == 200
        rows = r.get_json()["rows"]
        self.assertEqual([ok], [row["work"] for row in rows])
        row = rows[0]
        assert row["views"] == 2
        assert row["completions"] == 1
        self.assertEqual(191, row["net_seconds"])
        self.assertAlmostEqual(.955, row["net_fraction"])
        self.assertAlmostEqual(.955, row["avg_watched_fraction"])

    def test_bandwidth_counts_authorized_team_media_range_only(self):
        self.manifest.write_text(json.dumps({"institution": "station", "schema": 1, "works": []}), encoding="utf-8")
        clip = generate_replacement(self.root / "team-bandwidth.mp4", width=320)
        with clip.open("rb") as stream:
            upload = self.client.post("/api/library/uploads", headers=self.auth, data={
                "file": (stream, "fixture.mp4"), "upload_id": uuid.uuid4().hex,
            })
        self.assertEqual(201, upload.status_code, upload.get_data(as_text=True))
        work = upload.get_json()["id"]
        team = {"X-CuePorch-Team": "1"}
        manager = self.auth | team
        invite = self.client.post("/api/team/invitations", headers=manager, json={
            "email": "bandwidth@example.test", "role": "viewer",
        })
        self.assertEqual(201, invite.status_code)
        viewer = self.app.test_client()
        joined = viewer.post("/api/team/join", headers=team, json={
            "invitation": invite.get_json()["path"].split("#", 1)[1],
            "name": "Meter test", "password": "fixture-long-password",
        })
        self.assertEqual(201, joined.status_code)
        grant = f"/api/team/members/{joined.get_json()['id']}/works/{work}"
        media = f"/team/video/{work}/media"
        self.assertEqual(204, self.client.put(grant, headers=manager, json={}).status_code)
        with self.app.test_client().get(media) as response:
            self.assertEqual(401, response.status_code)
        with viewer.head(media) as response:
            self.assertEqual(200, response.status_code)
        with viewer.get(media, headers={"Range": "bytes=999999999-"}) as response:
            self.assertEqual(416, response.status_code)
        with viewer.get(media, headers={"Range": "bytes=20-99"}, buffered=True) as response:
            self.assertEqual(206, response.status_code)
            self.assertEqual(80, len(response.data))
        self.assertEqual(204, self.client.delete(grant, headers=manager, json={}).status_code)
        with viewer.get(media, headers={"Range": "bytes=20-99"}) as response:
            self.assertEqual(404, response.status_code)
        report = self.client.post("/api/analytics/bandwidth-report", headers=self.auth, json={
            "videos": [work], "bandwidth_group": "video",
        })
        self.assertEqual(200, report.status_code)
        self.assertEqual({"live_bytes": 0, "vod_bytes": 80, "total_bytes": 80}, report.get_json()["totals"])

    def _bandwidth_clip(self):
        self.manifest.write_text(json.dumps({"institution": "station", "schema": 1, "works": []}), encoding="utf-8")
        clip = generate_replacement(self.root / "bandwidth.mp4", width=320)
        with open(clip, "rb") as stream:
            response = self.client.post(
                "/api/library/uploads",
                headers=self.auth,
                data={
                    "file": (stream, "fixture.mp4"),
                    "upload_id": uuid.uuid4().hex,
                    "privacy": json.dumps({"visibility": "public", "embed": "anywhere", "domains": [], "download": True}),
                },
            )
        self.assertEqual(201, response.status_code, response.get_data(as_text=True))
        work = response.get_json()["id"]
        detail = self.client.get(f"/api/library/work/{work}", headers=self.auth)
        self.assertEqual(200, detail.status_code, detail.get_data(as_text=True))
        files = detail.get_json()["files"]
        playback = next((item for item in files if item.get("role") == "playback" and item.get("format", "").lower() == "mp4"), None)
        if playback is None:
            playback = next(item for item in files if item.get("role") == "original" and item.get("format", "").lower() == "mp4")
        expected = (self.root / "objects" / playback["sha256"]).read_bytes()
        return work, expected

    def test_bandwidth_counts_review_showcase_and_watch_download_ranges(self):
        work, source = self._bandwidth_clip()
        viewer = self.app.test_client()

        def check_range(viewer, path, first, last, headers=None):
            with viewer.get(path, headers={"Range": f"bytes={first}-{last}", **(headers or {})}, buffered=True) as response:
                self.assertEqual(response.status_code, 206)
                self.assertEqual(response.get_data(), source[first:last + 1])
                self.assertEqual(
                    response.headers["Content-Range"],
                    f"bytes {first}-{last}/{len(source)}",
                )
                self.assertTrue(
                    response.headers["Content-Disposition"].startswith("attachment")
                )

            with viewer.head(path, buffered=True) as response:
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.get_data(), b"")

            with viewer.get(path, headers={"Range": f"bytes={len(source)}-"}, buffered=True) as response:
                self.assertEqual(response.status_code, 416)

        resp = self.client.post(
            f"/api/library/work/{work}/review-links",
            json={"name": "Meter review", "password": "fixture-pass", "allow_download": True},
            headers=self.auth,
        )
        assert resp.status_code == 201
        review = resp.get_json()

        version = video_version_key(
            self.client.get(f"/api/library/work/{work}", headers=self.auth).get_json()
        )
        review_media = f"{review['path']}/media/{version}"
        assert viewer.get(review_media).status_code == 403

        unlock_resp = viewer.post(
            review["path"] + "/unlock",
            data={"password": "fixture-pass"},
        )
        assert unlock_resp.status_code in (302, 303)

        download_path = review_media + "?download=1"
        check_range(viewer, download_path, 20, 49)
        check_range(viewer, download_path, 0, 4, {"Referer": "https://reviews.example/invitation/private-link"})

        delete_resp = self.client.delete(
            f"/api/library/work/{work}/review-links/{review['id']}",
            headers=self.auth,
        )
        assert delete_resp.status_code == 204
        assert viewer.get(review_media).status_code == 404

        r = self.client.post("/api/showcases", headers=self.auth)
        assert r.status_code == 201
        showcase = r.get_json()
        r = self.client.put(f"/api/showcases/{showcase['id']}", headers=self.auth, json={
            "slug": "bandwidth-fixture",
            "revision": showcase["revision"],
            "settings": showcase["settings"] | dict(title="Meter showcase", visibility="public",
                                                     videos=[work], download=True),
        })
        assert r.status_code == 200
        output = r.get_json()
        watch = output["watch"]
        r = viewer.get(watch)
        assert r.status_code == 200
        m = re.search(rb'<script type="application/json" id="showcaseContents">(.*?)</script>', r.data, re.S)
        contents = json.loads(m.group(1))
        download = contents[0]["download"]
        check_range(viewer, download, 50, 89)
        check_range(viewer, download, 0, 10)
        r = self.client.delete(f"/api/showcases/{showcase['id']}", headers=self.auth)
        assert r.status_code == 204
        assert viewer.get(download).status_code == 404

        response = viewer.get(f"/watch/work/{work}")
        self.assertEqual(response.status_code, 200)
        match = re.search(rb'data-audio-download href="([^"]+)"', response.data)
        self.assertIsNotNone(match)
        path = unescape(match.group(1).decode())
        check_range(viewer, path, 90, 149)
        check_range(viewer, path, 0, 6)

        link_api = f"/api/library/work/{work}/file-links"
        available = self.client.get(link_api, headers=self.auth).get_json()
        started = self.client.post(link_api, headers=self.auth, json={"version": available["version"]})
        self.assertEqual(started.status_code, 202, started.get_data(as_text=True))
        deadline = monotonic() + 30
        while monotonic() < deadline:
            links = self.client.get(link_api, headers=self.auth).get_json()
            if links["state"] in ("ready", "failed"):
                break
            sleep(.25)
        self.assertEqual(links["state"], "ready", links)
        [rendition] = links["files"]
        root_headers = {"Range": "bytes=0-12", "Referer": "https://publisher.example/private/list"}
        with viewer.get(rendition["download"], headers=root_headers, buffered=True) as result:
            self.assertEqual((result.status_code, len(result.data)), (206, 13))
            self.assertTrue(result.headers["Content-Disposition"].startswith("attachment"))
        with viewer.get(rendition["download"], headers=root_headers | {"Sec-GPC": "1"}, buffered=True) as result:
            self.assertEqual((result.status_code, len(result.data)), (206, 13))
        with viewer.get(rendition["download"], headers={"Range": "bytes=13-19"}, buffered=True) as result:
            self.assertEqual((result.status_code, len(result.data)), (206, 7))
        with viewer.get(rendition["play"], headers=root_headers, buffered=True) as result:
            self.assertEqual((result.status_code, len(result.data)), (206, 13))
        self.assertEqual(viewer.head(rendition["download"], headers=root_headers).status_code, 206)
        self.assertEqual(viewer.get(rendition["download"], headers={"Range": "bytes=999999999-"}).status_code, 416)
        self.assertEqual(viewer.options(rendition["download"]).status_code, 204)
        with viewer.get(links["hls"], buffered=True) as manifest:
            self.assertEqual(manifest.status_code, 200)
            self.assertTrue(manifest.data.startswith(b"#EXTM3U"))
            adaptive_bytes = len(manifest.data)
        self.assertEqual(self.client.delete(link_api, headers=self.auth, json={"id": links["id"]}).status_code, 204)
        self.assertEqual(viewer.get(rendition["download"], headers=root_headers).status_code, 404)

        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        selection = {"videos": [work], "from": today, "to": today}
        bandwidth = "/api/analytics/bandwidth-report"
        report = self.client.post(bandwidth, headers=self.auth, json=selection | {"bandwidth_group": "video"}).get_json()
        self.assertEqual(report["totals"]["live_bytes"], 0)
        bytes_served = 130 + 5 + 11 + 7 + 13 + 13 + 7 + 13 + adaptive_bytes
        self.assertEqual(report["totals"]["total_bytes"], bytes_served)
        export = self.client.post(bandwidth + "?format=csv", headers=self.auth, json=selection).get_data(as_text=True)
        self.assertEqual(list(csv.DictReader(io.StringIO(export)))[-1]["on_demand_bytes"], str(bytes_served))

        video = "/api/analytics/video-report"
        options = selection | {"group": "date", "breakdown": "surface"}
        observed = self.client.post(video, headers=self.auth, json=options)
        self.assertEqual(observed.status_code, 200, observed.get_data(as_text=True))
        self.assertEqual(observed.json["totals"]["downloads"], 4)
        self.assertEqual(observed.json["totals"]["views"], 0)
        export = self.client.post(video + "?format=csv", headers=self.auth, json=options).get_data(as_text=True)
        rows = list(csv.DictReader(io.StringIO(export)))
        self.assertEqual({row["surface"]: int(row["downloads"]) for row in rows if row["surface"]},
                         {"watch": 1, "review": 1, "showcase": 1, "file_link": 1})
        direct = self.client.post(video, headers=self.auth,
                                  json=selection | {"surface": "file_link", "group": "source"})
        self.assertEqual(direct.status_code, 200, direct.get_data(as_text=True))
        self.assertEqual(direct.json["rows"][0]["category"], "https://publisher.example")

        server = make_server("127.0.0.1", 0, self.app, threaded=True, request_handler=QuietHandler)
        self.enterContext(service_worker(server))
        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.operator)})")
            page.goto(f"http://127.0.0.1:{server.server_port}/operator/analytics")
            page.fill("[name=from]", today)
            page.fill("[name=to]", today)
            page.get_by_role("combobox", name="Playback or download surface").select_option("file_link")
            page.get_by_role("button", name="Apply filters", exact=True).click()
            downloads = page.get_by_text("Downloads", exact=True).and_(page.locator("#reportTotals dt"))
            expect(downloads.locator("xpath=following-sibling::dd")).to_have_text("1")
            with page.expect_download() as downloaded:
                page.get_by_role("button", name="Download CSV", exact=True).click()
            with downloaded.value.path().open(encoding="utf-8", newline="") as external:
                self.assertEqual([row["downloads"] for row in csv.DictReader(external)], ["1"])

    def test_report_comparison(self):
        first, second = self.ids[:2]
        title = "Shared fixture title"
        self.manifest.write_text(json.dumps({"institution": "station", "schema": 1, "works": [
            {"id": uid, "title": title} for uid in (first, second)
        ]}), encoding="utf-8")
        sessions = [
            ("cmp-first-jan1", first, 1, "Phone", "US-CO"),
            ("cmp-first-jan2", first, 2, "Desktop", "US-NY"),
            ("cmp-second-jan2", second, 2, "Phone", "US-CO"),
        ]
        with closing(sqlite3.connect(self.db)) as con, con:
            con.executemany(
                "INSERT INTO video_analytics_session VALUES(?,?,?,?,?,?,?,?,?,?)",
                [(sid, uid, "fixture-cut", "watch", datetime(2026, 1, day, 12, tzinfo=timezone.utc).timestamp(),
                  1, 1, 0, 1000, "[]") for sid, uid, day, _, _ in sessions],
            )
            con.executemany("INSERT INTO video_analytics_context VALUES(?,?,?)", [
                (sid, "https://arts.example" if device == "Phone" else "https://station.example", device)
                for sid, _, _, device, _ in sessions
            ])
            con.executemany("INSERT INTO video_analytics_region VALUES(?,?)",
                            [(sid, region) for sid, _, _, _, region in sessions])

        dates = {"from": "2026-01-01", "to": "2026-01-02"}
        for kind, key, expected in (
            ("video", [first, ""], [("2026-01-01", 1), ("2026-01-02", 1)]),
            ("video", [second, ""], [("2026-01-02", 1)]),
            ("device", ["Phone", ""], [("2026-01-01", 1), ("2026-01-02", 1)]),
            ("region", ["US-NY", ""], [("2026-01-02", 1)]),
            ("source", ["https://arts.example", ""], [("2026-01-01", 1), ("2026-01-02", 1)]),
        ):
            with self.subTest(kind=kind, key=key):
                response = self.client.post(f"/api/analytics/{kind}-report", json=dates | {"compare": [key]},
                                            headers=self.auth)
                self.assertEqual(200, response.status_code, response.get_data(as_text=True))
                data = response.get_json()
                self.assertEqual(3, data["totals"]["views"])
                self.assertEqual(key, data["comparison"][0]["key"])
                self.assertEqual(expected, [(row["period"], row["views"]) for row in data["comparison"][0]["overview"]])
        path = "/api/analytics/video-report"
        self.assertEqual(403, self.client.post(path, json=dates | {"compare": [[first, ""]]}).status_code)
        for invalid in (None, [[first, ""]] * 2, [[first, ""]] * 11, [[self.ids[2], ""]]):
            self.assertEqual(422, self.client.post(path, json=dates | {"compare": invalid},
                                                   headers=self.auth).status_code)
        filtered = self.client.post(path, headers=self.auth,
                                    json=dates | {"videos": [first], "compare": [[second, ""]]})
        self.assertEqual(422, filtered.status_code)
        paired = self.client.post(path, headers=self.auth, json=dates | {
            "breakdown": "device", "compare": [[first, "Desktop"], [first, "Phone"]],
        }).get_json()
        self.assertEqual([["2026-01-02"], ["2026-01-01"]], [
            [bucket["period"] for bucket in item["overview"]] for item in paired["comparison"]
        ])

        server = make_server("127.0.0.1", 0, self.app, threaded=True, request_handler=QuietHandler)
        self.enterContext(service_worker(server))
        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.operator)})")
            page.goto(f"http://127.0.0.1:{server.server_port}/operator/analytics")
            page.fill("[name=from]", dates["from"])
            page.fill("[name=to]", dates["to"])
            page.get_by_role("button", name="Apply filters", exact=True).click()
            rows = page.locator("#reportRows input[type=checkbox]")
            rows.nth(0).check()
            rows.nth(1).check()

            expect(page.locator("#trendColumns th")).to_have_text(["UTC date", "Total", title, title])
            expect(page.locator("#reportTrend tr").nth(0).locator("td")).to_have_text(["2026-01-01", "1", "1", "—"])
            expect(page.locator("#reportTrend tr").nth(1).locator("td")).to_have_text(["2026-01-02", "2", "1", "1"])

            page.locator("#trendTotal").uncheck()
            expect(page.locator("#trendColumns th")).to_have_text(["UTC date", title, title])

            rows.nth(0).uncheck()
            rows.nth(1).uncheck()
            expect(page.locator("#reportTrend tr")).to_have_count(0)

            page.locator("#trendTotal").check()
            expect(page.locator("#reportTrend tr")).to_have_count(2)

    def test_operator_analytics_report_folder_limit(self):
        server = make_server("127.0.0.1", 0, self.app, threaded=True, request_handler=QuietHandler)
        self.enterContext(service_worker(server))
        base = f"http://127.0.0.1:{server.server_port}"
        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.operator)})")
            page.goto(base + "/operator/analytics")
            page.locator("#reportSelection").click()
            page.select_option("#reportFolder", "fixture-parent")
            expect(page.locator("#reportFolderCount")).to_have_text("10002 videos")
            page.locator("#reportFolderAdd").click()
            expect(page.locator("#reportStatus")).to_have_text("Choose up to 10,000 items.")
            expect(page.locator("#reportSelection")).to_have_text("All videos and events")
            page.select_option("#reportFolder", "fixture-child")
            expect(page.locator("#reportFolderCount")).to_have_text("10000 videos")
            page.click("#reportFolderAdd")
            expect(page.locator("#reportSelection")).to_have_text("10,000 selected")

            page.fill("#reportSearch", "Fixture 09999")
            expect(page.locator("#reportSelection")).to_have_text("10,000 selected")

            with page.expect_response(
                lambda r: r.request.method == "POST"
                and r.url.endswith("/api/analytics/video-report")
            ) as info:
                page.get_by_role("button", name="Apply filters", exact=True).click()

            assert info.value.status == 200
            result = info.value.json()
            filters = result["filters"]
            videos = filters["videos"]
            assert len(videos) == 10000
            assert self.ids[9999] in videos
            assert self.ids[10000] not in videos
            assert result["totals"]["views"] == 1

            page.select_option("#reportFolder", "fixture-overflow")
            page.click("#reportFolderAdd")
            expect(page.locator("#reportSelection")).to_have_text("10,000 selected")
            expect(page.locator("#reportStatus")).to_have_text("Choose up to 10,000 items.")
            page.select_option("#reportFolder", "fixture-child")
            page.click("#reportFolderRemove")
            expect(page.locator("#reportSelection")).to_have_text("All videos and events")
            assert self.client.get("/api/analytics/videos?folders=1").status_code == 403
            assert isinstance(self.client.get("/api/analytics/videos", headers=self.auth).get_json(), list)
