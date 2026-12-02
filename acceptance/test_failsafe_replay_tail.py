"""Verify the accepted Fail-safe tail survives a shorter host recording."""

from array import array
from contextlib import ExitStack, nullcontext
from hashlib import sha256
import re
import secrets
from threading import Event
from time import monotonic
from types import SimpleNamespace
from urllib.parse import urljoin
from uuid import uuid4
from xml.etree import ElementTree

import requests
from werkzeug.serving import make_server

from event_dash_format import NS
from event_replay_spool import available
from hdr_fixture import ffmpeg
from installed_dash_relay import create_event
from institution import create_app
from media_tools import LOCAL_FFMPEG, run_media
from test_drive_import import QuietHandler, service_worker


def wait_for(read, timeout=12):
    end = monotonic() + timeout
    while monotonic() < end:
        if value := read():
            return value
        Event().wait(.05)
    raise AssertionError("The Fail-safe event did not reach the expected state.")


def assert_tail(source, *options):
    frame = ffmpeg(*options, "-i", source, "-ss", "21", "-map", "0:v:0",
                   "-vf", "scale=1:1,format=rgb24", "-frames:v", "1", "-f", "rawvideo", "-").stdout
    assert len(frame) == 3 and frame[0] > 180 and frame[2] < 70, frame
    pcm = ffmpeg(*options, "-i", source, "-ss", "21", "-map", "0:a:0", "-t", "0.25",
                 "-ac", "1", "-ar", "48000", "-f", "s16le", "-").stdout
    samples = array("h", pcm)
    crossings = sum(a <= 0 < b for a, b in zip(samples, samples[1:]))
    assert len(samples) == 12000 and 160 <= crossings <= 170, (len(samples), crossings)


def decode_media(source, *options, audio_source=None):
    frames = ffmpeg(*options, "-i", source, "-map", "0:v:0", "-pix_fmt", "yuv420p",
                    "-f", "rawvideo", "-").stdout
    samples = ffmpeg(*options, "-i", audio_source or source, "-map", "0:a:0", "-ac", "1",
                     "-ar", "48000", "-f", "s16le", "-").stdout
    return frames, samples


def match_retained_audio(reference, retained):
    # The MP4 edit list can expose one AAC priming frame and round the
    # final edit by one sample. All common audible samples must match.
    offset = retained[:8192 + 2048].find(reference[:8192])
    assert 0 <= offset <= 2048 and offset % 2 == 0
    aligned = retained[offset:]
    assert abs(len(reference) - len(aligned)) <= 2
    size = min(len(reference), len(aligned))
    assert sha256(aligned[:size]).digest() == sha256(reference[:size]).digest()
    return offset // 2, (len(reference) - len(aligned)) // 2


def test_failsafe_replay_uses_full_finalized_contribution(tmp_path, monkeypatch, record_property):
    source = tmp_path / "encoder"
    source.mkdir()
    mpd = source / "feed.mpd"
    encoded = run_media([*LOCAL_FFMPEG, "-v", "error", "-f", "lavfi", "-i", "color=c=blue:s=320x180:r=4",
           "-f", "lavfi", "-i", "aevalsrc=sin(2*PI*if(lt(t\\,20)\\,440\\,660)*t):s=48000",
           "-vf", "drawbox=color=red:t=fill:enable='gte(t,20)'", "-t", "22", "-c:v", "libx264",
           "-threads", "2", "-g", "8", "-sc_threshold", "0", "-c:a", "aac", "-f", "dash", "-seg_duration", "2",
           "-adaptation_sets", "id=0,streams=v id=1,streams=a", mpd.name], cwd=source, timeout=20)
    assert encoded.returncode == 0, encoded.stderr
    final = mpd.read_bytes()
    live = ElementTree.fromstring(final)
    live.set("type", "dynamic")
    for timeline in live.findall(".//mpd:SegmentTimeline", NS):
        left = 2
        for segment in list(timeline):
            if not left:
                timeline.remove(segment)
                continue
            count = min(left, int(segment.get("r", "0")) + 1)
            segment.set("r", str(count - 1))
            left -= count
    remote = str(uuid4())
    host_replay = False
    host_publications = []

    def peer_call(method, path, **kwargs):
        if path == "/api/v1/users/me/videos":
            result = {"data": [], "total": 0}
        elif path == "/api/v1/config":
            result = {"live": {"dvr": {"maxWindow": 120}}}
        elif path == "/api/v1/videos/live":
            result = {"video": {"uuid": remote}}
        elif path.startswith("/api/v1/videos/live/"):
            result = {"rtmpUrl": "rtmp://127.0.0.1:1/live", "streamKey": "fixture-input"}
        elif method == "PUT":
            host_publications.append(kwargs["json"]["privacy"])
            result = {}
        else:
            result = {"isLive": not host_replay, "privacy": {"id": 3},
                      "state": {"id": 1 if host_replay else 4}, "duration": 20}
        return SimpleNamespace(json=lambda: result)

    peer = SimpleNamespace(origin="http://127.0.0.1:1", user={"videoChannels": [{"id": 1}]}, call=peer_call)
    monkeypatch.setattr("event_peer.connected_host", lambda expected=None: nullcontext(peer))
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    now = [0]
    from event_dash_buffer import Buffer, TARGET_DELAY
    buffers = []
    init = Buffer.__init__

    def controlled_clock(self, path, identity, window):
        init(self, path, identity, window, lambda: now[0])
        buffers.append(self)

    monkeypatch.setattr(Buffer, "__init__", controlled_clock)
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text('{"institution":"station","schema":1,"works":[]}', encoding="utf8")
    operator = secrets.token_urlsafe(32)
    with ExitStack() as stack:
        app = create_app(root, tmp_path / "station.sqlite", operator, "station")
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                stack.callback(stop)
        server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        stack.enter_context(service_worker(server))
        base = f"http://127.0.0.1:{server.server_port}"
        client = stack.enter_context(requests.Session())
        auth, operation, watch, password = create_event(base, operator, client, "Fail-safe final frames", replay=True)
        prepared = client.post(operation + "/dash", headers=auth, timeout=8)
        assert prepared.ok, prepared.text
        contribution = prepared.json()
        manifest = contribution["manifest"]
        encoder = {"Authorization": "Bearer " + contribution["token"]}
        first, rest = [], []
        for file in sorted(source.glob("*.m4s")):
            (first if file.name.startswith("init") or int(file.stem.rsplit("-", 1)[1]) < 3 else rest).append(file)

        def upload(items):
            for file in items:
                assert client.put(urljoin(manifest, file.name), headers=encoder, data=file.read_bytes(), timeout=5).status_code == 204

        upload(first)
        assert client.put(manifest, headers=encoder, data=ElementTree.tostring(live), timeout=5).status_code == 204
        now[0] += TARGET_DELAY + .5
        assert buffers[0].live(), (buffers[0].tracks, buffers[0].objects, buffers[0].media_time())
        unlocked = client.post(watch, data={"password": password}, timeout=5)
        viewer_access = re.search(r'data-audience-access="([^"]+)"', unlocked.text)[1]
        viewer = {"X-CuePorch-Event-Access": viewer_access, "Accept": "application/json"}
        status = client.get(watch + "&status=1", headers=viewer, timeout=5).json()
        assert status["status"] == "Live"
        old_hls = urljoin(base, status["address"])
        assert client.get(old_hls, timeout=5).ok
        # The encoder has not delivered the rest yet. The released prefix is
        # already available, and the host is allowed to finish independently.
        opens = int(operation.rsplit("/", 1)[1])
        uid = operation.rsplit("/", 2)[-2]
        host_replay = True
        upload(rest)
        assert client.put(manifest, headers=encoder, data=final, timeout=5).status_code == 204
        assert client.put(manifest, headers=encoder, data=final, timeout=5).status_code == 204
        now[0] += 30
        archive = wait_for(lambda: available(tmp_path / "interpreted-replays", uid, opens, remote))

        def released():
            state = client.get(watch + "&status=1", headers=viewer, timeout=5).json()
            return state if state["status"] == "Replay" else None

        replay = released() or wait_for(released)
        assert abs(archive.duration - 22) < .2
        url = urljoin(base, replay["address"])
        assert client.get(old_hls, timeout=5).status_code == 404
        assert client.get(watch + "&status=1", headers={"Accept": "application/json"}, timeout=5).status_code == 404
        http_decoder = ("-protocol_whitelist", "http,tcp,crypto")
        assert_tail(url, *http_decoder)
        # Decode the original AAC fragments directly so the reference includes
        # the final short fragment even when the DASH demuxer ends early.
        encoder_audio = tmp_path / "encoder-audio.mp4"
        audio_parts = [source / "init-stream1.m4s", *sorted(source.glob("chunk-stream1-*.m4s"))]
        encoder_audio.write_bytes(b"".join(part.read_bytes() for part in audio_parts))
        frames, samples = decode_media(mpd, audio_source=encoder_audio)
        assert len(frames) == 22 * 4 * 320 * 180 * 3 // 2
        assert 21.9 < len(samples) / (48000 * 2) <= 22.1
        replay_frames, replay_samples = decode_media(url, *http_decoder)
        video_hash = sha256(frames).hexdigest()
        audio_hash = sha256(samples).hexdigest()
        assert sha256(replay_frames).hexdigest() == video_hash
        assert sha256(replay_samples).hexdigest() == audio_hash
        health = client.get(operation + "/health", headers=auth, timeout=8).json()
        assert abs(health["duration"] - 22) < .2

        recording_route = operation + "/library-recording"
        client.post(recording_route, headers=auth, timeout=8).raise_for_status()

        def retained():
            state = client.get(recording_route, headers=auth, timeout=5).json()
            assert state["state"] != "failed", state
            return state["work"] if state["state"] == "ready" else None

        work = wait_for(retained)
        item = client.get(base + "/api/library/work/" + work, headers=auth, timeout=5).json()
        assert item["source_privacy"] == "private" and item["watch"] is None
        assert client.get(base + "/watch/work/" + work, timeout=5).status_code == 404
        [asset] = item["files"]
        retained_media = root / "objects" / asset["sha256"]
        assert_tail(str(retained_media))
        retained_frames, retained_samples = decode_media(retained_media)
        assert sha256(retained_frames).hexdigest() == video_hash
        priming, tail_rounding = match_retained_audio(samples, retained_samples)
        record_property("video_decoded_bytes", len(frames))
        record_property("video_decoded_sha256", video_hash)
        record_property("audio_decoded_bytes", len(samples))
        record_property("audio_decoded_sha256", audio_hash)
        record_property("retained_aac_priming_samples", priming)
        record_property("retained_aac_rounded_tail_samples", tail_rounding)
        assert host_publications == [3]
        client.delete(operation + "/delivery", headers=auth, timeout=8).raise_for_status()
        assert client.get(url, timeout=5).status_code == 404
