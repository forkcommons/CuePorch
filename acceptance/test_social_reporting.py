"""Report provider metrics across every destination and export consolidated JSON and CSV."""

from contextlib import ExitStack, closing
import csv
from io import StringIO
import json
import secrets
import sqlite3
from urllib.parse import unquote, urlsplit
from unittest.mock import patch
from uuid import uuid4

import pytest
import requests
from werkzeug.serving import make_server

import facebook_upload
from installed_versions import generate_replacement
from institution import create_app
import instagram_publication
import linkedin_profile
import linkedin_upload
import shopify_product_media
from test_drive_import import QuietHandler, service_worker
from test_review_rating_source import upload
import tumblr_publication
import tiktok_business
import workspace_oauth
import x_upload
import youtube_upload


METRICS = ("views", "impressions", "likes", "comments", "shares")
EMPTY = {name: None for name in METRICS}
COLUMNS = (
    "video_id", "video_title", "provider", "provider_name", "destination", "status", "reason", "link",
    *METRICS,
)
TIKTOK_REASON = (
    "TikTok Business does not expose view, impression, like, comment, or share counts "
    "for Asset Library uploads through the connected API."
)
TUMBLR_REASON = (
    "Tumblr's post API does not expose view, impression, like, comment, or share counts for this post."
)
SHOPIFY_REASON = (
    "Shopify's Admin API does not expose view, impression, like, comment, or share counts for product media."
)
DISCONNECTED_REASON = "Connect this provider account."
PERMISSION_REASON = (
    "The provider refused analytics access for this publication. "
    "Check the connected account and app permissions."
)
RATE_LIMIT_REASON = "The provider rate limit was reached. Try again later."


@pytest.fixture
def report_station(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_LINKEDIN_COMPANY_ID", "311")
    monkeypatch.setenv("CUEPORCH_FACEBOOK_CLIENT_SECRET", "fixture-app-secret")
    monkeypatch.setenv("CUEPORCH_INSTAGRAM_CLIENT_SECRET", "fixture-instagram-secret")
    collection = tmp_path / "collection"
    (collection / "objects").mkdir(parents=True)
    (collection / "manifest.json").write_text(
        json.dumps(dict(schema=1, institution="station", works=[])), encoding="utf8",
    )
    database = tmp_path / "institution.sqlite"
    credential = secrets.token_urlsafe(32)
    auth = {"Authorization": "Bearer " + credential}
    with patch("institution.library_worker.start", return_value=lambda: None):
        app = create_app(collection, database, credential, "station")
    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        service = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        cleanup.enter_context(service_worker(service))
        yield f"http://127.0.0.1:{service.server_port}", auth, database


def provider_connections(operator):
    base = {"access": "fixture-oauth", "expires": None, "refresh": None}
    return {
        "youtube": (
            workspace_oauth.Connection(youtube_upload.OAUTH, None, operator), dict(base),
        ),
        "facebook": (
            facebook_upload.PageConnection(None, operator),
            {"pages": {"222": {"token": "fixture-page", "name": "Fixture Page"}}},
        ),
        "linkedin": (
            linkedin_upload.CompanyConnection(None, operator), dict(base),
        ),
        "linkedin-profile": (
            linkedin_profile.ProfileConnection(None, operator),
            dict(base, access="fixture-profile-token", profile={"id": "P1", "name": "Fixture Person"}),
        ),
        "x": (
            x_upload.AccountConnection(None, operator),
            dict(base, account={"id": "719", "name": "@fixture"}),
        ),
        "instagram": (
            instagram_publication.InstagramConnection(None, operator),
            {"pages": {"555": {"token": "fixture-instagram", "name": "@fixture"}}},
        ),
        "tiktok": (
            tiktok_business.AdvertiserConnection(None, operator),
            {"access_token": "fixture-tiktok", "advertiser_ids": ["9001"]},
        ),
        "tumblr": (
            tumblr_publication.BlogConnection(None, operator),
            {"access": "fixture-tumblr", "expires": None, "refresh": "fixture-refresh",
             "blogs": {"fixtureblog": {"id": "fixtureblog", "name": "fixtureblog"}}},
        ),
        "shopify": (
            shopify_product_media.StoreConnection(None, operator),
            {"shop": "shop.myshopify.com", "access": "fixture", "refresh": "fixture-refresh",
             "expires": None, "refresh_expires": None},
        ),
    }


def reply(body, status=200):
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(body).encode("utf-8")
    response._content_consumed = True
    response.headers["Content-Type"] = "application/json"
    return response


def seed_connections(database, seed, keys):
    with closing(sqlite3.connect(database)) as con, con:
        for key in keys:
            item, tokens = seed[key]
            con.execute(
                "INSERT INTO workspace_integration_connection VALUES(?,?,?)",
                (item.key, uuid4().hex, item.cipher.encrypt(json.dumps(tokens).encode())),
            )


def seed_job(database, job_id, provider, remote, work, metadata, state="delivered", owner=""):
    with closing(sqlite3.connect(database)) as con, con:
        con.execute(
            """INSERT INTO social_publication(id,provider,connection,actor,work,cut,sha256,
               bytes,media_type,metadata,state,due,remote,connection_owner) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                job_id, provider, "fixture-connection",
                "team:" + owner if owner else "operator", work, "fixture-cut",
                "a" * 64, 10, "video/mp4", json.dumps(metadata), state, 0, remote, owner,
            ),
        )


def test_social_metrics_new_providers_and_consolidated_report(report_station, tmp_path, monkeypatch):
    base, auth, database = report_station
    clip = generate_replacement(tmp_path / "report.mp4", width=320)
    good = upload(base, auth, clip, "Report film")
    second = upload(base, auth, clip, "=SUM(A1_A2)")
    operator = auth["Authorization"].split()[-1]
    calls = []

    def provider(method, address, *, headers=None, params=None, **kwargs):
        parsed = urlsplit(address)
        label, path = parsed.hostname, unquote(parsed.path)
        calls.append((label, path, params))
        assert method == "GET"
        if label == "www.googleapis.com":
            if path.endswith("/channels"):
                assert params == {"mine": "true", "part": "id"}
                return reply({"items": [{"id": "channel-ok"}]})
            assert path.endswith("/videos") and params["id"] in ("AcbaAb_0123", "DcbaAb_0123")
            statistics = (
                {"viewCount": "25", "likeCount": "0", "commentCount": "1"}
                if params["id"] == "AcbaAb_0123"
                else {"viewCount": "10", "likeCount": "2"}
            )
            return reply({"items": [
                {"id": "OtherFilmZZ", "snippet": {"channelId": "channel-other"}, "statistics": {"viewCount": "900"}},
                {"id": params["id"], "snippet": {"channelId": "channel-ok"}, "statistics": statistics},
            ]})
        if label == "youtubeanalytics.googleapis.com":
            assert path == "/v2/reports"
            if params["filters"] == "video==AcbaAb_0123":
                return reply({"columnHeaders": [{"name": "shares"}], "rows": [[4]]})
            assert params["filters"] == "video==DcbaAb_0123"
            return reply({"columnHeaders": [{"name": "shares"}], "rows": [[1]]})
        if label == "graph.facebook.com":
            if path in ("/v27.0/999", "/v27.0/1000"):
                remote = path.rsplit("/", 1)[-1]
                assert headers["Authorization"] == "Bearer fixture-instagram"
                if remote == "999":
                    assert params["fields"] == "id,media_type,permalink,like_count,comments_count"
                    return reply({"id": "999", "media_type": "REELS", "like_count": 7, "comments_count": 3})
                return reply({"id": "1000", "media_type": "VIDEO"})
            if path in ("/v27.0/999/insights", "/v27.0/1000/insights"):
                assert headers["Authorization"] == "Bearer fixture-instagram"
                if path.startswith("/v27.0/999"):
                    return reply({"data": [
                        {"name": "views", "total_value": {"value": 120}},
                        {"name": "impressions", "values": [{"value": 150}]},
                        {"name": "likes", "total_value": {"value": 99}},
                        {"name": "comments", "total_value": {"value": 88}},
                        {"name": "shares", "total_value": {"value": 4}},
                    ]})
                return reply({"data": [
                    {"name": "plays", "total_value": {"value": 40}},
                    {"name": "likes", "total_value": {"value": 6}},
                    {"name": "comments", "total_value": {"value": 1}},
                ]})
            assert headers["Authorization"] == "Bearer fixture-page" and params["appsecret_proof"]
            if path.endswith("/video_insights"):
                assert "total_video_views" in params["metric"] and params["period"] == "lifetime"
                return reply({"data": [
                    {"name": "total_video_views", "period": "lifetime", "values": [{"value": 37}]},
                    {"name": "total_video_reactions_by_type_total", "period": "lifetime",
                     "values": [{"value": {"like": 0, "love": 8}}]},
                    {"name": "total_video_stories_by_action_type", "period": "lifetime",
                     "values": [{"value": {"share": 3}}]},
                ]})
            if path in ("/v27.0/177", "/v27.0/178"):
                remote = path.rsplit("/", 1)[-1]
                return reply({"id": remote, "from": {"id": "222"},
                              "comments": {"summary": {"total_count": 2 if remote == "177" else 1}}})
            raise AssertionError(path)
        if label == "api.linkedin.com":
            assert headers["X-Restli-Protocol-Version"] == "2.0.0"
            token = headers["Authorization"]
            if path == "/rest/posts/urn:li:ugcPost:349":
                assert token == "Bearer fixture-oauth"
                return reply({"id": "urn:li:ugcPost:349", "author": "urn:li:organization:311"})
            if path == "/rest/posts/urn:li:ugcPost:401":
                assert token == "Bearer fixture-profile-token"
                return reply({"id": "urn:li:ugcPost:401", "author": "urn:li:person:P1"})
            if path == "/rest/socialActions/urn:li:ugcPost:401":
                assert token == "Bearer fixture-profile-token"
                return reply({"likesSummary": {"totalLikes": 5}, "commentsSummary": {"totalFirstLevelComments": 2}})
            if path == "/rest/organizationalEntityShareStatistics":
                assert token == "Bearer fixture-oauth"
                remote = "urn:li:ugcPost:349"
                assert (params["ugcPosts"], params["organizationalEntity"]) == (
                    "List(" + remote + ")", "urn:li:organization:311")
                return reply({"elements": [{
                    "ugcPost": remote, "organizationalEntity": "urn:li:organization:311",
                    "totalShareStatistics": {"impressionCount": 34, "likeCount": 1, "commentCount": 0, "shareCount": 2},
                }]})
            if path == "/rest/videoAnalytics":
                assert params["q"] == "entity" and params["type"] == "VIDEO_VIEW"
                if params["entity"] == "urn:li:ugcPost:349":
                    assert token == "Bearer fixture-oauth"
                    return reply({"elements": [
                        {"entity": "urn:li:ugcPost:foreign", "statisticsType": "VIDEO_VIEW", "value": 999},
                        {"entity": "urn:li:ugcPost:349", "statisticsType": "VIDEO_VIEW", "value": 12},
                    ]})
                assert params["entity"] == "urn:li:ugcPost:401" and token == "Bearer fixture-profile-token"
                return reply({"elements": [
                    {"entity": "urn:li:ugcPost:401", "statisticsType": "VIDEO_VIEW", "value": 66},
                    {"entity": "urn:li:ugcPost:other", "statisticsType": "VIDEO_VIEW", "value": 999},
                ]})
            raise AssertionError(path)
        assert label == "api.x.com" and path == "/2/tweets/711"
        assert headers["Authorization"] == "Bearer fixture-oauth"
        assert params["expansions"] == "attachments.media_keys"
        return reply({
            "data": {
                "id": "711", "author_id": "719", "attachments": {"media_keys": ["13_727"]},
                "public_metrics": {"impression_count": 50, "like_count": 8, "reply_count": 1, "retweet_count": 3},
            },
            "includes": {"media": [
                {"media_key": "13_728", "type": "video", "public_metrics": {"view_count": 999}},
                {"media_key": "13_727", "type": "video", "public_metrics": {"view_count": 24}},
            ]},
        })

    monkeypatch.setattr(workspace_oauth, "provider_request", provider)
    monkeypatch.setattr(facebook_upload, "provider_request", provider)
    seed = provider_connections(operator)
    seed_connections(database, seed, tuple(seed))
    jobs = {}
    for provider_name, label, remote, work_id, state, owner, metadata in (
        ("youtube", "youtube-good", "AcbaAb_0123", good, "delivered", "", {}),
        ("youtube", "youtube-second", "DcbaAb_0123", second, "delivered", "", {}),
        ("youtube", "youtube-other", "EcbaAb_0123", good, "unconfirmed", "", {}),
        ("facebook", "facebook-good", "177", good, "delivered", "", {"company": "222"}),
        ("facebook", "facebook-second", "178", second, "delivered", "", {"company": "222"}),
        ("facebook", "facebook-hidden", "179", good, "delivered", "member-hidden", {"company": "222"}),
        ("linkedin", "linkedin-second", "urn:li:ugcPost:349", second, "delivered", "", {"company": "311"}),
        ("linkedin-profile", "profile-good", "urn:li:ugcPost:401", good, "delivered", "", {"company": "P1"}),
        ("x", "x-second", "711", second, "delivered", "", {"company": "719"}),
        ("x", "x-missing-work", "712", str(uuid4()), "delivered", "", {"company": "719"}),
        ("instagram", "instagram-good", "999", good, "delivered", "", {"company": "555"}),
        ("instagram", "instagram-second", "1000", second, "delivered", "", {"company": "555"}),
        ("tiktok", "tiktok-good", "tiktok_video_1", good, "delivered", "", {"company": "9001"}),
        ("tumblr", "tumblr-good", "777", good, "delivered", "", {"company": "fixtureblog"}),
        ("shopify", "shopify-good", "gid://shopify/Video/123", good, "delivered", "", {
            "company": "gid://shopify/Product/456", "shop": "shop.myshopify.com"}),
    ):
        jobs[label] = provider_name + "-" + uuid4().hex
        seed_job(database, jobs[label], provider_name, remote, work_id, metadata, state, owner)

    metrics_headers = {"X-CuePorch-Social-Metrics": "1"}

    def read_metrics(label, work_id, headers=None):
        return requests.post(
            base + "/api/analytics/social/" + jobs[label],
            headers=(headers or auth) | metrics_headers,
            json={"video": work_id}, timeout=15,
        )

    outcomes = {
        "instagram-good": ("reported", {
            "views": 120, "impressions": 150, "likes": 7, "comments": 3, "shares": 4}, None),
        "instagram-second": ("reported", {
            "views": 40, "impressions": None, "likes": 6, "comments": 1, "shares": None}, None),
        "profile-good": ("reported", {
            "views": 66, "impressions": None, "likes": 5, "comments": 2, "shares": None}, None),
        "tiktok-good": ("unavailable", EMPTY, TIKTOK_REASON),
        "tumblr-good": ("unavailable", EMPTY, TUMBLR_REASON),
        "shopify-good": ("unavailable", EMPTY, SHOPIFY_REASON),
    }
    for label, (status_name, values, reason) in outcomes.items():
        work_id = second if label == "instagram-second" else good
        before = len(calls)
        response = read_metrics(label, work_id)
        assert response.status_code == 200, response.text
        assert response.json() == {"status": status_name, "metrics": values, "reason": reason}
        if status_name == "unavailable":
            assert len(calls) == before

    listing = requests.get(base + "/api/analytics/social", headers=auth,
                           params={"video": good}, timeout=15)
    assert listing.status_code == 200, listing.text
    published = listing.json()["publications"]
    assert len(published) == 7
    assert all(item["work"] == good and item["title"] == "Report film" for item in published)
    assert {item["provider"]: item["link"] for item in published} == {
        "youtube": "https://www.youtube.com/watch?v=AcbaAb_0123",
        "facebook": "https://www.facebook.com/222/videos/177/",
        "linkedin-profile": "https://www.linkedin.com/feed/update/urn:li:ugcPost:401/",
        "instagram": None,
        "tiktok": "https://ads.tiktok.com/",
        "tumblr": "https://www.tumblr.com/fixtureblog/777",
        "shopify": "https://shop.myshopify.com/admin/products/456",
    }
    all_publications = requests.get(base + "/api/analytics/social", headers=auth, timeout=15)
    assert all_publications.status_code == 200, all_publications.text
    assert {item["id"] for item in all_publications.json()["publications"]} == {
        jobs[label] for label in (
            "youtube-good", "youtube-second", "facebook-good", "facebook-second", "linkedin-second",
            "profile-good", "x-second", "instagram-good", "instagram-second", "tiktok-good",
            "tumblr-good", "shopify-good",
        )
    }

    response = requests.get(base + "/api/analytics/social/report", headers=auth, timeout=20)
    assert response.status_code == 200, response.text
    report = response.json()
    assert report["filters"] == {"video": None, "provider": None, "destination": None}
    assert report["count"] == 12 and report["truncated"] is False
    assert report["statuses"] == {"reported": 9, "unavailable": 3}
    assert report["totals"] == {"views": 371, "impressions": 234, "likes": 29, "comments": 11, "shares": 20}
    assert report["reported"] == {"views": 9, "impressions": 3, "likes": 9, "comments": 8, "shares": 7}
    entries = {entry["id"]: entry for entry in report["publications"]}
    assert [entry["id"] for entry in report["publications"]] == [jobs[label] for label in (
        "shopify-good", "tumblr-good", "tiktok-good", "instagram-second", "instagram-good", "x-second",
        "profile-good", "linkedin-second", "facebook-second", "facebook-good", "youtube-second", "youtube-good",
    )]
    expected_entries = {
        jobs["shopify-good"]: dict(
            id=jobs["shopify-good"], work=good, title="Report film", provider="shopify", provider_name="Shopify",
            destination="gid://shopify/Product/456", link="https://shop.myshopify.com/admin/products/456",
            status="unavailable", reason=SHOPIFY_REASON, metrics=EMPTY),
        jobs["tumblr-good"]: dict(
            id=jobs["tumblr-good"], work=good, title="Report film", provider="tumblr", provider_name="Tumblr",
            destination="fixtureblog", link="https://www.tumblr.com/fixtureblog/777",
            status="unavailable", reason=TUMBLR_REASON, metrics=EMPTY),
        jobs["tiktok-good"]: dict(
            id=jobs["tiktok-good"], work=good, title="Report film", provider="tiktok", provider_name="TikTok Business",
            destination="9001", link="https://ads.tiktok.com/",
            status="unavailable", reason=TIKTOK_REASON, metrics=EMPTY),
        jobs["instagram-second"]: dict(
            id=jobs["instagram-second"], work=second, title="=SUM(A1_A2)", provider="instagram",
            provider_name="Instagram", destination="555", link=None, status="reported", reason=None,
            metrics={"views": 40, "impressions": None, "likes": 6, "comments": 1, "shares": None}),
        jobs["instagram-good"]: dict(
            id=jobs["instagram-good"], work=good, title="Report film", provider="instagram",
            provider_name="Instagram", destination="555", link=None, status="reported", reason=None,
            metrics={"views": 120, "impressions": 150, "likes": 7, "comments": 3, "shares": 4}),
        jobs["x-second"]: dict(
            id=jobs["x-second"], work=second, title="=SUM(A1_A2)", provider="x", provider_name="X",
            destination="719", link="https://x.com/i/web/status/711", status="reported", reason=None,
            metrics={"views": 24, "impressions": 50, "likes": 8, "comments": 1, "shares": 3}),
        jobs["profile-good"]: dict(
            id=jobs["profile-good"], work=good, title="Report film", provider="linkedin-profile",
            provider_name="LinkedIn Profile", destination="P1",
            link="https://www.linkedin.com/feed/update/urn:li:ugcPost:401/",
            status="reported", reason=None,
            metrics={"views": 66, "impressions": None, "likes": 5, "comments": 2, "shares": None}),
        jobs["linkedin-second"]: dict(
            id=jobs["linkedin-second"], work=second, title="=SUM(A1_A2)", provider="linkedin",
            provider_name="LinkedIn Company Pages", destination="311",
            link="https://www.linkedin.com/feed/update/urn:li:ugcPost:349/",
            status="reported", reason=None,
            metrics={"views": 12, "impressions": 34, "likes": 1, "comments": 0, "shares": 2}),
        jobs["facebook-second"]: dict(
            id=jobs["facebook-second"], work=second, title="=SUM(A1_A2)", provider="facebook",
            provider_name="Facebook Pages", destination="222",
            link="https://www.facebook.com/222/videos/178/", status="reported", reason=None,
            metrics={"views": 37, "impressions": None, "likes": 0, "comments": 1, "shares": 3}),
        jobs["facebook-good"]: dict(
            id=jobs["facebook-good"], work=good, title="Report film", provider="facebook",
            provider_name="Facebook Pages", destination="222",
            link="https://www.facebook.com/222/videos/177/", status="reported", reason=None,
            metrics={"views": 37, "impressions": None, "likes": 0, "comments": 2, "shares": 3}),
        jobs["youtube-second"]: dict(
            id=jobs["youtube-second"], work=second, title="=SUM(A1_A2)", provider="youtube",
            provider_name="YouTube", destination=None,
            link="https://www.youtube.com/watch?v=DcbaAb_0123", status="reported", reason=None,
            metrics={"views": 10, "impressions": None, "likes": 2, "comments": None, "shares": 1}),
        jobs["youtube-good"]: dict(
            id=jobs["youtube-good"], work=good, title="Report film", provider="youtube",
            provider_name="YouTube", destination=None,
            link="https://www.youtube.com/watch?v=AcbaAb_0123", status="reported", reason=None,
            metrics={"views": 25, "impressions": None, "likes": 0, "comments": 1, "shares": 4}),
    }
    assert entries == expected_entries
    assert report["videos"] == [
        dict(work=good, title="Report film", count=7, statuses={"reported": 4, "unavailable": 3},
             totals={"views": 248, "impressions": 150, "likes": 12, "comments": 8, "shares": 11},
             reported={"views": 4, "impressions": 1, "likes": 4, "comments": 4, "shares": 3}),
        dict(work=second, title="=SUM(A1_A2)", count=5, statuses={"reported": 5},
             totals={"views": 123, "impressions": 84, "likes": 17, "comments": 3, "shares": 9},
             reported={"views": 5, "impressions": 2, "likes": 5, "comments": 4, "shares": 4}),
    ]
    destinations = {(group["provider"], group["destination"]): group for group in report["destinations"]}
    assert [(group["provider"], group["destination"]) for group in report["destinations"]] == [
        ("shopify", "gid://shopify/Product/456"), ("tumblr", "fixtureblog"), ("tiktok", "9001"),
        ("instagram", "555"), ("x", "719"), ("linkedin-profile", "P1"), ("linkedin", "311"),
        ("facebook", "222"), ("youtube", None),
    ]
    assert destinations[("instagram", "555")] == dict(
        provider="instagram", provider_name="Instagram", destination="555", count=2,
        statuses={"reported": 2},
        totals={"views": 160, "impressions": 150, "likes": 13, "comments": 4, "shares": 4},
        reported={"views": 2, "impressions": 1, "likes": 2, "comments": 2, "shares": 1})
    assert destinations[("facebook", "222")] == dict(
        provider="facebook", provider_name="Facebook Pages", destination="222", count=2,
        statuses={"reported": 2},
        totals={"views": 74, "impressions": None, "likes": 0, "comments": 3, "shares": 6},
        reported={"views": 2, "impressions": 0, "likes": 2, "comments": 2, "shares": 2})
    assert destinations[("youtube", None)] == dict(
        provider="youtube", provider_name="YouTube", destination=None, count=2,
        statuses={"reported": 2},
        totals={"views": 35, "impressions": None, "likes": 2, "comments": 1, "shares": 5},
        reported={"views": 2, "impressions": 0, "likes": 2, "comments": 1, "shares": 2})
    assert destinations[("tiktok", "9001")] == dict(
        provider="tiktok", provider_name="TikTok Business", destination="9001", count=1,
        statuses={"unavailable": 1}, totals=EMPTY,
        reported={name: 0 for name in METRICS})

    def report_get(**params):
        return requests.get(base + "/api/analytics/social/report", headers=auth, params=params, timeout=20)

    filtered = report_get(video=good)
    assert filtered.status_code == 200, filtered.text
    video_report = filtered.json()
    assert video_report["filters"] == {"video": good, "provider": None, "destination": None}
    assert video_report["count"] == 7
    assert video_report["totals"] == {"views": 248, "impressions": 150, "likes": 12, "comments": 8, "shares": 11}
    assert video_report["videos"] == [report["videos"][0]]
    assert len(video_report["destinations"]) == 7
    assert {entry["work"] for entry in video_report["publications"]} == {good}

    instagram_report = report_get(provider="instagram").json()
    assert instagram_report["filters"] == {"video": None, "provider": "instagram", "destination": None}
    assert instagram_report["count"] == 2
    assert {entry["provider"] for entry in instagram_report["publications"]} == {"instagram"}
    assert instagram_report["totals"] == {"views": 160, "impressions": 150, "likes": 13, "comments": 4, "shares": 4}
    assert instagram_report["statuses"] == {"reported": 2}
    assert [group["work"] for group in instagram_report["videos"]] == [second, good]
    assert {group["work"]: group for group in instagram_report["videos"]}[good] == dict(
        work=good, title="Report film", count=1, statuses={"reported": 1},
        totals={"views": 120, "impressions": 150, "likes": 7, "comments": 3, "shares": 4},
        reported={"views": 1, "impressions": 1, "likes": 1, "comments": 1, "shares": 1})
    assert instagram_report["destinations"] == [dict(
        provider="instagram", provider_name="Instagram", destination="555", count=2,
        statuses={"reported": 2},
        totals={"views": 160, "impressions": 150, "likes": 13, "comments": 4, "shares": 4},
        reported={"views": 2, "impressions": 1, "likes": 2, "comments": 2, "shares": 1})]

    facebook_report = report_get(destination="222").json()
    assert facebook_report["filters"] == {"video": None, "provider": None, "destination": "222"}
    assert facebook_report["count"] == 2
    assert {entry["id"] for entry in facebook_report["publications"]} == {
        jobs["facebook-good"], jobs["facebook-second"]}
    assert facebook_report["totals"] == {"views": 74, "impressions": None, "likes": 0, "comments": 3, "shares": 6}
    empty_destination = report_get(video=second, provider="youtube", destination="").json()
    assert empty_destination["filters"] == {"video": second, "provider": "youtube", "destination": None}
    assert empty_destination["count"] == 1 and empty_destination["publications"][0]["id"] == jobs["youtube-second"]

    csv_response = requests.get(base + "/api/analytics/social/report.csv", headers=auth,
                                params={"video": good}, timeout=20)
    assert csv_response.status_code == 200, csv_response.text
    assert csv_response.headers["Content-Type"].startswith("text/csv")
    assert csv_response.headers["Content-Disposition"] == 'attachment; filename="cueporch-social-report.csv"'
    assert "no-store" in csv_response.headers["Cache-Control"]
    csv_rows = list(csv.DictReader(StringIO(csv_response.text)))
    assert list(csv_rows[0].keys()) == list(COLUMNS)
    assert [row["provider"] for row in csv_rows] == [
        "shopify", "tumblr", "tiktok", "instagram", "linkedin-profile", "facebook", "youtube"]
    csv_by_provider = {row["provider"]: row for row in csv_rows}
    assert csv_by_provider["instagram"] == {
        "video_id": good, "video_title": "Report film", "provider": "instagram", "provider_name": "Instagram",
        "destination": "555", "status": "reported", "reason": "", "link": "",
        "views": "120", "impressions": "150", "likes": "7", "comments": "3", "shares": "4",
    }
    assert csv_by_provider["tiktok"]["status"] == "unavailable"
    assert csv_by_provider["tiktok"]["reason"] == TIKTOK_REASON
    assert csv_by_provider["tiktok"]["link"] == "https://ads.tiktok.com/"
    assert [csv_by_provider["tiktok"][name] for name in METRICS] == [""] * 5
    assert csv_by_provider["youtube"] == {
        "video_id": good, "video_title": "Report film", "provider": "youtube", "provider_name": "YouTube",
        "destination": "", "status": "reported", "reason": "",
        "link": "https://www.youtube.com/watch?v=AcbaAb_0123",
        "views": "25", "impressions": "", "likes": "0", "comments": "1", "shares": "4",
    }
    assert csv_by_provider["linkedin-profile"]["link"] == (
        "https://www.linkedin.com/feed/update/urn:li:ugcPost:401/")

    full_csv = requests.get(base + "/api/analytics/social/report.csv", headers=auth, timeout=20)
    assert full_csv.status_code == 200, full_csv.text
    full_rows = list(csv.DictReader(StringIO(full_csv.text)))
    assert len(full_rows) == 12
    formula_row = next(row for row in full_rows if row["video_id"] == second and row["provider"] == "youtube")
    assert formula_row["video_title"] == "'=SUM(A1_A2)"
    format_csv = report_get(format="csv", video=good)
    assert format_csv.headers["Content-Type"].startswith("text/csv")
    assert format_csv.text == csv_response.text
    format_json = requests.get(base + "/api/analytics/social/report.csv", headers=auth,
                               params={"format": "json", "video": good}, timeout=20)
    assert format_json.headers["Content-Type"].startswith("application/json")
    assert format_json.json()["count"] == 7

    team = {"X-CuePorch-Team": "1"}
    invitation = requests.post(base + "/api/team/invitations", headers=auth | team,
                               json={"role": "contributor", "email": "publisher@example.invalid"}, timeout=15)
    assert invitation.status_code == 201, invitation.text
    member = requests.Session()
    joined = member.post(base + "/api/team/join", headers=team, json={
        "name": "Publisher", "password": "Fixture publication password",
        "invitation": invitation.json()["path"].split("#")[1],
    }, timeout=15)
    assert joined.status_code == 201, joined.text
    person = joined.json()["id"]
    shared = requests.put(base + f"/api/team/members/{person}/works/{good}", headers=auth | team,
                          json={"permission": "edit"}, timeout=15)
    assert shared.status_code == 204, shared.text
    with closing(sqlite3.connect(database)) as con, con:
        con.execute("UPDATE social_publication SET actor=? WHERE work=? AND state='delivered'",
                    ("team:" + person, good))
    member_header = team | {"Authorization": "Bearer team-session"}
    assert member.get(base + "/api/analytics/social/report", headers=member_header, timeout=15).status_code == 403
    own_report = member.get(base + "/api/analytics/social/report", headers=member_header,
                            params={"video": good}, timeout=20)
    assert own_report.status_code == 200, own_report.text
    assert own_report.json()["count"] == 7
    assert {entry["work"] for entry in own_report.json()["publications"]} == {good}
    member_metrics = member.post(base + "/api/analytics/social/" + jobs["instagram-good"],
                                 headers=member_header | metrics_headers, json={"video": good}, timeout=15)
    assert member_metrics.status_code == 200, member_metrics.text
    assert member_metrics.json()["status"] == "reported"
    revoked = requests.delete(base + f"/api/team/members/{person}/works/{good}", headers=auth | team,
                              json={}, timeout=15)
    assert revoked.status_code == 204, revoked.text
    denied = member.get(base + "/api/analytics/social/report", headers=member_header,
                        params={"video": good}, timeout=15)
    assert denied.status_code == 404


def test_social_report_empty_disconnected_and_boundaries(report_station, tmp_path, monkeypatch):
    base, auth, database = report_station
    clip = generate_replacement(tmp_path / "boundary.mp4", width=320)
    good = upload(base, auth, clip, "Boundary film")
    operator = auth["Authorization"].split()[-1]
    calls = []

    empty_report = requests.get(base + "/api/analytics/social/report", headers=auth,
                                params={"video": good}, timeout=15)
    assert empty_report.status_code == 200, empty_report.text
    assert empty_report.json() == {
        "filters": {"video": good, "provider": None, "destination": None},
        "publications": [], "videos": [], "destinations": [], "truncated": False,
        "count": 0, "statuses": {}, "totals": EMPTY, "reported": {name: 0 for name in METRICS},
    }
    empty_csv = requests.get(base + "/api/analytics/social/report.csv", headers=auth, timeout=15)
    assert empty_csv.status_code == 200
    assert empty_csv.text == ",".join(COLUMNS) + "\r\n"

    assert requests.get(base + "/api/analytics/social/report?video=" + str(uuid4()),
                        headers=auth, timeout=15).status_code == 404
    assert requests.get(base + "/api/analytics/social/report", timeout=15).status_code == 403
    assert requests.get(base + "/api/analytics/social/report", headers=auth | {"Origin": "https://stranger.example"},
                        timeout=15).status_code == 403
    for query in (
        {"provider": "myspace"},
        {"format": "xml"},
        {"destination": "bad\nvalue"},
        {"destination": "a" * 513},
    ):
        assert requests.get(base + "/api/analytics/social/report", headers=auth, params=query,
                            timeout=15).status_code == 400
        assert requests.get(base + "/api/analytics/social/report.csv", headers=auth, params=query,
                            timeout=15).status_code == 400
    assert requests.get(base + "/api/analytics/social/report", headers=auth, params={"destination": ""},
                        timeout=15).status_code == 200

    page = requests.get(base + "/operator/analytics/social", headers=auth, timeout=15)
    assert page.status_code == 200
    for marker in (
        'id="socialMetricsReport"', "Open consolidated report", 'id="socialMetricsCsv"',
        "Download CSV report", 'id="socialMetricsReportPanel"', "Consolidated report",
        'id="socialMetricsReportRows"',
    ):
        assert marker in page.text
    script = requests.get(base + "/static/ui/social_metrics.js", timeout=15)
    assert script.status_code == 200
    assert "/api/analytics/social/report" in script.text
    assert "cueporch-social-report.csv" in script.text

    def provider(method, address, *, headers=None, params=None, **kwargs):
        parsed = urlsplit(address)
        label, path = parsed.hostname, unquote(parsed.path)
        calls.append((label, path, params))
        assert method == "GET"
        if label == "graph.facebook.com":
            assert headers["Authorization"] == "Bearer fixture-instagram"
            if path == "/v27.0/999":
                with closing(sqlite3.connect(database)) as con, con:
                    con.execute("DELETE FROM workspace_integration_connection WHERE provider='instagram'")
                return reply({"id": "999", "media_type": "REELS", "like_count": 7, "comments_count": 3})
            assert path == "/v27.0/999/insights"
            return reply({"data": [
                {"name": "views", "total_value": {"value": 120}},
                {"name": "shares", "total_value": {"value": 4}},
            ]})
        if label == "api.linkedin.com":
            assert headers["Authorization"] == "Bearer fixture-profile-token"
            assert path == "/rest/posts/urn:li:ugcPost:401"
            return reply({}, 403)
        assert label == "api.x.com" and path == "/2/tweets/711"
        return reply({}, 429)

    monkeypatch.setattr(workspace_oauth, "provider_request", provider)
    monkeypatch.setattr(facebook_upload, "provider_request", provider)
    seed = provider_connections(operator)
    seed_connections(database, seed, ("instagram", "linkedin-profile", "x"))
    jobs = {}
    for provider_name, label, remote, metadata in (
        ("instagram", "instagram", "999", {"company": "555"}),
        ("linkedin-profile", "linkedin-profile", "urn:li:ugcPost:401", {"company": "P1"}),
        ("x", "x", "711", {"company": "719"}),
    ):
        jobs[label] = provider_name + "-" + uuid4().hex
        seed_job(database, jobs[label], provider_name, remote, good, metadata)

    response = requests.get(base + "/api/analytics/social/report", headers=auth, timeout=20)
    assert response.status_code == 200, response.text
    report = response.json()
    assert report["count"] == 3
    assert report["statuses"] == {"permission": 1, "rate_limit": 1, "disconnected": 1}
    assert report["totals"] == EMPTY and report["reported"] == {name: 0 for name in METRICS}
    entries = {entry["id"]: entry for entry in report["publications"]}
    assert [entry["provider"] for entry in report["publications"]] == ["x", "linkedin-profile", "instagram"]
    assert entries[jobs["instagram"]]["status"] == "disconnected"
    assert entries[jobs["instagram"]]["reason"] == DISCONNECTED_REASON
    assert entries[jobs["instagram"]]["metrics"] == EMPTY
    assert entries[jobs["instagram"]]["link"] is None
    assert entries[jobs["linkedin-profile"]]["status"] == "permission"
    assert entries[jobs["linkedin-profile"]]["reason"] == PERMISSION_REASON
    assert entries[jobs["linkedin-profile"]]["metrics"] == EMPTY
    assert entries[jobs["linkedin-profile"]]["link"] == "https://www.linkedin.com/feed/update/urn:li:ugcPost:401/"
    assert entries[jobs["x"]]["status"] == "rate_limit"
    assert entries[jobs["x"]]["reason"] == RATE_LIMIT_REASON
    assert entries[jobs["x"]]["metrics"] == EMPTY
    assert entries[jobs["x"]]["link"] == "https://x.com/i/web/status/711"
    assert report["videos"] == [dict(
        work=good, title="Boundary film", count=3,
        statuses={"permission": 1, "rate_limit": 1, "disconnected": 1},
        totals=EMPTY, reported={name: 0 for name in METRICS})]
    assert {group["provider"] for group in report["destinations"]} == {"instagram", "linkedin-profile", "x"}

    csv_rows = list(csv.DictReader(StringIO(requests.get(
        base + "/api/analytics/social/report.csv", headers=auth, timeout=20).text)))
    assert [row["provider"] for row in csv_rows] == ["x", "linkedin-profile", "instagram"]
    assert (csv_rows[0]["status"], csv_rows[0]["reason"]) == ("rate_limit", RATE_LIMIT_REASON)
    assert all(csv_rows[0][name] == "" for name in METRICS)

    before = len(calls)
    individual = requests.post(
        base + "/api/analytics/social/" + jobs["instagram"],
        headers=auth | {"X-CuePorch-Social-Metrics": "1"}, json={"video": good}, timeout=15,
    )
    assert individual.status_code == 200, individual.text
    assert individual.json() == {"status": "disconnected", "metrics": EMPTY, "reason": DISCONNECTED_REASON}
    assert len(calls) == before


def test_social_report_csv_truncation_headers(report_station, tmp_path, monkeypatch):
    base, auth, database = report_station
    clip = generate_replacement(tmp_path / "truncate.mp4", width=320)
    crowded = upload(base, auth, clip, "Crowded film")
    single = upload(base, auth, clip, "Single film")
    empty = upload(base, auth, clip, "Empty film")
    operator = auth["Authorization"].split()[-1]

    def unexpected_provider(*args, **kwargs):
        raise AssertionError("TikTok reporting must not make outbound provider requests.")

    monkeypatch.setattr(workspace_oauth, "provider_request", unexpected_provider)
    monkeypatch.setattr(facebook_upload, "provider_request", unexpected_provider)
    seed = provider_connections(operator)
    seed_connections(database, seed, ("tiktok",))
    for index in range(1, 102):
        seed_job(database, f"tiktok-{index:032x}", "tiktok", f"tiktok_video_{index}", crowded, {"company": "9001"})
    seed_job(database, f"tiktok-{200:032x}", "tiktok", "tiktok_video_200", single, {"company": "9001"})

    truncated_csv = requests.get(base + "/api/analytics/social/report.csv", headers=auth,
                                 params={"video": crowded}, timeout=20)
    assert truncated_csv.status_code == 200, truncated_csv.text
    assert truncated_csv.headers["X-CuePorch-Report-Truncated"] == "true"
    assert truncated_csv.headers["X-CuePorch-Report-Limit"] == "100"
    lines = truncated_csv.text.splitlines()
    assert len(lines) == 101
    rows = list(csv.DictReader(StringIO(truncated_csv.text)))
    assert len(rows) == 100

    format_csv = requests.get(base + "/api/analytics/social/report", headers=auth,
                              params={"video": crowded, "format": "csv"}, timeout=20)
    assert format_csv.status_code == 200, format_csv.text
    assert format_csv.headers["X-CuePorch-Report-Truncated"] == "true"
    assert format_csv.headers["X-CuePorch-Report-Limit"] == "100"
    assert format_csv.text == truncated_csv.text

    single_csv = requests.get(base + "/api/analytics/social/report.csv", headers=auth,
                              params={"video": single}, timeout=20)
    assert single_csv.status_code == 200, single_csv.text
    assert single_csv.headers["X-CuePorch-Report-Truncated"] == "false"
    assert single_csv.headers["X-CuePorch-Report-Limit"] == "100"
    assert len(list(csv.DictReader(StringIO(single_csv.text)))) == 1

    empty_csv = requests.get(base + "/api/analytics/social/report.csv", headers=auth,
                             params={"video": empty}, timeout=20)
    assert empty_csv.status_code == 200, empty_csv.text
    assert empty_csv.headers["X-CuePorch-Report-Truncated"] == "false"
    assert empty_csv.headers["X-CuePorch-Report-Limit"] == "100"
    assert len(list(csv.DictReader(StringIO(empty_csv.text)))) == 0
