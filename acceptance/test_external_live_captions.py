"""Send timed WebVTT over HTTP and play it as an admitted event viewer."""

from contextlib import nullcontext, suppress
from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
import logging
from pathlib import Path
import secrets
import subprocess
import tempfile
import threading
import time
from unittest.mock import Mock

from playwright.sync_api import expect, sync_playwright
import pytest
import requests
from werkzeug.serving import make_server

from browser import chromium
import event_captions
from event_media import Gateway
from institution import create_app
from installed_events import play_event
from subtitles import formatted
from test_drive_import import QuietHandler, service_worker
from test_event_caption_vocabulary import station


def test_external_caption_contributor(station, monkeypatch, tmp_path, record_property):
    app, token, jobs = station
    auth = {"Authorization": "Bearer " + token}
    server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
    base = f"http://127.0.0.1:{server.server_port}"
    slug = "town-hall-captioned"
    watch = f"{base}/events/{slug}"
    title = "Town hall captioned"
    now = datetime.now(timezone.utc)
    password = "synthetic-audience-pass"
    peer = "https://peer.example"
    remote = "fixture-live-caption"
    manifest = tmp_path / "0.m3u8"
    subprocess.run([
        "ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=10",
        "-t", "9", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-g", "10", "-sc_threshold", "0",
        "-threads", "1", "-an", "-f", "hls", "-hls_time", "1", "-hls_flags", "program_date_time",
        "-hls_playlist_type", "vod", "-hls_segment_filename", str(tmp_path / "0-%d.ts"), str(manifest),
    ], check=True, timeout=20)
    date = next(line.split(":", 1)[1] for line in manifest.read_text().splitlines()
                if line.startswith("#EXT-X-PROGRAM-DATE-TIME:"))
    first = datetime.fromisoformat(date)
    metadata = {"isLive": True, "privacy": {"id": 3}, "state": {"id": 1}, "streamingPlaylists": [
        {"type": 1, "playlistUrl": f"{peer}/static/streaming-playlists/hls/private/{remote}/0.m3u8"},
    ]}

    def media_read(origin, path, byte_range=None, stream=False):
        assert origin == peer
        data = (tmp_path / path.rsplit("/", 1)[-1]).read_bytes()
        reply = requests.Response()
        reply.status_code = 200
        reply.headers["Content-Length"] = str(len(data))
        reply.raw = BytesIO(data)
        reply._content = data
        return reply

    monkeypatch.setattr(Gateway, "metadata", lambda *args: metadata)
    monkeypatch.setattr(Gateway, "read", staticmethod(media_read))
    with service_worker(server), requests.Session() as sender, sync_playwright() as pw, chromium(
        pw, args=["--autoplay-policy=no-user-gesture-required"],
    ) as browser:
        created = requests.post(base + "/api/live-events", headers=auth, timeout=10, json={
            "slug": slug, "title": title, "visibility": "password", "view_password": password,
            "type": "live", "latency": "standard", "save_replay": False,
            "schedule": {"timezone": "UTC", "repeat": "days", "count": 2,
                         "start": (now - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M"),
                         "end": (now + timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M")},
        })
        assert created.status_code == 201, created.text
        event = created.json()
        uid = event["id"]
        opens, later = (slot["id"] for slot in event["occurrences"])
        path = f"{base}/api/live-events/{uid}/{opens}"
        later_path = f"{base}/api/live-events/{uid}/{later}"
        captions = f"{watch}/{opens}/captions"
        operator_url = path + "/caption-contributor"
        approval = f"{base}/api/actions/live-captions-{uid}-{opens}"
        with jobs["live"].tx() as con:
            con.execute("INSERT INTO live_occurrence VALUES(?,?,?,?,'ready')", (uid, opens, peer, remote))

        requests.put(base + "/api/policy/caption", json={"required": True}, headers=auth, timeout=10).raise_for_status()
        assert requests.post(operator_url, json={"language": "en"}, timeout=10).status_code == 403
        crossed = requests.post(operator_url, json={"language": "en"},
                                headers=auth | {"Origin": "https://other.example"}, timeout=10)
        assert crossed.status_code == 403
        operator = browser.new_page()
        operator.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(token)})")
        operator.goto(base + "/operator/live-events")
        operator.get_by_role("button", name=f"Open production for {title}", exact=False).first.click()
        operator.get_by_text("Live captions", exact=True).click()
        expect(operator.get_by_text("No active caption key.")).to_be_visible()
        operator.get_by_label("External caption language code").fill("en")
        issue = operator.get_by_role("button", name="Issue or rotate caption key")
        issue.click()
        expect(operator.get_by_text("A key is active for this occurrence.")).to_be_visible()
        input_url = operator.get_by_label("Caption input URL").input_value()
        key_field = operator.get_by_label("Caption contribution key")
        first_key = key_field.input_value()
        assert first_key and input_url == path + "/caption-input"
        state = requests.get(operator_url, headers=auth, timeout=10)
        assert "no-store" in state.headers["Cache-Control"] and first_key not in state.text
        assert requests.get(operator_url, headers={"Authorization": "Bearer " + first_key}, timeout=10).status_code == 403
        assert requests.put(path + "/captions", headers=auth, timeout=10,
                            json={"enabled": True, "language": "en"}).status_code == 409
        offset = round(first.timestamp() * 1000) - opens * 1000

        def cue(start, end, content):
            return (f"WEBVTT\n\n{formatted(offset + start)} --> {formatted(offset + end)}\n{content}\n").encode()

        def submit(key, content, url=input_url, mime="text/vtt"):
            return sender.post(url, data=content, headers={
                "Authorization": "Bearer " + key, "Content-Type": mime,
            }, timeout=10)

        first_cue = cue(1200, 4800, "The town hall is now in session.")
        assert submit(first_key, first_cue, later_path + "/caption-input").status_code == 404
        assert submit(token, first_cue).status_code == 404
        assert submit(first_key, first_cue, mime="text/plain").status_code == 415
        assert submit(first_key, b"wrong").status_code == 422
        assert submit(first_key, b"x" * 65537).status_code == 413
        assert submit(first_key, first_cue).json() == {"accepted": 1, "approval": "waiting"}
        assert submit(first_key, first_cue).json() == {"accepted": 0, "approval": "waiting"}
        assert submit(first_key, cue(1200, 4500, "Conflicting revision")).status_code == 409
        assert submit(first_key, cue(0, 1000, "Out of order")).status_code == 409
        assert requests.get(captions, timeout=10).status_code == 404
        assert requests.get(captions, headers={"Authorization": "Bearer " + first_key}, timeout=10).status_code == 404

        viewer = browser.new_page()
        viewer.add_init_script("""(() => {
            let factory;
            Object.defineProperty(window, 'Hls', {configurable: true, get: () => factory, set: Hls => {
                factory = new Proxy(Hls, {construct(target, args, constructor) {
                    window.fixturePlayer = Reflect.construct(target, args, constructor);
                    return window.fixturePlayer;
                }});
            }});
        })()""")
        viewer.goto(watch)
        viewer.get_by_label("Event password").fill(password)
        viewer.get_by_role("button", name="Unlock").click()
        viewer_header = {"X-CuePorch-Event-Access": viewer.locator("[data-audience-access]").get_attribute("data-audience-access")}
        held = requests.get(captions, headers=viewer_header, timeout=10)
        assert held.json() == {"enabled": True, "language": "en", "source": "external", "cues": []}
        assert "no-store" in held.headers["Cache-Control"]
        requests.post(approval + "/decision", headers=auth, json={"decision": "approve"}, timeout=10).raise_for_status()
        released = requests.get(captions, headers=viewer_header, timeout=10).json()["cues"]
        starts = opens * 1000 + offset + 1200
        assert released == [{"starts": starts, "ends": starts + 3600, "text": "The town hall is now in session."}]
        assert requests.get(captions, timeout=10).status_code == 404
        _, width, _ = play_event(viewer, watch, "Live", navigate=False)
        assert width == 320
        viewer.get_by_role("button", name="Show live captions").click()
        viewer.get_by_text("Live transcript", exact=True).click()
        video = viewer.locator("#eventPlayer video")
        video.evaluate("video => video.pause()")
        viewer.get_by_role("button", name="The town hall is now in session.").click()
        viewer.wait_for_function("!document.querySelector('#eventPlayer video').seeking")
        media_state = video.evaluate("""video => ({
            date: window.fixturePlayer?.playingDate?.getTime(),
            current: video.currentTime,
            cues: Array.from(video.textTracks).flatMap(track => Array.from(track.cues || [], cue => ({
                start: cue.startTime, end: cue.endTime, text: cue.text, active: Array.from(track.activeCues || []).includes(cue),
            }))),
        })""")
        assert abs(media_state["date"] - starts) < 200, media_state
        assert any(row["active"] and row["text"] == released[0]["text"] and abs(row["end"] - row["start"] - 3.6) < .05
                   for row in media_state["cues"]), media_state

        issue.click()
        expect(key_field).not_to_have_value(first_key)
        second_key = key_field.input_value()
        assert second_key
        second_cue = cue(5000, 7200, "Public comment starts next.")
        assert submit(first_key, second_cue).status_code == 404
        assert submit(second_key, second_cue).json() == {"accepted": 1, "approval": "eligible"}
        recent = requests.get(captions, headers=viewer_header, params={"since": starts}, timeout=10).json()["cues"]
        assert [row["text"] for row in recent] == ["Public comment starts next."]
        operator.get_by_role("button", name="Revoke caption key").click()
        expect(operator.get_by_text("No active caption key.")).to_be_visible()
        expect(key_field).to_be_hidden()
        assert submit(second_key, second_cue).status_code == 404
        assert len(requests.get(captions, headers=viewer_header, timeout=10).json()["cues"]) == 2

        # An operator can provision the next date ahead of time. That grant cannot write before its slot.
        future = requests.post(later_path + "/caption-contributor", headers=auth, json={"language": "en"}, timeout=10)
        assert future.status_code == 201
        assert submit(future.json()["token"], first_cue, later_path + "/caption-input").status_code == 404
        current = requests.post(operator_url, headers=auth, json={"language": "en"}, timeout=10)
        assert current.status_code == 201
        withdrawal_host = Mock()
        withdrawal_host.call.return_value.json.return_value = metadata
        monkeypatch.setattr("event_peer.connected_host", lambda *args: nullcontext(withdrawal_host))
        assert requests.delete(path + "/delivery", headers=auth, timeout=10).status_code == 204
        assert submit(current.json()["token"], second_cue).status_code == 404
        assert requests.get(captions, headers=viewer_header, timeout=10).status_code == 404
        assert requests.post(operator_url, headers=auth, json={"language": "en"}, timeout=10).status_code == 409
        record_property("external_caption_contribution", "real HTTP WebVTT sender, password-gated Chromium player and decoded HLS clock")
        record_property("contributor_scope_and_publication", "occurrence isolation, rotation, revocation, approval, retry and incremental receipt")


def test_live_caption_scheduler_teardown_is_clean(monkeypatch):
    """A failing earlier shutdown step must not leave the caption poller behind."""
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    for worker in ("library_worker", "library_caption_jobs", "review_push"):
        monkeypatch.setattr(f"institution.{worker}.start", lambda *args, **kwargs: None)

    unhandled = []
    monkeypatch.setattr(threading, "excepthook", lambda args: unhandled.append(args.exc_value))
    logged = []

    class Capture(logging.Handler):
        def emit(self, record):
            logged.append(record.getMessage())

    collector = Capture()
    logging.getLogger().addHandler(collector)
    jobs = {}
    original_init = event_captions.LiveCaptionJobs.__init__

    def capture(self, *args):
        original_init(self, *args)
        jobs["live"] = self

    monkeypatch.setattr(event_captions.LiveCaptionJobs, "__init__", capture)
    try:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "collection"
            root.mkdir()
            (root / "manifest.json").write_text('{"institution":"station","schema":1,"works":[]}')
            baseline = {thread for thread in threading.enumerate() if thread.name.startswith("CuePorch")}
            app = create_app(root, Path(directory) / "workspace.sqlite", secrets.token_urlsafe(32), "station")
            scheduler = jobs["live"]
            linkedin = app.extensions["stop_linkedin_live"]
            try:
                assert scheduler.thread.is_alive()

                def fail_linkedin():
                    raise RuntimeError("linkedin teardown failed")

                app.extensions["stop_linkedin_live"] = fail_linkedin
                with pytest.raises(RuntimeError, match="linkedin teardown failed"):
                    app.extensions["stop_event_capture"]()
                assert not scheduler.thread.is_alive(), "Live caption scheduler escaped shutdown"
            finally:
                app.extensions["stop_linkedin_live"] = linkedin
                with suppress(Exception):
                    app.extensions["stop_event_capture"]()
                for name, stop in reversed(list(app.extensions.items())):
                    if name.startswith("stop_") and name != "stop_event_capture" and callable(stop):
                        with suppress(Exception):
                            stop()
                deadline = time.monotonic() + 2
                while True:
                    survivors = [thread.name for thread in threading.enumerate()
                                 if thread.name.startswith("CuePorch") and thread not in baseline
                                 and thread.is_alive()]
                    if not survivors or time.monotonic() >= deadline:
                        break
                    time.sleep(0.05)
                assert not survivors, f"Workers survived teardown: {survivors}"
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline and not unhandled and not any(
            "no such table: live_occurrence" in message for message in logged
        ):
            time.sleep(0.05)
        assert not unhandled, f"Background thread failed during teardown: {unhandled}"
        assert not any("no such table: live_occurrence" in message for message in logged), logged
    finally:
        logging.getLogger().removeHandler(collector)
