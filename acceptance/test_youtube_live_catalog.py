import base64
import hashlib
import json
import secrets
import sqlite3
import sys
import unittest
from contextlib import ExitStack, closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlencode

import requests
from flask import Flask, redirect, request
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from installed_simulcast import wait_until
from test_drive_import import QuietHandler, service_worker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import event_simulcast
import live_destination_series
from institution import create_app
import youtube_live
from youtube_rtmps_fixture import check_destination_rtmps, check_youtube_rtmps


class YouTubeLiveCatalog(unittest.TestCase):
    def test_connect_catalog_pages_refresh_disconnect(self):
        with ExitStack() as cleanup:
            root = Path(cleanup.enter_context(TemporaryDirectory()))
            (root / "objects").mkdir()
            (root / "manifest.json").write_text(json.dumps(dict(institution="station", schema=1, works=[])))
            remote = Flask("youtube-live-fixture")
            provider = make_server("127.0.0.1", 0, remote, request_handler=QuietHandler, threaded=True)
            origin = f"http://127.0.0.1:{provider.server_port}"
            service = make_server("127.0.0.1", 0, remote, request_handler=QuietHandler, threaded=True)
            base = f"http://127.0.0.1:{service.server_port}"
            callback = base + "/integration/oauth/youtube-live/callback"
            observed = dict(refresh=False, revoked=False, uploaded=False)
            observed.update(broadcast_pages=[], broadcast_fetch=False, stream_fetch=False)
            observed.update(single_channel=False, show_created=False, writes=[])
            created_broadcast, created_stream = {}, {}
            completed_broadcasts = {}
            cleanup.enter_context(patch("event_peer.host_available", return_value=True))
            raw_secrets = ("old-live-access", "fresh-live-access", "live-refresh", "fixture-secret")
            cleanup.enter_context(patch.multiple(
                youtube_live,
                OAUTH=replace(
                    youtube_live.OAUTH,
                    authorization_url=origin + "/oauth/authorize",
                    token_url=origin + "/oauth/token",
                    revoke_url=origin + "/oauth/revoke",
                ),
                API=origin,
            ))
            cleanup.enter_context(patch.dict("os.environ", {
                "CUEPORCH_PUBLIC_URL": "",
                "CUEPORCH_YOUTUBE_LIVE_CLIENT_ID": "cueporch",
                "CUEPORCH_YOUTUBE_LIVE_CLIENT_SECRET": "fixture-secret",
            }))
            operator = secrets.token_urlsafe(32)
            database = root / "workspace.sqlite"
            scheduler_targets = set()
            original_update = event_simulcast.Simulcast.update

            def capture_candidates(self, candidates):
                nonlocal scheduler_targets
                if self.directory.name == "event-simulcast":
                    scheduler_targets = {row["id"] for _, _, rows, _ in candidates.values() for row in rows}
                    return
                original_update(self, candidates)

            cleanup.enter_context(patch.object(event_simulcast.Simulcast, "update", capture_candidates))
            cleanup.enter_context(patch.object(live_destination_series, "SCAN_INTERVAL", 0.2))

            with patch("institution.library_worker.start", return_value=lambda: None):
                app = create_app(root, database, operator, "station")
            stops = [stop for name, stop in app.extensions.items() if name.startswith("stop_")]

            def stop_app():
                while stops:
                    stops.pop()()

            cleanup.callback(stop_app)
            service.app = app

            @remote.get("/oauth/authorize")
            def authorize():
                assert request.args["client_id"] == "cueporch"
                assert request.args["redirect_uri"] == callback
                assert request.args["scope"] == youtube_live.OAUTH.scope
                assert request.args["code_challenge_method"] == "S256"
                observed["challenge"] = request.args["code_challenge"]
                return redirect(callback + "?" + urlencode(dict(state=request.args["state"], code="live-code")))

            @remote.post("/oauth/token")
            def token():
                assert request.form["client_id"] == "cueporch"
                assert request.form["client_secret"] == "fixture-secret"
                if request.form["grant_type"] == "authorization_code":
                    assert request.form["code"] == "live-code"
                    assert request.form["redirect_uri"] == callback
                    verifier = request.form["code_verifier"]
                    assert verifier
                    challenge = base64.urlsafe_b64encode(
                        hashlib.sha256(verifier.encode()).digest()
                    ).rstrip(b"=").decode()
                    assert challenge == observed["challenge"]
                    access, refresh = "old-live-access", "live-refresh"
                else:
                    assert request.form["grant_type"] == "refresh_token"
                    assert request.form["refresh_token"] == "live-refresh"
                    observed["refresh"] = True
                    access, refresh = "fresh-live-access", "live-refresh"
                return dict(
                    access_token=access,
                    refresh_token=refresh,
                    scope="https://www.googleapis.com/auth/youtube.force-ssl",
                    token_type="Bearer",
                    expires_in=3600,
                )

            @remote.post("/oauth/revoke")
            def revoke():
                assert request.form["token"] == "live-refresh"
                observed["revoked"] = True
                return "", 200

            @remote.post("/upload")
            def upload():
                observed["uploaded"] = True
                return "", 200

            @remote.get("/channels")
            def channels():
                assert request.args["mine"] == "true"
                assert request.args["part"] == "id,snippet"
                assert request.args["maxResults"] == "50"
                if observed["revoked"]:
                    return "revoked", 401
                auth = request.headers["Authorization"]
                if auth == "Bearer old-live-access":
                    return "expired", 401
                assert auth == "Bearer fresh-live-access"
                if request.args.get("pageToken") == "live-page-2":
                    return {"items": [{"id": "UC-live-2", "snippet": {"title": "Porch Live Two"}}]}
                if observed["single_channel"]:
                    return {"items": [{"id": "UC-live-1", "snippet": {"title": "Porch Live One"}}]}
                return {
                    "items": [{"id": "UC-live-1", "snippet": {"title": "Porch Live One"}}],
                    "nextPageToken": "live-page-2",
                }

            broadcast = {
                "id": "fixture-broadcast",
                "snippet": {
                    "channelId": "UC-live-1",
                    "title": "Porch Simulcast",
                    "scheduledStartTime": "2030-01-01T12:00:00Z",
                },
                "status": {"privacyStatus": "private", "lifeCycleStatus": "ready"},
                "contentDetails": {
                    "boundStreamId": "fixture-stream",
                    "enableAutoStart": True,
                    "enableAutoStop": True,
                },
            }
            non_eligible = {
                "id": "fixture-not-eligible",
                "snippet": {"channelId": "UC-live-1", "title": "Not eligible broadcast"},
                "status": {"privacyStatus": "public", "lifeCycleStatus": "complete"},
            }
            second_broadcast = {
                "id": "fixture-broadcast-2",
                "snippet": {
                    "channelId": "UC-live-1",
                    "title": "Porch Simulcast Two",
                    "scheduledStartTime": "2030-01-02T12:00:00Z",
                },
                "status": {"privacyStatus": "private", "lifeCycleStatus": "ready"},
                "contentDetails": {
                    "boundStreamId": "fixture-stream-2",
                    "enableAutoStart": True,
                    "enableAutoStop": True,
                },
            }

            @remote.get("/liveBroadcasts")
            def live_broadcasts():
                if request.args.get("id") in completed_broadcasts:
                    return {"items": [completed_broadcasts[request.args["id"]]]}
                if request.args.get("id") and request.args["id"] == created_broadcast.get("id"):
                    return {"items": [created_broadcast]}
                if request.args["part"] == "id,snippet":
                    assert request.args["mine"] == "true"
                    return {"items": [created_broadcast] if observed["show_created"] else []}
                if request.args.get("id"):
                    assert request.args["id"] == "fixture-broadcast"
                    observed["broadcast_fetch"] = True
                    return {"items": [broadcast]}
                assert request.args["mine"] == "true"
                if request.args.get("pageToken") == "broadcast-page-2":
                    observed["broadcast_pages"].append(2)
                    return {"items": [second_broadcast]}
                observed["broadcast_pages"].append(1)
                return {"items": [broadcast, non_eligible], "nextPageToken": "broadcast-page-2"}

            @remote.get("/liveStreams")
            def live_streams():
                if request.args.get("id") and request.args["id"] == created_stream.get("id"):
                    return {"items": [created_stream]}
                assert request.args["id"] == "fixture-stream"
                observed["stream_fetch"] = True
                return {"items": [{
                    "id": "fixture-stream",
                    "snippet": {"channelId": "UC-live-1", "title": "Porch Simulcast Stream"},
                    "cdn": {
                        "ingestionType": "rtmp",
                        "ingestionInfo": {
                            "rtmpsIngestionAddress": "rtmps://a.rtmps.youtube.com:443/live2",
                            "streamName": "fixture-live-stream-key",
                        },
                    },
                }]}

            @remote.post("/liveBroadcasts")
            def insert_broadcast():
                assert request.headers["Authorization"] == "Bearer fresh-live-access"
                assert request.args["part"] == "id,snippet,status,contentDetails"
                body = request.get_json()
                assert body["status"]["privacyStatus"] == "private"
                assert body["contentDetails"] == {"enableAutoStart": True, "enableAutoStop": True}
                assert body["snippet"]["description"].startswith("Created by CuePorch (")
                assert datetime.fromisoformat(body["snippet"]["scheduledStartTime"]) < datetime.fromisoformat(
                    body["snippet"]["scheduledEndTime"])
                broadcast_id = "series-broadcast" if observed.get("recurring_id") else "created-broadcast"
                if observed.get("restart"):
                    assert datetime.fromisoformat(body["snippet"]["scheduledStartTime"]).timestamp() > second + 10
                    broadcast_id = "restart-broadcast"
                elif observed.get("late"):
                    broadcast_id = "late-broadcast"
                created_broadcast.clear()
                created_broadcast.update(body, id=broadcast_id)
                created_broadcast["snippet"]["channelId"] = "UC-live-1"
                created_broadcast["status"]["lifeCycleStatus"] = "created"
                observed["writes"].append("broadcast")
                return {"error": "simulated loss after creating broadcast"}, 503

            @remote.post("/liveStreams")
            def insert_stream():
                assert request.headers["Authorization"] == "Bearer fresh-live-access"
                assert request.args["part"] == "id,snippet,cdn,contentDetails"
                body = request.get_json()
                assert body["cdn"] == {"resolution": "variable", "frameRate": "variable", "ingestionType": "rtmp"}
                assert body["contentDetails"] == {"isReusable": False}
                assert body["snippet"]["description"] == created_broadcast["snippet"]["description"]
                stream_id = "series-stream" if observed.get("recurring_id") else "created-stream"
                stream_key = "fixture-series-key" if observed.get("recurring_id") else "fixture-created-stream-key"
                if observed.get("restart"):
                    stream_id, stream_key = "restart-stream", "fixture-restart-key"
                elif observed.get("late"):
                    stream_id, stream_key = "late-stream", "fixture-late-key"
                created_stream.update(body, id=stream_id)
                created_stream["snippet"]["channelId"] = "UC-live-1"
                created_stream["cdn"]["ingestionInfo"] = {
                    "rtmpsIngestionAddress": "rtmps://a.rtmps.youtube.com:443/live2",
                    "streamName": stream_key,
                }
                observed["writes"].append("stream")
                return created_stream

            @remote.post("/liveBroadcasts/transition")
            def complete_broadcast():
                assert request.headers["Authorization"] == "Bearer fresh-live-access"
                assert request.args["id"] == created_broadcast["id"] == "series-broadcast"
                assert request.args["broadcastStatus"] == "complete"
                assert request.args["part"] == "id,snippet,status"
                assert created_broadcast["status"]["lifeCycleStatus"] == "live"
                if observed.get("unconfirmed_stop"):
                    return {"error": "simulated outage before completing broadcast"}, 503
                created_broadcast["status"]["lifeCycleStatus"] = "complete"
                completed_broadcasts[created_broadcast["id"]] = dict(created_broadcast)
                return {"error": "simulated loss after completing broadcast"}, 503

            @remote.post("/liveBroadcasts/bind")
            def bind_broadcast():
                assert request.headers["Authorization"] == "Bearer fresh-live-access"
                assert request.args["part"] == "id,snippet,contentDetails"
                assert request.args["id"] == created_broadcast["id"]
                assert request.args["streamId"] == created_stream["id"]
                assert not request.get_data()
                created_broadcast["status"]["lifeCycleStatus"] = "ready"
                created_broadcast["contentDetails"]["boundStreamId"] = created_stream["id"]
                observed["writes"].append("bind")
                return {"error": "simulated loss after binding"}, 503

            cleanup.enter_context(service_worker(provider))
            cleanup.enter_context(service_worker(service))
            with sync_playwright() as playwright, chromium(playwright) as browser:
                page = browser.new_page()
                api = page.context.request
                self.assertEqual(403, api.get(base + "/api/integrations/youtube-live/channels").status)
                page.add_init_script(
                    f"sessionStorage.setItem('cueporchOperator', {json.dumps(operator)});"
                )
                page.goto(base + "/operator/integrations")
                expect(page.get_by_role("heading", name="YouTube Live")).to_be_visible()
                page.get_by_role("button", name="Connect YouTube Live", exact=True).click()
                expect(page.locator("#integrationStatus")).to_contain_text("YouTube Live is connected.", timeout=15000)
                listed = api.get(
                    base + "/api/integrations/youtube-live/channels",
                    headers={"Authorization": f"Bearer {operator}"},
                )
                self.assertEqual(200, listed.status)
                for secret in raw_secrets:
                    self.assertNotIn(secret, listed.text())
                page.get_by_role("button", name="Show YouTube channels", exact=True).click()
                expect(page.get_by_text("Porch Live One")).to_be_visible(timeout=15000)
                page.get_by_role("button", name="More YouTube channels", exact=True).click()
                expect(page.get_by_text("Porch Live Two")).to_be_visible(timeout=15000)
                self.assertTrue(observed["refresh"])
                for secret in raw_secrets:
                    self.assertNotIn(secret, page.content())
                now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
                schedule = {
                    "timezone": "UTC",
                    "repeat": "days",
                    "count": 2,
                    "start": (now - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M"),
                    "end": (now + timedelta(minutes=12)).strftime("%Y-%m-%dT%H:%M"),
                }
                created = api.post(
                    base + "/api/live-events",
                    headers={"Authorization": f"Bearer {operator}"},
                    data={
                        "title": "YouTube rehearsal",
                        "slug": "youtube-rehearsal",
                        "visibility": "public",
                        "type": "live",
                        "latency": "standard",
                        "save_replay": False,
                        "schedule": schedule,
                    },
                )
                self.assertTrue(created.ok)
                created_body = created.json()
                event_id = created_body["id"]
                occurrences = created_body["occurrences"]
                occurrence_id = occurrences[0]["id"]
                self.assertIsInstance(event_id, str)
                self.assertIsInstance(occurrence_id, int)
                destinations_url = base + f"/api/live-events/{event_id}/{occurrence_id}/destinations"
                operator_headers = {"Authorization": f"Bearer {operator}"}

                def destination_rows(response):
                    return response.json()["destinations"]

                events = browser.new_page()
                events.add_init_script(
                    f"sessionStorage.setItem('cueporchOperator', {json.dumps(operator)});"
                )
                events.goto(base + "/operator/live-events")
                events.get_by_role("button", name="Open production for YouTube rehearsal", exact=False).first.click()
                events.get_by_text("Simulcast destinations", exact=True).click()
                events.get_by_role("button", name="Load YouTube broadcasts", exact=True).click()
                expect(events.locator("#youtubeBroadcastList option[value=fixture-broadcast]")).to_have_count(1)
                expect(events.locator("#youtubeBroadcastList option[value=fixture-not-eligible]")).to_have_count(0)
                events.get_by_role("button", name="More YouTube broadcasts", exact=True).click()
                expect(events.locator("#youtubeBroadcastList option[value=fixture-broadcast-2]")).to_have_count(1)
                events.get_by_role("combobox", name="YouTube broadcast", exact=True).select_option(value="fixture-broadcast")
                blocked = api.post(
                    destinations_url + "/youtube",
                    headers=operator_headers,
                    data=dict(broadcast="fixture-broadcast", channel="UC-live-1", series=True),
                )
                self.assertEqual(409, blocked.status)
                observed["single_channel"] = True
                series_checkbox = events.get_by_label("Create future YouTube broadcasts from this channel", exact=True)
                expect(series_checkbox).to_be_visible()
                expect(series_checkbox).not_to_be_checked()
                series_checkbox.check()
                events.get_by_role("button", name="Add YouTube destination", exact=True).click()
                expect(events.get_by_role("button", name="Turn off Porch Simulcast")).to_be_enabled()
                second_id = occurrences[1]["id"]
                series_url = base + f"/api/live-events/{event_id}/{second_id}/destinations/youtube/series"
                series = api.get(series_url, headers=operator_headers)
                self.assertTrue(series.ok)
                series_data = series.json()
                self.assertIs(True, series_data["active"])
                self.assertIs(True, series_data["inherited"])
                with closing(sqlite3.connect(database)) as db:
                    options, = db.execute("SELECT options FROM live_destination_series WHERE event=? AND provider='youtube-live'",
                                          (event_id,)).fetchone()
                    self.assertEqual({"privacy": broadcast["status"]["privacyStatus"]}, json.loads(options))
                deleted = api.delete(series_url, headers=operator_headers, data={"date": False})
                self.assertTrue(deleted.ok)
                observed["single_channel"] = False

                listed = api.get(destinations_url, headers=operator_headers)
                self.assertTrue(listed.ok)
                rows = destination_rows(listed)
                self.assertEqual(1, len(rows))
                destination = rows[0]
                self.assertEqual("waiting", destination["state"])
                self.assertNotIn("fixture-live-stream-key", listed.text())

                with closing(sqlite3.connect(database)) as conn:
                    secret_row = conn.execute(
                        "SELECT secret FROM live_simulcast_destination WHERE id = ?",
                        (destination["id"],),
                    ).fetchone()
                self.assertIsNotNone(secret_row)
                self.assertIsInstance(secret_row[0], bytes)
                self.assertNotIn(b"fixture-live-stream-key", secret_row[0])
                self.assertNotIn("fixture-live-stream-key", events.content())

                self.assertTrue(observed["broadcast_fetch"])
                self.assertTrue(observed["stream_fetch"])
                self.assertEqual([1, 2], observed["broadcast_pages"])

                other_occurrence_id = occurrences[1]["id"]
                other = api.get(
                    base + f"/api/live-events/{event_id}/{other_occurrence_id}/destinations",
                    headers=operator_headers,
                )
                self.assertTrue(other.ok)
                self.assertEqual([], destination_rows(other))

                self.assertEqual(
                    403,
                    api.post(
                        destinations_url + "/youtube",
                        headers=operator_headers,
                        data={"broadcast": "fixture-broadcast", "channel": "unowned"},
                    ).status,
                )
                self.assertEqual(
                    409,
                    api.post(
                        destinations_url + "/youtube",
                        headers=operator_headers,
                        data={"broadcast": "fixture-broadcast", "channel": "UC-live-1"},
                    ).status,
                )

                with closing(sqlite3.connect(database)) as connection, connection:
                    connection.execute(
                        "INSERT INTO live_occurrence(event,opens,origin,remote,delivery) VALUES (?,?,?,?,'ready')",
                        (event_id, occurrence_id, base, "fixture-remote"),
                    )

                wait_until(lambda: destination["id"] in scheduler_targets, 10, "The released YouTube destination was not selected.")
                check_youtube_rtmps(root, database, destination["id"], operator)

                observed["single_channel"] = True
                start = now + timedelta(hours=1)
                future = {
                    "title": "Future channel broadcast", "slug": "future-channel-broadcast",
                    "visibility": "public", "type": "live", "latency": "standard", "save_replay": False,
                    "schedule": dict(schedule, count=4, start=start.strftime("%Y-%m-%dT%H:%M"),
                                     end=(start + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")),
                }
                scheduled = api.post(base + "/api/live-events", headers=operator_headers, data=future)
                self.assertTrue(scheduled.ok, scheduled.text())
                creation = base + f"/api/live-events/{scheduled.json()['id']}/{int(start.timestamp())}/destinations/youtube/create"
                self.assertEqual(403, api.post(creation, data={}).status)

                creation_page = browser.new_page()
                creation_page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(operator)});")
                creation_page.goto(base + "/operator/live-events")
                creation_page.get_by_role("button", name="Open production for Future channel broadcast", exact=False).first.click()
                creation_page.get_by_text("Simulcast destinations", exact=True).click()
                expect(creation_page.get_by_role("checkbox", name="Create YouTube broadcasts for future dates")).to_be_checked()
                creation_page.get_by_role("button", name="Create YouTube broadcast").click()
                check_status = creation_page.get_by_role("button", name="Check creation status")
                expect(check_status).to_be_enabled()
                self.assertEqual(["broadcast"], observed["writes"])

                stop_app()
                with patch("institution.library_worker.start", return_value=lambda: None):
                    service.app = create_app(root, database, operator, "station")
                stops.extend(stop for name, stop in service.app.extensions.items() if name.startswith("stop_"))
                observed["show_created"] = True
                check_status.click()
                expect(check_status).to_be_enabled()
                self.assertEqual(["broadcast", "stream", "bind"], observed["writes"])
                check_status.click()
                expect(creation_page.get_by_text("YouTube broadcast created.")).to_be_visible()
                expect(creation_page.get_by_role("button", name="Turn off Future channel broadcast")).to_be_enabled()
                repeat = api.post(creation, headers=operator_headers, data={})
                self.assertEqual(200, repeat.status)
                self.assertEqual("complete", repeat.json()["state"])
                self.assertNotIn("fixture-created-stream-key", repeat.text() + creation_page.content())
                self.assertEqual(["broadcast", "stream", "bind"], observed["writes"])
                creation_page.close()

                series_event = scheduled.json()
                event_base = f"{base}/api/live-events/{series_event['id']}"
                _, second, third, fourth = [int(item["id"]) for item in series_event["occurrences"]]
                later_targets = f"{event_base}/{second}/destinations"
                skip_targets = f"{event_base}/{third}/destinations"
                last_series = f"{event_base}/{fourth}/destinations/youtube/series"
                series_suffix = "/youtube/series"
                active_series = dict(active=True, inherited=True, skipped=False)
                self.assertEqual(active_series, api.get(later_targets + series_suffix, headers=operator_headers).json())
                with closing(sqlite3.connect(database)) as connection:
                    connection.row_factory = sqlite3.Row
                    connection.execute("BEGIN IMMEDIATE")
                    row = connection.execute(
                        "SELECT * FROM live_destination_series WHERE event=? AND provider='youtube-live'",
                        (series_event["id"],),
                    ).fetchone()
                    live_destination_series.save(
                        connection, row["event"], row["provider"], row["owner"],
                        row["revision"], row["event_revision"], fourth, json.loads(row["options"]),
                    )
                    just_before_second = datetime.fromtimestamp(second, tz=timezone.utc) - timedelta(minutes=10)
                    due = live_destination_series.due(connection, just_before_second)
                    self.assertIn(second, {opens for row, opens in due if row["event"] == series_event["id"]})
                    connection.rollback()
                skipped = api.delete(skip_targets + series_suffix, headers=operator_headers, data={"date": True})
                self.assertTrue(skipped.ok, skipped.text())
                self.assertEqual(active_series | {"skipped": True, "restorable": True},
                                 api.get(skip_targets + series_suffix, headers=operator_headers).json())
                original_title = future["title"]
                revised_title = "Title-only revise keeps recurring inheritance"
                revised = api.put(event_base, headers=operator_headers,
                                  data=dict(series_event["event"], title=revised_title, revision=series_event["revision"]))
                self.assertTrue(revised.ok, revised.text())
                self.assertEqual(revised_title, revised.json()["event"]["title"])
                self.assertEqual(active_series, api.get(later_targets + series_suffix, headers=operator_headers).json())
                self.assertEqual(active_series | {"skipped": True, "restorable": True},
                                 api.get(skip_targets + series_suffix, headers=operator_headers).json())
                self.assertEqual(active_series, api.get(last_series, headers=operator_headers).json())
                restored = api.put(event_base, headers=operator_headers,
                                   data=dict(revised.json()["event"], title=original_title, revision=revised.json()["revision"]))
                self.assertTrue(restored.ok, restored.text())
                self.assertEqual(original_title, restored.json()["event"]["title"])

                policy = api.put(base + "/api/policy/publication", headers=operator_headers, data={"required": True})
                self.assertTrue(policy.ok, policy.text())
                held = api.post(base + "/api/live-events", headers=operator_headers,
                                data=dict(future, title="Needs publication approval", slug="needs-publication-approval"))
                self.assertTrue(held.ok, held.text())
                held_path = base + f"/api/live-events/{held.json()['id']}/{int(start.timestamp())}/destinations/youtube/create"
                refused = api.post(held_path, headers=operator_headers, data={})
                self.assertEqual(409, refused.status)
                self.assertEqual(["broadcast", "stream", "bind"], observed["writes"])

                third_local = series_event["occurrences"][2]["local"].replace("T", " ")
                skip_page = browser.new_page()
                skip_page.add_init_script(
                    f"sessionStorage.setItem('cueporchOperator', {json.dumps(operator)});"
                )
                skip_page.goto(base + "/operator/live-events")
                skip_page.get_by_role("button", name=f"Open production for Future channel broadcast at {third_local}",
                                      exact=True).click()
                skip_page.get_by_text("Simulcast destinations", exact=True).click()
                restore_button = skip_page.locator("#youtubeSeriesSkip")
                expect(restore_button).to_have_text("Restore YouTube on this date")
                restore_button.click()
                expect(restore_button).to_have_text("Skip YouTube on this date")
                self.assertEqual(active_series, api.get(skip_targets + series_suffix, headers=operator_headers).json())
                restored_again = api.put(skip_targets + series_suffix, headers=operator_headers, data={"date": True})
                self.assertTrue(restored_again.ok, restored_again.text())
                self.assertEqual(active_series, api.get(skip_targets + series_suffix, headers=operator_headers).json())
                expect(restore_button).to_have_text("Skip YouTube on this date")
                restore_button.click()
                expect(restore_button).to_have_text("Restore YouTube on this date")
                self.assertEqual(active_series | {"skipped": True, "restorable": True},
                                 api.get(skip_targets + series_suffix, headers=operator_headers).json())
                observed["recurring_id"] = True
                observed["show_created"] = False
                real_due = live_destination_series.due
                clock_at = datetime.fromtimestamp(second, tz=timezone.utc) - timedelta(minutes=10)
                stop_app()

                class SeriesClock(datetime):
                    @classmethod
                    def now(cls, tz=None):
                        return clock_at.astimezone(tz) if tz else clock_at.replace(tzinfo=None)

                with (patch.object(live_destination_series, "due", side_effect=lambda con, _: real_due(con, clock_at)),
                      patch.object(event_simulcast, "datetime", SeriesClock),
                      patch("institution.library_worker.start", return_value=lambda: None)):
                    service.app = create_app(root, database, operator, "station")
                    stops.extend(stop for name, stop in service.app.extensions.items() if name.startswith("stop_"))
                    wait_until(lambda: len(observed["writes"]) >= 4, 12,
                               "The scheduler did not send the recurring broadcast request.")
                    stop_app()
                    self.assertEqual(["broadcast", "stream", "bind", "broadcast"], observed["writes"])
                    with closing(sqlite3.connect(database)) as connection:
                        row = connection.execute(
                            "SELECT phase,broadcast FROM youtube_live_creation WHERE event=? AND opens=?",
                            (series_event["id"], second)).fetchone()
                        self.assertEqual(("broadcast_pending", None), tuple(row))

                    observed_writes = list(observed['writes'])
                    delete_response = api.delete(later_targets + series_suffix, headers=operator_headers, data={"date": True})
                    self.assertTrue(delete_response.ok, delete_response.text())
                    self.assertEqual(active_series | {"skipped": True, "restorable": True},
                                     api.get(later_targets + series_suffix, headers=operator_headers).json())
                    restored_again = api.put(later_targets + series_suffix, headers=operator_headers, data={"date": True})
                    self.assertTrue(restored_again.ok, restored_again.text())
                    self.assertEqual(observed_writes, list(observed['writes']))

                    clock_at = datetime.fromtimestamp(second + 10, tz=timezone.utc)
                    observed["show_created"] = True
                    service.app = create_app(root, database, operator, "station")
                    stops.extend(stop for name, stop in service.app.extensions.items() if name.startswith("stop_"))
                    wait_until(lambda: bool(destination_rows(api.get(later_targets, headers=operator_headers))),
                               12, "The restarted scheduler did not reconcile the YouTube broadcast after start.")
                    clock_at = datetime.fromtimestamp(third, tz=timezone.utc) - timedelta(minutes=10)
                    with closing(sqlite3.connect(database)) as connection:
                        connection.row_factory = sqlite3.Row
                        self.assertEqual([], list(real_due(connection, clock_at)))
                        row = connection.execute(
                            "SELECT phase,broadcast,stream FROM youtube_live_creation WHERE event=? AND opens=?",
                            (series_event["id"], second)).fetchone()
                        self.assertEqual(("complete", "series-broadcast", "series-stream"), tuple(row))
                self.assertEqual(second, int(datetime.fromisoformat(
                    created_broadcast["snippet"]["scheduledStartTime"]).timestamp()))
                self.assertEqual(["broadcast", "stream", "bind"] * 2, observed["writes"])
                kept = destination_rows(api.get(later_targets, headers=operator_headers))
                check_destination_rtmps(root, database, kept[0]["id"], operator, kept[0]["server"], "fixture-series-key")

                with closing(sqlite3.connect(database)) as con:
                    con.execute("INSERT INTO live_occurrence VALUES (?,?,'fixture','fixture','ready')",
                                (series_event["id"], second))
                    con.commit()

                class CurrentNow(datetime):
                    @classmethod
                    def now(cls, tz=None):
                        return datetime.fromtimestamp(second + 10, tz=timezone.utc)
                with patch.object(event_simulcast, "datetime", CurrentNow):
                    created_broadcast["status"]["lifeCycleStatus"] = "live"
                    observed["restart"] = True
                    old_path = later_targets + "/" + kept[0]["id"]
                    observed["unconfirmed_stop"] = True
                    blocked = api.put(old_path, headers=operator_headers, data={"enabled": False})
                    self.assertEqual(409, blocked.status, blocked.text())
                    blocked = api.put(old_path, headers=operator_headers, data={"enabled": True})
                    self.assertEqual(409, blocked.status, blocked.text())
                    self.assertFalse(destination_rows(api.get(later_targets, headers=operator_headers))[0]["enabled"])
                    self.assertEqual(["broadcast", "stream", "bind"] * 2, observed["writes"])
                    observed["unconfirmed_stop"] = False
                    r = api.put(old_path, headers=operator_headers, data={"enabled": False})
                    self.assertEqual(204, r.status, r.text())
                    self.assertIn("series-broadcast", completed_broadcasts)
                    r = api.put(old_path, headers=operator_headers, data={"enabled": True})
                    self.assertEqual(202, r.status, r.text())
                    stop_app()
                    with patch("institution.library_worker.start", return_value=lambda: None):
                        service.app = create_app(root, database, operator, "station")
                    stops.extend(stop for name, stop in service.app.extensions.items() if name.startswith("stop_"))
                    original_bound = youtube_live.bound_target

                    def skip_during_confirmation(*args, **kwargs):
                        bound = original_bound(*args, **kwargs)
                        response = requests.delete(
                            later_targets + series_suffix, headers=operator_headers, json={"date": True}, timeout=5,
                        )
                        self.assertEqual(200, response.status_code, response.text)
                        return bound

                    with patch.object(youtube_live, "bound_target", side_effect=skip_during_confirmation):
                        r = api.put(old_path, headers=operator_headers, data={"enabled": True})
                    self.assertEqual(409, r.status, r.text())
                    retained = destination_rows(api.get(later_targets, headers=operator_headers))
                    self.assertEqual([(old_path.rsplit("/", 1)[-1], False)],
                                     [(row["id"], row["enabled"]) for row in retained])
                    self.assertTrue(api.get(later_targets + series_suffix, headers=operator_headers).json()["skipped"])

                    r = api.put(old_path, headers=operator_headers, data={"enabled": True})
                    self.assertEqual(201, r.status, r.text())
                    kept = destination_rows(api.get(later_targets, headers=operator_headers))
                check_destination_rtmps(root, database, kept[0]["id"], operator, kept[0]["server"], "fixture-restart-key")
                self.assertEqual(active_series, api.get(later_targets + series_suffix, headers=operator_headers).json())
                self.assertNotEqual(kept[0]["id"], old_path.rsplit("/", 1)[-1])
                self.assertEqual(["broadcast", "stream", "bind"] * 3, observed["writes"])
                self.assertEqual([], destination_rows(api.get(skip_targets, headers=operator_headers)))
                self.assertTrue(api.delete(later_targets + series_suffix, headers=operator_headers, data={"date": True}).ok)
                self.assertFalse(api.get(later_targets + series_suffix, headers=operator_headers).json()["restorable"])
                self.assertEqual(409, api.put(later_targets + series_suffix, headers=operator_headers).status)
                clock_at = datetime.fromtimestamp(fourth+10, tz=timezone.utc)
                with closing(sqlite3.connect(database)) as con:
                    con.row_factory = sqlite3.Row
                    self.assertEqual([], list(real_due(con, clock_at)))
                    con.execute(
                        "INSERT INTO live_occurrence VALUES (?,?,'fixture','fixture','ready')",
                        (series_event["id"], fourth),
                    )
                    con.commit()
                    self.assertEqual([fourth], [opens for _, opens in real_due(con, clock_at)])

                observed["restart"] = False
                observed["late"] = True
                late_targets = f"{event_base}/{fourth}/destinations"
                expected_writes = list(observed["writes"]) + ["broadcast", "stream", "bind"]
                stop_app()

                with (patch.object(live_destination_series, "due", side_effect=lambda con, _: real_due(con, clock_at)),
                      patch.object(event_simulcast, "datetime", SeriesClock),
                      patch("institution.library_worker.start", return_value=lambda: None)):
                    service.app = create_app(root, database, operator, "station")
                    stops.extend(stop for name, stop in service.app.extensions.items() if name.startswith("stop_"))
                    wait_until(lambda: bool(destination_rows(api.get(late_targets, headers=operator_headers))),
                               12, "The restarted scheduler did not create the eligible late YouTube broadcast.")
                    with closing(sqlite3.connect(database)) as con:
                        con.row_factory = sqlite3.Row
                        self.assertEqual([], list(real_due(con, clock_at)))

                self.assertEqual(expected_writes, observed["writes"])
                self.assertEqual("late-broadcast", created_broadcast["id"])
                self.assertEqual(fourth + 25, int(datetime.fromisoformat(
                    created_broadcast["snippet"]["scheduledStartTime"]).timestamp()))
                late = destination_rows(api.get(late_targets, headers=operator_headers))
                self.assertEqual(1, len(late))
                self.assertTrue(late[0]["enabled"])
                check_destination_rtmps(root, database, late[0]["id"], operator, late[0]["server"], "fixture-late-key")

                self.assertTrue(api.delete(last_series, headers=operator_headers, data={"date": False}).ok)
                self.assertEqual(dict(active=False, inherited=False, skipped=False),
                                 api.get(last_series, headers=operator_headers).json())
                retained = destination_rows(api.get(later_targets, headers=operator_headers))
                self.assertEqual([row["id"] for row in kept], [row["id"] for row in retained])
                self.assertTrue(all(not row["enabled"] for row in retained))

                page.get_by_role("button", name="Disconnect YouTube Live", exact=True).click()
                expect(page.locator("#integrationStatus")).to_contain_text("YouTube Live disconnected.", timeout=15000)
                self.assertTrue(observed["revoked"])
                wait_until(lambda: destination["id"] not in scheduler_targets, 10, "The revoked YouTube destination remained selected.")
                listed = api.get(destinations_url, headers=operator_headers)
                self.assertTrue(listed.ok)
                rows = destination_rows(listed)
                self.assertEqual(1, len(rows))
                self.assertEqual("disconnected", rows[0]["state"])

                events.get_by_role("button", name="Refresh destinations", exact=True).click()
                expect(events.locator("#destinationList").get_by_text("Disconnected", exact=False)).to_be_visible()
                expect(events.get_by_role("button", name="Turn off Porch Simulcast")).to_be_disabled()

                events.close()
                self.assertFalse(observed["uploaded"])

                after = api.get(
                    base + "/api/integrations/youtube-live/channels",
                    headers={"Authorization": f"Bearer {operator}"},
                )
                self.assertEqual(409, after.status)
                self.assertFalse(observed["uploaded"])

                invite = api.post(base + "/api/team/invitations",
                    headers={"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1"}, data={"email": "admin@example.org", "role": "admin"})
                self.assertEqual(invite.status, 201)
                invite_token = invite.json()["path"].split("#", 1)[1]
                with browser.new_context() as team:
                    joined = team.request.post(base + "/api/team/join",
                        headers={"X-CuePorch-Team": "1"}, data={"invitation": invite_token, "name": "Admin", "password": "CuePorch team rehearsal password!"})
                    self.assertEqual(joined.status, 201)
                    connect = team.request.post(base + "/api/integrations/youtube-live/connect",
                        headers={"Authorization": "Bearer team-session", "X-CuePorch-Integration": "1"}, data={})
                    self.assertEqual(connect.status, 200)
                    authorization_url = connect.json()[
                        "authorization_url"]
                    signed_out = team.request.delete(base + "/api/team/session",
                        headers={"X-CuePorch-Team": "1"}, data={})
                    self.assertTrue(signed_out.ok)
                    oauth_page = team.new_page()
                    oauth_response = oauth_page.goto(authorization_url)
                    self.assertEqual(oauth_response.status, 403)
                    oauth_page.close()
                channels = api.get(base + "/api/integrations/youtube-live/channels",
                    headers={"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1"})
                self.assertEqual(channels.status, 409)
        print("YouTube Live OAuth PKCE, catalog page one/two via browser, 409 after disconnect and revoke passed.")
        print("YouTube creation, restart reconciliation, stream binding, repeat and configurable publication gating passed.")


if __name__ == "__main__":
    unittest.main()
