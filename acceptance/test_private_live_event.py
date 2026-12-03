import csv
import json
import re
import secrets
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from io import BytesIO, StringIO
from pathlib import Path
from queue import Queue
from time import monotonic
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import requests
from browser import chromium
from flask import Flask
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

import event_registrants
import library_events
from event_media import Gateway, local_hls
from institution import create_app
from installed_audio_tracks import SAMPLE_AUDIO
from installed_events import play_event
from installed_recording import DISPLAY_FIXTURE
from test_drive_import import QuietHandler, service_worker


PEER = "https://peer.example"
REMOTE = "private-fixture"
TEAM = {"X-CuePorch-Team": "1"}
WATCH = "/events/private-rehearsal"


def audio_fixture(directory):
    # One muxer gives all renditions the same clock. At 25 fps and 48 kHz,
    # 1.28 s contains exactly 32 video frames and 60 AAC frames.
    # Keep enough media past the switch for recovery and the analytics sample.
    subprocess.run([
        "ffmpeg", "-nostdin", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
        "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000",
        "-t", "38.4", "-map", "0:v:0", "-map", "1:a:0", "-map", "2:a:0",
        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
        "-g", "32", "-bf", "0", "-sc_threshold", "0", "-threads:v", "2",
        "-c:a", "aac", "-ac", "1", "-b:a", "64k",
        "-f", "hls", "-hls_time", "1.28", "-hls_playlist_type", "vod",
        "-hls_segment_type", "mpegts", "-var_stream_map", "v:0 a:0 a:1",
        "-hls_segment_filename", str(directory / "%v-%d.ts"), str(directory / "%v.m3u8"),
    ], check=True, timeout=60)

    (directory / "master.m3u8").write_text("\n".join([
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="English",LANGUAGE="en",'
        'DEFAULT=YES,AUTOSELECT=YES,URI="1.m3u8"',
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="Spanish",LANGUAGE="es",'
        'DEFAULT=NO,AUTOSELECT=YES,URI="2.m3u8"',
        '#EXT-X-STREAM-INF:BANDWIDTH=800000,CODECS="avc1.42c01e,mp4a.40.2",AUDIO="aud"',
        "0.m3u8",
        "",
    ]), encoding="ascii")


def hear_frequency(page, frequency):
    video = page.locator("#eventPlayer video")
    video.evaluate("video => { video.muted = false; }")
    deadline = monotonic() + 8
    no_signal_error = "No decoded audio signal reached the browser analyser."
    measure = f"""video => Promise.race([
        ({SAMPLE_AUDIO})(video),
        new Promise((_, reject) => setTimeout(() => reject(new Error({json.dumps(no_signal_error)})), 2000))
    ])"""
    measured = None
    while monotonic() < deadline:
        try:
            measured = video.evaluate(measure)
        except PlaywrightError as error:
            if no_signal_error not in str(error).partition("\n")[0]:
                raise
            continue
        if abs(measured - frequency) <= 24:
            return
    state = video.evaluate("""video => ({position: video.currentTime, duration: video.duration,
        ended: video.ended, paused: video.paused, readyState: video.readyState,
        audioContext: video.audioFixture?.context.state,
        buffered: Array.from({length: video.buffered.length},
            (_, i) => [video.buffered.start(i), video.buffered.end(i)])})""")
    raise AssertionError(f"Expected {frequency} Hz, last tone was {measured!r}. Media state: {state}")


class PrivateLiveEventTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "objects").mkdir()
        (self.root / "manifest.json").write_text(
            '{"institution":"station","schema":1,"works":[]}', encoding="utf-8"
        )
        self.db = self.root / "workspace.sqlite"
        operator = secrets.token_urlsafe(32)
        self.enterContext(patch.dict("os.environ", {"CUEPORCH_PUBLIC_URL": ""}))
        with patch("institution.library_worker.start", return_value=lambda: None):
            self.app = create_app(self.root, self.db, operator, "station")
        for name, stop in self.app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                self.addCleanup(stop)
        self.client = self.app.test_client()
        self.auth = {"Authorization": "Bearer " + operator}

    @contextmanager
    def tx(self):
        with closing(sqlite3.connect(self.db)) as con:
            con.row_factory = sqlite3.Row
            with con:
                yield con

    def create_event(self, slug, visibility, *, recurring=False, **settings):
        now = datetime.now(timezone.utc)
        start = (now - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M")
        end = (now + timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M")
        response = self.client.post(
            "/api/live-events", headers=self.auth, json={
                "title": "Private rehearsal", "slug": slug, "visibility": visibility,
                "type": "live", "latency": "standard", "save_replay": True,
                "schedule": {"timezone": "UTC", "repeat": "days" if recurring else "none",
                             "count": 2 if recurring else None, "start": start, "end": end},
                **settings,
            }
        )
        self.assertEqual(response.status_code, 201, response.get_data(as_text=True))
        return response.get_json()

    def issue_event_token(self, name, scope):
        response = self.client.post("/api/operator/live-api/credentials", headers=self.auth,
                                    json={"name": name, "scopes": [scope], "expires_in_days": 1})
        self.assertEqual(201, response.status_code, response.get_data(as_text=True))
        return {"Authorization": "Bearer " + response.json["token"]}

    def invite(self):
        response = self.client.post(
            "/api/team/invitations", headers={**self.auth, **TEAM},
            json={"email": "viewer@example.com", "role": "viewer"},
        )
        self.assertEqual(response.status_code, 201, response.get_data(as_text=True))
        return response.get_json()["path"].split("#", 1)[1]

    def make_media(self):
        subprocess.run(
            ["ffmpeg", "-nostdin", "-loglevel", "error", "-y",
             "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30", "-t", "4",
             "-c:v", "libx264", "-pix_fmt", "yuv420p", "-g", "30", "-sc_threshold", "0",
             "-f", "hls", "-hls_time", "1", "-hls_playlist_type", "vod",
             "-hls_segment_filename", str(self.root / "0-%d.ts"), str(self.root / "0.m3u8")],
            check=True, timeout=20,
        )

    def release_replay(self, event, opens):
        host = Mock()
        approval = Mock(side_effect=("waiting", "eligible"))
        with patch("event_peer.observe", return_value={"state": "replay"}):
            for expected in ("ready", "replay"):
                library_events.publish_replays(self.tx, self.db, PEER, Mock(return_value=host), approval)
                with self.tx() as con:
                    self.assertEqual(library_events.occurrence(con, event, opens)["delivery"], expected)
        self.assertEqual(approval.call_count, 2)
        self.assertEqual(approval.call_args.args[2], "replay")
        host.set_public.assert_not_called()

    def test_team_public_search_policy_excludes_anonymous_and_library_search(self):
        member = self.app.test_client()
        claim = member.post("/api/team/join", headers=TEAM, json={
            "invitation": self.invite(), "name": "Team viewer", "password": "viewer-password"})
        self.assertEqual(201, claim.status_code)
        policy_url = "/api/team/sharing-policy"
        headers = self.auth | TEAM
        policy = self.client.get(policy_url, headers=headers).json
        self.assertFalse(policy["prohibit_public_search"])
        public_query = "/watch/channels?q=concert"
        self.assertEqual(200, member.get(public_query).status_code)
        policy["prohibit_public_search"] = True
        updated = self.client.put(policy_url, headers=headers, json=policy)
        self.assertEqual(200, updated.status_code, updated.get_data(as_text=True))
        self.assertEqual(403, member.get(public_query).status_code)
        self.assertEqual(403, member.get("/operator/search?scope=watch&q=concert").status_code)
        self.assertNotIn(b'id="watchSearch"', member.get("/watch").data)
        self.assertNotIn(b'value="watch"', member.get("/team").data)
        self.assertEqual(200, self.client.get(public_query).status_code)
        self.assertEqual(302, member.get("/operator/search?scope=library&q=concert").status_code)
        self.assertEqual(409, self.client.put(policy_url, headers=headers, json=policy).status_code)
        self.assertEqual(200, self.client.put(policy_url, headers=headers,
                                             json=updated.json | {"prohibit_public_search": False}).status_code)
        self.assertEqual(200, member.get(public_query).status_code)

    def test_reuse_destinations_is_explicit_private_and_independent(self):
        source = self.create_event("original-production", "public", recurring=True)
        uid, date = source["id"], source["occurrences"][0]["id"]
        dest = f"/api/live-events/{uid}/{date}/destinations"
        key = secrets.token_urlsafe(30)
        for name, preset, reusable in [("Station", "custom", False), ("Syndication", "x", True), ("Date only", "x", False)]:
            saved = self.client.post(dest, headers=self.auth, json=dict(
                name=name, server="rtmps://uplink.example.org/live", key=key, preset=preset, reusable=reusable))
            self.assertEqual(200, saved.status_code, saved.get_data(as_text=True))
        body = {**source["event"], "reuse_event": uid, "reuse_destinations": True, "visibility": "private"}
        scheduler = self.issue_event_token("Scheduler", "schedule")
        self.assertEqual(403, self.client.post("/api/v1/live-events", headers=scheduler, json=body).status_code)
        reused = self.client.post("/api/live-events", headers=self.auth, json=body)
        self.assertEqual(201, reused.status_code, reused.get_data(as_text=True))
        result = reused.json
        url = f"/api/live-events/{result['id']}/{result['occurrences'][0]['id']}/destinations"
        options = self.client.get(url, headers=self.auth)
        self.assertNotIn(key, options.get_data(as_text=True))
        self.assertEqual(["Station", "Syndication"], [d["name"] for d in options.json["destinations"]])
        for d in options.json["destinations"]:
            self.assertFalse(d["enabled"])
            self.assertEqual(409, self.client.put(url + "/" + d["id"], headers=self.auth, json={"enabled": True}).status_code)
        original = self.client.get(dest, headers=self.auth).json["destinations"]
        self.assertTrue(all(d["enabled"] for d in original))
        self.assertFalse({d["id"] for d in original} & {d["id"] for d in options.json["destinations"]})

    def test_delete_calendar_event_emits_one_scoped_callback(self):
        created = self.create_event("deleted-calendar", "private")
        uid = created["id"]
        opens = created["occurrences"][0]["id"]
        url = "/api/v1/live-events/" + uid
        scheduler = self.issue_event_token("Calendar owner", "schedule")
        reader = self.issue_event_token("Calendar reader", "read")
        with self.tx() as con:
            con.execute("INSERT INTO live_webhook VALUES(?,?,?,?,0)",
                        ("receiver", "https://receiver.example/event", "unused", '["live-event-deleted"]'))
            con.execute("INSERT INTO live_occurrence VALUES(?,?,?,?,'ready')", (uid, opens, PEER, REMOTE))
        self.assertEqual(403, self.client.delete(url, headers=reader).status_code)
        self.assertEqual(409, self.client.delete(url, headers=scheduler).status_code)
        with self.tx() as con:
            self.assertEqual(0, con.execute("SELECT count(*) FROM live_webhook_delivery").fetchone()[0])
            con.execute("UPDATE live_occurrence SET delivery='withdrawn' WHERE event=?", (uid,))
        for _ in range(2):
            self.assertEqual(204, self.client.delete(url, headers=scheduler).status_code)
        self.assertEqual(404, self.client.get(url, headers=reader).status_code)
        self.assertEqual([], self.client.get("/api/v1/live-events", headers=reader).json["events"])
        with self.tx() as con:
            deliveries = con.execute("SELECT payload FROM live_webhook_delivery").fetchall()
            self.assertEqual(1, len(deliveries))
            payload = json.loads(deliveries[0][0])
            self.assertEqual(("live-event-deleted", uid, None), (payload["type"], payload["event"], payload["occurrence"]))
            self.assertEqual("deleted-calendar", con.execute("SELECT slug FROM live_deleted_event WHERE id=?", (uid,)).fetchone()[0])

    def test_remove_one_occurrence_registration_and_notify(self):
        created = self.create_event("remove-attendee", "public", recurring=True)
        uid = created["id"]
        dates = [entry["id"] for entry in created["occurrences"]]
        enroll = self.issue_event_token("Roster", "registrations")
        root = "/api/v1/live-events/" + uid
        form = self.client.get(root + "/registration", headers=enroll).json
        form["settings"]["enabled"] = True
        self.assertEqual(200, self.client.put(root + "/registration", json=form, headers=enroll).status_code)
        with self.tx() as con:
            con.execute("INSERT INTO live_webhook VALUES(?,?,?,?,0)",
                        ("receiver", "https://receiver.example/event", "unused", '["registration-deleted"]'))
        urls = [f"{root}/{date}/registrants" for date in dates]
        def add(url, email):
            response = self.client.post(url, json={"email": email}, headers=enroll)
            self.assertEqual(201, response.status_code, response.get_data(as_text=True))
            return response.json["id"]
        personal = add(urls[0], "one@example.org")
        add(urls[0], "two@example.org")
        add(urls[1], "one@example.org")
        page = "/events/remove-attendee"
        def viewer_grant(address):
            form_page = self.client.get(page).get_data(as_text=True)
            ticket = re.search(r'name="enrollment" value="([^"]+)"', form_page)[1]
            response = self.client.post(page, data={"enrollment": ticket, "email": address})
            self.assertEqual(200, response.status_code)
            return re.search(r'data-viewer-grant="([^"]+)"', response.get_data(as_text=True))[1]
        first_grant = viewer_grant("one@example.org")
        second_grant = viewer_grant("two@example.org")
        roster = self.client.get(urls[0] + "?email=one", headers=enroll).json["attendees"][0]["id"]
        self.assertEqual(404, self.client.delete(urls[1] + "/" + roster, headers=enroll).status_code)
        for _ in range(2):
            self.assertEqual(204, self.client.delete(urls[0] + "/" + roster, headers=enroll).status_code)
        self.assertEqual(404, self.client.get(root + "/registrants/" + roster, headers=enroll).status_code)
        for grant, retained in [(first_grant, False), (second_grant, True)]:
            page_html = self.client.get(page, headers={"X-CuePorch-Event-Viewer": grant}).get_data(as_text=True)
            self.assertEqual(retained, ('data-viewer-grant="' + grant + '"') in page_html)
        for url, remaining in zip(urls, ["two@example.org", "one@example.org"]):
            attendees = self.client.get(url, headers=enroll).json["attendees"]
            self.assertEqual([remaining], [attendee["email"] for attendee in attendees])
        with self.tx() as con:
            self.assertIsNone(con.execute("SELECT 1 FROM live_attendance_link WHERE id=?", (personal,)).fetchone())
            event_registrants.initialize(con)
            self.assertIsNone(con.execute("SELECT 1 FROM live_event_registrant WHERE id=?", (roster,)).fetchone())
            payloads = [json.loads(row[0]) for row in con.execute("SELECT payload FROM live_webhook_delivery")]
            self.assertEqual(1, len(payloads))
            self.assertEqual((uid, dates[0], {"registrant": roster}),
                             (payloads[0]["event"], payloads[0]["occurrence"], payloads[0]["data"]))

    def test_event_hosted_analytics(self):
        created = self.create_event("hosted-analytics", "private")
        uid = created["id"]
        opens = created["occurrences"][0]["id"]
        remote = "32afbe9b-f707-47d9-9048-09455917640b"
        with self.tx() as con:
            con.execute("INSERT INTO live_occurrence VALUES(?,?,?,?,?)", (uid, opens, PEER, remote, "ready"))
        path = f"/api/live-events/{uid}/{opens}/hosted-analytics?from=2026-01-01&to=2026-01-02"
        response = requests.Response()
        response.status_code = 200
        response.raw = BytesIO(b'{"totalViewers":7,"viewersPeak":3,"totalWatchTime":140.5,"averageWatchTime":20,"unused":"ignored"}')

        with patch('event_peer.authorization', return_value='Bearer fixture-provider'), \
                patch('event_media.requests.get', return_value=response) as upstream:
            self.assertEqual(self.client.get(path).status_code, 403)
            upstream.assert_not_called()
            r = self.client.get(path, headers=self.auth)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.get_json(), {
                "source": "PeerTube", "date_from": "2026-01-01", "date_to": "2026-01-02",
                "totalViewers": 7, "viewersPeak": 3, "totalWatchTime": 140.5, "averageWatchTime": 20,
            })
            url = upstream.call_args.args[0]
            self.assertEqual(url.split("?", 1)[0], f"{PEER}/api/v1/videos/{remote}/stats/overall")
            q = parse_qs(urlsplit(url).query)
            self.assertRegex(q['startDate'][0], r'^\d{4}-01-01T00:00:00(?:\.000000)?\+00:00$')
            self.assertRegex(q['endDate'][0], r'^\d{4}-01-02T23:59:59\.999000\+00:00$')
            h = upstream.call_args.kwargs['headers']
            self.assertEqual(h['Authorization'], 'Bearer fixture-provider')
            forbidden = requests.Response()
            forbidden.status_code = 403
            forbidden.raw = BytesIO(b'{}')
            upstream.return_value = forbidden
            self.assertEqual(self.client.get(path, headers=self.auth).status_code, 502)

        with patch("event_peer.audience_stats", return_value={
            "totalViewers": 7, "viewersPeak": 3, "totalWatchTime": 140.5,
            "averageWatchTime": None,
        }):
            response = self.client.get(path + "&format=csv", headers=self.auth)
            self.assertIn("hosted-analytics", response.headers.get("Content-Disposition", ""))
            rows = list(csv.reader(StringIO(response.get_data(as_text=True))))
            self.assertEqual(rows, [
                ["provider", "date_from", "date_to", "totalViewers", "viewersPeak", "totalWatchTime", "averageWatchTime"],
                ["PeerTube", "2026-01-01", "2026-01-02", "7", "3", "140.5", ""],
            ])
            server = make_server("127.0.0.1", 0, self.app, threaded=True, request_handler=QuietHandler)
            self.enterContext(service_worker(server))
            base = f"http://127.0.0.1:{server.server_port}"

            with sync_playwright() as playwright, chromium(playwright) as browser:
                operator = browser.new_page(accept_downloads=True)
                operator.add_init_script(
                    f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.auth['Authorization'].removeprefix('Bearer '))})"
                )
                operator.goto(base + "/operator/live-events")
                operator.get_by_role("button", name="Open production for Private rehearsal").click()
                operator.locator("#eventAnalytics summary").click()
                operator.locator("#eventHostedAnalytics [name=from]").fill("2026-01-01")
                operator.locator("#eventHostedAnalytics [name=to]").fill("2026-01-02")
                operator.get_by_role("button", name="Load PeerTube analytics", exact=True).click()
                expect(operator.locator("#eventHostedAnalyticsRows")).to_contain_text("140.5 s")
                expect(operator.locator("#eventHostedAnalyticsStatus")).to_contain_text("Loaded PeerTube")
                with operator.expect_download() as download_info:
                    operator.locator("#downloadHostedAnalytics").click()
                download = download_info.value
                assert download.suggested_filename.endswith(".csv")

    def test_registrant_replay_coverage(self):
        password = "synthetic-password"
        created = self.create_event("coverage-replay", "password", view_password=password, type="webinar", recurring=True)
        uid, opens = created["id"], created["occurrences"][0]["id"]
        registration_path = f"/api/live-events/{uid}/registration"
        registration = self.client.get(registration_path, headers=self.auth).get_json()
        registration["settings"].update(enabled=True, attendance_analytics=True)
        saved = self.client.put(registration_path, headers=self.auth, json=registration)
        self.assertEqual(200, saved.status_code, saved.get_data(as_text=True))
        with self.tx() as con:
            con.execute("INSERT INTO live_occurrence VALUES(?,?,?,?,?)", (uid, opens, PEER, REMOTE, "replay"))
        self.make_media()
        metadata = {
            "isLive": False, "duration": 4, "privacy": {"id": 3}, "state": {"id": 1},
            "streamingPlaylists": [{
                "type": 1, "playlistUrl": f"{PEER}/static/streaming-playlists/hls/private/{REMOTE}/0.m3u8",
            }],
        }
        server = make_server("127.0.0.1", 0, self.app, threaded=True, request_handler=QuietHandler)
        base = f"http://127.0.0.1:{server.server_port}"
        occurrence_path = f"/api/live-events/{uid}/{opens}"
        roster_path = occurrence_path + "/registrants"
        analytics = occurrence_path.replace("/api/", "/api/v1/", 1) + "/analytics"
        read_auth = self.issue_event_token("Webinar aggregate report", "read")
        registrations_auth = self.issue_event_token("Webinar registration desk", "registrations")
        denied = self.client.get(analytics, headers=registrations_auth)
        self.assertEqual(403, denied.status_code)
        self.assertIn("read scope", denied.json["error"]["message"])
        self.assertEqual(403, self.client.get(analytics.replace("/analytics", "/registrants"), headers=read_auth).status_code)
        empty = self.client.get(analytics, headers=read_auth)
        self.assertEqual(200, empty.status_code)
        self.assertEqual(0, empty.json["replay"]["plays"])
        venue = Flask("event-venue")
        venue.add_url_rule("/", view_func=lambda: f'<iframe name="event" src="{base}{created["watch"]}/embed"></iframe>')
        external = make_server("127.0.0.1", 0, venue, threaded=True, request_handler=QuietHandler)
        venue_url = f"http://localhost:{external.server_port}"
        mail = Queue()
        sign_on = self.app.extensions["registration_sign_on"]
        self.enterContext(patch.object(sign_on, "relay", object()))
        self.enterContext(patch("registration_return.mail_relay.deliver",
                                side_effect=lambda relay, address, subject, body: mail.put((address, body))))
        with service_worker(server), service_worker(external), patch.object(Gateway, "metadata", return_value=metadata), patch.object(
            Gateway, "media", side_effect=lambda origin, remote, gateway, filename, byte_range: local_hls(self.root, filename),
        ), sync_playwright() as pw, chromium(pw) as browser:
            def returning_viewer(email, consent, *, privacy_control=False):
                signup = browser.new_page()
                signup.goto(venue_url)
                form = signup.frame_locator("iframe")
                form.locator('[name="password"]').fill(password)
                form.locator('button[type="submit"]').click()
                form.locator('[name="email"]').fill(email)
                form.get_by_role("button", name="Register and watch", exact=True).click()
                expect(form.locator("#eventStatus")).to_have_text("Replay")
                signup.close()

                headers = {"Sec-GPC": "1"} if privacy_control else {}
                visitor = browser.new_page(extra_http_headers=headers)
                visitor.goto(venue_url)
                form = visitor.frame_locator("iframe")
                form.locator('[name="password"]').fill(password)
                form.locator('button[type="submit"]').click()
                form.get_by_role("button", name="Already registered?").click()
                form.locator('[name="return_email"]').fill(email)
                form.get_by_role("button", name="Send code").click()
                address, message = mail.get(timeout=10)
                self.assertEqual(email, address)
                code = re.search(r"\b[0-9]{8}\b", message)[0]
                choice = form.locator('[name="share_watch_time"]')
                if privacy_control:
                    expect(choice).to_have_count(0)
                    form.locator('[name="return_code"]').evaluate("""input => {
                        const forged = document.createElement('input');
                        forged.type = 'hidden';
                        forged.name = 'share_watch_time';
                        forged.value = 'yes';
                        input.form.append(forged);
                    }""")
                else:
                    expect(choice).not_to_be_checked()
                if consent:
                    choice.check()
                    form.locator('[name="return_code"]').fill("00000000" if code != "00000000" else "99999999")
                    form.get_by_role("button", name="Open registration").click()
                    expect(form.get_by_role("alert")).to_have_text("The code was invalid or expired.")
                    with self.tx() as con:
                        self.assertEqual(0, con.execute("SELECT count(*) FROM live_attendee_sharing").fetchone()[0])
                form.locator('[name="return_code"]').fill(code)
                form.get_by_role("button", name="Open registration").click()
                return visitor, form

            page, frame = returning_viewer("viewer@example.test", True)
            expect(frame.locator("#eventStatus")).to_have_text("Replay")
            video = frame.locator("#eventPlayer video")
            player = page.frame(name="event")
            def paused_sample(response):
                if not response.url.endswith("/api/event-playback") or response.request.method != "POST":
                    return False
                data = response.request.post_data_json
                return data["played"] and not data["playing"]

            player.wait_for_function("() => { const v = document.querySelector('#eventPlayer video'); return v && v.readyState >= 2; }")
            video.evaluate("async v => { v.muted = true; await v.play(); }")
            player.wait_for_function("() => document.querySelector('video').currentTime >= 0.7")
            with page.expect_response(paused_sample, timeout=10000) as first:
                video.evaluate("v => v.pause()")
            self.assertEqual(204, first.value.status)
            self.assertTrue(first.value.request.post_data_json.get("replay_intervals"))
            player.evaluate("""() => new Promise(res => {
                const v = document.querySelector('video');
                v.addEventListener('seeked', res, {once: true});
                v.currentTime = 2.5;
            })""")
            video.evaluate("v => v.play()")
            player.wait_for_function("() => document.querySelector('#eventPlayer video').currentTime >= 3.3")
            with page.expect_response(paused_sample, timeout=10000) as observed:
                video.evaluate("v => v.pause()")
            self.assertEqual(204, observed.value.status)
            self.assertEqual(320, video.evaluate("v => v.videoWidth"))
            intervals = observed.value.request.post_data_json["replay_intervals"]
            self.assertGreater(intervals[1][0] - intervals[0][1], 1000)
            attendee = self.client.get(roster_path, headers=self.auth).get_json()["attendees"][0]
            fraction = attendee["watch_time"]["replay_watched_fraction"]
            self.assertAlmostEqual(fraction, sum(last - first for first, last in intervals) / 4000)
            exported = self.client.get(occurrence_path + "/registration/export", headers=self.auth)
            rows = list(csv.DictReader(StringIO(exported.get_data(as_text=True))))
            self.assertEqual(fraction, float(rows[0]["replay_watched_fraction"]))

            declined, iframe = returning_viewer("declined@example.test", False)
            other_video = iframe.locator("#eventPlayer video")
            other_player = declined.frame(name="event")
            other_player.wait_for_function("() => document.querySelector('video')?.readyState >= 2")
            other_video.evaluate("async v => { v.muted = true; await v.play(); }")
            other_player.wait_for_function("() => document.querySelector('video').currentTime >= 0.7")
            with declined.expect_response(paused_sample, timeout=10000) as anonymous:
                other_video.evaluate("v => v.pause()")
            self.assertEqual(204, anonymous.value.status)
            opted_out, opted_out_frame = returning_viewer("opted-out@example.test", False, privacy_control=True)
            expect(opted_out_frame.locator("#eventStatus")).to_have_text("Replay")
            expect(opted_out_frame.locator("#stopAttendeeSharing")).to_have_count(0)
            opted_out.close()
            attendees = self.client.get(roster_path, headers=self.auth).get_json()["attendees"]
            self.assertIsNone(next(row for row in attendees if row["email"] == "declined@example.test")["watch_time"])
            self.assertIsNone(next(row for row in attendees if row["email"] == "opted-out@example.test")["watch_time"])
            with self.tx() as con:
                self.assertEqual(1, con.execute("SELECT count(*) FROM live_attendee_sharing").fetchone()[0])

            with page.expect_response(lambda response: response.url.endswith("/api/event-playback/withdraw-sharing")) as stopped:
                frame.locator("#stopAttendeeSharing").click()
            self.assertEqual(204, stopped.value.status)
            attendees = self.client.get(roster_path, headers=self.auth).get_json()["attendees"]
            self.assertTrue(all(row["watch_time"] is None for row in attendees))
            totals = self.client.get(occurrence_path + "/analytics", headers=self.auth).get_json()
            self.assertEqual(2, totals["replay"]["plays"])
            service_totals = requests.get(base + analytics, headers=read_auth, timeout=10)
            self.assertEqual(200, service_totals.status_code)
            self.assertEqual(totals, service_totals.json())
            self.assertNotIn("viewer@example.test", service_totals.text)
            self.assertNotIn("declined@example.test", service_totals.text)
            alternate = created["occurrences"][1]["id"]
            separate = requests.get(f"{base}/api/v1/live-events/{uid}/{alternate}/analytics", headers=read_auth, timeout=10)
            self.assertEqual(200, separate.status_code)
            self.assertEqual((0, 0), (separate.json()["live"]["plays"], separate.json()["replay"]["plays"]))
            with self.tx() as con:
                self.assertEqual(0, con.execute("SELECT count(*) FROM live_attendee_replay_coverage").fetchone()[0])

        with self.tx() as con:
            registrant, _ = event_registrants.record(con, uid, opens, "covered@example.test", {}, "form")
            sharing = event_registrants.share(con, registrant)
            for session, intervals in (("first", [[0, 1000], [2000, 3000]]), ("second", [[500, 1500], [2500, 3500]])):
                event_registrants.record_replay_coverage(con, session, sharing, REMOTE, 2, 4000, intervals)
            assert event_registrants.replay_coverage(con, registrant) == 0.75
            event_registrants.record_replay_coverage(con, session, sharing, REMOTE, 1, 4000, [[500, 1000]])
            assert event_registrants.replay_coverage(con, registrant) == 0.75
            event_registrants.stop_sharing(con, sharing)
            count = con.execute(
                "SELECT count(*) FROM live_attendee_replay_coverage WHERE sharing=?", (sharing,)
            ).fetchone()[0]
            assert count == 0

    def test_personal_join_link_live_watch_sharing(self):
        created = self.create_event("personal-attendance", "public")
        uid, opens = created["id"], created["occurrences"][0]["id"]
        path = f"/api/live-events/{uid}/{opens}"
        roster = path + "/registrants"
        settings = f"/api/live-events/{uid}/registration"
        registration = self.client.get(settings, headers=self.auth).json
        registration["settings"].update(enabled=True, attendance_analytics=True)
        self.assertEqual(200, self.client.put(settings, headers=self.auth, json=registration).status_code)
        enrolled = self.client.post(roster, headers=self.auth, json={"email": "personal@example.test"})
        self.assertEqual(201, enrolled.status_code, enrolled.text)
        join = enrolled.json
        invitation = self.invite()
        with self.tx() as con:
            con.execute("INSERT INTO live_occurrence VALUES(?,?,?,?,?)", (uid, opens, PEER, REMOTE, "ready"))
        self.make_media()
        metadata = {
            "isLive": True, "duration": 4, "privacy": {"id": 3}, "state": {"id": 1},
            "streamingPlaylists": [{
                "type": 1, "playlistUrl": f"{PEER}/static/streaming-playlists/hls/private/{REMOTE}/0.m3u8",
            }],
        }
        server = make_server("127.0.0.1", 0, self.app, threaded=True, request_handler=QuietHandler)
        base = f"http://127.0.0.1:{server.server_port}"
        with service_worker(server), patch.object(Gateway, "metadata", return_value=metadata), patch.object(
            Gateway, "media", side_effect=lambda origin, remote, gateway, filename, byte_range: local_hls(self.root, filename),
        ), sync_playwright() as pw, chromium(pw) as browser:
            gpc = browser.new_context(extra_http_headers={"Sec-GPC": "1"})
            excluded = gpc.new_page()
            excluded.goto(base + join["join"])
            expect(excluded.locator("#eventStatus")).to_have_text("Live")
            consent = "Share watch time with the event organizer"
            expect(excluded.get_by_role("button", name=consent)).to_have_count(0)

            page = browser.new_page()
            page.goto(base + join["join"])
            expect(page.locator("#eventStatus")).to_have_text("Live")
            self.assertIsNone(self.client.get(roster, headers=self.auth).json["attendees"][0]["watch_time"])
            page.get_by_role("button", name=consent, exact=True).click()
            expect(page.locator("#stopAttendeeSharing")).to_be_visible()
            video = page.locator("#eventPlayer video")
            page.wait_for_function("() => document.querySelector('video')?.readyState >= 2")
            video.evaluate("async v => { v.currentTime = 0; v.muted = true; await v.play(); }")
            page.wait_for_function("() => document.querySelector('video').currentTime >= 0.8")

            def paused_sample(response):
                if not response.url.endswith("/api/event-playback") or response.request.method != "POST":
                    return False
                data = response.request.post_data_json
                return data["played"] and not data["playing"]

            with page.expect_response(paused_sample) as observed:
                video.evaluate("v => v.pause()")
            response = observed.value
            self.assertEqual(204, response.status)
            measured = response.request.post_data_json
            self.assertGreater(measured["watched"], 0)
            watch = self.client.get(roster, headers=self.auth).json["attendees"][0]["watch_time"]
            self.assertEqual(measured["watched"] / 1000, watch["live_seconds"])
            self.assertEqual((1, 0), (watch["plays"], watch["replay_seconds"]))
            csv_url = path + "/registration/export"
            export = self.client.get(csv_url, headers=self.auth)
            csv_row = list(csv.DictReader(StringIO(export.text)))[0]
            self.assertEqual(watch["live_seconds"], float(csv_row["live_seconds"]))
            self.assertEqual("1", csv_row["plays"])
            self.assertIn("no-store", export.headers["Cache-Control"])

            team = browser.new_context()
            member = team.request.post(base + "/api/team/join", headers=TEAM, data={
                "invitation": invitation, "name": "Viewer", "password": "viewer-password",
            })
            self.assertEqual(201, member.status, member.text())
            for url in (roster, csv_url):
                self.assertEqual(403, team.request.get(base + url, headers=TEAM).status)
                self.assertEqual(403, page.request.get(base + url).status)

            operator = browser.new_page(accept_downloads=True)
            operator.add_init_script(
                f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.auth['Authorization'].removeprefix('Bearer '))})"
            )
            operator.goto(base + "/operator/live-events")
            operator.get_by_role("button", name="Open production for Private rehearsal").click()
            operator.get_by_text("Attendees for this occurrence", exact=True).click()
            expect(operator.get_by_role("columnheader", name="Playback starts")).to_be_visible()
            row = operator.locator("#eventRosterRows tr")
            expect(row.get_by_role("cell", name="personal@example.test")).to_be_visible()
            expect(row.get_by_role("cell", name="1", exact=True)).to_be_visible()
            expect(operator.locator("#eventAttendanceSummary")).to_contain_text(
                "1 of 1 registration had confirmed live attendance (100% at minimum)."
            )
            expect(operator.locator("#eventAttendanceSummary")).to_contain_text(
                "1 shared consented live watch data; 0 had no live measurement."
            )
            with operator.expect_download() as downloaded:
                operator.get_by_role("button", name="Download occurrence CSV").click()
            self.assertTrue(downloaded.value.suggested_filename.endswith(".csv"))
            with operator.expect_download() as downloaded:
                operator.get_by_role("button", name="Download live attendance summary CSV").click()
            [attendance] = csv.DictReader(StringIO(downloaded.value.path().read_text(encoding="utf8")))
            self.assertEqual(1.0, float(attendance["live_attendance_fraction"]))
            self.assertEqual(("1", "1", "0"), (attendance["measured_live"], attendance["confirmed_live"],
                                               attendance["unmeasured_live"]))

            revoked = self.client.delete(f"{roster}/{join['id']}/join", headers=self.auth)
            self.assertEqual(204, revoked.status_code, revoked.text)
            self.assertIsNone(self.client.get(roster, headers=self.auth).json["attendees"][0]["watch_time"])
            attendance = self.client.get(roster, headers=self.auth).json["attendance"]
            self.assertEqual((0, 1, 0), (attendance["measured_live"], attendance["unmeasured_live"],
                                        attendance["confirmed_live"]))
            self.assertIsNone(attendance["live_attendance_fraction"])
            self.assertIsNone(attendance["measured_live_attendance_fraction"])
            operator.get_by_text("Attendees for this occurrence", exact=True).click()
            operator.get_by_text("Attendees for this occurrence", exact=True).click()
            expect(operator.locator("#eventAttendanceSummary")).to_contain_text(
                "No consented live attendance measurements for 1 registration. Live attendance is unknown."
            )
            late = page.request.post(response.url, headers={
                "X-CuePorch-Playback": response.request.headers["x-cueporch-playback"],
            }, data={**measured, "sequence": measured["sequence"] + 1})
            self.assertEqual(404, late.status)
            self.assertEqual(1, self.client.get(path + "/analytics", headers=self.auth).json["live"]["plays"])

    def test_private_live_and_replay_require_active_team(self):
        created = self.create_event("private-rehearsal", "private")
        missing = self.create_event("missing-publication", "public")
        event = created["id"]
        opens = created["occurrences"][0]["id"]
        with self.tx() as con:
            con.execute("UPDATE live_event SET publication=NULL WHERE id=?", (missing["id"],))
            con.execute("INSERT INTO live_occurrence VALUES (?,?,?,?,?)", (event, opens, PEER, REMOTE, "ready"))
        invitation = self.invite()
        server = make_server("127.0.0.1", 0, self.app, threaded=True, request_handler=QuietHandler)
        base = f"http://127.0.0.1:{server.server_port}"
        with service_worker(server), sync_playwright() as pw, chromium(pw) as browser:
            anon = browser.new_context()
            team = browser.new_context()
            stable = base + WATCH
            self.assertEqual(anon.request.get(stable).status, 404)
            self.assertEqual(anon.request.get(stable + "/embed").status, 404)
            joined = team.request.post(base + "/api/team/join", headers=TEAM, data={
                "invitation": invitation, "name": "Viewer", "password": "viewer-password",
            })
            self.assertEqual(joined.status, 201, joined.text())
            authenticated = team.request.get(stable)
            self.assertEqual(authenticated.status, 200, "The active team member must be able to open the event")
            self.assertIn("noindex", authenticated.headers["x-robots-tag"])
            self.assertIn("no-store", authenticated.headers["cache-control"])
            self.assertEqual(team.request.get(base + "/events/missing-publication").status, 404)
            landing = f"/api/live-events/{event}/landing"
            landing_payload = {
                "revision": None,
                "settings": {
                    "enabled": True,
                    "theme": "dark",
                    "layout": "split",
                    "accent": "#3266aa",
                    "show_logo": True,
                    "show_poster": True,
                },
            }
            enabled = self.client.put(landing, headers=self.auth, json=landing_payload)
            self.assertEqual(enabled.status_code, 200, enabled.get_data(as_text=True))
            self.assertEqual(self.client.get(landing).status_code, 403)
            stale = self.client.put(landing, headers=self.auth, json=landing_payload)
            self.assertEqual(stale.status_code, 409, stale.get_data(as_text=True))
            from PIL import Image

            poster = BytesIO()
            Image.new("RGB", (160, 90), "#3266aa").save(poster, "PNG")
            poster.seek(0)
            uploaded = self.client.post(
                "/api/review-logos", headers=self.auth, data={"logo": (poster, "poster.png")},
            )
            self.assertEqual(uploaded.status_code, 201, uploaded.get_data(as_text=True))
            digest = uploaded.get_json()["logo"]
            artwork = self.client.put(
                f"/api/live-events/{event}/player", headers=self.auth, json={"poster": digest, "logo": digest},
            )
            self.assertEqual(artwork.status_code, 200, artwork.get_data(as_text=True))

            assert self.client.post(
                "/api/live-event-speaker-profiles",
                headers=self.auth,
                json=dict(name="Owen Lin", role="Moderator", bio="Hosts the discussion."),
            ).status_code == 201
            operator = browser.new_page()
            operator_token = self.auth["Authorization"].removeprefix("Bearer ")
            operator.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(operator_token)})")
            operator.goto(base + "/operator/live-events")
            developer = operator.get_by_text("Developer access", exact=True)
            developer.click()
            operator.get_by_label("Token name").fill("Live audience report")
            operator.get_by_role("button", name="Create token").click()
            issued = operator.get_by_label("New event API token")
            expect(issued).to_be_visible()
            read_auth = {"Authorization": "Bearer " + issued.input_value()}
            developer.click()
            analytics_url = f"{base}/api/v1/live-events/{event}/{opens}/analytics"
            unauthorized = requests.get(analytics_url, headers=self.auth, timeout=10)
            self.assertEqual(401, unauthorized.status_code)
            self.assertIn("Bearer", unauthorized.headers["WWW-Authenticate"])
            self.assertEqual(404, requests.get(stable, headers=read_auth, timeout=10).status_code)
            production = operator.get_by_role("row").filter(
                has=operator.get_by_role("cell", name="ready", exact=True)
            )
            production.get_by_role("button", name="Open production for Private rehearsal").click()
            panel = operator.locator("#eventLanding")
            panel.get_by_text("Event landing page", exact=True).click()
            expect(panel.get_by_role("combobox", name="Theme", exact=True)).to_have_value("dark")
            panel.get_by_role("combobox", name="Layout", exact=True).select_option("stacked")
            with operator.expect_response(
                lambda r: r.request.method == "POST"
                and r.url.endswith("/api/live-event-speaker-profiles")
            ) as speaker_profile_response:
                panel.get_by_role("button", name="New speaker profile").click()
                dialog = operator.get_by_role("dialog", name="Speaker profile", exact=True)
                dialog.get_by_label("Name").fill("Mina Reed")
                dialog.get_by_label("Role").fill("Keynote")
                dialog.get_by_label("Bio").fill("Founder and keynote speaker.")
                dialog.get_by_role("button", name="Save", exact=True).click()
            assert speaker_profile_response.value.status == 201
            speaker = speaker_profile_response.value.json()
            panel.get_by_role("combobox", name="Speaker", exact=True).select_option(
                label="Mina Reed"
            )
            panel.get_by_role("button", name="Add to lineup").click()
            panel.get_by_role("combobox", name="Speaker", exact=True).select_option(label="Owen Lin")
            panel.get_by_role("button", name="Add to lineup", exact=True).click()
            panel.get_by_role("button", name="Move Owen Lin up", exact=True).click()
            panel.get_by_role("button", name="Save landing page", exact=True).click()
            expect(panel.locator("#eventLandingStatus")).to_have_text("Saved")
            panel.locator("#eventLandingLanguage").select_option("es")
            panel.locator("#eventLandingTitle").fill("Ensayo privado")
            panel.locator("#eventLandingDescription").fill("Resumen privado")
            panel.get_by_role("button", name="Save landing page", exact=True).click()
            expect(panel.locator("#eventLandingStatus")).to_have_text("Saved")
            preview_url = panel.locator("#eventLandingPreviewLink").get_attribute("href")
            r = team.request.get(preview_url)
            assert r.status == 200
            assert r.headers["content-language"] == "es"
            assert "noindex" in r.headers["x-robots-tag"]
            assert "Ensayo privado" in r.text()
            assert (anon.request.get(preview_url)).status == 404
            draft = team.request.get(stable + "?lang=es")
            assert "Private rehearsal" in draft.text()
            speaker_fields = panel.locator("#eventLandingTranslatedSpeakers").get_by_role("group", name="Mina Reed")
            speaker_fields.locator("input").first.fill("Ponente principal")
            speaker_fields.locator("textarea").fill("Presentadora del ensayo")
            panel.locator("#eventLandingTranslationPublished").check()
            panel.get_by_role("button", name="Save landing page", exact=True).click()
            expect(panel.locator("#eventLandingStatus")).to_have_text("Saved")
            pub = team.new_page()
            pub.goto(stable + "?lang=es")
            expect(pub.locator("h1")).to_have_text("Ensayo privado")
            expect(pub.get_by_role("region", name="Ponentes").get_by_text("Mina Reed", exact=True)).to_be_visible()
            expect(pub.get_by_role("region", name="Ponentes").get_by_text("Ponente principal", exact=True)).to_be_visible()
            expect(pub.get_by_role("region", name="Ponentes").get_by_text("Presentadora del ensayo", exact=True)).to_be_visible()
            pub.get_by_role("link", name="English").click()
            expect(pub.locator("h1")).to_have_text("Private rehearsal")
            stale = team.request.get(preview_url)
            assert "Private translation preview" not in stale.text()
            self.assertEqual(created["watch"], WATCH)
            self.assertEqual(created["embed"], WATCH + "/embed")
            self.make_media()
            metadata = {
                "isLive": True, "privacy": {"id": 3}, "state": {"id": 1},
                "streamingPlaylists": [{
                    "type": 1, "playlistUrl": f"{PEER}/static/streaming-playlists/hls/private/{REMOTE}/0.m3u8",
                }],
            }
            with patch.object(Gateway, "metadata", return_value=metadata), patch.object(
                Gateway, "media",
                side_effect=lambda origin, remote, gateway, filename, byte_range: local_hls(self.root, filename),
            ):
                def played(response):
                    return (
                        response.url.endswith("/api/event-playback")
                        and response.request.method == "POST"
                        and response.request.post_data_json.get("played") is True
                    )

                page = team.new_page()
                with page.expect_response(played, timeout=15000) as live_sample:
                    playlist, width, _ = play_event(page, stable, "Live")
                self.assertEqual(204, live_sample.value.status)
                self.assertEqual(width, 320)
                duplicate = team.new_page()
                try:
                    with duplicate.expect_response(played, timeout=15000) as duplicate_sample:
                        _, duplicate_width, _ = play_event(duplicate, stable, "Live")
                    self.assertEqual((204, 320), (duplicate_sample.value.status, duplicate_width))
                finally:
                    duplicate.close()
                live_report = requests.get(analytics_url, headers=read_auth, timeout=10)
                self.assertEqual(200, live_report.status_code)
                self.assertIn("no-store", live_report.headers["Cache-Control"])
                self.assertEqual(2, live_report.json()["live"]["plays"])
                self.assertGreaterEqual(live_report.json()["live"]["peak"], 1)
                self.assertEqual(0, live_report.json()["replay"]["plays"])
                expect(page.locator("body")).to_have_attribute("data-landing-theme", "dark")
                expect(page.locator("body")).to_have_attribute("data-landing-layout", "stacked")
                hero_poster = page.locator(".event-landing-poster img")
                expect(hero_poster).to_be_visible()
                self.assertEqual(hero_poster.evaluate("async i => { await i.decode(); return i.naturalWidth }"), 160)
                self.assertEqual(anon.request.get(base + hero_poster.get_attribute("src")).status, 404)
                expect(page.locator(".event-landing-logo")).to_be_visible()
                speakers_region = page.get_by_role("region", name="Speakers")
                expect(speakers_region.get_by_text("Mina Reed")).to_be_visible()
                expect(speakers_region.get_by_text("Keynote", exact=True)).to_be_visible()
                expect(speakers_region.get_by_text("Founder and keynote speaker.", exact=True)).to_be_visible()
                expect(speakers_region.get_by_role("listitem").nth(0)).to_contain_text("Owen Lin")
                expect(speakers_region.get_by_role("listitem").nth(1)).to_contain_text("Mina Reed")
                expect(page.get_by_role("combobox", name="Audio track", exact=True)).to_have_count(0)
                segment = playlist.rsplit("/", 1)[0] + "/0-0.ts"
                self.assertEqual(team.request.get(segment).status, 200)
                for address in (playlist, segment):
                    self.assertEqual(anon.request.get(address).status, 404)
                page.route(base + "/embed-fixture", lambda route: route.fulfill(
                    content_type="text/html", body=f'<iframe src="{WATCH}/embed"></iframe>'
                ))
                page.goto(base + "/embed-fixture")
                frame = page.frame_locator("iframe")
                expect(frame.locator("#eventStatus")).to_have_text("Live")
                expect(frame.locator(".event-custom-landing")).to_have_count(0)
                expect(frame.locator("#eventSpeakersHeading")).to_have_count(0)
                frame.locator("video").evaluate("""video => {
                    if (video.readyState >= 2) return;
                    return new Promise(resolve => video.addEventListener("loadeddata", resolve, {once: true}));
                }""", timeout=15000)
                self.assertEqual(frame.locator("video").evaluate("video => video.videoWidth"), 320)

                self.release_replay(event, opens)
                metadata.update(isLive=False, duration=4)
                with page.expect_response(
                    lambda response: played(response) and response.request.post_data_json.get("completed") is True,
                    timeout=15000,
                ) as replay_sample:
                    replay, width, _ = play_event(page, stable, "Replay")
                self.assertEqual(204, replay_sample.value.status)
                self.assertEqual(width, 320)
                endpoint = f"/api/live-events/{event}/{opens}/analytics"
                self.assertEqual(403, self.client.get(endpoint).status_code)
                counts = self.client.get(endpoint, headers=self.auth).get_json()
                self.assertEqual((2, 2, 1), tuple(counts["live"][key] for key in (
                    "plays", "identified_plays", "unique_viewers",
                )))
                self.assertEqual((1, 1, 1), tuple(counts["replay"][key] for key in (
                    "plays", "unique_viewers", "finishes",
                )))
                self.assertGreater(counts["replay"]["average_watched_fraction"], 0)
                self.assertIsNone(counts["live"]["average_watched_fraction"])
                operator.get_by_text("Audience analytics", exact=True).click()
                expect(operator.get_by_role("columnheader", name="Unique viewers")).to_be_visible()
                with operator.expect_download() as exported:
                    operator.get_by_role("button", name="Download audience analytics CSV", exact=True).click()
                contents = exported.value.path().read_text(encoding="utf-8")
                rows = list(csv.DictReader(StringIO(contents)))
                self.assertEqual([("live", "2", "1"), ("replay", "1", "1")], [
                    (row["phase"], row["plays"], row["unique_viewers"]) for row in rows
                ])
                self.assertNotIn("viewer@example.com", contents)
                versioned = requests.get(analytics_url, headers=read_auth, timeout=10)
                self.assertEqual(200, versioned.status_code)
                self.assertEqual(counts, versioned.json())
                scoped_export = requests.get(analytics_url, params={"format": "csv"}, headers=read_auth, timeout=10)
                self.assertEqual(200, scoped_export.status_code)
                self.assertEqual(rows, list(csv.DictReader(StringIO(scoped_export.text))))
                self.assertIn("private", scoped_export.headers["Cache-Control"])
                head = requests.head(analytics_url, headers=read_auth, timeout=10)
                self.assertEqual((200, b""), (head.status_code, head.content))
                foreign = analytics_url.replace(f"/{opens}/", f"/{opens + 1}/")
                error = requests.get(foreign, headers=read_auth, timeout=10)
                self.assertEqual(404, error.status_code)
                self.assertEqual(404, error.json()["error"]["status"])
                developer.click()
                operator.get_by_role("button", name="Revoke Live audience report").click()
                expect(operator.locator("#liveApiStatus")).to_have_text("Token revoked.")
                self.assertEqual(401, requests.get(analytics_url, headers=read_auth, timeout=10).status_code)
                expect(page.locator("body")).to_have_attribute("data-landing-theme", "dark")
                expect(page.locator("body")).to_have_attribute("data-landing-layout", "stacked")
                self.assertEqual(anon.request.get(replay).status, 404)
                public_event = self.create_event("shared-speaker-public", "public")
                saved = self.client.get(f"/api/live-events/{event}/landing", headers=self.auth).get_json()
                resp = self.client.put(
                    f"/api/live-events/{public_event['id']}/landing",
                    headers=self.auth,
                    json={"revision": None, "settings": saved["settings"]},
                )
                assert resp.status_code == 200
                resp = self.client.put(
                    f"/api/live-event-speaker-profiles/{speaker['id']}",
                    headers=self.auth,
                    json=dict(revision=speaker["revision"], name=speaker["name"], role="Curator", bio=speaker["bio"]),
                )
                assert resp.status_code == 200
                page.reload()
                expect(page.get_by_role("region", name="Speakers").get_by_text("Curator", exact=True)).to_be_visible()
                operator.reload()
                production = operator.get_by_role("row").filter(
                    has=operator.get_by_role("cell", name="replay", exact=True)
                )
                production.get_by_role("button", name="Open production for Private rehearsal").click()
                panel.get_by_text("Event landing page", exact=True).click()
                panel.locator("#eventLandingLanguage").select_option("es")
                speaker_fields = operator.locator("#eventLandingTranslatedSpeakers").get_by_role("group", name="Mina Reed")
                expect(speaker_fields.get_by_text("Translation needs updating", exact=True)).to_be_visible()
                expect(speaker_fields.locator("input").first).to_have_value("Ponente principal")
                speaker_fields.get_by_role("button", name="Mark current").click()
                expect(speaker_fields.get_by_text("Translation needs updating", exact=True)).not_to_be_visible()
                panel.get_by_role("button", name="Save landing page", exact=True).click()
                expect(panel.locator("#eventLandingStatus")).to_be_visible()
                public_watch = self.client.get(public_event["watch"])
                assert public_watch.status_code == 200 and b"Curator" in public_watch.data
                logout = team.request.delete(base + "/api/team/session", headers=TEAM, data={})
                self.assertEqual(logout.status, 204)
                for address in (stable, stable + "/embed", segment, replay):
                    self.assertEqual(team.request.get(address).status, 404)


    def test_branded_password_event_language_switch(self):
        password = secrets.token_urlsafe(18)
        now = datetime.now(timezone.utc)
        start = (now - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M")
        end = (now + timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M")
        response = self.client.post(
            "/api/live-events", headers=self.auth, json={
                "title": "Private rehearsal", "slug": "branded-password",
                "visibility": "password",
                "type": "live", "latency": "standard", "save_replay": True,
                "view_password": password,
                "schedule": {
                    "timezone": "UTC", "repeat": "none",
                    "start": start, "end": end,
                },
            }
        )
        self.assertEqual(response.status_code, 201, response.get_data(as_text=True))
        record = response.get_json()

        translated_title = "Repaso privado en español único"
        put_response = self.client.put(
            f"/api/live-events/{record['id']}/landing",
            headers=self.auth,
            json={
                "revision": None,
                "settings": {
                    "enabled": True, "theme": "light", "layout": "stacked",
                    "accent": "#3266aa", "show_logo": True, "show_poster": False,
                    "localization": {
                        "base": "en",
                        "translations": {
                            "es": {
                                "title": translated_title,
                                "description": "",
                                "published": True,
                            }
                        },
                    },
                },
            },
        )
        self.assertEqual(
            put_response.status_code, 200,
            put_response.get_data(as_text=True),
        )

        watch = record["watch"]
        if not watch.startswith(("http://", "https://")):
            if not watch.startswith("/"):
                watch = "/" + watch

        es_client = self.app.test_client()
        locked = es_client.get(f"{watch}?lang=es")
        self.assertEqual(locked.status_code, 200)
        locked_body = locked.get_data(as_text=True)
        self.assertIn("unlock", locked_body.lower())
        self.assertNotIn(translated_title, locked_body)
        self.assertNotIn(password, locked_body)

        unlocked = es_client.post(
            f"{watch}?lang=es", data={"password": password}
        )
        self.assertEqual(unlocked.status_code, 200)
        translated_body = unlocked.get_data(as_text=True)
        self.assertIn(translated_title, translated_body)
        self.assertNotIn(password, translated_body)
        set_cookie = unlocked.headers.get("Set-Cookie", "")
        self.assertNotIn(password, set_cookie)
        self.assertIn("HttpOnly", set_cookie)

        en_view = es_client.get(f"{watch}?lang=en")
        self.assertEqual(en_view.status_code, 200)
        en_body = en_view.get_data(as_text=True)
        self.assertNotIn("unlock", en_body.lower())
        self.assertIn("Private rehearsal", en_body)
        self.assertNotIn(translated_title, en_body)

        fresh_client = self.app.test_client()
        fresh_locked = fresh_client.get(f"{watch}?lang=es")
        self.assertEqual(fresh_locked.status_code, 200)
        fresh_body = fresh_locked.get_data(as_text=True)
        self.assertIn("unlock", fresh_body.lower())
        self.assertNotIn(translated_title, fresh_body)
        self.assertNotIn(password, fresh_body)

    def test_recording_only_from_public_event(self):
        created = self.create_event("record-only-rehearsal", "public")
        folder = self.client.post("/api/library/folders", headers=self.auth, json={
            "name": "Event recordings", "color": "#286266", "parent": None,
        })
        self.assertEqual(folder.status_code, 201, folder.get_data(as_text=True))
        folder_id = folder.get_json()["id"]
        server = make_server("127.0.0.1", 0, self.app, threaded=True, request_handler=QuietHandler)
        base = f"http://127.0.0.1:{server.server_port}"
        flags = ["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream"]
        with service_worker(server), sync_playwright() as pw, chromium(pw, flags) as browser:
            context = browser.new_context(permissions=["camera", "microphone"])
            context.add_init_script("(" + DISPLAY_FIXTURE + ")()")
            context.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(self.auth['Authorization'][7:])})")
            page = context.new_page()
            page.goto(base + "/operator/live-events")
            page.get_by_role("button", name="Open production for Private rehearsal", exact=False).first.click()
            writes = []
            opens = created["occurrences"][0]["id"]
            prefix = f"{base}/api/live-events/{created['id']}/{opens}/"

            def capture_writes(request):
                if request.method != "GET" and request.url.startswith(prefix):
                    writes.append(request.url)

            page.on("request", capture_writes)
            page.get_by_role("link", name="Recording only", exact=True).click(timeout=4000)
            expect(page.get_by_label("Production mode")).to_have_value("record")
            viewer = browser.new_page()
            viewer.goto(base + created["watch"])
            expect(viewer.locator("#eventPlayer")).to_have_attribute("data-address", "")
            expect(viewer.locator("#eventPlayer video, #eventPlayer iframe")).to_have_count(0)

            title = "Public event rehearsal take"
            page.get_by_label("Recording title").fill(title)
            page.get_by_label("Destination folder").select_option(folder_id)
            page.locator("#recordLayout").select_option("screen", timeout=5000)
            page.get_by_role("button", name="Connect camera and microphone").click()
            expect(page.locator("#recordStatus")).to_have_text("Recording devices connected.")
            page.get_by_role("button", name="Share screen", exact=True).click()
            expect(page.locator("#recordStatus")).to_have_text("Screen sharing is ready.")
            page.get_by_role("button", name="Start recording", exact=True).click()
            expect(page.locator("#recordTime")).to_have_text("0:01", timeout=5000)
            page.get_by_role("button", name="Pause", exact=True).click()
            expect(page.locator("#recordStatus")).to_have_text("Recording paused.")
            page.get_by_role("button", name="Resume", exact=True).click()
            expect(page.locator("#recordTime")).to_have_text("0:02", timeout=5000)
            page.get_by_role("button", name="Stop", exact=True).click()
            expect(page.locator("#recordStatus")).to_contain_text("Recording ready.")
            page.get_by_role("button", name="Save recording", exact=True).click()
            expect(page.locator("#recordStatus")).to_have_text("Recording saved to the library.", timeout=30000)
            link = page.get_by_role("link", name="Open saved video")
            work_id = link.get_attribute("href").rsplit("/", 1)[-1]
            works = self.client.get("/api/library", headers=self.auth).get_json()
            work = next(item for item in works if item["id"] == work_id)
            self.assertEqual((work["folder"], work["title"]), (folder_id, title))
            self.assertEqual(viewer.request.get(f"{base}/watch/work/{work_id}").status, 404)
            details = self.client.get(f"/api/library/work/{work_id}/details", headers=self.auth)
            self.assertEqual(details.status_code, 200)
            media = details.get_json()["media"]
            self.assertEqual((media["width"], media["height"]), (1280, 720))
            self.assertTrue(media["audio"])

            link.click()
            preview = page.locator("video#workspacePreview")
            expect(preview).to_be_visible()
            preview.evaluate("async video => { video.muted = true; await video.play(); }")
            page.wait_for_function("""() => {
                const video = document.querySelector('#workspacePreview');
                if (!video || video.getVideoPlaybackQuality().totalVideoFrames === 0) return false;
                const canvas = document.createElement('canvas');
                canvas.width = canvas.height = 1;
                const paint = canvas.getContext('2d');
                paint.drawImage(video, video.videoWidth / 2, video.videoHeight / 2, 1, 1, 0, 0, 1, 1);
                const [red, , blue] = paint.getImageData(0, 0, 1, 1).data;
                return video.duration >= 1.8 && blue > 200 && red < 40;
            }""")
            viewer.reload()
            expect(viewer.locator("#eventPlayer")).to_have_attribute("data-address", "")
            expect(viewer.locator("#eventPlayer video, #eventPlayer iframe")).to_have_count(0)
            self.assertEqual(writes, [])
            with self.tx() as con:
                self.assertIsNone(con.execute(
                    "SELECT 1 FROM live_occurrence WHERE event=? AND delivery!='scheduled'", (created["id"],)
                ).fetchone())

    def flush_event_playback(self, page, position, expected_caption):
        page.wait_for_function(
            "(position) => document.querySelector('#eventPlayer video').currentTime >= position + .5",
            arg=position, timeout=8000,
        )
        def paused_with_track(response):
            request = response.request
            if request.method != "POST" or not request.url.endswith("/api/event-playback"):
                return False
            body = request.post_data_json
            return body["playing"] is False and any(
                audio == "alternate:es" and caption == expected_caption and ms > 0
                for audio, caption, ms in body.get("tracks", [])
            )

        with page.expect_response(paused_with_track, timeout=8000) as paused:
            page.locator("#eventPlayer video").evaluate("video => video.pause()")
        self.assertEqual(paused.value.status, 204, paused.value.text())
        return paused.value

    def assert_track_report(self, event, streaming, caption):
        today = datetime.now(timezone.utc).date().isoformat()
        filters = {
            "from": today, "to": today, "videos": [event], "group": "audio", "breakdown": "caption",
            "streaming": streaming, "audio_kind": "alternate", "audio_language": "es",
        }
        resp = self.client.post('/api/analytics/video-report', headers=self.auth, json=filters)
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertGreater(data["totals"]["watched_seconds"], 0)
        self.assertTrue(any(r["category"] == "es · Alternate audio" and r["breakdown"] == caption for r in data["rows"]))
        csv_resp = self.client.post('/api/analytics/video-report?format=csv', headers=self.auth, json=filters)
        self.assertEqual(csv_resp.status_code, 200)
        body = csv_resp.get_data(as_text=True)
        self.assertIn("Alternate audio", body)
        self.assertIn(caption, body)
        forbidden = self.client.post('/api/analytics/video-report', json=filters)
        self.assertEqual(forbidden.status_code, 403)
        return data["totals"]["watched_seconds"]

    def verify_track_ingest(self, page, response, event, watched_before):
        sample = response.request.post_data_json
        headers = {"X-CuePorch-Playback": response.request.headers["x-cueporch-playback"]}
        alternate = next(ms for audio, caption, ms in sample["tracks"] if (audio, caption) == ("alternate:es", "none"))
        fresh = sample["sequence"] + 100
        malformed = dict(sample, sequence=fresh, tracks=[["alternate:es", "none", sample["watched"] + 200000]])
        stale = dict(sample, tracks=[])
        dnt = dict(sample, sequence=fresh + 1, watched=sample["watched"] + 1000,
                   tracks=[["alternate:es", "none", alternate + 1000]])
        cases = (
            ({}, malformed, 422),
            ({}, stale, 204),
            ({"DNT": "1"}, dnt, 204),
            ({"Sec-GPC": "1"}, dict(dnt, sequence=fresh + 2), 204),
        )
        for preference, body, status in cases:
            result = page.request.post(response.url, headers=headers | preference, data=body)
            self.assertEqual(result.status, status, result.text())
            self.assertEqual(self.assert_track_report(event, "live", "Off"), watched_before)

    def test_private_live_audio_switching_and_replay_are_team_only(self):
        created = self.create_event("private-audio", "private")
        event, opens = created["id"], created["occurrences"][0]["id"]
        invitation = self.invite()
        audio_fixture(self.root)
        with self.tx() as con:
            con.execute("INSERT INTO live_occurrence VALUES(?,?,?,?,?)", (event, opens, PEER, REMOTE, "ready"))

        metadata = {
            "isLive": True, "privacy": {"id": 3}, "state": {"id": 1},
            "streamingPlaylists": [{
                "type": 1,
                "playlistUrl": f"{PEER}/static/streaming-playlists/hls/private/{REMOTE}/master.m3u8",
            }],
        }

        def local_read(origin, path, byte_range=None, stream=False):
            name = path.rsplit("/", 1)[-1]
            data = (self.root / name).read_bytes()
            response = requests.Response()
            response.status_code = 200
            response.headers.update({"Content-Length": str(len(data)), "Accept-Ranges": "bytes"})
            response.raw = BytesIO(data)
            response._content = data
            return response

        server = make_server("127.0.0.1", 0, self.app, threaded=True, request_handler=QuietHandler)
        base = f"http://127.0.0.1:{server.server_port}"
        stable = base + "/events/private-audio"
        with (
            service_worker(server), sync_playwright() as pw,
            chromium(pw, args=["--autoplay-policy=no-user-gesture-required"]) as browser,
        ):
            team = browser.new_context()
            anon = browser.new_context()
            joined = team.request.post(base + "/api/team/join", headers=TEAM, data={
                "invitation": invitation, "name": "Audio Viewer", "password": "viewer-password",
            })
            self.assertEqual(joined.status, 201, joined.text())
            with patch.object(Gateway, "metadata", return_value=metadata), patch.object(
                Gateway, "read", side_effect=local_read,
            ):
                page = team.new_page()
                playlist, width, _ = play_event(page, stable, "Live")
                self.assertEqual(width, 320)
                page.evaluate("() => { window.__eventVideo = document.querySelector('#eventPlayer video'); }")
                track = page.get_by_role("combobox", name="Audio track")
                expect(track).to_be_visible(timeout=2500)
                expect(track.locator("option:checked")).to_have_text("English")
                hear_frequency(page, 440)
                # Switch after playback has crossed the first full fragment.
                video = page.locator("#eventPlayer video")
                page.wait_for_function(
                    "() => document.querySelector('#eventPlayer video')?.currentTime >= 2",
                    timeout=8000,
                )
                before = video.evaluate("video => video.currentTime")
                track.select_option(label="Spanish")
                hear_frequency(page, 880)
                after = video.evaluate("video => video.currentTime")
                self.assertGreater(after, before)
                self.assertTrue(page.evaluate("() => window.__eventVideo === document.querySelector('#eventPlayer video')"))
                response = self.flush_event_playback(page, after, "none")
                watched = self.assert_track_report(event, "live", "Off")
                self.verify_track_ingest(page, response, event, watched)
                alt = playlist.replace("master.m3u8", "1.m3u8")
                self.assertEqual(team.request.get(alt).status, 200)
                self.assertEqual(anon.request.get(alt).status, 404)
                self.release_replay(event, opens)
                revision = secrets.token_hex(16)
                with self.tx() as con:
                    con.execute(
                        "INSERT INTO action(id,step,payload,status,decision,created) "
                        "VALUES (?, 'caption','{}','eligible','automatic',?)",
                        (revision, datetime.now(timezone.utc).timestamp()),
                    )
                    con.execute(
                        "INSERT INTO live_replay_captions VALUES (?,?,'en','ready',?,?,?)",
                        (event, opens, revision, revision,
                         json.dumps([{"start": 0, "end": 14000, "text": "Fixture caption"}])),
                    )
                metadata["isLive"] = False
                replay, width, _ = play_event(page, stable, "Replay")
                self.assertEqual(width, 320)
                track = page.get_by_role("combobox", name="Audio track")
                expect(track).to_be_visible(timeout=2500)
                self.assertEqual(track.locator("option").all_text_contents(), ["English", "Spanish"])
                page.get_by_role("button", name="Show replay captions").click()
                track.select_option(label="Spanish")
                hear_frequency(page, 880)
                replay_position = page.locator("#eventPlayer video").evaluate("video => video.currentTime")
                self.flush_event_playback(page, replay_position, "captions_ai:en")
                self.assert_track_report(event, "replay", "en · Automated captions")
                self.assertEqual(anon.request.get(replay).status, 404)


if __name__ == "__main__":
    unittest.main()
