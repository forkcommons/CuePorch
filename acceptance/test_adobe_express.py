"""Exercise the Express add-on inside a simulated cross-origin SDK host."""

from contextlib import ExitStack, closing, contextmanager
import hashlib
import json
from pathlib import Path
import secrets
import sqlite3
import subprocess
import uuid

from flask import Flask, send_file
from playwright.sync_api import expect, sync_playwright
import requests
from werkzeug.serving import make_server

from browser import chromium
from institution import create_app
from test_drive_import import QuietHandler, service_worker


def test_adobe_express_library_round_trip(tmp_path, monkeypatch, record_property):
    addon = Path(__file__).resolve().parents[1] / "integrations" / "adobe-express"

    @contextmanager
    def source_workspace(panel_origin):
        (tmp_path / "objects").mkdir()
        (tmp_path / "manifest.json").write_text('{"institution":"station","schema":1,"works":[]}')
        operator = secrets.token_urlsafe(32)
        monkeypatch.setenv("CUEPORCH_ADOBE_EXPRESS_ADDON_ORIGINS", panel_origin)
        monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
        monkeypatch.setattr("institution.library_worker.start", lambda *args: None)
        db = tmp_path / "workspace.sqlite"
        app = create_app(tmp_path, db, operator, "station")
        workspace = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        with ExitStack() as cleanup:
            for name, stop in app.extensions.items():
                if name.startswith("stop_") and callable(stop):
                    cleanup.callback(stop)
            cleanup.enter_context(service_worker(workspace))
            yield f"http://127.0.0.1:{workspace.server_port}", operator, db, tmp_path

    check_adobe_express(tmp_path, addon, source_workspace, record_property)


def check_adobe_express(tmp_path, addon, workspace, record_property):
    host = Flask("express-simulated-host")
    panel_host = Flask("express-simulated-addon", static_folder=addon, static_url_path="/addon")
    panel_server = make_server("127.0.0.1", 0, panel_host, threaded=True, request_handler=QuietHandler)
    panel_origin = f"http://127.0.0.1:{panel_server.server_port}"

    def clip(name, colour, size):
        path = tmp_path / (name + ".mp4")
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                        f"color={colour}:s={size}:r=12", "-t", "1", "-c:v", "libx264",
                        "-threads", "1", "-pix_fmt", "yuv420p", str(path)], check=True, timeout=15)
        return path

    original = clip("Source assembly", "red", "160x96")
    finished = clip("Finished page", "blue", "192x112")
    expected_sha = hashlib.sha256(finished.read_bytes()).hexdigest()
    @host.get("/")
    def wrapper():
        return ('<iframe title="Adobe Express add-on" sandbox="allow-scripts allow-same-origin '
                f'allow-popups allow-popups-to-escape-sandbox" src="{panel_origin}/addon/index.html"></iframe>')

    @panel_host.get("/rendered.mp4")
    def rendition():
        return send_file(finished, mimetype="video/mp4")

    host_server = make_server("127.0.0.1", 0, host, threaded=True, request_handler=QuietHandler)
    sdk = """
        window.simulatedExpress = {allow: true, renders: 0};
        export default {
          ready: Promise.resolve(),
          constants: {Range: {currentPage: 'currentPage'}, RenditionFormat: {mp4: 'video/mp4'}, RenditionIntent: {export: 'export'}},
          app: {document: {
            async addVideo(blob, attributes) {
              const element = document.createElement('video');
              element.src = URL.createObjectURL(blob);
              element.muted = true;
              await new Promise((resolve, reject) => {
                element.onloadeddata = resolve;
                element.onerror = reject;
              });
              window.simulatedExpress.video = {title: attributes.title, width: element.videoWidth};
              URL.revokeObjectURL(element.src);
            },
            async exportAllowed() { return window.simulatedExpress.allow; },
            async createRenditions(options, intent) {
              if (options.range !== 'currentPage' || options.format !== 'video/mp4' || intent !== 'export') throw Error();
              window.simulatedExpress.renders += 1;
              return [{title: 'Finished page', blob: await (await fetch('/rendered.mp4')).blob()}];
            },
          }},
        };
    """

    with ExitStack() as cleanup:
        base, operator, db, collection = cleanup.enter_context(workspace(panel_origin))
        api = base + "/api/integrations/adobe-express"
        staff = {"Authorization": "Bearer " + operator}
        bridge = staff | {"X-CuePorch-Adobe-Express": panel_origin}
        for server in (panel_server, host_server):
            cleanup.enter_context(service_worker(server))
        folder = requests.post(base + "/api/library/folders", headers=staff, timeout=10,
                               json={"name": "Adobe exports", "color": "#38628f"}).json()["id"]
        with original.open("rb") as file:
            uploaded = requests.post(base + "/api/library/uploads", headers=staff, timeout=15,
                                     data={"upload_id": str(uuid.uuid4())},
                                     files={"file": (original.name, file, "video/mp4")})
        assert uploaded.status_code == 201, uploaded.text
        work = uploaded.json()["id"]
        assert requests.get(api + "/videos", headers={"X-CuePorch-Adobe-Express": panel_origin}, timeout=10).status_code == 403
        assert requests.get(api + "/videos", headers=staff, timeout=10).status_code == 403
        assert requests.get(api + "/videos", headers=bridge | {"Origin": panel_origin}, timeout=10).status_code == 403
        assert requests.get(api + "/settings", headers=bridge, timeout=10).json() == {"confirm": False}
        denied = requests.get(base + "/operator/adobe-express", params={
            "operation": "import", "request": uuid.uuid4().hex, "origin": "https://untrusted.example",
        }, timeout=10)
        assert denied.status_code == 404

        with sync_playwright() as pw, chromium(pw) as browser:
            context = browser.new_context()
            context.route("https://express.adobe.com/static/add-on-sdk/sdk.js",
                          lambda route: route.fulfill(content_type="text/javascript", body=sdk,
                                                      headers={"Access-Control-Allow-Origin": panel_origin}))
            observed_sign_in = []

            def first_session_check(route):
                if not observed_sign_in:
                    observed_sign_in.append(route.request.frame.page.get_by_role(
                        "button", name="Use operator credential").is_disabled())
                route.continue_()

            context.route(api + "/settings", first_session_check)
            page = context.new_page()
            page.goto(f"http://127.0.0.1:{host_server.server_port}/")
            locator = page.frame_locator('iframe[title="Adobe Express add-on"]')
            frame = next(frame for frame in page.frames if frame.url.startswith(panel_origin))
            locator.get_by_label("Workspace address").fill(base)

            def popup(name):
                with context.expect_page() as opened:
                    locator.get_by_role("button", name=name).click()
                return opened.value

            def authorize(picker):
                expect(picker.get_by_role("heading", name="Adobe Express transfer")).to_be_visible()
                picker.get_by_label("Operator credential").fill(operator)
                picker.get_by_role("button", name="Use operator credential").click()

            chooser = popup("Add a Library video")
            authorize(chooser)
            expect(chooser.get_by_label("Library video")).to_have_value("")
            assert observed_sign_in == [True]
            expect(chooser.get_by_role("button", name="Send selected video to Adobe Express")).to_be_hidden()
            # The page ignores a forged transfer even when the nonce is visible to the popup's own page.
            frame.evaluate("""nonce => window.postMessage({request: nonce, type: 'cueporch-express-video',
                          title: 'Forged', blob: new Blob(['x'], {type: 'video/mp4'})}, location.origin)""",
                           arg=chooser.locator("body").get_attribute("data-request"))
            assert frame.evaluate("window.simulatedExpress.video") is None
            chooser.get_by_label("Library video").select_option(work)
            expect(locator.get_by_role("status")).to_have_text("The Library video was added to the current page.")
            assert frame.evaluate("window.simulatedExpress.video") == {"title": original.stem, "width": 160}

            frame.evaluate("window.simulatedExpress.allow = false")
            locator.get_by_role("button", name="Export current page to Library").click()
            expect(locator.get_by_role("status")).to_have_text("Adobe Express does not allow exporting this document.")
            assert frame.evaluate("window.simulatedExpress.renders") == 0
            frame.evaluate("window.simulatedExpress.allow = true")
            saver = popup("Export current page to Library")
            authorize(saver)
            expect(saver.get_by_label("Video title")).to_have_value("Finished page")
            expect(saver.get_by_role("button", name="Save private video")).to_be_hidden()
            saver.get_by_label("Library folder").select_option(folder)
            expect(locator.get_by_role("status")).to_have_text("The current page was saved to CuePorch Library.")
            outcome = saver.get_by_role("link", name="Open saved video").get_attribute("href").rsplit("/", 1)[1]
            saved = requests.get(base + f"/api/library/work/{outcome}/privacy", headers=staff, timeout=10).json()
            assert saved["visibility"] == "private"
            with closing(sqlite3.connect(db)) as con:
                assert con.execute("SELECT folder FROM library_placement WHERE work=?", (outcome,)).fetchone() == (folder,)
            stored = collection / "objects" / expected_sha
            assert stored.read_bytes() == finished.read_bytes()
            manifest = json.loads((collection / "manifest.json").read_text())["works"]
            assert any(item["id"] == outcome and any(f["sha256"] == expected_sha for f in item["files"]) for item in manifest)

            console = context.new_page()
            console.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(operator)})")
            console.goto(base + "/operator")
            console.get_by_role("button", name="Load settings and review queue").click()
            approval = console.get_by_label("Require approval for Adobe Express transfers")
            expect(approval).not_to_be_checked()
            with console.expect_response(lambda response: response.url.endswith("/api/policy/adobe_express_transfer")
                                         and response.request.method == "PUT") as changed:
                approval.check()
            assert changed.value.ok
            console.close()
            assert requests.get(api + "/settings", headers=bridge, timeout=10).json() == {"confirm": True}
            assert requests.get(api + "/videos/" + work, headers=bridge, timeout=10).status_code == 409
            assert requests.post(api + "/exports", headers=bridge, timeout=10).status_code == 409
            confirm_header = {"X-CuePorch-Adobe-Confirm": "1", "Origin": panel_origin}
            assert requests.get(api + "/videos/" + work, headers=bridge | confirm_header, timeout=10).status_code == 403
            chooser = popup("Add a Library video")
            authorize(chooser)
            chooser.get_by_label("Library video").select_option(work)
            expect(chooser.get_by_role("button", name="Send selected video to Adobe Express")).to_be_visible()
            expect(chooser.get_by_role("status")).to_have_text("Choose the video to copy into Adobe Express.")
            chooser.get_by_role("button", name="Send selected video to Adobe Express").click()
            expect(locator.get_by_role("status")).to_have_text("The Library video was added to the current page.")
            saver = popup("Export current page to Library")
            authorize(saver)
            expect(saver.get_by_label("Video title")).to_have_value("Finished page")
            saver.get_by_label("Library folder").select_option(folder)
            expect(saver.get_by_role("button", name="Save private video")).to_be_enabled()
            expect(saver.get_by_role("link", name="Open saved video")).to_be_hidden()
            saver.get_by_role("button", name="Save private video").click()
            expect(locator.get_by_role("status")).to_have_text("The current page was saved to CuePorch Library.")

            team = {"X-CuePorch-Team": "1"}
            invitation = requests.post(base + "/api/team/invitations", headers=staff | team, timeout=10,
                                       json={"email": "editor@example.invalid", "role": "admin"})
            assert invitation.status_code == 201, invitation.text
            joined = context.request.post(base + "/api/team/join", headers=team, data={
                "invitation": invitation.json()["path"].split("#", 1)[1],
                "name": "Fixture editor", "password": "fixture-editor-password",
            })
            assert joined.status == 201, joined.text()
            chooser = popup("Add a Library video")
            chooser.get_by_label("Library video").select_option(work)
            demoted = requests.put(base + f"/api/team/members/{joined.json()['id']}", headers=staff | team,
                                   json={"role": "viewer"}, timeout=10)
            assert demoted.status_code == 204, demoted.text
            chooser.get_by_role("button", name="Send selected video to Adobe Express").click()
            expect(chooser.get_by_role("status")).to_contain_text("The workspace denied this action.")
            chooser.close()
            expect(locator.get_by_role("button", name="Add a Library video")).to_be_enabled()

            chooser = popup("Add a Library video")
            authorize(chooser)
            chooser.get_by_label("Library video").select_option(work)
            deleted = requests.post(base + "/api/library/recently-deleted", headers=staff,
                                    json={"kind": "work", "items": [work]}, timeout=10)
            assert deleted.ok, deleted.text
            chooser.get_by_role("button", name="Send selected video to Adobe Express").click()
            expect(chooser.get_by_role("status")).to_contain_text("requested URL was not found")
            assert requests.get(api + "/videos/" + work, headers=bridge, timeout=10).status_code == 404
            chooser.close()
        record_property("express_simulated_host", "cross-origin iframe, SDK add video and current-page MP4 export with real binary media")
        record_property("workspace_permissions", "workspace auth, exact origin, private placement, denied SDK export, role and deletion revocation")
        record_property("operator_confirmation", "both transfer directions automatic by default and gated after enabling the operator toggle")
