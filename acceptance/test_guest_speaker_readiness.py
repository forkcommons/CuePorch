"""Verify guest speaker local device readiness before admission."""

from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
import json
from secrets import token_urlsafe
from urllib.parse import urljoin

import requests
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from institution import create_app
from test_drive_import import QuietHandler, service_worker


TONE_MEDIA = """((frequency) => {
  navigator.mediaDevices.getUserMedia = async () => {
    const canvas = document.createElement('canvas');
    canvas.width = 320; canvas.height = 180;
    const paint = canvas.getContext('2d');
    paint.fillStyle = '#146b5a';
    const draw = () => paint.fillRect(0, 0, canvas.width, canvas.height);
    draw(); setInterval(draw, 100);
    const media = canvas.captureStream(10);
    const sound = new AudioContext();
    const output = sound.createMediaStreamDestination();
    const tone = sound.createOscillator();
    tone.frequency.value = frequency;
    const gain = sound.createGain();
    gain.gain.value = .2;
    tone.connect(gain).connect(output);
    tone.start();
    await sound.resume();
    media.addTrack(output.stream.getAudioTracks()[0]);
    return media;
  };
})(440)"""

SILENT_MEDIA = """(() => {
  navigator.mediaDevices.getUserMedia = async () => {
    const canvas = document.createElement('canvas');
    canvas.width = 320; canvas.height = 180;
    const paint = canvas.getContext('2d');
    paint.fillStyle = '#146b5a';
    const draw = () => paint.fillRect(0, 0, canvas.width, canvas.height);
    draw(); setInterval(draw, 100);
    const media = canvas.captureStream(10);
    const sound = new AudioContext();
    const output = sound.createMediaStreamDestination();
    const silence = sound.createConstantSource();
    silence.offset.value = 0;
    silence.connect(output);
    silence.start();
    await sound.resume();
    media.addTrack(output.stream.getAudioTracks()[0]);
    return media;
  };
})()"""

DENIED_MEDIA = """(() => {
  navigator.mediaDevices.getUserMedia = async () => {
    throw new DOMException('Permission denied', 'NotAllowedError');
  };
})()"""


@contextmanager
def guest_room(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    collection = tmp_path / "collection"
    (collection / "objects").mkdir(parents=True)
    (collection / "manifest.json").write_text('{"institution":"station","schema":1,"works":[]}', encoding="utf8")
    operator = token_urlsafe(32)
    auth = {"Authorization": "Bearer " + operator}
    app = create_app(collection, tmp_path / "station.sqlite", operator, "station")
    with ExitStack() as stack:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                stack.callback(stop)
        service = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        stack.enter_context(service_worker(service))
        base = f"http://127.0.0.1:{service.server_port}"
        now = datetime.now(timezone.utc)
        schedule = {name: (now + timedelta(minutes=offset)).strftime("%Y-%m-%dT%H:%M")
                    for name, offset in (("start", -1), ("end", 18))}
        created = requests.post(base + "/api/live-events", headers=auth, timeout=10, json={
            "title": "Guest readiness rehearsal", "visibility": "private", "type": "live",
            "latency": "standard", "save_replay": False,
            "schedule": schedule | {"timezone": "UTC", "repeat": "none"},
        })
        created.raise_for_status()
        event = created.json()
        (occurrence,) = event["occurrences"]
        speakers = f"{base}/api/live-events/{event['id']}/{occurrence['id']}/speakers"
        required = requests.put(speakers, headers=auth, json={"review": True}, timeout=10)
        required.raise_for_status()
        yield base, speakers, auth


def invitation(base, speakers, auth, name):
    issued = requests.post(speakers, headers=auth, json={"name": name}, timeout=10)
    issued.raise_for_status()
    return urljoin(base, issued.json()["link"])


def test_guest_microphone_check_is_local_and_distinguishes_no_signal(tmp_path, monkeypatch):
    with guest_room(tmp_path, monkeypatch) as (base, speakers, auth):
        with sync_playwright() as playwright:
            with chromium(playwright, ["--autoplay-policy=no-user-gesture-required"]) as browser:
                with browser.new_context() as context:
                    context.add_init_script(TONE_MEDIA)
                    page = context.new_page()
                    page.goto(invitation(base, speakers, auth, "Audible guest"))
                    page.get_by_role("button", name="Join with camera and mic").click()
                    expect(page.get_by_label("My camera preview")).to_be_visible()
                    check = page.get_by_role("region", name="Local device check")
                    expect(check).to_be_visible()
                    expect(check).to_contain_text("Local check only")
                    expect(check).to_contain_text("does not mean you are on air")
                    expect(page.locator("#guestMicStatus")).to_contain_text("picking up sound", timeout=10000)
                    expect(page.get_by_role("meter", name="Microphone input level")).not_to_have_js_property("value", 0)
                    expect(page.locator("#guestSpeakerStatus")).to_contain_text("Waiting for the producer")

                with browser.new_context() as context:
                    context.add_init_script(SILENT_MEDIA)
                    page = context.new_page()
                    page.goto(invitation(base, speakers, auth, "Silent guest"))
                    page.get_by_role("button", name="Join with camera and mic").click()
                    expect(page.get_by_label("My camera preview")).to_be_visible()
                    expect(page.locator("#guestMicStatus")).to_contain_text("No microphone signal yet", timeout=10000)
                    expect(page.get_by_role("meter", name="Microphone input level")).to_have_js_property("value", 0)
                    expect(page.locator("#guestSpeakerStatus")).to_contain_text("Waiting for the producer")


def test_guest_permission_error_explains_how_to_recover(tmp_path, monkeypatch):
    with guest_room(tmp_path, monkeypatch) as (base, speakers, auth):
        with sync_playwright() as playwright:
            with chromium(playwright) as browser:
                with browser.new_context() as context:
                    context.add_init_script(DENIED_MEDIA)
                    page = context.new_page()
                    page.goto(invitation(base, speakers, auth, "Blocked guest"))
                    page.get_by_role("button", name="Join with camera and mic").click()
                    expect(page.locator("#guestSpeakerStatus")).to_contain_text("Allow access in this browser", timeout=5000)
                    expect(page.get_by_role("button", name="Join with camera and mic")).to_be_enabled()
                    expect(page.get_by_label("My camera preview")).to_be_hidden()
                    assert page.evaluate("document.querySelector('#guestSpeakerPreview').srcObject === null")
