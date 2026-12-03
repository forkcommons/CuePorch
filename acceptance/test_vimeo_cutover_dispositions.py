"""Verify private, durable manual follow-ups for Vimeo cutover groups."""

import csv
import io
import json
import secrets
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from institution import create_app
from test_drive_import import QuietHandler, service_worker
from vimeo_cutover_disposition import SCHEMA, records, save

SESSION_KEY = "cueporchOperator"
SOURCE = "/users/10"


def group(source_id, title, complete):
    return {
        "id": f"vimeo-group-{source_id}",
        "uri": f"/groups/{source_id}",
        "source_id": source_id,
        "title": title,
        "source_visibility": "public",
        "source_privacy": {"view": "anybody", "join": "invite"},
        "source_member_count": 12,
        "source_video_count": 3,
        "source_members": [],
        "members": [],
        "missing": [],
        "membership_complete": complete,
        "issues": [] if complete else ["Vimeo returned HTTP 403 while reading group videos."],
    }


class VimeoCutoverDispositionStorage(unittest.TestCase):
    def test_records_are_scoped_to_the_workspace_database(self):
        first = sqlite3.connect(":memory:")
        first.row_factory = sqlite3.Row
        first.executescript(SCHEMA)
        second = sqlite3.connect(":memory:")
        second.row_factory = sqlite3.Row
        second.executescript(SCHEMA)
        self.addCleanup(first.close)
        self.addCleanup(second.close)

        save(
            first,
            SOURCE,
            "group",
            "601",
            "/groups/601",
            "not migrating",
            "The owner is keeping this group on Vimeo.",
            "operator",
        )
        record = records(first, SOURCE, "group")["601"]
        self.assertEqual(
            ("not migrating", "The owner is keeping this group on Vimeo.", "/groups/601"),
            (record["disposition"], record["note"], record["source_uri"]),
        )
        self.assertEqual({}, records(second, SOURCE, "group"))


class VimeoCutoverDispositionTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(TemporaryDirectory(ignore_cleanup_errors=True)))
        self.home = self.temp / "collection"
        (self.home / "objects").mkdir(parents=True)
        (self.home / "manifest.json").write_text(
            json.dumps({"institution": "station", "schema": 1, "works": []}), encoding="utf-8"
        )
        self.database = self.temp / "workspace.sqlite"
        self.credential = secrets.token_urlsafe(32)
        self.auth = {"Authorization": f"Bearer {self.credential}"}

        vimeo = self.temp / "workspace-vimeo"
        vimeo.mkdir()
        (vimeo / "migration.json").write_text(
            json.dumps(
                {
                    "institution": "station",
                    "source": "https://api.vimeo.com",
                    "account": SOURCE,
                }
            ),
            encoding="utf-8",
        )
        (vimeo / "manifest.json").write_text(
            json.dumps(
                {
                    "institution": "station",
                    "schema": 1,
                    "works": [],
                    "showcases": [],
                    "channels": [],
                    "groups": [
                        group("601", "Local Filmmakers", True),
                        group("602", "Closed Workshop", False),
                    ],
                    "folders": [],
                    "live_event_archives": [],
                }
            ),
            encoding="utf-8",
        )
        (self.temp / "workspace-vimeo-progress.json").write_text(
            json.dumps({"state": "transferred"}), encoding="utf-8"
        )

        self.enterContext(
            patch.dict(
                "os.environ",
                {"CUEPORCH_PUBLIC_URL": "", "CUEPORCH_PEERTUBE_ORIGIN": ""},
            )
        )
        with patch("institution.library_worker.start", return_value=lambda: None):
            self.app = create_app(
                self.home,
                self.database,
                self.credential,
                "station",
            )
        for name, stop in self.app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                self.addCleanup(stop)
        self.client = self.app.test_client()

    def start(self):
        server = make_server(
            "127.0.0.1", 0, self.app, threaded=True, request_handler=QuietHandler
        )
        self.enterContext(service_worker(server))
        return f"http://127.0.0.1:{server.server_port}"

    def preview(self):
        response = self.client.get("/api/migration", headers=self.auth)
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def test_manual_disposition_is_source_bound_private_and_state_preserving(self):
        denied = self.client.post(
            "/api/migration/dispositions/group/601",
            json={"disposition": "owner input needed"},
        )
        self.assertEqual(denied.status_code, 403)

        with closing(sqlite3.connect(self.database)) as con, con:
            con.row_factory = sqlite3.Row
            save(
                con,
                "/users/99",
                "group",
                "601",
                "/groups/601",
                "not migrating",
                "A different Vimeo account marked this source.",
                "someone else",
            )
            self.assertEqual(
                {},
                records(con, SOURCE, "group"),
            )
            self.assertIn(
                "601",
                records(con, "/users/99", "group"),
            )

        preview = self.preview()
        groups = {group["source_id"]: group for group in preview["groups"]}
        self.assertEqual("sign in to create", groups["601"]["recreation"]["state"])
        self.assertEqual("source video list incomplete", groups["602"]["recreation"]["state"])
        self.assertNotIn("manual_disposition", groups["601"])

        saved = self.client.post(
            "/api/migration/dispositions/group/601",
            headers=self.auth,
            json={
                "disposition": "owner input needed",
                "note": "Owner will recreate this group with the original members.",
            },
        )
        self.assertEqual(saved.status_code, 200, saved.get_data(as_text=True))
        record = saved.get_json()
        self.assertEqual("601", record["source_id"])
        self.assertEqual("owner input needed", record["disposition"])
        self.assertGreater(record["updated"], 0)

        preview = self.preview()
        self.assertEqual("transferred", preview["state"])
        groups = {group["source_id"]: group for group in preview["groups"]}
        self.assertEqual("sign in to create", groups["601"]["recreation"]["state"])
        self.assertEqual(
            {
                "disposition": "owner input needed",
                "note": "Owner will recreate this group with the original members.",
                "source_uri": "/groups/601",
                "updated": record["updated"],
            },
            groups["601"]["manual_disposition"],
        )
        self.assertNotIn("manual_disposition", groups["602"])

        with closing(sqlite3.connect(self.database)) as con:
            saved_row = con.execute(
                """SELECT account, resource, source_id, disposition, note
                   FROM vimeo_cutover_disposition WHERE account=?""",
                (SOURCE,),
            ).fetchone()
            self.assertEqual(
                (
                    SOURCE,
                    "group",
                    "601",
                    "owner input needed",
                    "Owner will recreate this group with the original members.",
                ),
                saved_row,
            )
            self.assertEqual(0, con.execute("SELECT COUNT(*) FROM vimeo_group_cutover").fetchone()[0])
            self.assertEqual(0, con.execute("SELECT COUNT(*) FROM audience_group").fetchone()[0])
            self.assertEqual(
                0,
                con.execute("SELECT COUNT(*) FROM audience_group_playback_grant").fetchone()[0],
            )

        response = self.client.get("/api/migration/resources.csv", headers=self.auth)
        self.assertEqual(response.status_code, 200)
        rows = list(csv.DictReader(io.StringIO(response.get_data(as_text=True))))
        group_row = next(row for row in rows if row["resource"] == "group")
        self.assertIn("manual_disposition", group_row)
        self.assertEqual("601", group_row["source_id"])
        self.assertEqual("requires private draft", group_row["state"])
        self.assertEqual(
            "owner input needed: Owner will recreate this group with the original members.",
            group_row["manual_disposition"],
        )

        self.assertEqual(
            404,
            self.client.post(
                "/api/migration/dispositions/group/999",
                headers=self.auth,
                json={"disposition": "not migrating"},
            ).status_code,
        )
        self.assertEqual(
            404,
            self.client.post(
                "/api/migration/dispositions/portfolio/601",
                headers=self.auth,
                json={"disposition": "not migrating"},
            ).status_code,
        )
        self.assertEqual(
            422,
            self.client.post(
                "/api/migration/dispositions/group/601",
                headers=self.auth,
                json={"disposition": "transferred"},
            ).status_code,
        )
        self.assertEqual(
            422,
            self.client.post(
                "/api/migration/dispositions/group/601",
                headers=self.auth,
                json={"disposition": "owner input needed", "note": " "},
            ).status_code,
        )
        self.assertEqual(
            422,
            self.client.post(
                "/api/migration/dispositions/group/601",
                headers=self.auth,
                json={"disposition": "owner input needed", "note": "x" * 1001},
            ).status_code,
        )

        updated = self.client.post(
            "/api/migration/dispositions/group/601",
            headers=self.auth,
            json={"disposition": "manual recreation", "note": "Owner will recreate manually."},
        )
        self.assertEqual(updated.status_code, 200, updated.get_data(as_text=True))
        groups = {group["source_id"]: group for group in self.preview()["groups"]}
        self.assertEqual("manual recreation", groups["601"]["manual_disposition"]["disposition"])
        self.assertEqual("Owner will recreate manually.", groups["601"]["manual_disposition"]["note"])
        with closing(sqlite3.connect(self.database)) as con:
            self.assertEqual(
                1,
                con.execute(
                    "SELECT COUNT(*) FROM vimeo_cutover_disposition WHERE account=?",
                    (SOURCE,),
                ).fetchone()[0],
            )

        cleared = self.client.delete("/api/migration/dispositions/group/601", headers=self.auth)
        self.assertEqual(cleared.status_code, 200, cleared.get_data(as_text=True))
        groups = {group["source_id"]: group for group in self.preview()["groups"]}
        self.assertNotIn("manual_disposition", groups["601"])
        self.assertEqual("sign in to create", groups["601"]["recreation"]["state"])

    def test_manual_disposition_survives_reload_and_is_visible_in_the_screen(self):
        base = self.start()
        with sync_playwright() as playwright, chromium(playwright) as browser:
            context = browser.new_context()
            page = context.new_page()
            page.goto(f"{base}/operator/migration")
            page.evaluate(
                """([key, credential]) => sessionStorage.setItem(key, credential)""",
                [SESSION_KEY, self.credential],
            )
            page.reload()
            expect(page.locator("#migrationCutover")).to_be_visible()
            group_rows = page.locator("#groupInventoryRows tr")
            expect(group_rows).to_have_count(2)
            first = group_rows.nth(0)
            expect(first).to_contain_text("Local Filmmakers")
            first.get_by_text("Record manual follow-up").click()
            first.get_by_label("Disposition").select_option("owner input needed")
            first.get_by_label("Follow-up note").fill("Owner will recreate this group.")
            first.get_by_role("button", name="Save manual follow-up").click()
            expect(page.locator("#groupInventoryIssue")).to_contain_text("Manual follow-up saved")
            first = page.locator("#groupInventoryRows tr").nth(0)
            expect(first).to_contain_text("Manual follow-up: Owner input needed")
            expect(first).to_contain_text("Owner will recreate this group.")

            page.reload()
            expect(page.locator("#migrationCutover")).to_be_visible()
            first = page.locator("#groupInventoryRows tr").nth(0)
            expect(first).to_contain_text("Manual follow-up: Owner input needed")
            expect(first).to_contain_text("Owner will recreate this group.")
            first.get_by_text("Manual follow-up: Owner input needed").click()
            first.get_by_role("button", name="Clear manual follow-up").click()
            expect(page.locator("#groupInventoryIssue")).to_contain_text("Manual follow-up cleared")
            first = page.locator("#groupInventoryRows tr").nth(0)
            expect(first).to_contain_text("Record manual follow-up")
            expect(first).not_to_contain_text("Owner will recreate this group.")

        groups = {group["source_id"]: group for group in self.preview()["groups"]}
        self.assertNotIn("manual_disposition", groups["601"])
        self.assertEqual("sign in to create", groups["601"]["recreation"]["state"])


if __name__ == "__main__":
    unittest.main()
