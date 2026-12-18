"""Read provider-only metrics using delivered receipts and ordinary report controls."""

from contextlib import closing
import json
import sqlite3
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from playwright.sync_api import expect
import pytest
import requests

import facebook_upload
from installed_versions import generate_replacement
import linkedin_upload
from test_review_rating_source import review_station, upload
import workspace_oauth
import x_upload
import youtube_upload


@pytest.fixture
def social_station(request, monkeypatch):
    monkeypatch.setenv("CUEPORCH_LINKEDIN_COMPANY_ID", "311")
    monkeypatch.setenv("CUEPORCH_FACEBOOK_CLIENT_SECRET", "fixture-app-secret")
    return request.getfixturevalue("review_station")


def test_social_metrics_reports(social_station, tmp_path, monkeypatch):
    base, auth, owner_page, browser, database = social_station
    clip = generate_replacement(tmp_path / "provider.mp4", width=320)
    good = upload(base, auth, clip, "Provider film")
    foreign = upload(base, auth, clip, "Unrelated film")
    operator = auth["Authorization"].split()[-1]
    team = {"X-CuePorch-Team": "1"}
    team_header = team | {"Authorization": "Bearer team-session"}
    metrics_header = {"X-CuePorch-Social-Metrics": "1"}
    calls = []
    ownership_changed = set()
    disconnected_during = set()
    analytics_denied = set()

    def admin(path, body):
        response = requests.post(base + path, headers=auth | team, json=body, timeout=15)
        assert response.status_code == 201, response.text
        return response.json()

    def reply(body, status=200):
        response = requests.Response()
        response.status_code = status
        response._content = json.dumps(body).encode("utf-8")
        response._content_consumed = True
        response.headers["Content-Type"] = "application/json"
        return response

    def provider(method, address, *, headers=None, params=None, **kwargs):
        path = unquote(urlsplit(address).path)
        label = urlsplit(address).hostname
        calls.append((label, path, params))
        assert method == "GET" and headers["Authorization"].startswith("Bearer fixture-")
        if label == "www.googleapis.com":
            if path.endswith("/channels"):
                assert params == {"mine": "true", "part": "id"}
                return reply({"items": [{"id": "channel-ok"}]})
            assert path.endswith("/videos") and params["id"] in ("DcbaAb_0123", "AcbaAb_0123")
            source = "channel-other" if params["id"] in ownership_changed else "channel-ok"
            return reply({"items": [
                {"id": "OtherFilmZZ", "snippet": {"channelId": "channel-ok"}, "statistics": {"viewCount": "900"}},
                {"id": params["id"], "snippet": {"channelId": source},
                 "statistics": {"viewCount": "25", "likeCount": "0"}},
            ]})
        if label == "youtubeanalytics.googleapis.com":
            assert path == "/v2/reports" and params["filters"] == "video==AcbaAb_0123"
            if "youtube" in analytics_denied:
                return reply({"error": "insufficientPermissions"}, 403)
            return reply({"columnHeaders": [{"name": "shares"}], "rows": [[4]]})
        if label == "graph.facebook.com":
            assert headers["Authorization"] == "Bearer fixture-page" and params["appsecret_proof"]
            if path.endswith("/video_insights"):
                assert "total_video_views" in params["metric"] and params["period"] == "lifetime"
                data = [{"name": name, "period": "lifetime", "values": [{"value": value}]} for name, value in (
                    ("total_video_views", 37), ("total_video_reactions_by_type_total", {"like": 0, "love": 8}),
                    ("total_video_stories_by_action_type", {"share": 3}),
                )]
                if "facebook" in disconnected_during:
                    with closing(sqlite3.connect(database)) as con, con:
                        con.execute("DELETE FROM workspace_integration_connection WHERE provider='facebook'")
                return reply({"data": data})
            assert path.endswith("/177") and "from" in params["fields"]
            return reply({"id": "177", "from": {"id": "222"}, "comments": {"summary": {"total_count": 2}}})
        if label == "api.linkedin.com":
            assert headers["X-Restli-Protocol-Version"] == "2.0.0"
            remote = "urn:li:ugcPost:349"
            organization = "urn:li:organization:311"
            if path == "/rest/posts/" + remote:
                return reply({"id": remote, "author": organization})
            if path.endswith("/videoAnalytics"):
                assert params["entity"] == remote and params["type"] == "VIDEO_VIEW"
                return reply({"elements": [
                    {"entity": "urn:li:ugcPost:foreign", "statisticsType": "VIDEO_VIEW", "value": 999},
                    {"entity": remote, "statisticsType": "VIDEO_VIEW", "value": 12},
                ]})
            assert params["ugcPosts"] == "List(" + remote + ")" and params["organizationalEntity"] == organization
            return reply({"elements": [{"ugcPost": remote, "organizationalEntity": organization, "totalShareStatistics": {
                "impressionCount": 34, "likeCount": 1, "commentCount": 0, "shareCount": 2,
            }}]})
        assert label == "api.x.com" and path == "/2/tweets/711"
        assert params["expansions"] == "attachments.media_keys"
        return reply({"data": {
            "id": "711", "author_id": "719", "attachments": {"media_keys": ["13_727"]},
            "public_metrics": {"impression_count": 50, "like_count": 8, "reply_count": 1, "retweet_count": 3},
        }, "includes": {"media": [
            {"media_key": "13_728", "type": "video", "public_metrics": {"view_count": 999}},
            {"media_key": "13_727", "type": "video", "public_metrics": {"view_count": 24}},
        ]}})

    monkeypatch.setattr(workspace_oauth, "provider_request", provider)
    monkeypatch.setattr(facebook_upload, "provider_request", provider)
    # The service fixture is already running. Its test OAuth records contain only synthetic grants.
    seed = {
        "youtube": workspace_oauth.Connection(youtube_upload.OAUTH, None, operator),
        "facebook": facebook_upload.PageConnection(None, operator),
        "linkedin": linkedin_upload.CompanyConnection(None, operator),
        "x": x_upload.AccountConnection(None, operator),
    }
    app = owner_page.request
    with browser.new_context() as member:
        invitation = admin("/api/team/invitations", {"role": "contributor", "email": "publisher@example.invalid"})
        authenticated = member.request.post(base + "/api/team/join", headers=team, data={
            "name": "Publisher", "password": "Fixture publication password", "invitation": invitation["path"].split("#")[1],
        })
        assert authenticated.status == 201, authenticated.text()
        person = authenticated.json()["id"]
        for target in (good, foreign):
            response = app.put(base + f"/api/team/members/{person}/works/{target}",
                               headers=auth | team, data={"permission": "edit"})
            assert response.status == 204, response.text()

        def connection(key, fields, owner_id=""):
            item = seed[key].for_member(owner_id)
            con.execute("INSERT INTO workspace_integration_connection VALUES(?,?,?)", (
                item.key, uuid4().hex, item.cipher.encrypt(json.dumps(fields).encode()),
            ))

        jobs = {}
        with closing(sqlite3.connect(database)) as con, con:
            base_token = {"access": "fixture-oauth", "expires": None, "refresh": None}
            for name in ("youtube", "linkedin"):
                connection(name, base_token)
            connection("youtube", base_token, person)
            connection("facebook", {"pages": {"222": {"token": "fixture-page"}}})
            connection("x", base_token | {"account": {"id": "719", "name": "@fixture"}})
            for provider_name, remote, account, work, scope, state in (
                ("youtube", "AcbaAb_0123", "", good, "", "delivered"),
                ("youtube", "DcbaAb_0123", "", good, person, "delivered"),
                ("youtube", "EcbaAb_0123", "", foreign, "", "unconfirmed"),
                ("facebook", "177", "222", good, "", "delivered"),
                ("linkedin", "urn:li:ugcPost:349", "311", good, "", "delivered"),
                ("x", "711", "719", good, "", "delivered"),
            ):
                job = provider_name + "-" + uuid4().hex
                jobs[remote] = job
                con.execute("""INSERT INTO social_publication(id,provider,connection,actor,work,cut,sha256,
                    bytes,media_type,metadata,state,due,remote,connection_owner) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
                    job, provider_name, "old-connection", "team:" + scope if scope else "operator", work, "fixture-cut",
                    "a" * 64, 10, "video/mp4", json.dumps({"company": account}), state, 0, remote, scope,
                ))

        def read(context, remote, work_id, headers):
            return context.post(base + "/api/analytics/social/" + jobs[remote], headers=headers | metrics_header,
                                data={"video": work_id})

        owner_page.goto(base + f"/operator/videos/{good}/analytics")
        owner_page.get_by_role("link", name="Social analytics", exact=True).click()
        expect(owner_page.get_by_role("heading", name="Social analytics for this video")).to_be_visible()
        body = owner_page.locator("#socialMetricsRows")
        expect(body.get_by_role("row")).to_have_count(4)
        assert not calls
        for provider_name, expected in (
            ("YouTube", ("25", "Unavailable", "0", "Unavailable", "4")),
            ("Facebook Pages", ("37", "Unavailable", "0", "2", "3")),
            ("LinkedIn Company Pages", ("12", "34", "1", "0", "2")),
            ("X", ("24", "50", "8", "1", "3")),
        ):
            row = body.get_by_role("row").filter(has=owner_page.get_by_role("cell", name=provider_name, exact=True))
            row.get_by_role("button", name=f"Refresh metrics for Provider film on {provider_name}").click()
            expect(row.get_by_role("cell").nth(2)).to_have_text(expected[0])
            for index, number in enumerate(expected, 2):
                expect(row.get_by_role("cell").nth(index)).to_have_text(number)
        assert read(app, "DcbaAb_0123", good, auth).status == 404
        assert read(app, "EcbaAb_0123", foreign, auth).status == 404
        assert read(app, "AcbaAb_0123", foreign, auth).status == 404
        assert read(app, "AcbaAb_0123", good, auth | {"Origin": "https://stranger.example"}).status == 403
        assert read(member.request, "AcbaAb_0123", good, team_header).status == 404
        own = member.request.get(base + f"/api/analytics/social?video={good}", headers=team_header).json()["publications"]
        assert [item["id"] for item in own] == [jobs["DcbaAb_0123"]]
        ownership_changed.add("DcbaAb_0123")
        member_page = member.new_page()
        member_page.goto(base + f"/operator/videos/{good}/social?destination=youtube&team=1")
        member_page.get_by_role("link", name="Social analytics for this video").click()
        member_page.get_by_role("button", name="Refresh metrics for Provider film on YouTube").click()
        expect(member_page.locator("#socialMetricsRows")).to_contain_text("Unavailable from provider")
        assert "25" not in member_page.locator("#socialMetricsRows").inner_text()

        owner_page.get_by_role("link", name="All social publications").click()
        owner_page.get_by_label("Platform").select_option("youtube")
        expect(body.get_by_role("row")).to_have_count(1)
        body.get_by_role("button", name="Refresh metrics for Provider film on YouTube").click()
        expect(owner_page.locator("#socialMetricsTotals")).to_contain_text("25 (1 reported)")
        analytics_denied.add("youtube")
        outcome = read(app, "AcbaAb_0123", good, auth)
        assert outcome.json()["metrics"] == {
            "comments": None, "impressions": None, "likes": 0, "shares": None, "views": 25,
        }
        disconnected_during.add("facebook")
        outcome = read(app, "177", good, auth)
        assert outcome.ok, outcome.text()
        assert outcome.json()["status"] == "disconnected"
        assert all(value is None for value in outcome.json()["metrics"].values())
        number_of_calls = len(calls)
        assert read(app, "177", good, auth).json()["status"] == "disconnected"
        assert len(calls) == number_of_calls
        revoked = app.delete(base + f"/api/team/members/{person}/works/{good}", headers=auth | team, data={})
        assert revoked.status == 204
        assert read(member.request, "DcbaAb_0123", good, team_header).status == 404
        assert len(calls) == number_of_calls


@pytest.mark.parametrize("config", (youtube_upload.OAUTH, facebook_upload.OAUTH, linkedin_upload.OAUTH))
def test_analytics_read_scopes_are_opt_in(config, monkeypatch):
    connection = workspace_oauth.Connection(config, None, "fixture-operator")
    variable = "CUEPORCH_" + config.key.upper() + "_ANALYTICS"
    monkeypatch.delenv(variable, raising=False)
    args = ("https://workspace.example/callback", "fixture-state", "")
    assert connection.authorization_query(*args)["scope"] == config.scope
    monkeypatch.setenv(variable, "1")
    assert set(connection.authorization_query(*args)["scope"].split()) == set(
        (config.scope + " " + config.analytics_scope).split()
    )
    assert connection.scope_allowed(config.scope)


def test_social_report_stale_response_and_csv_truncation_notice(social_station):
    base, _auth, owner_page, _browser, _database = social_station
    owner_page.goto(base + "/operator/analytics/social")
    expect(owner_page.locator("#socialMetricsPanel")).to_be_visible()
    status = owner_page.locator("#socialMetricsStatus")
    provider_select = owner_page.get_by_label("Platform")
    report_button = owner_page.locator("#socialMetricsReport")
    csv_button = owner_page.locator("#socialMetricsCsv")
    report_panel = owner_page.locator("#socialMetricsReportPanel")
    report_rows = owner_page.locator("#socialMetricsReportRows")
    report_summary = owner_page.locator("#socialMetricsReportSummary")

    owner_page.evaluate("""() => {
      const originalFetch = window.fetch.bind(window);
      window.__pendingReports = [];
      window.fetch = (input, init) => {
        const url = typeof input === "string" ? input : input.url;
        if (url.includes("/api/analytics/social/report")) {
          return new Promise((resolve, reject) => {
            window.__pendingReports.push({ url, resolve, reject });
          });
        }
        return originalFetch(input, init);
      };
    }""")

    provider_select.select_option("youtube")
    expect(status).to_have_text("No eligible confirmed publications.")
    report_button.click()
    expect(report_button).to_be_disabled()
    expect(status).to_have_text("Loading social report...")
    assert owner_page.evaluate("() => window.__pendingReports.length") == 1
    assert "provider=youtube" in owner_page.evaluate("() => window.__pendingReports[0].url")

    provider_select.select_option("linkedin")
    expect(status).to_have_text("No eligible confirmed publications.")
    expect(report_panel).to_be_hidden()
    expect(report_rows.get_by_role("row")).to_have_count(0)
    expect(report_summary).to_have_text("")
    expect(report_button).to_be_enabled()

    stale_youtube_report = {
        "filters": {"video": None, "provider": "youtube", "destination": None},
        "count": 1,
        "statuses": {"reported": 1},
        "totals": {"views": 999, "impressions": None, "likes": 1, "comments": 0, "shares": 0},
        "reported": {"views": 1, "impressions": 0, "likes": 1, "comments": 1, "shares": 1},
        "publications": [],
        "videos": [{
            "work": "stale-work", "title": "Stale YouTube Film", "count": 1,
            "statuses": {"reported": 1},
            "totals": {"views": 999, "impressions": None, "likes": 1, "comments": 0, "shares": 0},
            "reported": {"views": 1, "impressions": 0, "likes": 1, "comments": 1, "shares": 1},
        }],
        "destinations": [],
        "truncated": False,
    }
    owner_page.evaluate("""async (payload) => {
      window.__pendingReports[0].resolve(new Response(JSON.stringify(payload), {
        status: 200, headers: { "Content-Type": "application/json" }
      }));
      await new Promise(r => setTimeout(r, 0));
    }""", stale_youtube_report)
    expect(report_panel).to_be_hidden()
    expect(report_rows.get_by_role("row")).to_have_count(0)
    expect(report_summary).to_have_text("")
    expect(status).to_have_text("No eligible confirmed publications.")

    report_button.click()
    assert owner_page.evaluate("() => window.__pendingReports.length") == 2
    provider_select.select_option("youtube")
    expect(status).to_have_text("No eligible confirmed publications.")
    owner_page.evaluate("""async () => {
      window.__pendingReports[1].reject(new Error("Stale LinkedIn report error"));
      await new Promise(r => setTimeout(r, 0));
    }""")
    expect(report_panel).to_be_hidden()
    expect(status).to_have_text("No eligible confirmed publications.")

    fresh_youtube_report = dict(stale_youtube_report, videos=[dict(stale_youtube_report["videos"][0], title="Fresh YouTube Film")])
    report_button.click()
    assert owner_page.evaluate("() => window.__pendingReports.length") == 3
    owner_page.evaluate("""async (payload) => {
      window.__pendingReports[2].resolve(new Response(JSON.stringify(payload), {
        status: 200, headers: { "Content-Type": "application/json" }
      }));
      await new Promise(r => setTimeout(r, 0));
    }""", fresh_youtube_report)
    expect(report_panel).to_be_visible()
    expect(report_summary).to_contain_text("1 publication")
    expect(report_rows).to_contain_text("Fresh YouTube Film")
    expect(status).to_have_text("")

    csv_button.click()
    assert owner_page.evaluate("() => window.__pendingReports.length") == 4
    owner_page.evaluate("""async () => {
      window.__pendingReports[3].resolve(new Response("video_id\\r\\n", {
        status: 200,
        headers: {
          "Content-Type": "text/csv",
          "X-CuePorch-Report-Truncated": "true",
          "X-CuePorch-Report-Limit": "100",
        }
      }));
      await new Promise(r => setTimeout(r, 0));
    }""")
    expect(status).to_contain_text("truncated to the newest 100 publications")
    expect(csv_button).to_be_enabled()

    csv_button.click()
    assert owner_page.evaluate("() => window.__pendingReports.length") == 5
    owner_page.evaluate("""async () => {
      window.__pendingReports[4].resolve(new Response("video_id\\r\\n", {
        status: 200,
        headers: {
          "Content-Type": "text/csv",
          "X-CuePorch-Report-Truncated": "false",
          "X-CuePorch-Report-Limit": "100",
        }
      }));
      await new Promise(r => setTimeout(r, 0));
    }""")
    expect(status).to_have_text("")
    expect(csv_button).to_be_enabled()

    csv_button.click()
    assert owner_page.evaluate("() => window.__pendingReports.length") == 6
    provider_select.select_option("linkedin")
    expect(status).to_have_text("No eligible confirmed publications.")
    owner_page.evaluate("""async () => {
      window.__pendingReports[5].resolve(new Response("video_id\\r\\n", {
        status: 200,
        headers: {
          "Content-Type": "text/csv",
          "X-CuePorch-Report-Truncated": "true",
          "X-CuePorch-Report-Limit": "100",
        }
      }));
      await new Promise(r => setTimeout(r, 0));
    }""")
    expect(status).to_have_text("No eligible confirmed publications.")
    expect(csv_button).to_be_enabled()

    csv_button.click()
    assert owner_page.evaluate("() => window.__pendingReports.length") == 7
    provider_select.select_option("youtube")
    expect(status).to_have_text("No eligible confirmed publications.")
    owner_page.evaluate("""async () => {
      window.__pendingReports[6].reject(new Error("Stale CSV error"));
      await new Promise(r => setTimeout(r, 0));
    }""")
    expect(status).to_have_text("No eligible confirmed publications.")
    expect(csv_button).to_be_enabled()
