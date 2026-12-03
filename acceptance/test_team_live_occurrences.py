"""Compare measured live activity for repeated occurrences in Team analytics."""

from contextlib import ExitStack, closing
import csv
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
import sqlite3
from secrets import token_hex, token_urlsafe

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
import event_analytics
from institution import create_app
from test_drive_import import QuietHandler, service_worker


def test_live_occurrence_comparison_lists_each_measured_occurrence(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    root = tmp_path / "workspace"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text(
        json.dumps(dict(institution="Occurrence fixture", schema=1, works=[])), encoding="utf-8")
    key = token_urlsafe(32)
    database = root / "workspace.sqlite"

    with ExitStack() as stack:
        app = create_app(root, database, key, "Occurrence fixture")
        for label, stop in app.extensions.items():
            if label.startswith("stop_") and callable(stop):
                stack.callback(stop)
        server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        stack.enter_context(service_worker(server))
        base = f"http://127.0.0.1:{server.server_port}"
        owner = {"Authorization": "Bearer " + key, "X-CuePorch-Team": "1"}
        client = app.test_client()

        now = datetime.now(timezone.utc)
        first = (now - timedelta(minutes=5)).replace(second=0, microsecond=0)
        created = client.post("/api/live-events", base_url=base, headers=owner, json={
            "slug": "weekly-briefing", "title": "Weekly briefing", "type": "webinar", "visibility": "private",
            "latency": "standard", "save_replay": True, "schedule": {
                "timezone": "UTC", "repeat": "none", "start": first.strftime("%Y-%m-%dT%H:%M"),
                "end": (first + timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M"),
            },
        })
        assert created.status_code == 201, created.text
        uid = created.json["id"]
        opens = created.json["occurrences"][0]["id"]
        second = opens + 7 * 24 * 3600
        second_date = datetime.fromtimestamp(second, timezone.utc).date().isoformat()
        with closing(sqlite3.connect(database)) as con:
            con.row_factory = sqlite3.Row
            with con:
                for phase, watched in (("live", 4500), ("replay", 1500)):
                    event_analytics.record(con, uid, opens, phase, token_hex(12), {
                        "sequence": 1, "played": True, "playing": False, "watched": watched,
                    })
                event_analytics.record(con, uid, second, "live", token_hex(12), {
                    "sequence": 1, "played": True, "playing": False, "watched": 1000,
                })

        period = f"?from={first.date().isoformat()}&to={second_date}"
        report = client.get("/api/team/analytics/occurrences" + period, base_url=base, headers=owner)
        assert report.status_code == 200, report.text
        body = report.json
        assert [(row["opens"], row["metrics"]["live"]["watched_ms"], row["metrics"]["replay"]["watched_ms"])
                for row in body["occurrences"]] == [(second, 1000, 0), (opens, 4500, 1500)]
        assert {row["title"] for row in body["occurrences"]} == {"Weekly briefing"}
        assert {row["state"] for row in body["occurrences"]} == {"measured"}
        assert all(row["starts"].endswith("+00:00") for row in body["occurrences"])

        export = client.get("/api/team/analytics/occurrences" + period + "&format=csv",
                            base_url=base, headers=owner)
        assert export.status_code == 200, export.text
        exported = list(csv.DictReader(StringIO(export.text)))
        assert len(exported) == 4
        assert {row["event"] for row in exported} == {"Weekly briefing"}
        assert [row["occurrence_utc"] for row in exported].count(body["occurrences"][0]["starts"]) == 2
        assert {row["phase"] for row in exported} == {"live", "replay"}
        assert {row["state"] for row in exported} == {"measured"}

        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page(accept_downloads=True)
            page.goto(base + "/team/analytics")
            page.get_by_label("Operator credential").fill(key)
            page.get_by_role("button", name="Open team analytics").click()
            panel = page.locator("#teamLiveAnalytics")
            expect(panel).to_be_visible()
            panel.get_by_label("Report").select_option("occurrences")
            panel.get_by_label("From (UTC)").fill(first.date().isoformat())
            panel.get_by_label("To (UTC)").fill(second_date)
            panel.get_by_role("button", name="Load live report").click()
            expect(panel.get_by_role("columnheader", name="Occurrence (UTC)")).to_be_visible()
            expect(panel.locator("#teamLiveAnalyticsRows tr")).to_have_count(4)
            expect(panel.locator("#teamLiveAnalyticsRows")).to_contain_text("Weekly briefing")
            expect(panel.locator("#teamLiveAnalyticsRows")).to_contain_text("Measured")
            expect(panel.locator("#teamLiveAnalyticsStatus")).to_contain_text(
                "Only occurrences with measured playback are listed."
            )
            with page.expect_download() as downloaded:
                panel.get_by_role("button", name="Download live CSV").click()
            assert downloaded.value.suggested_filename == "team-live-occurrences.csv"
            panel.get_by_label("Report").select_option("events")
            panel.get_by_role("button", name="Load live report").click()
            expect(panel.get_by_role("columnheader", name="Occurrence (UTC)")).to_be_hidden()
            expect(panel.locator("#teamLiveAnalyticsRows tr")).to_have_count(2)
            expect(panel.locator("#teamLiveAnalyticsRows")).to_contain_text("Weekly briefing")
