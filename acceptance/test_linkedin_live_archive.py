"""Publish completed LinkedIn Live cuts to a Company Page and Profile with holds, retry and dedupe."""

from contextlib import ExitStack, closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep, time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from flask import Flask, request
from werkzeug.serving import make_server
import requests

from test_drive_import import QuietHandler, service_worker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from institution import create_app
import linkedin_profile
import linkedin_upload as linkedin
import social_publication
from workspace_oauth import provider_request


class LinkedInLiveArchive(unittest.TestCase):
    def test_replay_archive_publishes_to_page_and_profile_with_hold_retry_and_dedupe(self):
        with ExitStack() as cleanup:
            root = Path(cleanup.enter_context(TemporaryDirectory()))
            (root / "objects").mkdir()
            (root / "manifest.json").write_text(json.dumps(dict(institution="station", schema=1, works=[])))
            clip = root / "archive.mp4"
            subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                            "-i", "testsrc2=size=640x360:rate=24", "-t", "5", "-c:v", "libx264",
                            "-preset", "ultrafast", "-crf", "18", "-movflags", "+faststart", str(clip)],
                           check=True, capture_output=True)
            video = clip.read_bytes()
            middle = len(video) // 2
            digest = hashlib.sha256(video).hexdigest()
            self.assertGreaterEqual(len(video), linkedin.MIN_BYTES)

            remote = Flask("linkedin-archive-fixture")
            provider = make_server("127.0.0.1", 0, remote, request_handler=QuietHandler, threaded=True)
            origin = f"http://127.0.0.1:{provider.server_port}"
            database = root / "workspace.sqlite"
            operator = secrets.token_urlsafe(32)
            company_owner = "urn:li:organization:12345"
            person_owner = "urn:li:person:FixturePerson"

            company_token = "fixture-linkedin"
            profile_token = "fixture-linkedin-profile"
            received = {}
            failed_once = set()
            init_owners = []
            posts = []
            post_ids = {}
            fail_post = False

            def signed_request(method, url, **kwargs):
                parsed = urlsplit(url)
                self.assertEqual(("PUT", "https", "www.linkedin.com"), (method, parsed.scheme, parsed.netloc))
                return provider_request(method, origin + parsed.path + "?" + parsed.query, **kwargs)

            cleanup.enter_context(patch.multiple(linkedin, API=origin + "/rest", POLL_SECONDS=1,
                                                 provider_request=signed_request))
            cleanup.enter_context(patch.object(social_publication, "RETRY_SECONDS", (3, 3)))
            cleanup.enter_context(patch.dict("os.environ", {
                "CUEPORCH_PUBLIC_URL": "",
                "CUEPORCH_LINKEDIN_CLIENT_ID": "cueporch",
                "CUEPORCH_LINKEDIN_CLIENT_SECRET": "fixture-secret",
                "CUEPORCH_LINKEDIN_COMPANY_ID": "12345",
                "CUEPORCH_LINKEDIN_PROFILE_CLIENT_ID": "cueporch-profile",
                "CUEPORCH_LINKEDIN_PROFILE_CLIENT_SECRET": "fixture-profile-secret",
            }))
            with patch("institution.library_worker.start", return_value=lambda: None):
                app = create_app(root, database, operator, "station")
            stops = [stop for name, stop in app.extensions.items() if name.startswith("stop_")]

            def stop_app():
                while stops:
                    stops.pop()()

            @remote.before_request
            def check_headers():
                if request.path.startswith("/rest/"):
                    token = request.headers.get("Authorization", "").removeprefix("Bearer ")
                    self.assertIn(token, (company_token, profile_token))
                    for key, value in linkedin.HEADERS.items():
                        self.assertEqual(request.headers[key], value)

            @remote.post("/rest/videos")
            def videos():
                if request.args["action"] == "initializeUpload":
                    body = request.json["initializeUploadRequest"]
                    owner = body["owner"]
                    expected = profile_token if owner.startswith("urn:li:person:") else company_token
                    self.assertEqual(request.headers["Authorization"], "Bearer " + expected)
                    self.assertIn(owner, (company_owner, person_owner))
                    self.assertEqual(body["fileSizeBytes"], len(video))
                    self.assertIs(body["uploadCaptions"], False)
                    self.assertIs(body["uploadThumbnail"], False)
                    uid = f"Fixture{len(received) + 1}"
                    init_owners.append(owner)
                    received[uid] = dict(owner=owner, token=expected, parts={}, finalized=False)
                    parts = [(0, middle - 1), (middle, len(video) - 1)]
                    return dict(value=dict(
                        video="urn:li:video:" + uid, uploadToken="fixture-token-" + uid,
                        uploadUrlsExpireAt=int((time() + 500) * 1000),
                        uploadInstructions=[dict(
                            firstByte=first, lastByte=last,
                            uploadUrl=f"https://www.linkedin.com/dms-uploads/{uid}/uploadedVideo?sau={index}",
                        ) for index, (first, last) in enumerate(parts)],
                    ))
                self.assertEqual(request.args["action"], "finalizeUpload")
                incoming = request.json["finalizeUploadRequest"]
                uid = incoming["video"].split(":")[-1]
                record = received[uid]
                self.assertFalse(record["finalized"])
                self.assertEqual(incoming["uploadToken"], "fixture-token-" + uid)
                self.assertEqual(incoming["uploadedPartIds"], [f"tag-{uid}-0", f"tag-{uid}-1"])
                record["finalized"] = True
                return "", 200

            @remote.put("/dms-uploads/<uid>/uploadedVideo")
            def media_part(uid):
                self.assertNotIn("Authorization", request.headers)
                self.assertEqual(request.content_type, "application/octet-stream")
                index = int(request.args["sau"])
                data = request.get_data()
                expected = video[:middle] if index == 0 else video[middle:]
                self.assertEqual(data, expected)
                if uid == "Fixture1" and index == 1 and uid not in failed_once:
                    failed_once.add(uid)
                    return "transfer interrupted", 503
                self.assertNotIn(index, received[uid]["parts"])
                received[uid]["parts"][index] = data
                return "", 201, {"ETag": f'"tag-{uid}-{index}"'}

            @remote.get("/rest/videos/<video_id>")
            def video_status(video_id):
                uid = video_id.split(":")[-1]
                record = received[uid]
                self.assertEqual(request.headers["Authorization"], "Bearer " + record["token"])
                state = "AVAILABLE" if record["finalized"] else "WAITING_UPLOAD"
                return dict(owner=record["owner"], id=video_id, status=state)

            @remote.post("/rest/posts")
            def create_post():
                nonlocal fail_post
                body = request.json
                uid = body["content"]["media"]["id"].split(":")[-1]
                record = received[uid]
                self.assertEqual(body["author"], record["owner"])
                self.assertEqual(request.headers["Authorization"], "Bearer " + record["token"])
                self.assertEqual(body["visibility"], "PUBLIC")
                self.assertEqual(body["lifecycleState"], "PUBLISHED")
                self.assertEqual(body["distribution"]["feedDistribution"], "MAIN_FEED")
                posts.append(dict(uid=uid, author=body["author"], title=body["content"]["media"]["title"],
                                  commentary=body["commentary"]))
                if fail_post:
                    fail_post = False
                    return "connection lost after commit", 502
                if body["author"].startswith("urn:li:person:"):
                    post_id = f"urn:li:ugcPost:{91000000 + len(posts)}"
                else:
                    post_id = "urn:li:share:87654321"
                post_ids[uid] = post_id
                return "", 201, {"x-restli-id": post_id}

            cleanup.enter_context(service_worker(provider))
            service = make_server("127.0.0.1", 0, app, request_handler=QuietHandler, threaded=True)
            base = f"http://127.0.0.1:{service.server_port}"
            cleanup.enter_context(service_worker(service))
            cleanup.callback(stop_app)

            auth = {"Authorization": "Bearer " + operator}
            post_headers = auth | {"X-CuePorch-Social": "1"}

            upload = requests.post(base + "/api/library/uploads", headers=auth, files={
                "file": ("archive.mp4", video, "video/mp4"),
            }, data={"upload_id": str(uuid4())}, timeout=30)
            self.assertEqual(201, upload.status_code, upload.text)
            clip_uid = upload.json()["id"]

            company_connection = linkedin.CompanyConnection(None, operator)
            profile_connection = linkedin_profile.ProfileConnection(None, operator)
            rev_company, rev_profile = uuid4().hex, uuid4().hex
            company_blob = company_connection.cipher.encrypt(json.dumps(
                dict(access=company_token, expires=None, refresh=None)).encode())
            profile_blob = profile_connection.cipher.encrypt(json.dumps(dict(
                access=profile_token, expires=None, refresh=None,
                profile=dict(id="FixturePerson", name="Fixture Person"),
            )).encode())

            starts = (datetime.now(timezone.utc) - timedelta(days=4)).replace(second=0, microsecond=0)
            schedule = dict(
                timezone="UTC", repeat="days", interval=1, weekdays=[], count=4, until=None,
                start=starts.strftime("%Y-%m-%dT%H:%M"),
                end=(starts + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M"),
            )
            settings = dict(
                title="Replay broadcast", description="", visibility="public", type="live",
                latency="standard", save_replay=True, archive_replay=True, schedule=schedule,
            )
            eid = str(uuid4())
            opens0 = int(starts.timestamp())
            opens1, opens2, opens3 = (opens0 + 86400 * day for day in (1, 2, 3))
            pending_start = (datetime.now(timezone.utc) + timedelta(hours=2)).replace(second=0, microsecond=0)
            pending_settings = dict(
                title="Pending broadcast", description="", visibility="public", type="live",
                latency="standard", save_replay=False, archive_replay=False,
                schedule=dict(timezone="UTC", repeat="none", interval=1, weekdays=[], count=None, until=None,
                              start=pending_start.strftime("%Y-%m-%dT%H:%M"),
                              end=(pending_start + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")),
            )
            peid = str(uuid4())
            opens4 = int(pending_start.timestamp())

            with closing(sqlite3.connect(database)) as db, db:
                db.execute("INSERT INTO workspace_integration_connection VALUES(?,?,?)",
                           (company_connection.key, rev_company, company_blob))
                db.execute("INSERT INTO workspace_integration_connection VALUES(?,?,?)",
                           (profile_connection.key, rev_profile, profile_blob))
                db.execute("INSERT INTO live_event VALUES(?,?,?,?,?,?)",
                           (eid, "archive-replay", uuid4().hex, json.dumps(settings), "public", starts.isoformat()))
                db.execute("INSERT INTO live_event VALUES(?,?,?,?,?,?)",
                           (peid, "pending-replay", uuid4().hex, json.dumps(pending_settings), "public",
                            pending_start.isoformat()))
                db.executemany("INSERT INTO live_occurrence VALUES(?,?,?,?,?)", [
                    (eid, opens0, "fixture-origin", "fixture-remote-0", "replay"),
                    (eid, opens1, "", "", "ready"),
                    (eid, opens2, "", "", "ready"),
                    (eid, opens3, "", "", "ready"),
                    (peid, opens4, "fixture-origin", "fixture-remote-4", "staged"),
                ])
                db.execute("INSERT INTO live_imported_replay VALUES(?,?,?,?,?,?)",
                           (eid, opens0, "fixture-remote-0", clip_uid, digest, "approved"))
                db.executemany("INSERT INTO live_library_recording VALUES(?,?,?,?,?,?)", [
                    (eid, opens1, "ready", clip_uid, None, 0),
                    (eid, opens2, "waiting", None, None, 0),
                    (eid, opens3, "ready", clip_uid, None, 0),
                ])

            company_path = f"/api/live-events/{eid}/{opens0}/destinations/linkedin/archive"
            profile_path = f"/api/live-events/{eid}/{opens1}/destinations/linkedin-member/archive"
            rejected_path = f"/api/live-events/{eid}/{opens2}/destinations/linkedin-member/archive"
            unconfirmed_path = f"/api/live-events/{eid}/{opens3}/destinations/linkedin-member/archive"
            pending_path = f"/api/live-events/{peid}/{opens4}/destinations/linkedin/archive"

            def wait_for(check, seconds=20, message="The expected LinkedIn archive state did not arrive."):
                deadline = monotonic() + seconds
                while monotonic() < deadline:
                    result = check()
                    if result:
                        return result
                    sleep(0.1)
                raise AssertionError(message)

            def archive_state(path):
                response = requests.get(base + path, headers=auth, timeout=10)
                response.raise_for_status()
                return response.json()

            def delivered(path):
                data = archive_state(path)
                return data if data["archive"] and data["archive"]["state"] == "delivered" else None

            self.assertEqual(403, requests.get(base + company_path, timeout=10).status_code)
            first = archive_state(company_path)
            self.assertEqual(("linkedin", "LinkedIn Company Page", eid, opens0),
                             (first["provider"], first["provider_name"], first["event"], first["opens"]))
            self.assertIs(first["completed"], True)
            self.assertEqual(clip_uid, first["work"])
            self.assertEqual(dict(state="ready", work=clip_uid, source="replay", error=None), first["recording"])
            self.assertIsNone(first["archive"])
            self.assertEqual("12345", first["company"])
            self.assertEqual([{"id": "12345", "name": "12345"}], first["pages"])
            self.assertIs(first["connected"], True)
            self.assertIs(first["configured"], True)
            self.assertEqual(rev_company, first["connection_revision"])
            cut = first["cut"]
            self.assertIsInstance(cut, str)
            self.assertTrue(cut)

            pending_source = archive_state(pending_path)
            self.assertIs(pending_source["completed"], False)
            self.assertEqual(dict(state="pending", work=None, source=None, error="The occurrence has not finished yet."),
                             pending_source["recording"])
            blocked_pending = requests.post(base + pending_path, headers=post_headers,
                                            json={"id": str(uuid4()), "cut": cut}, timeout=10)
            self.assertEqual(409, blocked_pending.status_code, blocked_pending.text)
            self.assertIn("not finished", blocked_pending.text)

            pending_recording = archive_state(rejected_path)
            self.assertIs(pending_recording["completed"], True)
            self.assertIsNone(pending_recording["work"])
            self.assertEqual(
                dict(state="pending", work=None, source=None, error="The Library recording is still being prepared."),
                pending_recording["recording"])
            blocked_recording = requests.post(base + rejected_path, headers=post_headers,
                                              json={"id": str(uuid4()), "cut": cut}, timeout=10)
            self.assertEqual(409, blocked_recording.status_code, blocked_recording.text)
            self.assertIn("still being prepared", blocked_recording.text)

            unauthenticated = requests.post(base + company_path,
                                            headers={"X-CuePorch-Social": "1", "Content-Type": "application/json"},
                                            json={"id": str(uuid4()), "cut": cut}, timeout=10)
            self.assertEqual(403, unauthenticated.status_code)
            stale_cut = requests.post(base + company_path, headers=post_headers, json={
                "id": str(uuid4()), "title": "Cut check", "description": "", "visibility": "public",
                "cut": "stale-cut",
            }, timeout=10)
            self.assertEqual(409, stale_cut.status_code, stale_cut.text)
            self.assertIn("current cut changed", stale_cut.text)

            with closing(sqlite3.connect(database)) as db, db:
                db.execute("DELETE FROM workspace_integration_connection WHERE provider='linkedin'")
            missing_connection = requests.post(base + company_path, headers=post_headers, json={
                "id": str(uuid4()), "title": "Missing connection", "description": "", "visibility": "public",
                "cut": cut, "connection_scope": "workspace", "connection_revision": rev_company,
            }, timeout=10)
            self.assertEqual(409, missing_connection.status_code, missing_connection.text)
            self.assertIn("Connect this provider", missing_connection.text)
            with closing(sqlite3.connect(database)) as db, db:
                db.execute("INSERT INTO workspace_integration_connection VALUES(?,?,?)",
                           (company_connection.key, rev_company, company_blob))

            self.assertTrue(requests.put(base + "/api/policy/publication", headers=auth,
                                         json={"required": True}, timeout=10).ok)
            company_id = str(uuid4())
            company_body = {
                "id": company_id, "title": "Company replay", "description": "Replay description",
                "visibility": "public", "connection_scope": "workspace",
                "connection_revision": rev_company, "cut": cut,
            }
            held = requests.post(base + company_path, headers=post_headers, json=company_body, timeout=10)
            self.assertEqual(202, held.status_code, held.text)
            held_payload = held.json()
            job_id = "linkedin-" + UUID(company_id).hex
            self.assertEqual(job_id, held_payload["archive"]["id"])
            self.assertEqual("waiting for publication approval", held_payload["archive"]["state"])
            self.assertEqual(("waiting", "12345", clip_uid),
                             (held_payload["archive"]["approval"], held_payload["archive"]["company"],
                              held_payload["archive"]["work"]))
            self.assertEqual("waiting for publication approval", held_payload["jobs"][0]["state"])
            sleep(1.3)
            self.assertEqual({}, received)
            self.assertEqual([], posts)
            decision = requests.post(base + f"/api/actions/{job_id}/decision", headers=auth,
                                     json={"decision": "approve"}, timeout=10)
            self.assertEqual(204, decision.status_code, decision.text)

            def checkpoint():
                with closing(sqlite3.connect(database)) as db:
                    row = db.execute("SELECT offset,attempts,session FROM social_publication WHERE id=?",
                                     (job_id,)).fetchone()
                return row if row and row[1] >= 1 else None

            saved = wait_for(checkpoint, seconds=15, message="The interrupted part was not retried.")
            self.assertEqual((middle, 1), saved[:2])
            self.assertNotIn(b"fixture-token-", saved[2])
            self.assertEqual({0}, set(received["Fixture1"]["parts"]))
            self.assertEqual([], posts)
            company_delivered = wait_for(lambda: delivered(company_path), seconds=25)
            self.assertEqual("https://www.linkedin.com/feed/update/urn:li:share:87654321/",
                             company_delivered["archive"]["link"])
            self.assertEqual("urn:li:share:87654321", company_delivered["archive"]["remote"])
            self.assertIsNone(company_delivered["archive"]["error"])
            self.assertEqual(1, len(posts))
            self.assertEqual(("Fixture1", company_owner, "Company replay", "Replay description"),
                             (posts[0]["uid"], posts[0]["author"], posts[0]["title"], posts[0]["commentary"]))
            self.assertIs(received["Fixture1"]["finalized"], True)
            self.assertEqual(digest, hashlib.sha256(
                b"".join(received["Fixture1"]["parts"][index] for index in (0, 1))).hexdigest())
            self.assertEqual([company_owner], init_owners)
            self.assertEqual(1, len(posts))

            repeat = requests.post(base + company_path, headers=post_headers, json=company_body, timeout=10)
            self.assertEqual(200, repeat.status_code, repeat.text)
            self.assertEqual((job_id, "delivered"), (repeat.json()["archive"]["id"], repeat.json()["archive"]["state"]))
            dedupe = requests.post(base + company_path, headers=post_headers,
                                   json=company_body | {"id": str(uuid4())}, timeout=10)
            self.assertEqual(200, dedupe.status_code, dedupe.text)
            self.assertEqual(job_id, dedupe.json()["archive"]["id"])
            self.assertEqual(([company_owner], 1), (init_owners, len(posts)))

            self.assertTrue(requests.put(base + "/api/policy/publication", headers=auth,
                                         json={"required": False}, timeout=10).ok)
            profile_source = archive_state(profile_path)
            self.assertEqual(("linkedin-profile", "LinkedIn Profile"),
                             (profile_source["provider"], profile_source["provider_name"]))
            self.assertIs(profile_source["completed"], True)
            self.assertEqual(clip_uid, profile_source["work"])
            self.assertEqual(dict(state="ready", work=clip_uid, source="library-recording", error=None),
                             profile_source["recording"])
            self.assertEqual([{"id": "FixturePerson", "name": "Fixture Person"}], profile_source["pages"])
            self.assertEqual("FixturePerson", profile_source["company"])
            self.assertEqual(rev_profile, profile_source["connection_revision"])
            profile_body = {
                "id": str(uuid4()), "title": "Profile replay", "description": "Profile description",
                "visibility": "public", "connection_scope": "workspace",
                "connection_revision": rev_profile, "cut": cut,
            }
            profile_started = requests.post(base + profile_path, headers=post_headers, json=profile_body, timeout=10)
            self.assertEqual(202, profile_started.status_code, profile_started.text)
            self.assertEqual(("FixturePerson", clip_uid),
                             (profile_started.json()["archive"]["company"], profile_started.json()["archive"]["work"]))
            profile_delivered = wait_for(lambda: delivered(profile_path), seconds=25)
            self.assertEqual("https://www.linkedin.com/feed/update/" + post_ids["Fixture2"] + "/",
                             profile_delivered["archive"]["link"])
            self.assertEqual((person_owner, "Profile replay", "Profile description"),
                             (posts[-1]["author"], posts[-1]["title"], posts[-1]["commentary"]))
            self.assertEqual([company_owner, person_owner], init_owners)

            with closing(sqlite3.connect(database)) as db, db:
                db.execute("UPDATE live_library_recording SET state='ready',work=? WHERE event=? AND opens=?",
                           (clip_uid, eid, opens2))
            ready_later = archive_state(rejected_path)
            self.assertIs(ready_later["completed"], True)
            self.assertEqual(clip_uid, ready_later["work"])
            self.assertEqual("library-recording", ready_later["recording"]["source"])

            self.assertTrue(requests.put(base + "/api/policy/publication", headers=auth,
                                         json={"required": True}, timeout=10).ok)
            before_hold = (list(init_owners), len(posts))
            rejected_body = {
                "id": str(uuid4()), "title": "Rejected replay", "description": "Rejected description",
                "visibility": "public", "connection_scope": "workspace",
                "connection_revision": rev_profile, "cut": cut,
            }
            rejected = requests.post(base + rejected_path, headers=post_headers, json=rejected_body, timeout=10)
            self.assertEqual(202, rejected.status_code, rejected.text)
            rejected_id = rejected.json()["archive"]["id"]
            self.assertEqual("waiting for publication approval", rejected.json()["archive"]["state"])
            sleep(1.3)
            self.assertEqual(before_hold, (init_owners, len(posts)))
            denied = requests.post(base + f"/api/actions/{rejected_id}/decision", headers=auth,
                                   json={"decision": "reject"}, timeout=10)
            self.assertEqual(204, denied.status_code, denied.text)
            rejected_state = archive_state(rejected_path)
            self.assertEqual(("rejected", "rejected"),
                             (rejected_state["archive"]["state"], rejected_state["archive"]["approval"]))
            self.assertIsNone(rejected_state["archive"]["link"])
            self.assertTrue(requests.put(base + "/api/policy/publication", headers=auth,
                                         json={"required": False}, timeout=10).ok)
            retry_rejected = requests.post(base + rejected_path, headers=post_headers,
                                           json=rejected_body | {"id": str(uuid4())}, timeout=10)
            self.assertEqual(202, retry_rejected.status_code, retry_rejected.text)
            self.assertNotEqual(rejected_id, retry_rejected.json()["archive"]["id"])
            retry_delivered = wait_for(lambda: delivered(rejected_path), seconds=25)
            self.assertEqual("https://www.linkedin.com/feed/update/" + post_ids["Fixture3"] + "/",
                             retry_delivered["archive"]["link"])
            self.assertEqual(before_hold[0] + [person_owner], init_owners)
            self.assertEqual(before_hold[1] + 1, len(posts))

            fail_post = True
            uncertain_id = str(uuid4())
            uncertain = requests.post(base + unconfirmed_path, headers=post_headers, json={
                "id": uncertain_id, "title": "Uncertain replay", "description": "Uncertain description",
                "visibility": "public", "connection_scope": "workspace",
                "connection_revision": rev_profile, "cut": cut,
            }, timeout=10)
            self.assertEqual(202, uncertain.status_code, uncertain.text)

            def unconfirmed_state():
                data = archive_state(unconfirmed_path)
                return data if data["archive"] and data["archive"]["state"] == "unconfirmed" else None

            unconfirmed = wait_for(unconfirmed_state, seconds=25)
            self.assertIsNone(unconfirmed["archive"]["link"])
            self.assertEqual(clip_uid, unconfirmed["archive"]["work"])
            self.assertIn("Check the LinkedIn Profile before sending another.", unconfirmed["archive"]["error"])
            self.assertEqual("Fixture4", posts[-1]["uid"])
            before_dedupe = (list(init_owners), len(posts))
            dedupe_unconfirmed = requests.post(base + unconfirmed_path, headers=post_headers, json={
                "id": str(uuid4()), "title": "Uncertain replay", "description": "Uncertain description",
                "visibility": "public", "connection_scope": "workspace",
                "connection_revision": rev_profile, "cut": cut,
            }, timeout=10)
            self.assertEqual(200, dedupe_unconfirmed.status_code, dedupe_unconfirmed.text)
            self.assertEqual("linkedin-profile-" + UUID(uncertain_id).hex, unconfirmed["archive"]["id"])
            self.assertEqual(unconfirmed["archive"]["id"], dedupe_unconfirmed.json()["archive"]["id"])
            self.assertEqual("unconfirmed", dedupe_unconfirmed.json()["archive"]["state"])
            self.assertEqual(before_dedupe, (init_owners, len(posts)))

    def test_archive_post_receipt_matches_requested_company_page(self):
        with ExitStack() as cleanup:
            root = Path(cleanup.enter_context(TemporaryDirectory()))
            (root / "objects").mkdir()
            (root / "manifest.json").write_text(json.dumps(dict(institution="station", schema=1, works=[])))
            clip = root / "archive.mp4"
            subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                            "-i", "testsrc2=size=640x360:rate=24", "-t", "5", "-c:v", "libx264",
                            "-preset", "ultrafast", "-crf", "18", "-movflags", "+faststart", str(clip)],
                           check=True, capture_output=True)
            video = clip.read_bytes()
            digest = hashlib.sha256(video).hexdigest()
            database = root / "workspace.sqlite"
            operator = secrets.token_urlsafe(32)
            auth = {"Authorization": "Bearer " + operator}
            post_headers = auth | {"X-CuePorch-Social": "1"}
            company_a, company_b = "11111", "22222"
            company_connection = linkedin.CompanyConnection(None, operator)
            rev_company = uuid4().hex
            company_blob = company_connection.cipher.encrypt(json.dumps(
                dict(access="fixture-linkedin", expires=None, refresh=None)).encode())

            def start_station(company_id):
                stack = ExitStack()
                stack.enter_context(patch.dict("os.environ", {
                    "CUEPORCH_PUBLIC_URL": "",
                    "CUEPORCH_LINKEDIN_CLIENT_ID": "cueporch",
                    "CUEPORCH_LINKEDIN_CLIENT_SECRET": "fixture-secret",
                    "CUEPORCH_LINKEDIN_COMPANY_ID": company_id,
                }))
                with patch("institution.library_worker.start", return_value=lambda: None):
                    app = create_app(root, database, operator, "station")
                stops = [stop for name, stop in app.extensions.items() if name.startswith("stop_")]

                def stop_app():
                    while stops:
                        stops.pop()()

                service = make_server("127.0.0.1", 0, app, request_handler=QuietHandler, threaded=True)
                stack.enter_context(service_worker(service))
                stack.callback(stop_app)
                return stack, f"http://127.0.0.1:{service.server_port}"

            starts = (datetime.now(timezone.utc) - timedelta(days=4)).replace(second=0, microsecond=0)
            settings = dict(
                title="Multi-page replay", description="", visibility="public", type="live",
                latency="standard", save_replay=True, archive_replay=True,
                schedule=dict(
                    timezone="UTC", repeat="none", interval=1, weekdays=[], count=None, until=None,
                    start=starts.strftime("%Y-%m-%dT%H:%M"),
                    end=(starts + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M"),
                ),
            )
            eid = str(uuid4())
            opens = int(starts.timestamp())
            archive_path = f"/api/live-events/{eid}/{opens}/destinations/linkedin/archive"

            station_a, base_a = start_station(company_a)
            with station_a:
                upload = requests.post(base_a + "/api/library/uploads", headers=auth, files={
                    "file": ("archive.mp4", video, "video/mp4"),
                }, data={"upload_id": str(uuid4())}, timeout=30)
                self.assertEqual(201, upload.status_code, upload.text)
                clip_uid = upload.json()["id"]
                with closing(sqlite3.connect(database)) as db, db:
                    db.execute("INSERT INTO workspace_integration_connection VALUES(?,?,?)",
                               (company_connection.key, rev_company, company_blob))
                    db.execute("INSERT INTO live_event VALUES(?,?,?,?,?,?)",
                               (eid, "multi-page-replay", uuid4().hex, json.dumps(settings), "public",
                                starts.isoformat()))
                    db.execute("INSERT INTO live_occurrence VALUES(?,?,?,?,?)",
                               (eid, opens, "fixture-origin", "fixture-remote-0", "replay"))
                    db.execute("INSERT INTO live_imported_replay VALUES(?,?,?,?,?,?)",
                               (eid, opens, "fixture-remote-0", clip_uid, digest, "approved"))
                self.assertTrue(requests.put(base_a + "/api/policy/publication", headers=auth,
                                             json={"required": True}, timeout=10).ok)
                initial_a = requests.get(base_a + archive_path, headers=auth, timeout=10)
                self.assertEqual(200, initial_a.status_code, initial_a.text)
                cut = initial_a.json()["cut"]
                req_a = str(uuid4())
                body_a = {
                    "id": req_a, "title": "Page A replay", "description": "", "visibility": "public",
                    "connection_scope": "workspace", "connection_revision": rev_company, "cut": cut,
                }
                created_a = requests.post(base_a + archive_path, headers=post_headers, json=body_a, timeout=10)
                self.assertEqual(202, created_a.status_code, created_a.text)
                job_a = "linkedin-" + UUID(req_a).hex
                self.assertEqual((job_a, company_a),
                                 (created_a.json()["archive"]["id"], created_a.json()["archive"]["company"]))

            station_b, base_b = start_station(company_b)
            with station_b:
                req_b = str(uuid4())
                body_b = {
                    "id": req_b, "title": "Page B replay", "description": "", "visibility": "public",
                    "connection_scope": "workspace", "connection_revision": rev_company, "cut": cut,
                }
                created_b = requests.post(base_b + archive_path, headers=post_headers, json=body_b, timeout=10)
                self.assertEqual(202, created_b.status_code, created_b.text)
                job_b = "linkedin-" + UUID(req_b).hex
                self.assertEqual((job_b, company_b),
                                 (created_b.json()["archive"]["id"], created_b.json()["archive"]["company"]))
                self.assertNotEqual(job_a, job_b)

            station_a2, base_a2 = start_station(company_a)
            with station_a2:
                repeat_a = requests.post(base_a2 + archive_path, headers=post_headers, json=body_a, timeout=10)
                self.assertEqual(200, repeat_a.status_code, repeat_a.text)
                self.assertEqual((job_a, company_a),
                                 (repeat_a.json()["archive"]["id"], repeat_a.json()["archive"]["company"]))
                dedupe_a = requests.post(base_a2 + archive_path, headers=post_headers,
                                         json=body_a | {"id": str(uuid4())}, timeout=10)
                self.assertEqual(200, dedupe_a.status_code, dedupe_a.text)
                self.assertEqual((job_a, company_a),
                                 (dedupe_a.json()["archive"]["id"], dedupe_a.json()["archive"]["company"]))
                get_a = requests.get(base_a2 + archive_path, headers=auth,
                                     params={"company": company_a}, timeout=10)
                self.assertEqual(200, get_a.status_code, get_a.text)
                self.assertEqual((job_a, company_a),
                                 (get_a.json()["archive"]["id"], get_a.json()["archive"]["company"]))
                get_b = requests.get(base_a2 + archive_path, headers=auth,
                                     params={"company": company_b}, timeout=10)
                self.assertEqual(200, get_b.status_code, get_b.text)
                self.assertEqual((job_b, company_b),
                                 (get_b.json()["archive"]["id"], get_b.json()["archive"]["company"]))
                get_latest = requests.get(base_a2 + archive_path, headers=auth, timeout=10)
                self.assertEqual(200, get_latest.status_code, get_latest.text)
                self.assertEqual((job_b, company_b),
                                 (get_latest.json()["archive"]["id"], get_latest.json()["archive"]["company"]))


if __name__ == "__main__":
    unittest.main()
