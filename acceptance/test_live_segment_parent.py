"""Exercise optional parent delivery across two real CuePorch processes."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from datetime import datetime, timedelta, timezone
from multiprocessing import get_context
import os
import secrets
import sqlite3
import subprocess
from threading import Event
from time import monotonic
from unittest.mock import patch

from flask import Flask, Response, request
import requests
from werkzeug.serving import make_server

from test_drive_import import QuietHandler, service_worker

from event_media import PARENT_ENDPOINT
from institution import create_app


TEAM = {"X-CuePorch-Team": "1"}
US = {"X-CuePorch-Region": "US", "Accept": "application/json"}
HLS = "/static/streaming-playlists/hls/private/feed/"
FIRST = "0-00001.ts"
WEAK = "0-00002.ts"


def serve(workspace, database, operator, settings, ready, stopped):
    with ExitStack() as stack:
        stack.enter_context(patch.dict("os.environ", settings))
        os.environ.pop("CUEPORCH_LIVE_SEGMENT_SERVE_TOKEN", None)
        stack.enter_context(patch("institution.library_worker.start", return_value=lambda: None))
        station = create_app(workspace, database, operator, "station")
        for name, hook in station.extensions.items():
            if name.startswith("stop_") and callable(hook):
                stack.callback(hook)
        server = make_server("127.0.0.1", 0, station, threaded=True, request_handler=QuietHandler)
        stack.enter_context(service_worker(server))
        ready.send(server.server_port)
        ready.close()
        stopped.wait(120)


def test_protected_segments_share_a_trusted_parent_between_viewer_processes(tmp_path, monkeypatch):
    path = tmp_path / "fixture.ts"
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=80x64:rate=12", "-t", "1", "-c:v", "mpeg2video",
                    "-f", "mpegts", str(path)], check=True, timeout=20,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    segment = path.read_bytes()
    database = tmp_path / "workspace.sqlite"
    (tmp_path / "manifest.json").write_text('{"institution":"station","schema":1,"works":[]}', encoding="utf-8")
    parent_operator, viewer_operator, relay = (secrets.token_urlsafe(32) for _ in range(3))
    origin = Flask("live-segment-parent-origin")
    reads = Counter()
    version = 1
    available = True
    wait_for_edge, edge_arrived = Event(), Event()

    @origin.get("/api/v1/oauth-clients/local")
    def oauth_client():
        return {"client_id": "fixture-client", "client_secret": "fixture-client-secret"}

    @origin.post("/api/v1/users/token")
    def oauth_token():
        assert request.form["username"] == "fixture-viewer" and request.form["password"] == "fixture-password"
        return {"access_token": secrets.token_urlsafe(32), "expires_in": 600}

    @origin.get("/api/v1/users/me")
    def oauth_account():
        assert request.headers["Authorization"].startswith("Bearer ")
        return {"id": 1}

    @origin.get("/api/v1/videos/feed")
    def metadata():
        return {"isLive": True, "privacy": {"id": 3}, "state": {"id": 1},
                "streamingPlaylists": [{"type": 1, "playlistUrl": request.host_url.rstrip("/") + HLS + "0.m3u8"}]}

    @origin.get(HLS + "<filename>")
    def read_segment(filename):
        assert request.headers["Authorization"].startswith("Bearer ")
        reads[filename] += 1
        if not available:
            return Response(status=503)
        if filename == FIRST and reads[filename] == 1:
            wait_for_edge.set()
            assert edge_arrived.wait(5)
        response = Response(segment * version)
        response.headers["Cache-Control"] = "public, immutable, max-age=30"
        response.headers["ETag"] = f'"v{version}"' if filename != WEAK else 'W/"ambiguous"'
        return response

    with ExitStack() as cleanup:
        upstream = make_server("127.0.0.1", 0, origin, threaded=True, request_handler=QuietHandler)
        cleanup.enter_context(service_worker(upstream))
        upstream_address = f"http://127.0.0.1:{upstream.server_port}"
        settings = {
            "CUEPORCH_PUBLIC_URL": "", "CUEPORCH_ANALYTICS_PROXIES": "127.0.0.1",
            "CUEPORCH_PEERTUBE_ORIGIN": upstream_address, "PEERTUBE_USERNAME": "fixture-viewer",
            "PEERTUBE_PASSWORD": "fixture-password", "CUEPORCH_LIVE_SEGMENT_PARENT": "",
        }
        cleanup.enter_context(patch.dict("os.environ", settings | {"CUEPORCH_LIVE_SEGMENT_SERVE_TOKEN": relay}))
        cleanup.enter_context(patch("institution.library_worker.start", return_value=lambda: None))
        clock_offset = 0
        monkeypatch.setattr("event_media.monotonic", lambda: monotonic() + clock_offset)
        parent = create_app(tmp_path, database, parent_operator, "station")
        for name, hook in parent.extensions.items():
            if name.startswith("stop_") and callable(hook):
                cleanup.callback(hook)
        transport = cleanup.enter_context(ExitStack())
        listener = make_server("127.0.0.1", 0, parent, threaded=True, request_handler=QuietHandler)
        transport.enter_context(service_worker(listener))
        parent_url = f"http://127.0.0.1:{listener.server_port}"

        @parent.before_request
        def observe_parent_read():
            if request.endpoint == "parent_live_segment":
                edge_arrived.set()

        admin = {"Authorization": "Bearer " + parent_operator}
        now = datetime.now(timezone.utc)
        created = requests.post(parent_url + "/api/live-events", headers=admin, timeout=8, json={
            "title": "Private stations", "slug": "private-stations", "visibility": "private", "type": "live",
            "latency": "standard", "save_replay": False, "regional_policy": {"mode": "allow", "areas": ["US"]},
            "schedule": {"timezone": "UTC", "repeat": "none",
                         "start": (now - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M"),
                         "end": (now + timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M")},
        })
        assert created.status_code == 201, created.text
        event = created.json()
        uid, opens = event["id"], event["occurrences"][0]["id"]
        with closing(sqlite3.connect(database)) as con, con:
            con.execute("INSERT INTO live_occurrence VALUES(?,?,?,?,?)", (uid, opens, upstream_address, "feed", "ready"))

        process_context = get_context("spawn")
        ready, destination = process_context.Pipe(duplex=False)
        stopped = process_context.Event()
        # The edge gets the narrow relay credential, never the parent's operator or upstream session.
        process = process_context.Process(target=serve, args=(tmp_path, database, viewer_operator, settings | {
            "CUEPORCH_LIVE_SEGMENT_PARENT": parent_url, "CUEPORCH_LIVE_SEGMENT_PARENT_TOKEN": relay,
        }, destination, stopped))
        process.start()
        destination.close()

        def stop_viewer():
            stopped.set()
            process.join(15)
            if process.is_alive():
                process.terminate()
                process.join(5)

        cleanup.callback(stop_viewer)
        cleanup.callback(ready.close)
        assert ready.poll(30), "The independent viewer process did not start."
        viewer_url = f"http://127.0.0.1:{ready.recv()}"

        def viewer(base, credential, label):
            invitation = requests.post(base + "/api/team/invitations", timeout=8, headers=TEAM | {
                "Authorization": "Bearer " + credential}, json={"email": label + "@example.test", "role": "viewer"})
            assert invitation.status_code == 201
            session = cleanup.enter_context(requests.Session())
            joined = session.post(base + "/api/team/join", headers=TEAM, timeout=8,
                                  json={"invitation": invitation.json()["path"].split("#", 1)[1],
                                        "name": label, "password": "Viewer fixture passphrase"})
            assert joined.status_code == 201, joined.text
            watch = session.get(base + "/events/private-stations", headers=US, timeout=8)
            assert watch.status_code == 200 and watch.json()["status"] == "Live"
            return session.get, base + watch.json()["address"].rsplit("/", 1)[0] + "/", joined.json()["id"]

        parent_get, direct, _ = viewer(parent_url, parent_operator, "first")
        edge_get, edge, revoked_id = viewer(viewer_url, viewer_operator, "second")
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(parent_get, direct + FIRST, headers=US, timeout=8)
            assert wait_for_edge.wait(5)
            second = pool.submit(edge_get, edge + FIRST, headers=US, timeout=8)
            for response in (first.result(), second.result()):
                assert response.status_code == 200 and response.content == segment
                assert response.headers["Cache-Control"] == "private, no-store"
                assert "X-CuePorch-Live-Parent" not in response.headers
        assert reads[FIRST] == 1
        assert requests.post(parent_url + PARENT_ENDPOINT, json={}, timeout=8).status_code == 403
        refused = requests.post(parent_url + PARENT_ENDPOINT, timeout=8,
                                headers={"Authorization": "Bearer " + relay}, json={
                                    "event": uid, "revision": "old-revision", "opens": opens,
                                    "gateway": 0, "filename": FIRST, "scope": "obsolete-scope",
                                })
        assert refused.status_code == 409 and reads[FIRST] == 1
        denied = edge_get(edge + FIRST, headers=US | {"X-CuePorch-Region": "CA"}, timeout=8)
        assert denied.status_code == 403 and not denied.content and reads[FIRST] == 1

        version = 2
        clock_offset = 6
        assert edge_get(edge + FIRST, headers=US, timeout=8).content == segment * 2
        assert parent_get(direct + FIRST, headers=US, timeout=8).content == segment * 2
        assert reads[FIRST] == 2
        assert edge_get(edge + WEAK, headers=US, timeout=8).content == segment * 2
        version = 1
        assert parent_get(direct + WEAK, headers=US, timeout=8).content == segment
        assert reads[WEAK] == 2

        survivor_get, survivor, _ = viewer(viewer_url, viewer_operator, "survivor")
        revoked = requests.delete(parent_url + "/api/team/members/" + revoked_id, headers=TEAM | admin, timeout=8, json={})
        assert revoked.status_code == 204
        denied = edge_get(edge + FIRST, headers=US, timeout=8)
        assert denied.status_code == 404 and not denied.content and reads[FIRST] == 2
        transport.close()
        assert survivor_get(survivor + FIRST, headers=US, timeout=8).content == segment
        assert reads[FIRST] == 3
        with closing(sqlite3.connect(database)) as con, con:
            con.execute("UPDATE live_occurrence SET delivery='withdrawn' WHERE event=? AND opens=?", (uid, opens))
        denied = survivor_get(survivor + FIRST, headers=US, timeout=8)
        assert denied.status_code == 404 and not denied.content and reads[FIRST] == 3
