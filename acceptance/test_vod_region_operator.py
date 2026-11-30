import json
import secrets
import threading
import uuid
from contextlib import ExitStack

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from institution import create_app
import installed_editing
from browser import chromium

HEADER = "MODE,COUNTRY,REGION,CITY,ZIP CODE\r\n"
GEOGRAPHY = HEADER + "allowed,US,US-CO,Longmont,\r\nallowed,CA,,,\r\n"
POSTAL = HEADER + "allowed,US,,,00501\r\n"


def _csv(name, text):
    return {"name": name, "mimeType": "text/csv", "buffer": text.encode("utf-8")}


def test_video_regions_screen_preview_save_download_guest(tmp_path, monkeypatch):
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text(json.dumps({"institution": "station", "schema": 1, "works": []}), encoding="utf-8")
    db = tmp_path / "workspace.sqlite"
    operator = secrets.token_urlsafe(32)
    monkeypatch.setattr("institution.library_worker.start", lambda *a, **k: None)
    monkeypatch.setenv("CUEPORCH_ANALYTICS_PROXIES", "127.0.0.2")
    app = create_app(root, db, operator, "station")
    master = tmp_path / "fixture.mp4"
    installed_editing.fixture(master)
    auth = {"Authorization": "Bearer " + operator}
    privacy = {"visibility": "public", "embed": "anywhere", "domains": [], "download": False}

    with ExitStack() as stack:
        for name, callback in list(app.extensions.items()):
            if name.startswith("stop_"):
                stack.callback(callback)
        client = app.test_client()
        with master.open("rb") as stream:
            upload = client.post(
                "/api/library/uploads",
                headers=auth,
                data={
                    "file": (stream, "Regional.mp4", "video/mp4"),
                    "upload_id": uuid.uuid4().hex,
                    "privacy": json.dumps(privacy),
                },
                content_type="multipart/form-data",
            )
        assert upload.status_code in (200, 201, 202), upload.data
        uid = upload.get_json()["id"]
        put = client.put(
            f"/api/library/work/{uid}/privacy",
            headers=auth,
            data=json.dumps(privacy),
            content_type="application/json",
        )
        assert put.status_code == 200, put.data

        server = make_server("127.0.0.1", 0, app, threaded=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as playwright:
                browser = chromium(playwright)
                try:
                    page = browser.new_page()
                    page.add_init_script(
                        'sessionStorage.setItem("cueporchOperator", ' + json.dumps(operator) + ');'
                    )
                    page.goto(f"http://127.0.0.1:{server.server_port}/operator/videos/{uid}/regions")
                    expect(page.locator("#regionsPanel")).to_be_visible()
                    page.locator("#regionsImport").set_input_files(
                        [_csv("countries.csv", GEOGRAPHY), _csv("postal.csv", POSTAL)]
                    )
                    expect(page.locator("#previewStatus")).to_contain_text("Preview loaded")
                    expect(page.locator("#activeSummary")).to_contain_text("Anywhere")
                    expect(page.locator("#regionsAreas")).to_have_value(
                        chr(10).join(["US-CO | Longmont", "CA", "00501"])
                    )
                    page.get_by_role("button", name="Save", exact=True).click()
                    expect(page.locator("#regionsStatus")).to_contain_text("Saved")
                    with page.expect_download() as download_info:
                        page.get_by_role("button", name="Download active CSV", exact=True).click()
                    csv_text = open(download_info.value.path(), encoding="utf-8").read()
                    assert "Longmont" in csv_text
                    assert "00501" in csv_text
                finally:
                    browser.close()
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

        state_response = client.get(f"/api/library/work/{uid}/regions", headers=auth)
        assert state_response.status_code == 200, state_response.data
        state = state_response.get_json()
        active = state.get("current") or state.get("active") or state
        assert active["mode"] == "allow"
        assert set(active["areas"]) == {"US-CO | Longmont", "CA", "00501"}
        guest = app.test_client().get(f"/api/library/work/{uid}/regions/export")
        assert guest.status_code == 403
