"""Check installed Marketo form consent, optional approval, and duplicate delivery protection."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from uuid import uuid4

from flask import Flask, request
from playwright.sync_api import sync_playwright
import requests
from werkzeug.serving import make_server

from browser import chromium
from focused_installed_drive import digest, installed_workspace
from test_constant_contact_forms import ConstantContactFormsTest
from test_drive_import import QuietHandler, service_worker


def main(launcher, package, receipt):
    with TemporaryDirectory(prefix="cueporch-marketo-") as scratch:
        root = Path(scratch)
        video = root / "fixture.mp4"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                        "-i", "testsrc2=size=320x180:rate=24", "-t", "2", "-c:v", "libx264", str(video)], check=True)
        sink = Flask("isolated-marketo-fixture")
        leads, deliveries = {}, []
        program = {"id": 52, "name": "Arts screening", "channel": "Screenings", "type": "Event"}

        @sink.before_request
        def check_bearer():
            if request.path.startswith("/rest/"):
                assert request.headers.get("Authorization") == "Bearer fixture-token"

        @sink.post("/identity/oauth/token")
        def token():
            assert request.args["client_id"] == "fixture-client" and request.args["client_secret"] == "fixture-secret"
            return dict(access_token="fixture-token", token_type="bearer", expires_in=3600)

        @sink.get("/rest/asset/v1/program/52.json")
        def detail():
            return dict(success=True, result=[program])

        @sink.get("/rest/asset/v1/channel/byName.json")
        def channel():
            return dict(success=True, result=[{"name": "Screenings", "progressionStatuses": [
                {"name": "Registered", "hidden": False},
            ]}])

        @sink.route("/rest/v1/leads.json", methods=["GET", "POST"])
        def contact():
            if request.method == "GET":
                email = request.args["filterValues"]
                return dict(success=True, result=[leads[email]] if email in leads else [])
            customer, = request.json["input"]
            email = customer["email"]
            assert request.json["action"] == "createOnly" and email not in leads
            leads[email] = dict(customer, id=17)
            return dict(success=True, result=[{"status": "created", "id": 17}])

        @sink.post("/rest/v1/programs/52/members/status.json")
        def membership():
            assert request.json == {"statusName": "Registered", "input": [{"leadId": 17}]}
            deliveries.append(request.json)
            return dict(success=True, result=[{"status": "updated", "seq": 0, "leadId": 17}])

        server = make_server("127.0.0.1", 0, sink, threaded=True, request_handler=QuietHandler)
        with service_worker(server), installed_workspace(root, launcher, {
            "CUEPORCH_PUBLIC_URL": "", "CUEPORCH_MARKETO_ORIGIN": f"http://127.0.0.1:{server.server_port}",
            "CUEPORCH_MARKETO_CLIENT_ID": "fixture-client", "CUEPORCH_MARKETO_CLIENT_SECRET": "fixture-secret",
        }) as (base, operator, _):
            check_gallery(base, operator, video, leads, deliveries)
    receipt.write_text(json.dumps(dict(
        execution=os.getenv("CUEPORCH_FOCUSED_EXECUTION", "signed-build-layout"),
        candidate="76dd1576ccb2a4eb427b766720e5c6d120c7ef13",
        installer_sha256=digest(package), launcher_sha256=digest(launcher),
        local_only_without_consent=True, browser_playback_after_registration=True,
        consented_send_waits_for_approval=True, one_provider_contact_and_membership=True,
        external_tenant_used=False,
    ), indent=2) + "\n")


def check_gallery(base, operator, video, leads, deliveries):
    with requests.Session() as api:
        api.headers.update({"Authorization": f"Bearer {operator}", "X-CuePorch-Integration": "1"})

        def checked(method, path, **kwargs):
            result = api.request(method, base + path, timeout=25, **kwargs)
            result.raise_for_status()
            return result.json()

        member = checked("POST", "/api/library/uploads", data={
            "upload_id": str(uuid4()), "privacy": json.dumps({"visibility": "public", "embed": "anywhere"}),
        }, files={"file": ("gallery.mp4", video.read_bytes(), "video/mp4")})["id"]
        showcase = checked("POST", "/api/showcases", json={})
        url = f"/api/showcases/{showcase['id']}"
        current = checked("GET", url)
        checked("PUT", url, json={"revision": current["revision"], "slug": "marketo-gallery",
                "settings": current["settings"] | {"title": "Fixture gallery", "visibility": "public", "videos": [member]}})
        registration = checked("GET", url + "/registration")
        checked("PUT", url + "/registration", json={"revision": registration["revision"],
                "settings": registration["settings"] | {"enabled": True, "first_name": "required", "last_name": "required"}})
        delivery = url + "/registration/marketo/outbound"
        checked("PUT", delivery, json={"list_id": "52"})
        checked("PUT", "/api/policy/event_contact_sync", json={"required": True})
        visitor = ConstantContactFormsTest()
        with sync_playwright() as playwright, chromium(playwright) as browser:
            for email, accepted in (("declined@example.test", False), ("contact@example.test", True),
                                    ("CONTACT@example.test", True)):
                visitor.play_in_browser(browser, base, "/showcases/marketo-gallery", email, accepted,
                                        consent_field="marketo_form_consent")
        assert checked("GET", delivery)["states"] == {"waiting": 1}
        assert not leads and not deliveries
        checked("PUT", "/api/policy/event_contact_sync", json={"required": False})
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            states = checked("GET", delivery)["states"]
            if states == {"sent": 1}:
                break
            time.sleep(.2)
        else:
            raise AssertionError(states)
        assert list(leads) == ["contact@example.test"] and len(deliveries) == 1


if __name__ == "__main__":
    main(*(Path(x).resolve() for x in sys.argv[1:]))
