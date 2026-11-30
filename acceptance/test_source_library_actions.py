"""Run the existing Library card, details and alias journeys against source."""

from contextlib import ExitStack
import json
import secrets
from uuid import uuid4

import pytest
import requests
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from demo_source import build_server
from installed_cards import check_cards, check_share_clipboard
from installed_versions import generate_replacement
from installed_video_details import check_imported_video_details, check_video_details, check_workspace
from institution import create_app
from test_drive_import import QuietHandler, service_worker


@pytest.fixture(scope="module")
def source_library(tmp_path_factory):
    root = tmp_path_factory.mktemp("source-library")
    (root / "objects").mkdir()
    (root / "manifest.json").write_text('{"institution":"station","schema":1,"works":[]}', encoding="utf-8")
    database = root / "station.sqlite"
    operator = secrets.token_urlsafe(32)
    auth = {"Authorization": "Bearer " + operator}
    env = {
        "CUEPORCH_PUBLIC_URL": "",
        "CUEPORCH_PEERTUBE_ORIGIN": "",
        "CUEPORCH_OPERATOR_KEYS": json.dumps({"Second operator": "fixture-distinct-operator-key"}),
    }
    with ExitStack() as stack:
        settings = stack.enter_context(pytest.MonkeyPatch.context())
        for key, value in env.items():
            settings.setenv(key, value)
        settings.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
        source = build_server(root / "vimeo")
        source.privacy_fixture = "initial"
        source.privacy_domain = "station.example"
        stack.enter_context(service_worker(source))
        app = create_app(root, database, operator, "station",
                         simulation=f"http://127.0.0.1:{source.server_port}")
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                stack.callback(stop)
        service = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        stack.enter_context(service_worker(service))
        base = f"http://127.0.0.1:{service.server_port}"
        browser = stack.enter_context(chromium(stack.enter_context(sync_playwright())))
        context = stack.enter_context(browser.new_context(permissions=["clipboard-read", "clipboard-write"],
                                                         timezone_id="America/Denver"))
        context.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(operator)})")
        page = context.new_page()
        page.goto(base + "/operator/migration")
        page.wait_for_function("typeof document.querySelector('#transfer')?.onclick === 'function'")
        page.get_by_role("button", name="Preview transfer").click()
        expect(page.locator("#status")).to_have_text("inventoried", timeout=30000)
        page.get_by_role("button", name="Transfer privately").click()
        expect(page.locator("#status")).to_have_text("transferred", timeout=30000)
        yield base, auth, database, context, browser


def send(base, auth, method, path, **kwargs):
    response = requests.request(method, base + path, headers=auth, timeout=25, **kwargs)
    response.raise_for_status()
    return response.json() if response.content else None


def create_folder(base, auth, name):
    return send(base, auth, "POST", "/api/library/folders", json={"name": name, "color": "#794522"})["id"]


def upload(base, auth, source, title, folder=None):
    payload = {"upload_id": str(uuid4()), "privacy": json.dumps({
        "visibility": "public", "embed": "anywhere", "domains": [], "download": False,
    })}
    if folder is not None:
        payload["folder"] = folder
    with source.open("rb") as clip:
        return send(base, auth, "POST", "/api/library/uploads",
                    files={"file": (title + ".mp4", clip, "video/mp4")}, data=payload)["id"]


def open_library(page, base):
    page.goto(base + "/operator/library")
    page.wait_for_function("typeof document.querySelector('#load')?.onclick === 'function'")
    page.get_by_role("button", name="Load library").click()
    expect(page.locator("#result")).to_have_text("Library loaded.")


def test_source_library_card_actions(source_library, tmp_path):
    base, auth, database, context, _ = source_library
    page = context.new_page()
    folder = create_folder(base, auth, "November meetings")
    imported = send(base, auth, "GET", "/api/library")
    meeting = next(work for work in imported if work["title"] == "Station meeting")
    send(base, auth, "PUT", "/api/library/placement", json={"works": [meeting["id"]], "folder": folder})
    check_cards(page, base, auth, database, meeting)

    name = "Card sharing sample"
    source = generate_replacement(tmp_path / "public.mp4")
    uid = upload(base, auth, source, name)
    open_library(page, base)
    check_share_clipboard(page, name, f"{base}/watch/work/{uid}", f"{base}/embed/work/{uid}")


def test_source_video_details_and_share_alias(source_library, tmp_path):
    base, auth, database, context, browser = source_library
    page = context.new_page()
    folder = create_folder(base, auth, "Station programs")
    source = generate_replacement(tmp_path / "details.mp4")
    upload(base, auth, source, "Inherited upload", folder=folder)
    open_library(page, base)
    check_video_details(page, browser, base, auth)
    check_imported_video_details(base, auth)
    check_workspace(page, browser, base, auth, database)
