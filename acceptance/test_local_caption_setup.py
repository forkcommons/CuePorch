"""Verify local caption setup states, operator guidance and the help link."""

from contextlib import ExitStack
import json
from pathlib import Path
import secrets
import subprocess
import sys
from threading import Thread

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import caption_adapter
from cueporch import import_collection
from institution import create_app

HELP_LINK = "https://github.com/forkcommons/CuePorch/blob/main/OPERATIONS.md#set-up-local-captions-on-windows"


def test_setup_status_distinguishes_missing_runtime_and_model(tmp_path, monkeypatch):
    monkeypatch.setattr(caption_adapter, "command", lambda: ([], {}))
    assert caption_adapter.setup_status() == dict(
        runtime="missing", speech_model="not_checked", state="runtime_missing",
    )

    models = tmp_path / "models"
    models.mkdir()
    monkeypatch.setattr(caption_adapter, "command",
                        lambda: (["fixture-textflowkit"], {"TEXTFLOWKIT_MODELS_DIR": str(models)}))
    assert caption_adapter.setup_status() == dict(
        runtime="found", speech_model="missing", state="model_missing",
    )

    (models / "whistle.cact").write_bytes(b"fixture speech model")
    assert caption_adapter.setup_status() == dict(
        runtime="found", speech_model="found", state="ready",
    )


def test_operator_sees_actionable_setup_states_and_help_link(tmp_path, monkeypatch):
    collection = tmp_path / "library"
    source = tmp_path / "video.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=s=128x72:r=5:d=1", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(source)],
                   check=True)
    manifest = tmp_path / "intake.json"
    manifest.write_text(json.dumps(dict(institution="station", works=[dict(
        title="Local caption setup", provider="cueporch-upload", source_id="local-caption-setup",
        source_url="", files=[dict(role="playback", format="mp4", path="video.mp4")],
    )])), encoding="utf8")
    import_collection(manifest, collection)
    work = json.loads((collection / "manifest.json").read_text(encoding="utf8"))["works"][0]["id"]

    models = tmp_path / "models"
    models.mkdir()
    monkeypatch.setattr(caption_adapter, "command",
                        lambda: (["fixture-textflowkit"], {"TEXTFLOWKIT_MODELS_DIR": str(models)}))
    monkeypatch.setattr(caption_adapter, "translation_runtime", lambda: None)
    monkeypatch.setattr("institution.library_worker.start", lambda *args: None)
    operator = secrets.token_urlsafe(32)
    headers = {"Authorization": "Bearer " + operator}
    app = create_app(collection, tmp_path / "institution.sqlite", operator, "station")
    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        server = cleanup.enter_context(make_server("127.0.0.1", 0, app))
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        cleanup.callback(thread.join, 4)
        cleanup.callback(server.shutdown)
        origin = f"http://127.0.0.1:{server.server_port}"
        page_url = origin + f"/operator/videos/{work}/languages"

        with sync_playwright() as playwright:
            browser = chromium(playwright)
            page = browser.new_page()

            def open_languages():
                page.goto(page_url)
                if page.get_by_label("Operator credential").is_visible():
                    page.get_by_label("Operator credential").fill(operator)
                    page.get_by_role("button", name="Open video languages").click()
                expect(page.locator("#languagesEditor")).to_be_visible()

            open_languages()
            expect(page.locator("#captionSetupStatus")).to_contain_text(
                "Whistle speech model file was not found")
            expect(page.locator("#captionSetupStatus")).to_contain_text("Set the original language")
            expect(page.locator("#generateCaptions")).to_be_disabled()
            expect(page.get_by_role("link", name="Local caption setup guide")).to_have_attribute(
                "href", "/help?q=local+captions")

            page.goto(origin + "/help?q=local+captions")
            expect(page.get_by_role("link", name="Set up local captions")).to_have_attribute("href", HELP_LINK)

            (models / "whistle.cact").write_bytes(b"fixture speech model")
            setup = page.request.get(origin + f"/api/library/work/{work}/caption-jobs", headers=headers).json()["setup"]
            assert setup == dict(runtime="found", speech_model="found", state="ready")
            open_languages()
            expect(page.locator("#captionSetupStatus")).to_contain_text(
                "Generate a short caption to confirm the local model recognizes this recording.")

            monkeypatch.setattr(caption_adapter, "command", lambda: ([], {}))
            setup = page.request.get(origin + f"/api/library/work/{work}/caption-jobs", headers=headers).json()["setup"]
            assert setup == dict(runtime="missing", speech_model="not_checked", state="runtime_missing")
            open_languages()
            expect(page.locator("#captionSetupStatus")).to_contain_text("Local TextFlowKit was not found")
            expect(page.get_by_role("link", name="Local caption setup guide")).to_be_visible()
