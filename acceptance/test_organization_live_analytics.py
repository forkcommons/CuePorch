"""Aggregate-only organization reporting over separately authorized HTTPS workspaces."""

from contextlib import ExitStack, closing
import csv
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
from secrets import token_hex, token_urlsafe
import sqlite3

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
import event_analytics
import event_registrants
from institution import create_app
from installed_simulcast import tls_certificate
from organization_live_analytics import ORGANIZATION_REPORT, ROSTER, WORKSPACE_REPORT
from test_drive_import import QuietHandler, service_worker


def test_enrolled_workspaces_report_only_aggregate_data(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    certificate, certificate_key = tls_certificate(tmp_path)
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(certificate))
    credential_path = "/api/operator/live-api/credentials"

    with ExitStack() as stack:
        def workspace(name, *, https=False, service=None):
            root = tmp_path / name
            (root / "objects").mkdir(parents=True)
            (root / "manifest.json").write_text(json.dumps(dict(institution=name, schema=1, works=[])), encoding="utf-8")
            key = token_urlsafe(32)
            database = root / "workspace.sqlite"
            app = create_app(root, database, key, name)
            for label, stop in app.extensions.items():
                if label.startswith("stop_") and callable(stop):
                    stack.callback(stop)
            tls = (str(certificate), str(certificate_key)) if https else None
            server = make_server("127.0.0.1", 0, app, threaded=True, ssl_context=tls, request_handler=QuietHandler)
            (service if service is not None else stack).enter_context(service_worker(server))
            server_origin = f'{"https" if https else "http"}://127.0.0.1:{server.server_port}'
            owner = {"Authorization": "Bearer " + key, "X-CuePorch-Team": "1"}
            return app.test_client(), server_origin, owner, database

        hub = workspace("hub")
        alpha = workspace("alpha", https=True)
        beta_service = stack.enter_context(ExitStack())
        beta = workspace("beta", https=True, service=beta_service)
        monkeypatch.setenv("CUEPORCH_ORGANIZATION_REPORT_ORIGINS", f"{alpha[1]} {beta[1]}")

        def call(work, method, path, auth=None, **kwargs):
            return work[0].open(path, method=method, base_url=work[1], headers=work[2] if auth is None else auth, **kwargs)

        def issue(work, *scopes):
            result = call(work, "POST", credential_path, json={"name": "Report fixture", "scopes": scopes})
            assert result.status_code == 201
            grant = result.json
            return grant["id"], {"Authorization": "Bearer " + grant["token"]}

        now = datetime.now(timezone.utc)
        when = (now - timedelta(minutes=5)).replace(second=0, microsecond=0)
        end = when + timedelta(minutes=15)
        period = f"?from={when.date().isoformat()}&to={when.date().isoformat()}"

        def record(work, slug, observations, *, offset=timedelta()):
            start = when + offset
            finish = end + offset
            created = call(work, "POST", "/api/live-events", json={
                "slug": slug, "title": "Synthetic webinar", "type": "webinar", "visibility": "private",
                "latency": "standard", "save_replay": True, "schedule": {
                    "timezone": "UTC", "repeat": "none", "start": start.strftime("%Y-%m-%dT%H:%M"),
                    "end": finish.strftime("%Y-%m-%dT%H:%M"),
                },
            })
            assert created.status_code == 201
            uid = created.json["id"]
            opens = created.json["occurrences"][0]["id"]
            with closing(sqlite3.connect(work[3])) as con:
                con.row_factory = sqlite3.Row
                with con:
                    for phase, ms in observations:
                        event_analytics.record(con, uid, opens, phase, token_hex(12),
                                               {"sequence": 1, "played": bool(ms), "playing": False, "watched": ms})
            return uid, opens

        alpha_event, alpha_opens = record(alpha, "alpha-rehearsal", [("live", 4250), ("replay", 2000)])
        record(alpha, "out-of-range", [("live", 91_000)], offset=timedelta(days=-1))
        record(beta, "beta-rehearsal", [("live", 1250), ("live", 0)])
        alpha_id, alpha_share = issue(alpha, "analytics_share")
        _, beta_share = issue(beta, "analytics_share")
        _, ordinary_read = issue(alpha, "read")
        org_id, org_read = issue(hub, "organization_analytics")
        _, hub_read = issue(hub, "read")
        team_events = "/api/team/analytics/events"
        team_organization = "/api/team/analytics/organization"
        roster_path = f"/api/live-events/{alpha_event}/{alpha_opens}"
        assert call(alpha, "GET", team_events + period, alpha_share).status_code == 403
        assert call(hub, "GET", team_organization + period, org_read).status_code == 403
        assert call(alpha, "GET", roster_path + "/registrants", {}).status_code == 403
        invite = call(alpha, "POST", "/api/team/invitations", json={"email": "admin@fixture.test", "role": "admin"})
        assert invite.status_code == 201
        admin = alpha[0].application.test_client()
        team_session = {"Authorization": "Bearer team-session", "X-CuePorch-Team": "1"}
        joined = admin.post("/api/team/join", headers=team_session, base_url=alpha[1], json={
            "invitation": invite.json["path"].split("#", 1)[1], "name": "Test admin", "password": "Fixture strong phrase 92!",
        })
        assert joined.status_code == 201
        assert admin.get(team_events + period, headers=team_session, base_url=alpha[1]).status_code == 200
        assert admin.get(team_organization + period, headers=team_session, base_url=alpha[1]).status_code == 403
        local_report = call(alpha, "GET", team_events + period).json
        assert local_report["events"] == [{"id": alpha_event, "title": "Synthetic webinar", "metrics": {
            "live": {"loads": 1, "plays": 1, "watched_ms": 4250},
            "replay": {"loads": 1, "plays": 1, "watched_ms": 2000},
        }}]
        local_csv = list(csv.DictReader(StringIO(call(alpha, "GET", team_events + period + "&format=csv").text)))
        assert [(row["event"], row["phase"], row["watched_ms"]) for row in local_csv] == [
            ("Synthetic webinar", "live", "4250"), ("Synthetic webinar", "replay", "2000"),
        ]
        with closing(sqlite3.connect(alpha[3])) as con, con:
            con.row_factory = sqlite3.Row
            sessions = dict(con.execute("SELECT phase,id FROM live_playback WHERE event=?", (alpha_event,)))
            for phase in ("live", "replay", "unshared"):
                registrant, _ = event_registrants.record(con, alpha_event, alpha_opens, phase + "@fixture.test", {}, "api")
                if phase in sessions:
                    share = event_registrants.share(con, registrant)
                    event_registrants.link_sample(con, sessions[phase], share)
                    if phase == "live":
                        live_share = share
        summary = call(alpha, "GET", roster_path + "/registrants?email=replay").json
        assert summary["total"] == 1 and summary["attendance"] == {
            "registered": 3, "measured_live": 1, "unmeasured_live": 2, "confirmed_live": 1,
            "live_attendance_fraction": 1 / 3, "measured_live_attendance_fraction": 1.0,
        }
        summary_csv = call(alpha, "GET", roster_path + "/registration/export?summary=1")
        [summary_row] = csv.DictReader(StringIO(summary_csv.text))
        assert summary_row["measured_live"] == "1" and summary_row["unmeasured_live"] == "2"
        assert float(summary_row["live_attendance_fraction"]) == summary["attendance"]["live_attendance_fraction"]
        assert float(summary_row["measured_live_attendance_fraction"]) == 1.0
        assert "@fixture.test" not in summary_csv.text
        with closing(sqlite3.connect(alpha[3])) as con, con:
            event_registrants.stop_sharing(con, live_share)
        assert call(alpha, "GET", roster_path + "/registrants").json["attendance"] == {
            "registered": 3, "measured_live": 0, "unmeasured_live": 3, "confirmed_live": 0,
            "live_attendance_fraction": None, "measured_live_attendance_fraction": None,
        }
        assert call(alpha, "GET", WORKSPACE_REPORT + period, ordinary_read).status_code == 403
        assert call(alpha, "GET", "/api/v1/live-events", alpha_share).status_code == 403
        assert call(beta, "GET", WORKSPACE_REPORT + period, alpha_share).status_code == 401
        assert call(hub, "GET", ORGANIZATION_REPORT + period, hub_read).status_code == 403
        assert call(hub, "GET", ROSTER, org_read).status_code == 403
        combined_grant = call(alpha, "POST", credential_path,
                              json={"name": "Excessive share grant", "scopes": ["analytics_share", "registrations"]})
        assert combined_grant.status_code == 422

        # A navigation link does not enroll a source or authorize access to one.
        link = call(hub, "POST", "/api/team/workspace-links", json={"name": "Alpha", "origin": alpha[1], "groups": []})
        assert link.status_code == 201
        initial = call(hub, "GET", ORGANIZATION_REPORT + period, org_read).json
        assert initial["complete"] and len(initial["workspaces"]) == 1
        assert initial["totals"]["live"]["plays"] == 0
        forbidden = call(hub, "POST", ROSTER, json={"name": "Unapproved", "origin": "https://unapproved.invalid",
                                                    "token": alpha_share["Authorization"][7:]})
        assert forbidden.status_code == 422
        refused = call(hub, "POST", ROSTER, json={"name": "Alpha", "origin": alpha[1],
                                                  "token": beta_share["Authorization"][7:]})
        assert refused.status_code == 403
        assert call(hub, "GET", ROSTER).json["workspaces"] == []

        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page(accept_downloads=True)
            page.goto(hub[1] + "/operator/live-events")
            page.get_by_label("Operator credential").fill(hub[2]["Authorization"][7:])
            page.get_by_role("button", name="Open live events").click()
            page.get_by_text("Organization live analytics", exact=True).click()
            panel = page.locator("#organizationLiveAnalytics")
            for name, ws, grant in (("Alpha newsroom", alpha, alpha_share), ("Beta studio", beta, beta_share)):
                panel.get_by_label("Workspace name").fill(name)
                panel.get_by_label("Reporting workspace HTTPS origin").fill(ws[1])
                panel.get_by_label("Workspace aggregate sharing token").fill(grant["Authorization"][7:])
                panel.get_by_role("button", name="Save workspace reporting grant").click()
                expect(panel.get_by_role("status")).to_have_text("Workspace reporting grant saved.")
                expect(panel.get_by_label("Workspace aggregate sharing token")).to_have_value("")
            for field in ("Occurrence start date", "Occurrence end date"):
                panel.get_by_label(field).fill(when.date().isoformat())
            panel.get_by_role("button", name="Load organization report", exact=True).click()
            expect(panel.get_by_role("status")).to_have_text("All enrolled workspaces included.")
            expect(panel.get_by_role("row", name="Organization live Complete 3 2 5.5")).to_be_visible()
            with page.expect_download() as downloaded:
                panel.get_by_role("button", name="Download organization report CSV").click()
            exported = list(csv.DictReader(StringIO(downloaded.value.path().read_text(encoding="utf8"))))
            assert exported[0]["watched_ms"] == "5500" and exported[0]["state"] == "complete"

            page.goto(hub[1] + "/team/analytics")
            live = page.get_by_role("region", name="Live event analytics")
            expect(live).to_be_visible()
            live.get_by_role("combobox", name="Report", exact=True).select_option("organization")
            live.get_by_label("From (UTC)").fill(when.date().isoformat())
            live.get_by_label("To (UTC)").fill(when.date().isoformat())
            live.get_by_role("button", name="Load live report").click()
            expect(live.get_by_role("row", name="Organization Live Complete 3 2 5.5")).to_be_visible()
            expect(live.get_by_text("Synthetic webinar")).to_have_count(0)
            with page.expect_download() as downloaded:
                live.get_by_role("button", name="Download live CSV").click()
            team_exported = list(csv.DictReader(StringIO(downloaded.value.path().read_text(encoding="utf8"))))
            assert team_exported == exported

            local = browser.new_page(ignore_https_errors=True)
            local.goto(alpha[1] + "/team/analytics")
            local.get_by_label("Operator credential").fill(alpha[2]["Authorization"][7:])
            local.get_by_role("button", name="Open team analytics").click()
            live = local.get_by_role("region", name="Live event analytics")
            live.get_by_label("From (UTC)").fill(when.date().isoformat())
            live.get_by_label("To (UTC)").fill(when.date().isoformat())
            live.get_by_role("button", name="Load live report").click()
            expect(live.get_by_role("row", name="Synthetic webinar Live 1 1 4.25")).to_be_visible()

        report = call(hub, "GET", ORGANIZATION_REPORT + period, org_read)
        assert report.status_code == 200
        assert report.json["totals"] == {
            "live": {"loads": 3, "plays": 2, "watched_ms": 5500},
            "replay": {"loads": 1, "plays": 1, "watched_ms": 2000},
        }
        assert report.json["complete"] and "no-store" in report.headers["Cache-Control"]
        roster = call(hub, "GET", ROSTER).json["workspaces"]
        assert all(set(row) == {"id", "name", "origin", "revision"} for row in roster)
        for grant in (alpha_share, beta_share):
            secret = grant["Authorization"][7:]
            assert secret not in report.get_data(as_text=True)
            assert secret.encode() not in hub[3].read_bytes()
        assert "alpha-rehearsal" not in report.get_data(as_text=True)

        assert call(alpha, "DELETE", f"{credential_path}/{alpha_id}").status_code == 204
        partial = call(hub, "GET", ORGANIZATION_REPORT + period, org_read).json
        assert not partial["complete"]
        assert [row["state"] for row in partial["workspaces"]] == ["ready", "grant_refused", "ready"]
        assert partial["workspaces"][1]["metrics"] is None
        assert partial["totals"]["live"]["watched_ms"] == 1250
        _, replacement = issue(alpha, "analytics_share")
        entry = roster[0]
        replaced = call(hub, "PUT", ROSTER + "/" + entry["id"], json=entry | {"token": replacement["Authorization"][7:]})
        assert replaced.status_code == 200
        assert call(hub, "DELETE", ROSTER + "/" + entry["id"], json={"revision": entry["revision"]}).status_code == 409

        beta_service.close()
        outage = call(hub, "GET", ORGANIZATION_REPORT + period, org_read).json
        assert not outage["complete"]
        assert [row["state"] for row in outage["workspaces"]] == ["ready", "ready", "unavailable"]
        assert outage["totals"]["live"]["watched_ms"] == 4250
        assert outage["totals"]["replay"]["watched_ms"] == 2000
        entry = roster[1]
        assert call(hub, "DELETE", ROSTER + "/" + entry["id"], json={"revision": entry["revision"]}).status_code == 204
        complete = call(hub, "GET", ORGANIZATION_REPORT + period, org_read).json
        assert complete["complete"] and len(complete["workspaces"]) == 2
        assert call(hub, "DELETE", f"{credential_path}/{org_id}").status_code == 204
        assert call(hub, "GET", ORGANIZATION_REPORT + period, org_read).status_code == 401
