"""Exercise every configured policy on fresh and reopened institutional databases."""

import json
import secrets
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from flask import Flask
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from installed_approval_controls import check_approval_controls
from browser import chromium
from test_drive_import import QuietHandler, service_worker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from institution import STEPS, create_app


class Policy(unittest.TestCase):
    def test_operator_switches_and_queue(self):
        with tempfile.TemporaryDirectory() as temp, ExitStack() as services, ExitStack() as workers:
            for worker in ("library_worker", "library_caption_jobs", "review_push"):
                services.enter_context(patch(f"institution.{worker}.start"))
            root = Path(temp)
            collection = root / "collection"
            collection.mkdir()
            (collection / "objects").mkdir()
            (collection / "manifest.json").write_text(json.dumps(dict(institution="station", schema=1, works=[])))
            secret = secrets.token_hex(24)
            auth = {"Authorization": "Bearer " + secret}
            service = make_server("127.0.0.1", 0, Flask("policy"), request_handler=QuietHandler, threaded=True)

            def start():
                app = create_app(collection, root / "station.db", secret, "station")
                for name, stop in app.extensions.items():
                    if name.startswith("stop_") and callable(stop):
                        workers.callback(stop)
                service.app = app

            start()
            services.enter_context(service_worker(service))
            base = f"http://127.0.0.1:{service.server_port}"
            with sync_playwright() as playwright, chromium(playwright) as browser:
                self.assertEqual(check_approval_controls(browser, base, secret), sorted(STEPS))
                page = browser.new_page()
                page.goto(base + "/operator")
                page.get_by_label("Operator credential", exact=True).fill(secret)
                load = page.get_by_role("button", name="Load settings and review queue")
                load.click()
                switches = page.locator("#settings input[type=checkbox]")
                expect(switches).to_have_count(len(STEPS))

                def set_required(required):
                    seen = set()
                    for switch in switches.all():
                        if required:
                            expect(switch).not_to_be_checked()
                        else:
                            expect(switch).to_be_checked()
                        with page.expect_response(lambda r: r.url.startswith(base + "/api/policy/")
                                                  and r.request.method == "PUT") as change:
                            switch.set_checked(required)
                        response = change.value
                        self.assertEqual(response.status, 200, response.url)
                        seen.add(response.url.rsplit("/", 1)[-1])
                    self.assertEqual(seen, set(STEPS))

                set_required(True)
                self.assertEqual(page.request.get(base + "/api/policy", headers=auth).json(),
                                 {step: True for step in STEPS})
                for step in STEPS:
                    pending = page.request.put(base + "/api/actions/browser-" + step, headers=auth,
                                               data={"step": step, "payload": {"workflow": step}})
                    self.assertEqual("waiting", pending.json()["status"])
                # Keep the HTTP fixture bound and restart the application and its workers.
                workers.close()
                start()
                page.reload()
                page.get_by_label("Operator credential", exact=True).fill(secret)
                load.click()
                steps = page.locator("#queue > p")
                expect(steps).to_have_count(len(STEPS))
                set_required(False)
                expect(steps).to_have_count(0)
                self.assertEqual(page.request.get(base + "/api/policy", headers=auth).json(),
                                 {step: False for step in STEPS})

    def test_all_steps(self):
        with tempfile.TemporaryDirectory() as temp, ExitStack() as services, ExitStack() as station_workers:
            # These workers are unrelated to the policy API.
            for worker in ("library_worker", "library_caption_jobs", "review_push"):
                services.enter_context(patch(f"institution.{worker}.start"))
            root = Path(temp)
            secret = secrets.token_hex(24)
            headers = {"Authorization": "Bearer " + secret}

            def institution(name, workers):
                library = root / name
                library.mkdir(exist_ok=True)
                (library / "manifest.json").write_text(
                    json.dumps(dict(institution=name, schema=1, works=[]))
                )
                app = create_app(library, root / (name + ".db"), secret, name)
                for extension, stop in app.extensions.items():
                    if extension.startswith("stop_") and callable(stop):
                        workers.callback(stop)
                return app.test_client()

            first = institution("station", station_workers)
            other = institution("arts", services)
            self.assertEqual(first.get("/api/policy").status_code, 403)
            self.assertEqual(
                first.get("/api/policy", headers=headers).json,
                {key: False for key in STEPS},
            )
            for step in STEPS:

                def put(client, path, data):
                    return client.put(path, headers=headers, json=data)

                policy = "/api/policy/" + step
                action = "/api/actions/" + step
                body = dict(step=step, payload={"revision": "a"})
                self.assertEqual(
                    put(first, action + "-auto", body).json["status"], "eligible"
                )
                put(first, policy, {"required": True})
                self.assertFalse(other.get("/api/policy", headers=headers).json[step])
                for suffix in ("released", "rejected", "approved"):
                    self.assertEqual(
                        put(first, action + suffix, body).json["status"], "waiting"
                    )
                station_workers.close()
                first = institution("station", station_workers)
                self.assertTrue(first.get("/api/policy", headers=headers).json[step])
                for suffix, decision in [
                    ("rejected", "reject"),
                    ("approved", "approve"),
                ]:
                    self.assertEqual(
                        first.post(
                            action + suffix + "/decision",
                            headers=headers,
                            json={"decision": decision},
                        ).status_code,
                        204,
                    )
                put(first, policy, {"required": False})
                for suffix, state, decider in [
                    ("rejected", "rejected", "operator"),
                    ("approved", "eligible", "operator"),
                    ("released", "eligible", None),
                ]:
                    rec = first.get(action + suffix, headers=headers).json
                    self.assertEqual((rec["status"], rec["actor"]), (state, decider))
                    self.assertEqual(
                        put(first, action + suffix, body).json["status"], state
                    )
            public = dict(
                destination="http://localhost:19000/videos/embed/one",
                public_authorized=True,
                description="Meeting",
                revision="live",
            )
            path = "/api/routes/meeting/weekly"
            put(first, path, public)
            put(first, "/api/policy/replay", {"required": True})
            replay = dict(
                public,
                destination="http://localhost:19000/videos/embed/two",
                revision="replay",
            )
            put(first, path, replay)
            self.assertEqual(
                first.get("/embed/meeting/weekly").location, public["destination"]
            )
            put(first, "/api/policy/replay", {"required": False})
            self.assertEqual(
                first.get("/embed/meeting/weekly").location, replay["destination"]
            )
            put(first, path, public)
            self.assertEqual(
                first.get("/embed/meeting/weekly").location, replay["destination"]
            )


if __name__ == "__main__":
    unittest.main()
