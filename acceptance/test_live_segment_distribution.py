"""Exercise the protected live gateway with two real viewer sessions and a local origin."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from datetime import datetime, timedelta, timezone
import secrets
import sqlite3
import subprocess
from threading import Event, Lock
from time import monotonic
from unittest.mock import Mock, patch

from flask import Flask, Response, request
import requests
from werkzeug.serving import make_server

from test_drive_import import QuietHandler, service_worker

import event_media
from institution import create_app


TEAM = {"X-CuePorch-Team": "1"}
US = {"X-CuePorch-Region": "US", "Accept": "application/json"}
PREFIX = "/static/streaming-playlists/hls/private/feed/"


def test_live_segment_reuses_only_current_authorized_immutable_bytes(tmp_path):
    with ExitStack() as cleanup:
        path = tmp_path / "fixture.ts"
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                        "testsrc2=size=80x64:rate=12", "-t", "1", "-c:v", "mpeg2video",
                        "-f", "mpegts", str(path)], check=True, timeout=20)
        segment = path.read_bytes()
        db = tmp_path / "workspace.sqlite"
        (tmp_path / "manifest.json").write_text('{"institution":"station","schema":1,"works":[]}', encoding="utf-8")
        credential = secrets.token_urlsafe(32)
        cleanup.enter_context(patch.dict("os.environ", {
            "CUEPORCH_PUBLIC_URL": "", "CUEPORCH_ANALYTICS_PROXIES": "127.0.0.1",
        }))
        cleanup.enter_context(patch("event_peer.authorization", return_value="Bearer local-origin"))
        cleanup.enter_context(patch("institution.library_worker.start", return_value=lambda: None))
        clock_offset = 0
        cleanup.enter_context(patch("event_media.monotonic", side_effect=lambda: monotonic() + clock_offset))
        station = create_app(tmp_path, db, credential, "station")
        for name, stop in station.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)

        origin = Flask("protected-local-origin")
        origin_reads = Counter()
        origin_lock = Lock()
        viewer_requests = 0
        started = Event()
        overlapping = Event()
        first_filename = "0-00001.ts"
        version, available = 1, True

        @station.before_request
        def mark_overlapping_viewers():
            nonlocal viewer_requests
            if request.endpoint == "event_media_file" and request.path.endswith("/" + first_filename):
                with origin_lock:
                    viewer_requests += 1
                    if viewer_requests == 2:
                        overlapping.set()

        @origin.get("/api/v1/videos/feed")
        def metadata():
            assert request.headers["Authorization"] == "Bearer local-origin"
            return {
                "isLive": True, "privacy": {"id": 3}, "state": {"id": 1},
                "streamingPlaylists": [{"type": 1, "playlistUrl": request.host_url.rstrip("/") + PREFIX + "0.m3u8"}],
            }

        @origin.get(PREFIX + "<filename>")
        def read_segment(filename):
            assert request.headers["Authorization"] == "Bearer local-origin"
            identity = request.host, filename
            with origin_lock:
                origin_reads[identity] += 1
                count = origin_reads[identity]
            if filename == "0.m3u8":
                return "#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:1,\n" + first_filename + "\n"
            if not available:
                return Response(status=503)
            if filename == first_filename and version == 1 and count == 1:
                started.set()
                assert overlapping.wait(5), "Both viewer requests must overlap at CuePorch."
            payload = segment if version == 1 else segment * 2
            if request.headers.get("Range"):
                return Response(payload[:8], status=206, headers={"Content-Range": f"bytes 0-7/{len(payload)}"})
            response = Response(payload)
            response.headers["Accept-Ranges"] = "bytes"
            response.headers["Cache-Control"] = "public, immutable, max-age=30"
            response.headers["ETag"] = f'"v{version}"' if filename == first_filename else 'W/"ambiguous"'
            return response

        def serve(app):
            server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
            cleanup.enter_context(service_worker(server))
            return f"http://127.0.0.1:{server.server_port}"

        host = serve(origin)
        another_host = serve(origin)
        base = serve(station)
        operator = {"Authorization": "Bearer " + credential}

        def create_live(slug, source, earlier=2):
            now = datetime.now(timezone.utc)
            created = requests.post(base + "/api/live-events", headers=operator, timeout=8, json={
                "title": "Private distribution", "slug": slug, "visibility": "private",
                "type": "live", "latency": "standard", "save_replay": False,
                "regional_policy": {"mode": "allow", "areas": ["US"]},
                "schedule": {"timezone": "UTC", "repeat": "none",
                             "start": (now - timedelta(minutes=earlier)).strftime("%Y-%m-%dT%H:%M"),
                             "end": (now + timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M")},
            })
            assert created.status_code == 201, created.text
            result = created.json()
            uid, opens = result["id"], result["occurrences"][0]["id"]
            with closing(sqlite3.connect(db)) as con, con:
                con.execute("INSERT INTO live_occurrence VALUES(?,?,?,?,?)", (uid, opens, source, "feed", "ready"))
            return uid, opens

        uid, opens = create_live("protected-distribution", host)

        def viewer(label):
            invited = requests.post(base + "/api/team/invitations", headers=TEAM | operator, timeout=8,
                                    json={"email": f"{label}@example.test", "role": "viewer"})
            assert invited.status_code == 201, invited.text
            session = cleanup.enter_context(requests.Session())
            joined = session.post(base + "/api/team/join", headers=TEAM, timeout=8,
                                  json={"invitation": invited.json()["path"].split("#")[1], "name": label,
                                        "password": "Rehearsal passphrase"})
            assert joined.status_code == 201, joined.text
            return session, joined.json()["id"]

        first, first_id = viewer("viewer-one")
        second, _ = viewer("viewer-two")

        def watch(session, slug="protected-distribution"):
            result = session.get(base + "/events/" + slug, headers=US, timeout=8)
            assert result.status_code == 200, result.text
            assert result.json()["status"] == "Live", result.json()
            return base + result.json()["address"].rsplit("/", 1)[0] + "/"

        first_path, second_path = watch(first), watch(second)
        url = first_path + first_filename
        other_url = second_path + first_filename
        key = host.split("://", 1)[1], first_filename

        def fetch(session, address, headers=US):
            return session.get(address, headers=headers, timeout=8)

        def denied(result, status):
            assert result.status_code == status
            assert result.content == b""
            assert "no-store" in result.headers["Cache-Control"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            miss = pool.submit(fetch, first, url)
            assert started.wait(5), "The first authorized request must reach the real origin."
            also = pool.submit(fetch, second, other_url)
            for served in (miss.result(), also.result()):
                assert served.status_code == 200 and served.content == segment
                assert served.headers["Cache-Control"] == "private, no-store"
                assert served.headers["Accept-Ranges"] == "bytes"
        assert origin_reads[key] == 1

        denied(requests.get(url, headers=US, timeout=8), 404)
        denied(fetch(second, other_url, US | {"X-CuePorch-Region": "CA"}), 403)
        assert origin_reads[key] == 1
        partial = fetch(second, other_url, US | {"Range": "bytes=0-7"})
        assert partial.status_code == 206 and partial.content == segment[:8]
        assert origin_reads[key] == 2

        revoked = requests.delete(base + "/api/team/members/" + first_id, headers=TEAM | operator, json={}, timeout=8)
        assert revoked.status_code == 204, revoked.text
        denied(fetch(first, url), 404)
        assert fetch(second, other_url).content == segment
        assert origin_reads[key] == 2

        create_live("different-clock", host, earlier=4)
        assert fetch(second, watch(second, "different-clock") + first_filename).content == segment
        assert origin_reads[key] == 3
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("UPDATE live_occurrence SET origin=? WHERE event=? AND opens=?", (another_host, uid, opens))
        assert fetch(second, other_url).content == segment
        second_key = another_host.split("://", 1)[1], first_filename
        assert origin_reads[second_key] == 1

        version = 2
        clock_offset = 6
        changed = fetch(second, other_url)
        assert changed.status_code == 200 and changed.content == segment * 2
        assert fetch(second, other_url).content == segment * 2
        assert origin_reads[second_key] == 2

        unversioned = second_path + "0-00002.ts"
        assert fetch(second, unversioned).content == segment * 2
        version = 1
        assert fetch(second, unversioned).content == segment
        assert origin_reads[(second_key[0], "0-00002.ts")] == 2

        clock_offset = 12
        available = False
        denied(fetch(second, other_url), 404)
        assert origin_reads[second_key] == 3
        available, version = True, 2
        assert fetch(second, other_url).content == segment * 2
        assert origin_reads[second_key] == 4

        upstream = Mock()
        upstream.call.side_effect = lambda method, path: requests.request(method, another_host + path,
                                                                           headers={"Authorization": "Bearer local-origin"},
                                                                           timeout=8)
        with patch("event_peer.connected_host") as connection:
            connection.return_value.__enter__.return_value = upstream
            withdrawn = requests.delete(f"{base}/api/live-events/{uid}/{opens}/delivery", headers=operator, timeout=8)
        assert withdrawn.status_code == 204, withdrawn.text
        denied(fetch(second, other_url), 404)
        assert origin_reads[second_key] == 4


def test_live_segment_cache_evicts_lru_to_fit_both_limits():
    gateway = event_media.Gateway()
    entry = event_media.LiveRepresentation('"v1"', monotonic() + 20, 4, b"test-auth-hash", "")
    with patch.multiple(event_media, LIVE_CACHE_ITEMS=2, LIVE_CACHE_BYTES=16):
        gateway.live_cache_put(("one",), entry, b"1111")
        gateway.live_cache_put(("two",), entry, b"2222")
        assert gateway.live_cache_get(("one",)) == (entry, b"1111")
        gateway.live_cache_put(("three",), entry, b"3333")
        assert gateway.live_cache_get(("two",)) is None
        assert gateway.live_cache_bytes == 8
        with patch.object(event_media, "LIVE_CACHE_BYTES", 4):
            gateway.live_cache_put(("four",), entry, b"4444")
            assert gateway.live_cache_get(("four",)) == (entry, b"4444")
            assert gateway.live_cache_bytes == 4
            assert gateway.live_cache_get(("one",)) is None
            assert gateway.live_cache_get(("three",)) is None
