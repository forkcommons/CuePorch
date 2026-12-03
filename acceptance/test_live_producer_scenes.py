"""Compose a branded guest-grid scene and take it to air in Live Studio."""

from contextlib import closing, ExitStack
from datetime import datetime, timedelta, timezone
from io import BytesIO
import hashlib
import json
from pathlib import Path
import secrets
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

from PIL import Image
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from institution import create_app

PRIMARY = "#c81e3a"
PRIMARY_RGB = [200, 30, 58]
LOGO_RGB = [255, 212, 0]


def serve(cleanup, app):
    server = cleanup.enter_context(make_server("127.0.0.1", 0, app))
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    cleanup.callback(thread.join, 4)
    cleanup.callback(server.shutdown)
    return f"http://127.0.0.1:{server.server_port}"


def sample(page, selector, x, y):
    return page.evaluate(
        """([selector, x, y]) => {
          const canvas = document.querySelector(selector);
          const context = canvas.getContext("2d");
          return Array.from(context.getImageData(
            Math.floor(canvas.width * x), Math.floor(canvas.height * y), 1, 1).data).slice(0, 3);
        }""",
        [selector, x, y],
    )


class LiveProducerScenes(unittest.TestCase):
    def test_guest_grid_tiles_every_on_air_feed(self):
        with TemporaryDirectory() as temporary, ExitStack() as cleanup:
            root = Path(temporary)
            (root / "manifest.json").write_text(json.dumps(dict(institution="station", schema=1, works=[])))
            operator = secrets.token_urlsafe(32)
            with patch("institution.library_worker.start"), patch("institution.review_push.start"):
                app = create_app(root, root / "workspace.sqlite", operator, "station")
            for name, stop in app.extensions.items():
                if name.startswith("stop_") and callable(stop):
                    cleanup.callback(stop)
            origin = serve(cleanup, app)

            with sync_playwright() as playwright, chromium(playwright) as browser:
                page = browser.new_page()
                page.goto(origin + "/operator/record")
                result = page.evaluate("""async () => {
                  const {drawRecording} = await import("/static/ui/recording_composition.js");
                  const feed = color => {
                    const canvas = document.createElement("canvas");
                    canvas.width = 160; canvas.height = 90;
                    const context = canvas.getContext("2d");
                    context.fillStyle = color; context.fillRect(0, 0, canvas.width, canvas.height);
                    return canvas;
                  };
                  const first = feed("#ff0000"), second = feed("#00ff00");
                  const output = document.createElement("canvas");
                  output.width = 640; output.height = 360;
                  const context = output.getContext("2d");
                  const sample = (x, y) => Array.from(context.getImageData(x, y, 1, 1).data).slice(0, 3);
                  drawRecording(context, {layout: "grid", color: "#123456", background: "solid"},
                    null, null, [first, second]);
                  const paired = {background: sample(10, 10), left: sample(160, 180), right: sample(480, 180)};
                  drawRecording(context, {layout: "grid", color: "#123456", background: "solid"}, first, null);
                  return {paired, local: sample(320, 180)};
                }""")
                self.assertEqual(result["paired"], {"background": [18, 52, 86], "left": [255, 0, 0],
                                                    "right": [0, 255, 0]})
                self.assertEqual(result["local"], [255, 0, 0])

    def test_branded_guest_grid_scene_previews_and_goes_on_air(self):
        with TemporaryDirectory() as temporary, ExitStack() as cleanup:
            root = Path(temporary)
            (root / "manifest.json").write_text(json.dumps(dict(institution="station", schema=1, works=[])))
            operator = secrets.token_urlsafe(32)
            with patch("institution.library_worker.start"), patch("institution.review_push.start"):
                app = create_app(root, root / "workspace.sqlite", operator, "station")
            for name, stop in app.extensions.items():
                if name.startswith("stop_") and callable(stop):
                    cleanup.callback(stop)
            origin = serve(cleanup, app)
            auth = {"Authorization": "Bearer " + operator}

            logo = BytesIO()
            Image.new("RGB", (64, 64), "#ffd400").save(logo, "PNG")
            logo_bytes = logo.getvalue()
            digest = hashlib.sha256(logo_bytes).hexdigest()
            with closing(sqlite3.connect(root / "workspace.sqlite")) as con:
                con.execute("INSERT INTO review_logo VALUES (?,?,?)", (digest, "image/png", logo_bytes))
                con.commit()

            with sync_playwright() as playwright, chromium(playwright) as browser:
                page = browser.new_page()
                page.add_init_script("sessionStorage.setItem('cueporchOperator', " + json.dumps(operator) + ");")
                kit = page.request.post(origin + "/api/library/brand-kits",
                                        headers=auth | {"Content-Type": "application/json"}, data=json.dumps({
                                            "name": "Station live kit",
                                            "style": {"primary": PRIMARY, "text": "#ffffff", "background": "#102226",
                                                      "accent": "#a44913", "icon": "#ffffff", "font": "sans", "logo": digest},
                                        }))
                self.assertEqual(kit.status, 201, kit.text())

                now = datetime.now(timezone.utc)
                schedule = {name: (now + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M")
                            for name, minutes in (("start", -1), ("end", 15))}
                event = page.request.post(origin + "/api/live-events", headers=auth, data={
                    "title": "Guest panel rehearsal", "visibility": "private", "type": "live", "latency": "standard",
                    "schedule": schedule | {"timezone": "UTC", "repeat": "none"},
                })
                self.assertEqual(event.status, 201, event.text())
                info = event.json()
                suffix = f"{info['id']}/{info['occurrences'][0]['id']}"
                deck_path = f"/api/live-events/{suffix}/scenes"

                page.goto(origin + f"/operator/live-events/{suffix}/studio")
                expect(page.locator("#recordStudio")).to_be_visible()
                page.get_by_text("Scenes and graphics", exact=True).click()
                scenes = page.locator("#studioScenes")
                status = scenes.locator("#studioSceneStatus")

                scenes.get_by_label("Reusable brand kit").select_option(label="Station live kit")
                scenes.get_by_role("button", name="Use brand kit", exact=True).click()
                expect(status).to_have_text("Scenes saved.")
                self.assertEqual(scenes.get_by_label("Graphic color", exact=True).input_value(), PRIMARY)

                scenes.get_by_label("Scene template").select_option(label="Guest grid")
                scenes.get_by_role("button", name="Add scene", exact=True).click()
                expect(scenes.get_by_role("button", name="Guest grid", exact=True)).to_be_visible()
                self.assertEqual(scenes.get_by_label("Scene layout").input_value(), "grid")
                scenes.get_by_label("Scene name").fill("Branded guest grid")
                scenes.get_by_label("Lower-third primary text").fill("Evening news")
                scenes.get_by_label("Lower-third secondary text").fill("CuePorch")
                scenes.get_by_role("button", name="Save scene", exact=True).click()
                expect(status).to_have_text("Scenes saved.")

                saved = page.request.get(origin + deck_path, headers=auth).json()
                self.assertEqual([scene["layout"] for scene in saved["scenes"]], ["grid"])
                self.assertEqual((saved["brand"]["primary"], saved["brand"]["logo"]),
                                 (PRIMARY, "kit-" + kit.json()["revision"]))
                stale = page.request.put(origin + deck_path, headers=auth | {"Content-Type": "application/json"},
                                         data=json.dumps({"revision": "stale", "brand": saved["brand"],
                                                          "scenes": saved["scenes"]}))
                self.assertEqual(stale.status, 409, stale.text())
                self.assertIn("The studio scenes changed. Load them again before saving.", stale.text())

                page.wait_for_function(
                    """([x, y, expected]) => {
                      const canvas = document.querySelector("#studioPreview");
                      const data = canvas.getContext("2d").getImageData(
                        Math.floor(canvas.width * x), Math.floor(canvas.height * y), 1, 1).data;
                      return data[0] === expected[0] && data[1] === expected[1] && data[2] === expected[2];
                    }""", arg=[0.71, 0.80, PRIMARY_RGB], timeout=8000)
                page.wait_for_function(
                    """([x, y, expected]) => {
                      const canvas = document.querySelector("#studioPreview");
                      const data = canvas.getContext("2d").getImageData(
                        Math.floor(canvas.width * x), Math.floor(canvas.height * y), 1, 1).data;
                      return data[0] === expected[0] && data[1] === expected[1] && data[2] === expected[2];
                    }""", arg=[0.91, 0.89, LOGO_RGB], timeout=8000)

                self.assertNotEqual(sample(page, "#recordCanvas", 0.71, 0.80), PRIMARY_RGB)
                self.assertNotEqual(sample(page, "#recordCanvas", 0.91, 0.89), LOGO_RGB)
                scenes.get_by_role("button", name="Take scene", exact=True).click()
                expect(status).to_have_text("On stage: Branded guest grid")
                scenes.get_by_role("button", name="Show lower third", exact=True).click()
                expect(scenes.get_by_role("button", name="Hide lower third", exact=True)).to_be_visible()
                page.wait_for_function(
                    """([x, y, expected]) => {
                      const canvas = document.querySelector("#recordCanvas");
                      const data = canvas.getContext("2d").getImageData(
                        Math.floor(canvas.width * x), Math.floor(canvas.height * y), 1, 1).data;
                      return data[0] === expected[0] && data[1] === expected[1] && data[2] === expected[2];
                    }""", arg=[0.71, 0.80, PRIMARY_RGB], timeout=8000)
                page.wait_for_function(
                    """([x, y, expected]) => {
                      const canvas = document.querySelector("#recordCanvas");
                      const data = canvas.getContext("2d").getImageData(
                        Math.floor(canvas.width * x), Math.floor(canvas.height * y), 1, 1).data;
                      return data[0] === expected[0] && data[1] === expected[1] && data[2] === expected[2];
                    }""", arg=[0.91, 0.89, LOGO_RGB], timeout=8000)

                scenes.get_by_role("button", name="Return to camera and screen", exact=True).click()
                expect(status).to_have_text("Camera and screen on stage.")
                page.wait_for_function(
                    """([x, y, expected]) => {
                      const canvas = document.querySelector("#recordCanvas");
                      const data = canvas.getContext("2d").getImageData(
                        Math.floor(canvas.width * x), Math.floor(canvas.height * y), 1, 1).data;
                      return data[0] !== expected[0] || data[1] !== expected[1] || data[2] !== expected[2];
                    }""", arg=[0.71, 0.80, PRIMARY_RGB], timeout=8000)

        print("Guest grid tiles, branded preview, on-air scene, lower third, logo, revision and return passed.")


if __name__ == "__main__":
    unittest.main()
