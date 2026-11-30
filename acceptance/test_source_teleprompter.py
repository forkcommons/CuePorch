"""Run the studio and guest teleprompter checks against the source service.

For voice acceptance, configure local TextFlowKit and set CUEPORCH_TEST_PROMPTER_SPEECH
to a WAV saying "The city council meeting will begin at seven this evening.
Welcome to the public session." A stock synthetic voice works as the microphone input.
"""

from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from playwright.sync_api import sync_playwright
import requests
from werkzeug.serving import make_server

from browser import chromium
from installed_recording import (
    DISPLAY_FIXTURE, check_guest_prompter, check_prompter_controls,
    check_prompter_screen_suppression, check_voice_prompter,
)
from test_drive_import import QuietHandler
from test_webinar_email import service_worker

from institution import create_app


RECORD = "/operator/record"


@contextmanager
def teleprompter_service():
    with ExitStack() as cleanup:
        root = Path(cleanup.enter_context(TemporaryDirectory()))
        (root / "objects").mkdir()
        (root / "manifest.json").write_text(
            json.dumps(dict(institution="station", schema=1, works=[])), encoding="utf-8",
        )
        operator = secrets.token_urlsafe(32)
        auth = {"Authorization": f"Bearer {operator}"}
        with patch("institution.library_worker.start", return_value=lambda: None):
            app = create_app(root, root / "workspace.sqlite", operator, "station")
        for name, stop in app.extensions.items():
            if name.startswith("stop_"):
                cleanup.callback(stop)
        service = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        base = f"http://127.0.0.1:{service.server_port}"
        cleanup.enter_context(service_worker(service))
        now = datetime.now(timezone.utc)
        schedule = {name: (now + timedelta(minutes=offset)).strftime("%Y-%m-%dT%H:%M")
                    for name, offset in (("start", -1), ("end", 18))}
        event = requests.post(base + "/api/live-events", headers=auth, timeout=10, json={
            "title": "Source teleprompter rehearsal", "visibility": "private", "type": "live",
            "latency": "standard", "save_replay": False,
            "schedule": schedule | {"timezone": "UTC", "repeat": "none"},
        })
        event.raise_for_status()
        entry = event.json()
        occurrence = f"{entry['id']}/{entry['occurrences'][0]['id']}"
        yield base, auth, f"/operator/live-events/{occurrence}/studio", f"/api/live-events/{occurrence}/speakers"


class SourceTeleprompter(unittest.TestCase):
    def test_record_and_live_controls(self):
        flags = ["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream"]
        with teleprompter_service() as (base, auth, live, _), sync_playwright() as playwright:
            with chromium(playwright, flags) as browser:
                for studio in (RECORD, live):
                    with self.subTest(studio=studio), browser.new_context(permissions=["camera", "microphone"]) as context:
                        context.add_init_script("(" + DISPLAY_FIXTURE + ")()")
                        context.add_init_script(
                            "sessionStorage.setItem('cueporchOperator', "
                            + json.dumps(auth["Authorization"][7:]) + ")",
                        )
                        page = context.new_page()
                        page.goto(base + studio)
                        check_prompter_controls(page)
                        check_prompter_screen_suppression(page)

    def test_record_live_and_guest_voice(self):
        speech = os.environ.get("CUEPORCH_TEST_PROMPTER_SPEECH")
        if not speech:
            self.skipTest("CUEPORCH_TEST_PROMPTER_SPEECH requires the spoken script WAV and local TextFlowKit")
        self.assertTrue(Path(speech).is_file(), speech)
        with teleprompter_service() as (base, auth, live, speakers), sync_playwright() as playwright:
            for studio in (RECORD, live):
                with self.subTest(studio=studio):
                    result = check_voice_prompter(playwright, base, auth, speech, studio)
                    self.assertGreater(result["spoken_script_offset"], result["silent_script_offset"])
            with self.subTest(studio="guest"):
                result = check_guest_prompter(playwright, base, auth, speech, base + speakers)
                self.assertGreater(result["spoken_script_offset"], result["silent_script_offset"])
