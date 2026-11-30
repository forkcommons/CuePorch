"""Exercise the protected live gateway with a bounded concurrent audience and a local origin."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from datetime import datetime, timedelta, timezone
import secrets
import sqlite3
import subprocess
from threading import Event, Lock
from time import monotonic, sleep
from urllib.parse import urljoin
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


def test_live_segment_reuses_only_current_authorized_immutable_bytes(tmp_path, record_property):
    with ExitStack() as cleanup:
        first_filename, continuity_filename = "0-00000.ts", "0-00001.ts"
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                        "testsrc2=size=80x64:rate=12", "-t", "2", "-c:v", "mpeg2video", "-g", "12",
                        "-sc_threshold", "0", "-f", "hls", "-hls_time", "1",
                        "-hls_segment_filename", str(tmp_path / "0-%05d.ts"), str(tmp_path / "fixture.m3u8")],
                       check=True, timeout=20)
        segment = (tmp_path / first_filename).read_bytes()
        continuation = (tmp_path / continuity_filename).read_bytes()
        assert continuation != segment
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
        viewer_count = 12
        viewer_requests = Counter()
        all_arrived = {filename: Event() for filename in (first_filename, continuity_filename)}
        revocable_fill = Event()
        resume_origin = Event()
        version, available = 1, True

        @station.before_request
        def mark_overlapping_viewers():
            filename = request.view_args.get("filename") if request.view_args else None
            if request.endpoint == "event_media_file" and filename in all_arrived:
                with origin_lock:
                    viewer_requests[filename] += 1
                    if viewer_requests[filename] == viewer_count:
                        all_arrived[filename].set()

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
                return ("#EXTM3U\n#EXT-X-TARGETDURATION:2\n"
                        f"#EXTINF:1,\n{first_filename}\n#EXTINF:1,\n{continuity_filename}\n")
            if not available:
                return Response(status=503)
            if filename == first_filename and version == 1 and count == 1:
                assert all_arrived[filename].wait(5), "The cold viewer cohort must overlap at CuePorch."
            if filename == continuity_filename and count == 1:
                revocable_fill.set()
                assert resume_origin.wait(5), "The in-flight fill must overlap membership revocation."
            payload = continuation if filename == continuity_filename else segment if version == 1 else segment * 2
            if request.headers.get("Range"):
                return Response(payload[:8], status=206, headers={"Content-Range": f"bytes 0-7/{len(payload)}"})
            response = Response(payload)
            response.headers["Accept-Ranges"] = "bytes"
            response.headers["Cache-Control"] = "public, immutable, max-age=30"
            response.headers["ETag"] = f'"v{version}"' if filename in all_arrived else 'W/"ambiguous"'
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

        viewers = [viewer(f"viewer-{index}") for index in range(viewer_count)]
        first, first_id = viewers[0]
        second, _ = viewers[1]

        def watch(session, slug="protected-distribution"):
            result = session.get(base + "/events/" + slug, headers=US, timeout=8)
            assert result.status_code == 200, result.text
            assert result.json()["status"] == "Live", result.json()
            return base + result.json()["address"].rsplit("/", 1)[0] + "/"

        paths = [(session, watch(session)) for session, _ in viewers]
        first_path, second_path = paths[0][1], paths[1][1]
        url = first_path + first_filename
        other_url = second_path + first_filename
        key = host.split("://", 1)[1], first_filename

        def fetch(session, address, headers=US):
            return session.get(address, headers=headers, timeout=8)

        def denied(result, status):
            assert result.status_code == status
            assert result.content == b""
            assert "no-store" in result.headers["Cache-Control"]

        started_at = monotonic()
        manifests = [fetch(session, path + "0.m3u8") for session, path in paths]
        for manifest in manifests:
            assert manifest.status_code == 200
            assert [line for line in manifest.text.splitlines() if line and not line.startswith("#")] == [
                first_filename, continuity_filename,
            ]

        cold_at = monotonic()
        with ThreadPoolExecutor(max_workers=viewer_count) as pool:
            cold = list(pool.map(lambda route: fetch(route[0], urljoin(route[1], first_filename)), paths))
        cold_elapsed = monotonic() - cold_at
        for served in cold:
            assert served.status_code == 200 and served.content == segment
            assert served.headers["Cache-Control"] == "private, no-store"
            assert served.headers["Accept-Ranges"] == "bytes"
        cold_origin_fetches = origin_reads[key]
        assert cold_origin_fetches == 1

        denied(requests.get(url, headers=US, timeout=8), 404)
        denied(fetch(second, other_url, US | {"X-CuePorch-Region": "CA"}), 403)
        assert origin_reads[key] == 1
        partial = fetch(second, other_url, US | {"Range": "bytes=0-7"})
        assert partial.status_code == 206 and partial.content == segment[:8]
        assert origin_reads[key] == 2

        continuity_at = monotonic()
        with ThreadPoolExecutor(max_workers=viewer_count) as pool:
            in_flight = pool.submit(fetch, first, first_path + continuity_filename)
            try:
                assert revocable_fill.wait(5)
                continuing = [pool.submit(fetch, session, path + continuity_filename) for session, path in paths[1:]]
                assert all_arrived[continuity_filename].wait(5)
                revoked = requests.delete(base + "/api/team/members/" + first_id, headers=TEAM | operator, json={}, timeout=8)
                assert revoked.status_code == 204, revoked.text
            finally:
                resume_origin.set()
            interrupted = in_flight.result()
            survivors = [task.result() for task in continuing]
        continuity_elapsed = monotonic() - continuity_at
        denied(interrupted, 404)
        denied(fetch(first, url), 404)
        for served in survivors:
            assert served.status_code == 200 and served.content == continuation
        continuation_fetches = origin_reads[(key[0], continuity_filename)]
        assert continuation_fetches == 2
        assert origin_reads[key] == 2

        media_bytes = sum(len(response.content) for response in cold + survivors)
        manifest_bytes = sum(len(response.content) for response in manifests)
        measured_bytes = media_bytes + manifest_bytes + len(partial.content)
        deadline = monotonic() + 5
        while True:
            report = requests.post(base + "/api/analytics/bandwidth-report", headers=TEAM | operator, timeout=8,
                                   json={"videos": [uid], "bandwidth_group": "video"})
            assert report.status_code == 200, report.text
            workspace_bytes = report.json()["totals"]["live_bytes"]
            if workspace_bytes == measured_bytes or monotonic() >= deadline:
                break
            sleep(.025)
        assert workspace_bytes == measured_bytes
        for metric, value in {
            "viewer_accounts": viewer_count,
            "cold_segment_clients": len(cold),
            "cold_segment_origin_fetches": cold_origin_fetches,
            "cold_segment_seconds": round(cold_elapsed, 3),
            "revocation_overlap_clients": viewer_count,
            "retained_viewers": len(survivors),
            "revoked_viewers": 1,
            "revoked_requests_denied": 2,
            "continuity_segment_origin_fetches": continuation_fetches,
            "revocation_phase_seconds": round(continuity_elapsed, 3),
            "media_bytes_to_viewers": media_bytes,
            "origin_media_bytes_including_range": (len(segment) * cold_origin_fetches + len(partial.content)
                                                   + len(continuation) * continuation_fetches),
            "manifest_bytes_to_viewers": manifest_bytes,
            "range_bytes_to_viewers": len(partial.content),
            "reported_live_bytes": workspace_bytes,
            "unexpected_errors": 0,
            "workload_elapsed_seconds": round(monotonic() - started_at, 3),
        }.items():
            record_property(metric, value)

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
