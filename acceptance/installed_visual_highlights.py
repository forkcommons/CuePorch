"""Run the installed visual highlight worker with a controlled loopback model."""

import base64
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
import subprocess
from uuid import uuid4

from PIL import Image
from playwright.sync_api import expect
import requests

from test_webinar_email import service_worker


MODEL = "cueporch-visual-fixture"


class VisualModel(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/api/tags":
            self.reply({"models": [{"name": MODEL}]})
        else:
            self.send_error(404)

    def do_POST(self):
        if self.path != "/api/generate":
            self.send_error(404)
            return
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        images = payload.get("images", [])
        samples = []
        for encoded in images:
            with Image.open(BytesIO(base64.b64decode(encoded))) as frame:
                samples.append(frame.convert("RGB").getpixel((20, 20)))
        prior = "previous clip ranges" in payload["prompt"]
        if payload["model"] != MODEL or len(samples) != 2 or samples[0][0] < 200 or samples[1][2] < 200:
            self.send_error(422)
            return
        self.server.jobs.append(prior)
        cue = 2 if prior or "only the blue shot" in payload["prompt"] else 1
        self.reply({"done": True, "response": json.dumps({"clips": [{"first": cue, "last": cue}]})})

    def reply(self, payload):
        data = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


@contextmanager
def visual_model_fixture():
    server = ThreadingHTTPServer(("127.0.0.1", 0), VisualModel)
    server.jobs = []
    with service_worker(server):
        yield {"CUEPORCH_OLLAMA_HOST": f"http://127.0.0.1:{server.server_port}", "CUEPORCH_OLLAMA_MODEL": MODEL}, server


def check_visual_highlights(browser, base, operator, root, model):
    media = root / "colored-shots.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=320x180:r=8:d=2",
                    "-f", "lavfi", "-i", "color=blue:s=320x180:r=8:d=2",
                    "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0", "-c:v", "libx264",
                    "-threads", "1", str(media)], check=True, timeout=20)
    captions = b"WEBVTT\n\n00:00:00.000 --> 00:00:01.800\nMusic\n\n00:00:02.100 --> 00:00:03.900\nMusic\n"
    with requests.Session() as client:
        client.headers["Authorization"] = "Bearer " + operator
        with media.open("rb") as stream:
            uploaded = client.post(base + "/api/library/uploads", timeout=30, data={"upload_id": uuid4().hex},
                                   files={"file": ("Visual test.mp4", stream, "video/mp4")})
        uploaded.raise_for_status()
        uid = uploaded.json()["id"]
        languages = f"{base}/api/library/work/{uid}/languages"
        version = client.get(languages, timeout=10).json()["version"]
        client.post(languages, timeout=15, data={"version": version, "language": "en"},
                    files={"track": ("timed.vtt", captions, "text/vtt")}).raise_for_status()
        page = browser.new_page()
        page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(operator)})")
        page.goto(base + "/operator/videos/" + uid)
        form = page.locator('form[data-ai-step="ai_highlights"]')
        auto = form.get_by_label("Save the private highlight reel automatically")
        generate = form.get_by_role("button", name="Suggest highlight ranges")
        status = form.get_by_role("status")
        expect(auto).to_be_checked()
        auto.uncheck()
        form.get_by_label("Use sampled video frames", exact=False).check()
        prompt = form.get_by_label("Describe the highlight reel")
        prompt.fill("Select the red shot")
        generate.click()
        expect(status).to_contain_text("Draft ready", timeout=30_000)
        draft_url = f"{base}/api/library/work/{uid}/ai-drafts"
        red = client.get(draft_url, timeout=10).json()["jobs"]["ai_highlights"]
        assert red["result"]["clips"] == [{"start": 0, "end": 1800}]

        policy = base + "/api/policy/ai_highlights"
        client.put(policy, json={"required": True}, timeout=10).raise_for_status()
        prompt.fill("Refine the selection with only the blue shot")
        auto.check()
        generate.click()
        expect(status).to_have_text("Waiting for operator approval.")
        assert model.jobs == [False]
        client.put(policy, json={"required": False}, timeout=10).raise_for_status()
        expect(status).to_have_text("Private highlight reel saved.", timeout=45_000)
        assert model.jobs == [False, True]
        final = client.get(draft_url, timeout=10).json()["jobs"]["ai_highlights"]
        assert final["id"] != red["id"] and final["state"] == "saved"
        reel = final["result"]["work"]
        assert requests.get(base + "/watch/work/" + reel, timeout=10).status_code == 404
        output = client.get(f"{base}/api/library/work/{reel}/languages/en", timeout=10)
        output.raise_for_status()
        cue, = output.json()["cues"]
        assert (cue["start"], cue["end"], cue["text"]) == (0, 1800, "Music"), cue
        form.get_by_role("link", name="Preview private reel").click()
        video = page.locator("video").filter(visible=True).first
        frame = video.evaluate("""async video => {
          video.muted = true;
          const presented = new Promise((resolve, reject) => {
            let request;
            const timeout = setTimeout(() => {
              video.cancelVideoFrameCallback(request);
              reject(new Error("No presented highlight frame."));
            }, 8000);
            const sample = (_now, frame) => {
              if (frame.mediaTime < 0.25) {
                request = video.requestVideoFrameCallback(sample);
                return;
              }
              clearTimeout(timeout);
              const canvas = document.createElement('canvas');
              canvas.width = canvas.height = 1;
              const painter = canvas.getContext('2d');
              painter.drawImage(video, Math.floor(video.videoWidth / 2), Math.floor(video.videoHeight / 2),
                                1, 1, 0, 0, 1, 1);
              resolve({time: frame.mediaTime, rgba: Array.from(painter.getImageData(0, 0, 1, 1).data)});
            };
            request = video.requestVideoFrameCallback(sample);
          });
          await video.play();
          const sample = await presented;
          video.pause();
          return sample;
        }""")
        red_channel, _, blue_channel, alpha = frame["rgba"]
        assert blue_channel > 200 and red_channel < 30 and alpha == 255, frame
    return dict(actual_frames_sampled=True, prior_ranges_sent=True, draft_review_optional=True,
                configured_approval_holds_job=True, automatic_private_render=True,
                rendered_blue_shot=True, subtitles_retimed=True)
