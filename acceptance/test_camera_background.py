"""Exercise the real in-browser camera segmentation on decoded Studio takes."""

import base64
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import secrets

from playwright.sync_api import expect, sync_playwright

from browser import chromium
from institution import create_app
from installed_recording import DISPLAY_FIXTURE
from media_tools import LOCAL_FFMPEG, run_media
from test_studio_scripts import serve


def test_camera_effects_on_record_and_live_studio_takes(tmp_path, monkeypatch):
    camera = tmp_path / "camera.y4m"
    portrait = Path(__file__).parent / "fixtures" / "US-Navy-Grace-Hopper.jpg"
    result = run_media([
        *LOCAL_FFMPEG, "-v", "error", "-threads", "1", "-filter_complex_threads", "1",
        "-f", "lavfi", "-i", "color=s=512x384:r=12:d=1", "-i", str(portrait),
        "-filter_complex", "[0:v]geq=lum='if(mod(floor(X/5),2),210,50)':cb=128:cr=128[bg];"
        "[1:v]scale=-2:360[person];[bg][person]overlay=(W-w)/2:(H-h)/2",
        "-pix_fmt", "yuv420p", str(camera),
    ], timeout=30)
    assert result.returncode == 0, result.stderr
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *a, **kw: None)
    (tmp_path / "manifest.json").write_text(json.dumps(dict(institution="station", schema=1, works=[])))
    operator = secrets.token_urlsafe(32)
    app = create_app(tmp_path, tmp_path / "workspace.sqlite", operator, "station")

    with sync_playwright() as playwright, ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        origin = serve(cleanup, app)
        browser = cleanup.enter_context(chromium(playwright, [
            "--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream",
            f"--use-file-for-fake-video-capture={camera}", "--enable-unsafe-swiftshader",
        ]))
        context = browser.new_context(permissions=["camera"])
        context.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(operator)})")
        context.add_init_script("(" + DISPLAY_FIXTURE + ")()")
        page = context.new_page()
        requests = []
        page.on("request", lambda request: requests.append(request.url))
        assert page.goto(origin + "/operator/record").ok
        start = page.get_by_role("button", name="Start recording")
        recording_status = page.locator("#recordStatus")
        status = page.locator("#cameraEffectStatus")
        effect = page.get_by_label("Camera background", exact=True)
        connect = page.get_by_role("button", name="Connect camera and microphone")
        take = page.get_by_label("Finished recording")

        def devices():
            page.get_by_label("Aspect ratio").select_option("4:3")
            page.get_by_role("checkbox", name="Microphone").uncheck()
            connect.click()
            expect(recording_status).to_have_text("Recording devices connected.")

        def record_pixels(points=((256, 145), (52, 130), (59, 130))):
            page.evaluate("""() => {
                window.__recordTimer?.disconnect();
                window.__recordTimes = [];
                const clock = document.querySelector("#recordTime");
                window.__recordTimer = new MutationObserver(() => {
                    if (clock.textContent) window.__recordTimes.push(clock.textContent);
                });
                window.__recordTimer.observe(clock, {childList: true, characterData: true, subtree: true});
            }""")
            start.click()
            expect(recording_status).to_have_text("Recording.")
            # The timer starts with MediaRecorder, while "Recording." is published
            # by the first data event; capture the exact timer transition directly.
            assert "0:01" in page.evaluate("window.__recordTimes")
            expect(take).to_be_hidden()
            page.get_by_role("button", name="Stop", exact=True).click()
            expect(take).to_be_visible()
            page.wait_for_function("""() => {
                const video = document.querySelector("#takePreview");
                return video.currentSrc.startsWith("blob:") && video.currentSrc === video.src
                    && video.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA;
            }""")
            return take.evaluate("""async (video, points) => {
                video.muted = true;
                await video.play();
                await new Promise(resolve => {
                    const sample = (_now, frame) => {
                        if (frame.mediaTime >= .3) resolve();
                        else video.requestVideoFrameCallback(sample);
                    };
                    video.requestVideoFrameCallback(sample);
                });
                const canvas = document.createElement("canvas");
                canvas.width = 512; canvas.height = 384;
                const context = canvas.getContext("2d");
                context.drawImage(video, 0, 0, 512, 384);
                return points.map(([x, y]) =>
                    [...context.getImageData(x, y, 1, 1).data].slice(0, 3));
            }""", points)

        devices()
        baseline = record_pixels()
        assert abs(baseline[1][0] - baseline[2][0]) > 100
        assert not any("/vendor/selfie-segmentation/" in url for url in requests)
        devices()
        effect.select_option("image")
        expect(start).to_be_disabled()
        expect(status).to_have_text("Choose a background image.")
        custom = page.evaluate("""() => {
            const canvas = Object.assign(document.createElement("canvas"), {width: 32, height: 32});
            const context = canvas.getContext("2d");
            context.fillStyle = "#19d54f"; context.fillRect(0, 0, 32, 32);
            return canvas.toDataURL().split(",")[1];
        }""")
        page.get_by_label("Camera background image").set_input_files({
            "name": "studio.png", "mimeType": "image/png", "buffer": base64.b64decode(custom),
        })
        expect(status).to_have_text("Camera effect ready.", timeout=45000)
        replaced = record_pixels()
        assert sum(abs(left - right) for left, right in zip(baseline[0], replaced[0])) < 65
        assert all(sum(abs(a - b) for a, b in zip(pixel, [25, 213, 79])) < 60 for pixel in replaced[1:])
        assert any(url.endswith(".wasm") for url in requests)
        assert any(url.endswith(".tflite") for url in requests)
        assert all(url.startswith(origin + "/") or url.startswith("blob:") for url in requests)

        devices()
        effect.select_option("transparent")
        expect(status).to_have_text("Camera effect ready.", timeout=45000)
        transparent = record_pixels()
        assert sum(abs(a - b) for a, b in zip(baseline[0], transparent[0])) < 65
        for pixel in transparent[1:]:
            assert sum(abs(a - b) for a, b in zip(pixel, [36, 75, 77])) < 35

        devices()
        page.get_by_role("button", name="Share screen", exact=True).click()
        expect(recording_status).to_have_text("Screen sharing is ready.")
        expect(status).to_have_text("Camera effect ready.", timeout=45000)
        foreground, beneath_camera, outside_camera = record_pixels(((427, 301), (370, 301), (200, 301)))
        assert sum(abs(a - b) for a, b in zip(baseline[0], foreground)) < 80
        assert outside_camera[2] > 220
        assert sum(abs(a - b) for a, b in zip(beneath_camera, outside_camera)) < 35

        now = datetime.now(timezone.utc)
        schedule = {name: (now + timedelta(minutes=offset)).strftime("%Y-%m-%dT%H:%M")
                    for name, offset in (("start", -1), ("end", 15))}
        live = page.request.post(origin + "/api/live-events", headers={"Authorization": "Bearer " + operator}, data={
            "title": "Camera effect rehearsal", "visibility": "private", "type": "live", "latency": "standard",
            "schedule": schedule | {"timezone": "UTC", "repeat": "none"}, "save_replay": False,
        })
        assert live.ok, live.text()
        event = live.json()
        suffix = f"{event['id']}/{event['occurrences'][0]['id']}"
        page.goto(origin + f"/operator/live-events/{suffix}/studio")
        page.get_by_label("Production mode").select_option("record")
        devices()
        effect.select_option("blur")
        expect(status).to_have_text("Camera effect ready.", timeout=45000)
        blurred = record_pixels()
        assert sum(abs(left - right) for left, right in zip(baseline[0], blurred[0])) < 65
        assert abs(blurred[1][0] - blurred[2][0]) < 20
        devices()
        effect.select_option("off")
        restored = record_pixels()
        assert abs(restored[1][0] - restored[2][0]) > 100
