"""Exercise live parity through a packaged station, with real media and signed HTTPS receipts."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import hmac
import json
import secrets
import socket
from time import monotonic, sleep, time
from urllib.parse import urljoin

import requests
from playwright.sync_api import expect, sync_playwright

from browser import chromium
from installed_event_webhooks import webhook_receiver
from installed_events import play_event, wait_broadcast_pixel
from installed_rtmp_relay import CHECK_COLOUR, disconnected, marked_feed
from installed_speakers import MEDIA_FIXTURE


DEMO_SECONDS = 34
LIVE_PARITY_ENV = {"CUEPORCH_MAX_LIVE_INPUTS": "1", "CUEPORCH_MAX_LIVE_SESSION_SECONDS": str(DEMO_SECONDS)}


@contextmanager
def live_parity_fixture(root, env):
    with webhook_receiver(root) as receiver:
        env.update(LIVE_PARITY_ENV)
        env.update(receiver[0])
        yield receiver


def event(window, title, suffix, password, *, recurring=False):
    start = (window - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M")
    end = (window + timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M")
    schedule = dict(timezone="UTC", start=start, end=end, repeat="days" if recurring else "none")
    if recurring:
        schedule.update(interval=1, count=2)
    return dict(title=title, slug=f"installed-live-{suffix}", visibility="password", view_password=password,
                type="live", latency="low", dvr_seconds=120, save_replay=False, schedule=schedule)


def production(base, entry, *, versioned=False):
    path = "/api/v1/live-events" if versioned else "/api/live-events"
    return f"{base}{path}/{entry['id']}/{entry['occurrences'][0]['id']}"


def studio_page(browser, base, keys, entry):
    page = browser.new_page()
    page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(keys['operator'])})")
    page.add_init_script(MEDIA_FIXTURE + '("#00ff00", 440)')
    page.add_init_script("""navigator.mediaDevices.getDisplayMedia = async () => {
        const canvas = document.createElement('canvas');
        canvas.width = 640; canvas.height = 360;
        const context = canvas.getContext('2d');
        context.fillStyle = '#ff0000';
        const paint = () => context.fillRect(0, 0, canvas.width, canvas.height);
        paint();
        setInterval(paint, 40);
        return canvas.captureStream(25);
    };""")
    page.goto(base + "/operator/live-events")
    expect(page.locator("#stationLiveLimits")).to_have_text(
        f"Concurrent station inputs: 1 · Station live duration per occurrence: {DEMO_SECONDS} seconds")
    warnings = page.locator("#eventCalendarRows").get_by_text(
        "If station-produced, exceeds concurrent input limit", exact=True)
    expect(warnings).to_have_count(2)
    page.get_by_role("button", name=f"Open production for {entry['event']['title']}", exact=False).first.click()
    page.get_by_role("link", name="Open browser studio").click()
    page.get_by_role("button", name="Connect camera and microphone").click()
    page.get_by_role("button", name="Share screen").click()
    page.get_by_text("Scenes and graphics", exact=True).click()
    scenes = page.locator("#studioScenes")
    for name in ("Camera only", "Presentation focus"):
        scenes.get_by_label("Scene template").select_option(label=name)
        with page.expect_response(lambda response: response.url.endswith("/scenes") and
                                  response.request.method == "PUT") as saved:
            scenes.get_by_role("button", name="Add scene", exact=True).click()
        assert saved.value.ok
    return page, scenes


def take(scenes, name):
    scenes.get_by_role("button", name=name, exact=True).click()
    scenes.get_by_role("button", name="Take scene").click()
    expect(scenes.locator("#studioSceneStatus")).to_have_text("On stage: " + name)


def unlocked_audience(browser, base, entry, password):
    page = browser.new_page()
    watch = urljoin(base, entry["watch"]) + f"?occurrence={entry['occurrences'][0]['id']}"
    page.goto(watch)
    page.get_by_label("Event password").fill(password)
    page.get_by_role("button", name="Unlock event").click()
    return page, watch


def verify_browser_limit(browser, base, keys, auth, producer, receiver, studio_entry, srt_entry, password):
    endpoint = production(base, studio_entry) + "/browser"
    operator, scenes = studio_page(browser, base, keys, studio_entry)
    viewer, watch = unlocked_audience(browser, base, studio_entry, password)
    take(scenes, "Camera only")
    token = None
    try:
        with operator.expect_response(lambda result: result.url == endpoint and result.request.method == "POST",
                                      timeout=45000) as opened:
            operator.get_by_role("button", name="Go live", exact=True).click()
        assert opened.value.status == 201, f"Live Studio returned HTTP {opened.value.status}"
        token = opened.value.json()["token"]
        started = monotonic()
        blocked = requests.post(production(base, srt_entry, versioned=True) + "/srt", headers=producer,
                                json=receiver, timeout=10)
        assert blocked.status_code == 409 and "live input limit of 1" in blocked.text
        expect(viewer.locator("#eventStatus")).to_have_text("Live", timeout=20000)
        _, width, _ = play_event(viewer, watch, "Live", navigate=False)
        player = viewer.locator("#eventPlayer video")
        wait_broadcast_pixel(player, .35, .5, [0, 255, 0])
        wait_broadcast_pixel(player, .86, .5, [0, 255, 0])
        take(scenes, "Presentation focus")
        wait_broadcast_pixel(player, .35, .5, [255, 0, 0])
        wait_broadcast_pixel(player, .86, .5, [0, 255, 0])
        expect(operator.locator("#recordStatus")).to_contain_text(
            "Broadcast stopped. The local recording continues.", timeout=(DEMO_SECONDS + 12) * 1000)
        elapsed = monotonic() - started
        assert DEMO_SECONDS - 2 <= elapsed < DEMO_SECONDS + 18, elapsed
        resp = requests.post(endpoint, headers=auth, timeout=10)
        assert resp.status_code == 409 and f"station live duration of {DEMO_SECONDS} seconds" in resp.text
        operator.get_by_role("button", name="Stop", exact=True).click()
        expect(operator.get_by_label("Finished recording")).to_be_visible(timeout=20000)
        return {"decoded_scene_width": width, "live_seconds_after_admission": round(elapsed, 2),
                "camera_only_and_presentation_focus_decoded": True,
                "second_input_refused_then_first_expired": True, "local_recording_continued": True}
    finally:
        if token:
            requests.delete(endpoint + "/" + token, headers=auth, timeout=8)
        viewer.close()
        operator.close()


def verify_srt(browser, base, ffmpeg, reader, producer, srt_entry, settings, password):
    endpoint = production(base, srt_entry, versioned=True) + "/srt"
    assert requests.post(endpoint, json=settings, timeout=8).status_code == 401
    assert requests.post(endpoint, headers=reader, json=settings, timeout=8).status_code == 403
    assert requests.delete(endpoint, headers=reader, timeout=8).status_code == 403
    deadline = monotonic() + 10
    while True:
        prepared = requests.post(endpoint, headers=producer, json=settings, timeout=30)
        if (prepared.status_code != 409 or "live input limit of 1" not in prepared.text
                or monotonic() >= deadline):
            break
        sleep(.2)
    prepared.raise_for_status()
    connection = prepared.json()
    link, secret = connection["server"], connection["passphrase"]
    assert link == f"srt://127.0.0.1:{settings['port']}" and len(secret) >= 20
    viewer, watch = unlocked_audience(browser, base, srt_entry, password)
    try:
        repeat = requests.post(endpoint, headers=producer, json=settings, timeout=8)
        repeat.raise_for_status()
        assert repeat.json() == connection
        assert secret not in viewer.content()
        with marked_feed(link, secrets.token_urlsafe(21), ffmpeg, None, "red", "320x180", 25, 440) as invalid:
            assert disconnected(invalid, 10), "The listener accepted a different SRT passphrase."
        with marked_feed(link, secret, ffmpeg, None, "blue", "320x180", 25, 770) as sender:
            expect(viewer.locator("#eventStatus")).to_have_text("Live", timeout=22000)
            _, width, _ = play_event(viewer, watch, "Live", navigate=False)
            viewer.wait_for_function(CHECK_COLOUR, arg=2, timeout=10000)
            assert sender.poll() is None
            assert requests.delete(endpoint, headers=producer, timeout=10).status_code == 204
            assert disconnected(sender, 15), "The scoped stop did not close the sender."
        return {"decoded_srt_width": width, "encrypted_srt_recovered_station_slot": True,
                "wrong_passphrase_rejected": True, "srt_producer_scope_and_stop": True}
    finally:
        requests.delete(endpoint, headers=producer, timeout=8)
        viewer.close()


def verify_rotation(base, auth, reader, fixture, password):
    env, messages = fixture
    collection = base + "/api/operator/live-api/webhooks"
    registered = requests.post(collection, headers=auth, timeout=10, json={
        "endpoint": env["CUEPORCH_EVENT_WEBHOOK_ORIGINS"] + "/receive", "topics": ["live-event-updated"],
    })
    registered.raise_for_status()
    item = registered.json()
    endpoint = f"{collection}/{item['id']}"
    old_secret = item["signing_secret"]

    def verified(headers, raw, key):
        stamp = headers["X-CuePorch-Timestamp"]
        expected = hmac.new(key.encode("ascii"), stamp.encode("ascii") + b"." + raw, sha256).hexdigest()
        return hmac.compare_digest(headers["X-CuePorch-Signature"], "v1=" + expected)

    try:
        proposal = event(datetime.now(timezone.utc), "Webhook rotation rehearsal", "rotation", password)
        created = requests.post(base + "/api/live-events", headers=auth, json=proposal, timeout=10)
        created.raise_for_status()
        headers, raw, status = messages.get(timeout=25)
        first = json.loads(raw)
        assert status == 503 and verified(headers, raw, old_secret)
        assert first["event"] == created.json()["id"] and first["data"]["change"] == "created"
        assert first["id"] == headers["X-CuePorch-Delivery"]

        rotate = endpoint + "/rotate"
        assert requests.post(rotate, headers=reader, timeout=10).status_code == 403
        rotated = requests.post(rotate, headers=auth, timeout=12)
        rotated.raise_for_status()
        assert "no-store" in rotated.headers["Cache-Control"]
        new_secret = rotated.json()["signing_secret"]
        assert rotated.json()["id"] == item["id"] and new_secret != old_secret

        headers, repeated, status = messages.get(timeout=35)
        assert status == 204 and repeated == raw and headers["X-CuePorch-Delivery"] == first["id"]
        assert abs(time() - int(headers["X-CuePorch-Timestamp"])) < 20
        assert verified(headers, repeated, new_secret) and not verified(headers, repeated, old_secret)
        deadline = monotonic() + 6
        while monotonic() < deadline:
            delivery, = requests.get(endpoint, headers=auth, timeout=8).json()["deliveries"]
            if delivery["state"] == "delivered":
                break
            sleep(.1)
        assert delivery["id"] == first["id"] and delivery["attempts"] == 2 and delivery["state"] == "delivered"
        matches = requests.get(collection, headers=auth, timeout=10).json()["webhooks"]
        assert all("signing_secret" not in row for row in matches)
        return {"rotated_owner_only": True, "retry_kept_payload_and_id": True,
                "retry_signed_with_new_key_only": True}
    finally:
        requests.delete(endpoint, headers=auth, timeout=12).raise_for_status()


def check_live_parity(base, keys, ffmpeg, receiver, *, restart=None):
    """Run against an isolated installed station with the live_parity_fixture configured."""
    auth = {"Authorization": "Bearer " + keys["operator"]}
    home = base + "/api/live-events"
    manage = base + "/api/operator/live-api/credentials"

    def issue(scope):
        result = requests.post(manage, headers=auth, timeout=10, json={
            "name": f"Installed parity {scope}", "scopes": [scope],
        })
        result.raise_for_status()
        return {"Authorization": "Bearer " + result.json()["token"]}

    def schedule(proposal):
        result = requests.post(home, headers=auth, timeout=12, json=proposal)
        result.raise_for_status()
        return result.json()

    producer, reader = issue("produce"), issue("read")
    now = datetime.now(timezone.utc)
    password = secrets.token_urlsafe(16)
    studio = schedule(event(now, "Timed Live Studio", "studio", password, recurring=True))
    srt = schedule(event(now, "Scoped SRT production", "srt", password))
    calendar = requests.get(home, headers=auth, timeout=10).json()
    assert calendar["station_capacity"] == 1 and calendar["station_session_seconds"] == DEMO_SECONDS
    dated = {entry["id"]: entry["occurrences"] for entry in calendar["events"]}
    assert dated[studio["id"]][0]["station_capacity_warning"]
    assert not dated[studio["id"]][1].get("station_capacity_warning")
    assert dated[srt["id"]][0]["station_capacity_warning"]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as bind:
        bind.bind(("127.0.0.1", 0))
        settings = {"interface": "127.0.0.1", "port": bind.getsockname()[1]}
    with sync_playwright() as pw, chromium(pw) as browser:
        result = verify_browser_limit(browser, base, keys, auth, producer, settings, studio, srt, password)
        print(f"Live Studio decoded both layouts at {result['decoded_scene_width']}px and expired on schedule.", flush=True)
        result.update(verify_srt(browser, base, ffmpeg, reader, producer, srt, settings, password))
        print(f"Scoped SRT used the freed slot and decoded at {result['decoded_srt_width']}px.", flush=True)
    result.update(verify_rotation(base, auth, reader, receiver, password))
    print("Webhook retry retained its delivery ID and verified with the rotated key.", flush=True)
    if restart:
        base = restart()
        expired = requests.post(production(base, studio) + "/browser", headers=auth, timeout=12)
        assert expired.status_code == 409 and f"station live duration of {DEMO_SECONDS} seconds" in expired.text
        result["expiry_survived_packaged_restart"] = True
    return result
