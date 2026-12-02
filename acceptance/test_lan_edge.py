"""Exercise a site edge and the central CuePorch rights checks over HTTP."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from datetime import datetime, timedelta, timezone
import os
import secrets
import sqlite3
from statistics import quantiles
import subprocess
from threading import Barrier, Lock
from time import perf_counter, sleep
from urllib.parse import urlsplit

from flask import Flask, Response, request
import requests
from werkzeug.serving import make_server

from institution import create_app
from lan_edge import GROUP_HEADER, PREFIX, SCOPE_HEADER, TOKEN_HEADER, create_app as create_edge
from test_drive_import import QuietHandler, service_worker


ORIGIN_PATH = "/static/streaming-playlists/hls/private/feed/"
SEGMENT = "0-00000.ts"


def generate_capacity_media(directory):
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=640x360:rate=24", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
                    "-t", "16", "-c:v", "libx264", "-preset", "ultrafast", "-threads", "2", "-g", "48",
                    "-sc_threshold", "0", "-c:a", "aac", "-f", "hls", "-hls_time", "2", "-hls_list_size", "0",
                    "-start_number", "1", "-hls_segment_filename", "0-%05d.ts", "capacity.m3u8"],
                   cwd=directory, check=True, timeout=30)
    return {file.name: file.read_bytes() for file in sorted(directory.glob("*.ts"))}


def measure_edge_delivery(edge, tickets, media, station_available):
    viewers = 32
    with ExitStack() as resources:
        clients = [resources.enter_context(requests.Session()) for _ in range(viewers)]
        for client in clients:
            client.trust_env = False
        pool = resources.enter_context(ThreadPoolExecutor(max_workers=viewers))
        gate = Barrier(viewers, timeout=15)
        request_ms = []

        def fetch(index, name):
            session = clients[index]
            ticket = tickets[index % len(tickets)]
            gate.wait()
            start = perf_counter()
            response = session.get(edge + ticket.rsplit("/", 1)[0] + "/" + name, timeout=15)
            return response, (perf_counter() - start) * 1000

        def batch(name, status):
            for response, elapsed in pool.map(lambda index: fetch(index, name), range(viewers)):
                assert response.status_code == status
                if status == 200:
                    assert response.content == media[name]
                    request_ms.append(elapsed)
                else:
                    assert media[name] not in response.content

        outage_at = list(media)[3]
        started = perf_counter()
        for name in media:
            batch(name, 200)
            if name == outage_at:
                station_available(False)
                batch(name, 502)
                station_available(True)
                batch(name, 200)
        elapsed = perf_counter() - started

    percentiles = quantiles(request_ms, n=100, method="inclusive")
    return {
        "concurrent_http_clients": viewers,
        "segments": len(media),
        "media_seconds": len(media) * 2,
        "successful_segment_responses": len(request_ms),
        "blocked_responses_during_authority_outage": viewers,
        "wall_seconds_including_outage": round(elapsed, 3),
        "p50_segment_request_ms": round(percentiles[49], 2),
        "p95_segment_request_ms": round(percentiles[94], 2),
        "p99_segment_request_ms": round(percentiles[98], 2),
        "load_viewer_media_bytes": viewers * (sum(map(len, media.values())) + len(media[outage_at])),
    }


def launch_edge(cleanup, origin, token, command):
    import os
    import socket
    import subprocess
    import time

    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        port = s.getsockname()[1]

    process = subprocess.Popen(
        command + ['--port', str(port)],
        env=os.environ | {
            'CUEPORCH_LAN_EDGE_ORIGIN': origin,
            'CUEPORCH_LAN_EDGE_TOKEN': token,
        },
    )

    def stop():
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    cleanup.callback(stop)

    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError('LAN edge exited before becoming ready')
        try:
            with socket.create_connection(('127.0.0.1', port), timeout=0.25):
                return f'http://127.0.0.1:{port}'
        except OSError:
            time.sleep(0.05)

    raise TimeoutError('LAN edge did not start listening')


def test_lan_edge_reuses_one_authorized_body_for_two_playing_clients(tmp_path, monkeypatch, record_property):
    fixture = tmp_path / SEGMENT
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=80x64:rate=12", "-t", "1", "-c:v", "mpeg2video", "-f", "mpegts", str(fixture)],
                   check=True, timeout=15)
    payload = fixture.read_bytes()
    load = {}
    if os.environ.get("CUEPORCH_TEST_LAN_EDGE_CAPACITY") == "1":
        directory = tmp_path / "capacity-media"
        directory.mkdir()
        load = generate_capacity_media(directory)
        assert len(load) == 8
    token, operator = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    monkeypatch.setenv("CUEPORCH_LAN_EDGE_TOKEN", token)
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args: lambda: None)
    monkeypatch.setattr("event_peer.authorization", lambda origin: "Bearer trusted-host")
    (tmp_path / "manifest.json").write_text('{"institution":"Station","schema":1,"works":[]}', encoding="utf8")
    database = tmp_path / "workspace.sqlite"
    station = create_app(tmp_path, database, operator, "Station")
    peer = Flask("edge-acceptance-peer")
    reads, wan_bodies, load_wan_bodies = [], [], []
    counters = Lock()
    available = True

    @peer.get("/api/v1/videos/feed")
    def metadata():
        return {"isLive": True, "privacy": {"id": 3}, "state": {"id": 1}, "viewers": 2,
                "streamingPlaylists": [{"type": 1, "playlistUrl": request.host_url.rstrip("/") + ORIGIN_PATH + "0.m3u8"}]}

    @peer.get(ORIGIN_PATH + "<filename>")
    def peer_media(filename):
        assert request.headers["Authorization"] == "Bearer trusted-host"
        if filename == "0.m3u8":
            body = f"#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:1,\n{SEGMENT}\n"
            return body + "".join(f"#EXTINF:2,\n{name}\n" for name in load)
        if filename in load:
            return Response(load[filename], headers={"Cache-Control": "public, immutable, max-age=30",
                                                     "ETag": '"' + filename + '"'})
        assert filename == SEGMENT
        with counters:
            reads.append(request.headers.get("Range"))
        if request.headers.get("Range"):
            return Response(payload[:8], status=206, headers={"Content-Range": f"bytes 0-7/{len(payload)}"})
        return Response(payload, headers={"Cache-Control": "public, immutable, max-age=30", "ETag": '"first"',
                                          "Accept-Ranges": "bytes"})

    def station_available(value):
        nonlocal available
        available = value

    @station.before_request
    def simulate_wan_outage():
        if not available and request.endpoint == "lan_event_media":
            return Response(status=503)

    @station.after_request
    def count_wan_body(response):
        if (request.endpoint == "lan_event_media" and request.method == "GET"
                and request.view_args["filename"] == SEGMENT and response.status_code in (200, 206)):
            with counters:
                wan_bodies.append(response.content_length)
        if (request.endpoint == "lan_event_media" and request.method == "GET"
                and request.view_args["filename"] in load and response.status_code == 200):
            with counters:
                load_wan_bodies.append(response.content_length)
        return response

    with ExitStack() as cleanup:
        for name, hook in station.extensions.items():
            if name.startswith("stop_") and callable(hook):
                cleanup.callback(hook)

        def serve(app, address="127.0.0.1"):
            listener = make_server(address, 0, app, threaded=True, request_handler=QuietHandler)
            cleanup.enter_context(service_worker(listener))
            return f"http://{address}:{listener.server_port}"

        peer_url, base = serve(peer), serve(station)
        bind = os.getenv("CUEPORCH_TEST_LAN_EDGE_BIND", "127.0.0.1")
        if bind == '127.0.0.1':
            import sys
            from pathlib import Path

            service = os.environ.get('CUEPORCH_TEST_LAN_EDGE_SERVICE')
            if service:
                command = [service]
            else:
                command = [
                    sys.executable,
                    str(Path(__file__).resolve().parents[1] / 'desktop_service.py'),
                ]
            command.append('--lan-edge')
            edge = launch_edge(cleanup, base, token, command)
        else:
            edge = serve(create_edge(base, token), bind)
        one = cleanup.enter_context(requests.Session())
        two = cleanup.enter_context(requests.Session())
        one.trust_env = two.trust_env = False
        auth = {"Authorization": f"Bearer {operator}"}
        now = datetime.now(timezone.utc)
        created = one.post(base + "/api/live-events", headers=auth, timeout=8, json={
            "title": "Public station edge", "slug": "station-edge", "visibility": "public", "type": "live",
            "latency": "standard", "save_replay": False,
            "schedule": {"timezone": "UTC", "repeat": "none",
                         "start": (now - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M"),
                         "end": (now + timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M")},
        })
        assert created.status_code == 201, created.text
        event = created.json()
        uid, opens = event["id"], event["occurrences"][0]["id"]
        with closing(sqlite3.connect(database)) as con, con:
            con.execute("INSERT INTO live_occurrence VALUES(?,?,?,?,?)", (uid, opens, peer_url, "feed", "ready"))

        def address(session):
            watch = session.get(base + "/events/station-edge", headers={"Accept": "application/json"}, timeout=8)
            assert watch.status_code == 200 and watch.json()["status"] == "Live", watch.text
            path = urlsplit(watch.json()["address"]).path
            assert path.startswith(PREFIX + "/")
            manifest = session.get(base + path, timeout=8)
            assert manifest.ok and SEGMENT in manifest.text
            return path.rsplit("/", 1)[0] + "/" + SEGMENT

        first = address(one)
        sleep(1.05)
        second = address(two)
        assert first != second
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = (pool.submit(one.get, edge + first, timeout=8), pool.submit(two.get, edge + second, timeout=8))
            for index, job in enumerate(jobs):
                answer = job.result()
                assert answer.status_code == 200 and answer.content == payload
                assert {"private", "no-store"} == {part.strip() for part in answer.headers["Cache-Control"].split(",")}
                assert not ({GROUP_HEADER, SCOPE_HEADER, TOKEN_HEADER} & answer.headers.keys())
                destination = tmp_path / f"viewer-{index}.ts"
                destination.write_bytes(answer.content)
                subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(destination),
                                "-map", "0:v:0", "-f", "null", "-"], check=True, timeout=15)
        assert reads == [None] and wan_bodies == [len(payload)]
        record_property("viewer_media_bytes", 2 * len(payload))
        record_property("central_media_bytes", sum(wan_bodies))
        record_property("site_bound_to_lan", bind != "127.0.0.1")

        partial = two.get(edge + second, headers={"Range": "bytes=0-7"}, timeout=8)
        assert partial.status_code == 206 and partial.content == payload[:8]
        assert reads == [None, "bytes=0-7"] and wan_bodies[-1] == 8
        assert one.get(edge + first, timeout=8).content == payload and wan_bodies == [len(payload), 8]
        if load:
            measurements = measure_edge_delivery(edge, (first, second), load, station_available)
            assert sorted(load_wan_bodies) == sorted(map(len, load.values()))
            for name, value in measurements.items():
                record_property(name, value)
            record_property("load_central_media_bytes", sum(load_wan_bodies))
        available = False
        denied = one.get(edge + first, timeout=8)
        assert denied.status_code >= 500 and payload not in denied.content
        available = True
        with closing(sqlite3.connect(database)) as con, con:
            con.execute("UPDATE live_occurrence SET delivery='withdrawn' WHERE event=? AND opens=?", (uid, opens))
        denied = two.get(edge + second, timeout=8)
        assert denied.status_code == 404 and payload not in denied.content
        assert reads == [None, "bytes=0-7"]

        # A currently authorized private viewer can use the ordinary gateway.
        # Rewriting its playback path does not opt the private event into LAN reuse.
        with closing(sqlite3.connect(database)) as con, con:
            con.execute("UPDATE live_event SET settings=json_set(settings,'$.visibility','private') WHERE id=?", (uid,))
            con.execute("UPDATE live_occurrence SET delivery='ready' WHERE event=? AND opens=?", (uid, opens))
        team = {"X-CuePorch-Team": "1"}
        invited = one.post(base + "/api/team/invitations", headers=team | auth, timeout=8,
                           json={"email": "lan-viewer@example.test", "role": "viewer"})
        assert invited.status_code == 201, invited.text
        joined = one.post(base + "/api/team/join", headers=team, timeout=8, json={
            "invitation": invited.json()["path"].split("#", 1)[1], "name": "LAN viewer",
            "password": "Private rehearsal passphrase",
        })
        assert joined.status_code == 201, joined.text
        watch = one.get(base + "/events/station-edge", headers={"Accept": "application/json"}, timeout=8)
        assert watch.ok and watch.json()["status"] == "Live", watch.text
        ordinary = urlsplit(watch.json()["address"]).path.rsplit("/", 1)[0] + "/" + SEGMENT
        assert ordinary.startswith("/event-media/")
        assert one.get(base + ordinary, timeout=8).content == payload
        cookie = "; ".join(f"{name}={value}" for name, value in one.cookies.items())
        private_edge = one.get(edge + ordinary.replace("/event-media/", PREFIX + "/", 1),
                               headers={"Cookie": cookie}, timeout=8)
        assert private_edge.status_code == 404 and payload not in private_edge.content
        assert wan_bodies == [len(payload), 8]
