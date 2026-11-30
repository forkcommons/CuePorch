import json
import secrets
import threading
from unittest.mock import patch

import pytest
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from institution import create_app

IMPORT = "/api/live-events/regions/import"
HEADER = "MODE,COUNTRY,REGION,CITY,ZIP CODE\r\n"
GEOGRAPHY = HEADER + "allowed,US,US-CO,Longmont,\r\nallowed,CA,,,\r\n"
POSTAL = HEADER + "allowed,US,,,00501\r\n"


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.delenv("CUEPORCH_PEERTUBE_ORIGIN", raising=False)
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text(json.dumps(dict(schema=1, institution="station", works=[])))
    token = secrets.token_urlsafe(32)
    with patch("institution.library_worker.start", return_value=lambda: None):
        app = create_app(root, tmp_path / "workspace.sqlite", token, "station")
    try:
        yield app, token
    finally:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                stop()


def test_preview_validates_entire_selection(workspace):
    app, token = workspace
    client = app.test_client()
    auth = {"Authorization": "Bearer " + token}
    def preview(body):
        return client.post(IMPORT, json=body, headers=auth)

    assert client.post(IMPORT, json={"csv": GEOGRAPHY}).status_code in (401, 403)
    assert preview({"csv": GEOGRAPHY}).get_json() == dict(mode="allow", areas=["US-CO | Longmont", "CA"])
    assert preview({"files": ["\ufeff" + GEOGRAPHY, POSTAL]}).get_json() == dict(
        mode="allow", areas=["US-CO | Longmont", "CA", "00501"]
    )
    assert preview({"files": [POSTAL, POSTAL]}).get_json()["areas"] == ["00501"]
    thousand = HEADER + "".join(f"allowed,US,,,{n:05d}\r\n" for n in range(1000, 2000))
    for files in ([POSTAL, "bad header"], [GEOGRAPHY, POSTAL.replace("allowed", "blocked")],
                  [thousand, POSTAL], [POSTAL] * 3):
        assert preview({"files": files}).status_code == 422


def test_operator_previews_two_files_without_losing_previous_selection(workspace):
    app, token = workspace
    server = make_server("127.0.0.1", 0, app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    def upload(name, content):
        return {"name": name, "mimeType": "text/csv", "buffer": content.encode("utf-8")}
    try:
        with sync_playwright() as playwright:
            browser = chromium(playwright)
            try:
                page = browser.new_page()
                page.add_init_script("sessionStorage.setItem('cueporchOperator', " + json.dumps(token) + ");")
                page.goto(f"http://127.0.0.1:{server.server_port}/operator/live-events")
                page.get_by_role("button", name="New event").click()
                form = page.locator("#newEventForm")
                form.get_by_role("combobox", name="Regional availability", exact=True).select_option("allow")
                picker = form.get_by_label("Import regional availability CSV")
                areas = form.get_by_label("Locations, one per line")
                picker.set_input_files([upload("countries.csv", GEOGRAPHY), upload("postal.csv", POSTAL)])
                expect(areas).to_have_value("US-CO | Longmont\nCA\n00501")
                picker.set_input_files([upload("countries.csv", GEOGRAPHY), upload("postal.csv", POSTAL.replace("allowed", "blocked"))])
                expect(page.locator("#eventsStatus")).to_contain_text("across files")
                expect(areas).to_have_value("US-CO | Longmont\nCA\n00501")
                assert picker.evaluate("(input) => input.files.length") == 2
            finally:
                browser.close()
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
