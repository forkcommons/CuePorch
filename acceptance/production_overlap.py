"""Loopback overlap of protected production paths using compact synthetic feeds."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from threading import Barrier, Lock
from time import monotonic, sleep
from urllib.parse import urljoin, urlsplit

from flask import Flask, Response, request
from playwright.sync_api import sync_playwright
import requests
from werkzeug.serving import make_server

from browser import chromium
from event_media import Gateway
from installed_rtmp_relay import marked_feed
from installed_speakers import MEDIA_FIXTURE, wait_color
from production_overlap_support import (
    RegistrationScenario,
    _create_public_low_latency_srt_event, _current_time, _open_live_view, _wait_colour,
)
from test_drive_import import QuietHandler, service_worker
from test_live_interpreter_input import interpreter_fixture


COLOURS = [
    ("#ff0000", [255, 0, 0]), ("#00ff00", [0, 255, 0]), ("#0000ff", [0, 0, 255]),
    ("#ffff00", [255, 255, 0]), ("#ff00ff", [255, 0, 255]), ("#00ffff", [0, 255, 255]),
    ("#ff8000", [255, 128, 0]),
]
PREFIX = "/static/streaming-playlists/hls/private/combined-caption/"
SMALL_CAMERA = MEDIA_FIXTURE.replace("640", "160").replace("360", "90").replace(
    "captureStream(25)", "captureStream(10)",
).replace("setInterval(paint, 40)", "setInterval(paint, 100)")


def create_event(base, auth, slug, kind):
    now = datetime.now(timezone.utc)
    response = requests.post(base + "/api/live-events", headers=auth, timeout=12, json={
        "title": slug, "slug": slug, "visibility": "public", "type": kind,
        "latency": "standard", "save_replay": False, "archive_replay": False,
        "schedule": {"timezone": "UTC", "repeat": "none",
                     "start": (now - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M"),
                     "end": (now + timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M")},
    })
    assert response.ok, response.text
    return response.json()


def suffix(event):
    return f"{event['id']}/{event['occurrences'][0]['id']}"


def caption_origin(root, speech, cleanup):
    output = root / "caption-sample"
    output.mkdir()
    subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-stream_loop", "-1", "-i", str(speech),
         "-t", "23", "-c:a", "aac", "-ar", "48000", "-f", "hls", "-hls_time", "2",
         "-hls_flags", "program_date_time", "-hls_playlist_type", "event",
         "-hls_segment_filename", str(output / "0-%05d.ts"), str(output / "0.m3u8")],
        check=True, timeout=15,
    )
    manifest = (output / "0.m3u8").read_text().splitlines()
    header = [line for line in manifest if line.startswith(
        ("#EXTM3U", "#EXT-X-VERSION:", "#EXT-X-TARGETDURATION:", "#EXT-X-MEDIA-SEQUENCE:"),
    )]
    rows = []
    pending = []
    for line in manifest:
        if line.startswith(("#EXTINF:", "#EXT-X-PROGRAM-DATE-TIME:")):
            pending.append(line)
        elif line.endswith(".ts"):
            rows.append((*pending, line))
            pending.clear()
    assert len(rows) >= 10
    origin = Flask("local-caption-media")
    published = {"segments": 0}

    @origin.before_request
    def authorize():
        if request.headers.get("Authorization") != "Bearer private-fixture-origin":
            return Response(status=403)

    @origin.get("/api/v1/videos/combined-caption")
    def metadata():
        return {"isLive": True, "privacy": {"id": 3}, "state": {"id": 1}, "streamingPlaylists": [
            {"type": 1, "playlistUrl": request.host_url.rstrip("/") + PREFIX + "master.m3u8"},
        ]}

    @origin.get(PREFIX + "<filename>")
    def media(filename):
        if filename == "master.m3u8":
            return "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=96000\n0.m3u8\n"
        if filename == "0.m3u8":
            return "\n".join([*header, *(line for row in rows[:published["segments"]] for line in row)]) + "\n"
        if filename in {row[-1] for row in rows[:published["segments"]]}:
            return Response((output / filename).read_bytes(), mimetype="video/mp2t")
        return Response(status=404)

    server = make_server("127.0.0.1", 0, origin, threaded=True, request_handler=QuietHandler)
    cleanup.enter_context(service_worker(server))
    return f"http://127.0.0.1:{server.server_port}", published


def open_speakers(browser, base, auth, webinar):
    staff = browser.new_page()
    token = auth["Authorization"].removeprefix("Bearer ")
    staff.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(token)})")
    staff.goto(f"{base}/operator/live-events/{suffix(webinar)}/studio")
    panel = staff.locator("#studioSpeakers")
    panel.get_by_text("Speakers", exact=True).click()
    approval = panel.get_by_label("Approve invited speakers before they connect")
    if approval.is_checked():
        with staff.expect_response(lambda result: result.request.method == "PUT"
                                   and result.url.endswith("/speakers")) as changed:
            approval.uncheck()
        assert changed.value.status == 204
    guests = []
    for index, (hex_colour, rgb) in enumerate(COLOURS):
        name = f"Guest {index + 1}"
        panel.get_by_label("Speaker name").fill(name)
        with staff.expect_response(lambda result: result.request.method == "POST"
                                   and result.url.endswith("/speakers")) as invitation:
            panel.get_by_role("button", name="Create invitation").click()
        assert invitation.value.status == 201
        guest = browser.new_page()
        guest.add_init_script(SMALL_CAMERA + f"({json.dumps(hex_colour)}, {440 + index * 35})")
        guest.goto(panel.get_by_label("Speaker invitation link").input_value())
        guest.get_by_role("button", name="Join with camera and mic").click()
        guest.get_by_label("My camera preview").wait_for(state="visible")
        guests.append((panel.get_by_label(f"Preview of {name}"), rgb))
    return guests


def eventual(check, timeout=30):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        value = check()
        if value:
            return value
        sleep(.15)
    raise AssertionError(f"Timed out waiting for {check.__name__}")


def test_combined_production(tmp_path, monkeypatch, record_property):
    speech = Path(os.environ["CUEPORCH_TEST_SPEECH"])
    with ExitStack() as cleanup:
        app, base, auth, certificate, db = cleanup.enter_context(
            interpreter_fixture(os.environ["CUEPORCH_TEST_MEDIAMTX"]),
        )
        origin, fragments = caption_origin(tmp_path, speech, cleanup)
        metadata = Gateway.metadata
        monkeypatch.setattr(Gateway, "metadata", lambda self, host, remote: (
            metadata(self, host, remote) if host == origin else
            {"isLive": True, "privacy": {"id": 3}, "state": {"id": 4}}
        ))
        # Only the separate loopback hosted-origin fixture uses a synthetic service credential.
        monkeypatch.setattr("event_peer.authorization", lambda host: "Bearer private-fixture-origin")
        request_impl = requests.Session.request

        def loopback_only(session, method, url, **kwargs):
            assert urlsplit(url).hostname in {"localhost", "127.0.0.1"}, "unexpected nonlocal fixture request"
            return request_impl(session, method, url, **kwargs)

        monkeypatch.setattr(requests.Session, "request", loopback_only)

        red, red_encoder = _create_public_low_latency_srt_event(
            base, auth, "Production red", "production-red", "combined-red",
        )
        blue, blue_encoder = _create_public_low_latency_srt_event(
            base, auth, "Production blue", "production-blue", "combined-blue",
        )
        webinar = create_event(base, auth, "contention-webinar", "webinar")
        captions = create_event(base, auth, "contention-captions", "live")
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("INSERT INTO live_occurrence VALUES(?,?,?,?,?)",
                        (captions["id"], captions["occurrences"][0]["id"], origin, "combined-caption", "ready"))

        registration = RegistrationScenario()
        registration.app, registration.auth, registration.base = app, auth, base
        registration._enable_registration(webinar["id"])
        registration.event_id = webinar["id"]
        registration_url = registration._watch_url(webinar["slug"], webinar["occurrences"][0]["id"])
        caption_route = f"{base}/api/live-events/{suffix(captions)}/captions"
        audience_captions = f"{base}/events/{captions['slug']}/{captions['occurrences'][0]['id']}/captions"
        reply = requests.put(caption_route, headers=auth, json={"enabled": True, "language": "en"}, timeout=10)
        assert reply.ok, reply.text

        def caption_rows():
            response = requests.get(audience_captions, timeout=10)
            assert response.ok, response.text
            return response.json()["cues"]

        def guest_count():
            result = requests.get(f"{base}/api/live-events/{suffix(webinar)}/speakers", headers=auth, timeout=10)
            assert result.ok, result.text
            return sum(row["connected"] for row in result.json()["speakers"])

        browser_args = ["--autoplay-policy=no-user-gesture-required", "--disable-background-timer-throttling",
                        "--disable-backgrounding-occluded-windows", "--disable-renderer-backgrounding"]
        with sync_playwright() as pw, chromium(pw, browser_args) as browser, ExitStack() as feeds:
            red_feed = feeds.enter_context(marked_feed(red_encoder["server"], red_encoder["passphrase"], "ffmpeg",
                                                       certificate, "red", "320x180", 12, 440))
            blue_feed = feeds.enter_context(marked_feed(blue_encoder["server"], blue_encoder["passphrase"], "ffmpeg",
                                                        certificate, "blue", "320x180", 12, 660))
            red_page, blue_page = browser.new_page(), browser.new_page()
            _open_live_view(red_page, base + red["watch"])
            _open_live_view(blue_page, base + blue["watch"])
            _wait_colour(red_page, 0)
            _wait_colour(blue_page, 2)
            blue_playlist = urljoin(base, blue_page.locator("#eventPlayer").get_attribute("data-address"))

            def blue_segments():
                result = requests.get(blue_playlist, timeout=5)
                assert result.status_code == 200, result.status_code
                lines = result.text.splitlines()
                variant = next((line for line in lines if not line.startswith("#") and line.endswith(".m3u8")), None)
                if variant:
                    variant_reply = requests.get(urljoin(blue_playlist, variant), timeout=5)
                    assert variant_reply.ok
                    lines = variant_reply.text.splitlines()
                return {line for line in lines if not line.startswith("#") and line.endswith(".ts")}

            assert eventual(blue_segments, timeout=10)
            guests = open_speakers(browser, base, auth, webinar)
            for preview, rgb in guests:
                wait_color(preview, rgb)
            assert eventual(lambda: guest_count() == 7)

            results, lock = [], Lock()
            # Four viewer clients start together. The interval models form-reading time and
            # keeps a real stream of HTML registrations active during both caption batches.
            cohort = Barrier(5, timeout=10)
            emails = [f"combined-{index:03d}@example.invalid" for index in range(100)]

            def registrant(index):
                if index < 4:
                    cohort.wait()
                sleep(.42)
                registration._register_one(emails[index], registration_url, results, lock)

            with ThreadPoolExecutor(max_workers=4) as clients:
                work = [clients.submit(registrant, index) for index in range(len(emails))]
                cohort.wait()
                active_at = monotonic()
                red_start, blue_start = _current_time(red_page), _current_time(blue_page)
                fragments["segments"] = 5
                try:
                    first_cues = eventual(caption_rows, timeout=24)
                except AssertionError as error:
                    detail = requests.get(caption_route, headers=auth, timeout=10)
                    raise AssertionError(f"First caption batch unavailable: {detail.text}") from error
                during_captions = len(results)
                assert 0 < during_captions < 100, during_captions
                assert red_feed.poll() is None and blue_feed.poll() is None
                assert guest_count() == 7
                assert eventual(lambda: _current_time(red_page) - red_start > 2
                                and _current_time(blue_page) - blue_start > 2, timeout=8)
                _wait_colour(red_page, 0)
                _wait_colour(blue_page, 2)
                overlap = monotonic() - active_at
                first_red_advance = _current_time(red_page) - red_start
                first_blue_advance = _current_time(blue_page) - blue_start

                red_feed.terminate()
                red_feed.wait(timeout=8)
                red_stopped_at = monotonic()
                registrations_at_stop = len(results)
                blue_after_stop = _current_time(blue_page)
                blue_segments_at_stop = blue_segments()
                fragments["segments"] = 10
                later_cues = eventual(lambda: len(caption_rows()) > len(first_cues), timeout=20)
                assert eventual(lambda: len(results) > registrations_at_stop, timeout=8)
                continued_registration = len(results) - registrations_at_stop
                assert eventual(lambda: _current_time(blue_page) - blue_after_stop > 4, timeout=12)
                continued_blue_advance = _current_time(blue_page) - blue_after_stop
                new_blue_segments = eventual(lambda: blue_segments() - blue_segments_at_stop, timeout=12)
                _wait_colour(blue_page, 2)
                assert blue_feed.poll() is None
                assert guest_count() == 7
                for preview, rgb in guests:
                    wait_color(preview, rgb)
                after_stop = monotonic() - red_stopped_at
                for task in work:
                    task.result(timeout=40)

            assert len(results) == 100 and all(item[0] for item in results), results
            registration._assert_export_contains_each_once(emails)
            registration._assert_anonymous_denied()
            registration._assert_second_event_empty()
            assert not requests.get(f"{base}/events/{blue['slug']}/{blue['occurrences'][0]['id']}/captions",
                                    timeout=10).json()["cues"]
            published = caption_rows()
            assert later_cues and all(row["text"].strip() and row["ends"] > row["starts"] for row in published)
            assert len(published) > len(first_cues)
            for metric, value in {
                "configured_srt_programs": 2,
                "webrtc_guests_decoded_before_and_after_stop": len(guests),
                "registration_http_clients": 4,
                "registered_distinct": len(results),
                "completed_registrations_when_first_cues_seen": during_captions,
                "more_registrations_after_red_stopped": continued_registration,
                "combined_sample_seconds": round(overlap, 3),
                "red_media_advance_seconds": round(first_red_advance, 3),
                "blue_media_advance_seconds": round(first_blue_advance, 3),
                "first_cue_count": len(first_cues),
                "final_cue_count": len(published),
                "after_red_stopped_sample_seconds": round(after_stop, 3),
                "blue_media_after_red_stopped_seconds": round(continued_blue_advance, 3),
                "new_blue_segments_after_red_stopped": len(new_blue_segments),
                "other_event_registered_email_matches": 0,
                "other_program_caption_cues": 0,
            }.items():
                record_property(metric, value)
