"""Exercise a Library drop into a nested folder and its retry after that folder moves.

The drop prepares the work on the server and then loses its answer, which is what an interrupted
upload leaves behind. The folder is moved to the library root through the folder editor before the
dialog retries the same file, so the retry has to reuse the prepared work and its placement instead
of adding a second copy.
"""

from base64 import b64encode
from contextlib import ExitStack, closing
import hashlib
import json
import secrets
import sqlite3

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from installed_versions import generate_replacement
from institution import create_app
from test_drive_import import QuietHandler, service_worker


def test_dropped_upload_retries_after_folder_move_without_duplicating(tmp_path, monkeypatch):
    collection = tmp_path / "collection"
    (collection / "objects").mkdir(parents=True)
    manifest = collection / "manifest.json"
    manifest.write_text(json.dumps(dict(institution="station", schema=1, works=[])), encoding="utf-8")
    database = tmp_path / "workspace.sqlite"
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_PEERTUBE_ORIGIN", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    operator = secrets.token_urlsafe(32)
    auth = {"Authorization": "Bearer " + operator}
    clip = generate_replacement(tmp_path / "input.mp4", width=320)
    app = create_app(collection, database, operator, "station")
    client = app.test_client()
    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)

        def create_folder(name, parent=None):
            response = client.post("/api/library/folders", headers=auth,
                                   json={"name": name, "color": "#123456", "parent": parent})
            assert response.status_code == 201, response.get_data(as_text=True)
            return response.json["id"]

        programs = create_folder("Programs")
        evening = create_folder("Evening", programs)
        server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        cleanup.enter_context(service_worker(server))
        base = f"http://127.0.0.1:{server.server_port}"
        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            credential = f"sessionStorage.setItem('cueporchOperator', {json.dumps(operator)})"
            attempts = []

            def drop_first_answer(route):
                attempts.append(route.request.method)
                if len(attempts) > 1:
                    route.continue_()
                    return
                # The preparation itself completes and the work is placed; the browser only loses the answer.
                route.fetch()
                route.fulfill(status=503, content_type="text/html",
                              body="<p>The library changed while this upload prepared.</p>")

            page.route("**/api/library/uploads", drop_first_answer)
            page.add_init_script(credential)
            page.goto(base + "/operator/library")
            page.get_by_role("button", name="Load library").click()
            expect(page.locator("#result")).to_have_text("Library loaded.")
            page.get_by_role("navigation", name="Folders").get_by_role("button", name="Evening", exact=True).click()
            expect(page.locator("#folderTitle")).to_have_text("Evening")
            page.evaluate("""clip => {
                const transfer = new DataTransfer();
                transfer.items.add(new File(
                    [Uint8Array.from(atob(clip), character => character.charCodeAt(0))],
                    'Evening news.mp4', {type: 'video/mp4'},
                ));
                document.body.dispatchEvent(new DragEvent('drop', {bubbles: true, cancelable: true, dataTransfer: transfer}));
            }""", b64encode(clip.read_bytes()).decode())
            dialog = page.get_by_role("dialog", name="Upload files")
            expect(dialog).to_be_visible()
            expect(dialog.get_by_label("Upload to").locator("option:checked")).to_have_text("Programs / Evening")
            dialog.get_by_role("button", name="Upload selected files").click()
            expect(dialog.get_by_role("status")).to_have_text("1 file(s) need attention.", timeout=30000)
            expect(dialog.locator("#uploadFiles li")).to_contain_text(
                "The library changed while this upload prepared.")
            assert [work["title"] for work in json.loads(manifest.read_text(encoding="utf-8"))["works"]] == [
                "Evening news"], "The interrupted attempt did not leave exactly one prepared work."

            mover = browser.new_page()
            mover.add_init_script(credential)
            mover.goto(base + "/operator/library")
            mover.get_by_role("button", name="Load library").click()
            expect(mover.locator("#result")).to_have_text("Library loaded.")
            mover.get_by_role("navigation", name="Folders").get_by_role("button", name="Evening", exact=True).click()
            expect(mover.locator("#folderTitle")).to_have_text("Evening")
            mover.locator("#editFolder").click()
            editor = mover.get_by_role("dialog", name="Edit folder")
            editor.get_by_label("Parent folder").select_option("")
            editor.get_by_role("button", name="Save folder").click()
            expect(mover.locator("#result")).to_have_text("Folder saved.")
            folders = {row["name"]: row for row in client.get("/api/library/folders", headers=auth).json}
            assert folders["Evening"]["parent"] is None, "The folder move did not reach the library."

            dialog.get_by_role("button", name="Retry failed files").click()
            expect(dialog.get_by_role("status")).to_have_text("All files added.", timeout=30000)
            expect(dialog.locator("#uploadFiles li")).to_contain_text("Added privately")
            assert attempts == ["POST", "POST"], attempts
            works = json.loads(manifest.read_text(encoding="utf-8"))["works"]
            assert [work["title"] for work in works] == ["Evening news"], "The retry duplicated the work."
            assert works[0]["source_upload_sha256"] == hashlib.sha256(clip.read_bytes()).hexdigest()
            with closing(sqlite3.connect(database)) as con:
                assert con.execute("SELECT folder FROM library_placement").fetchall() == [(evening,)]
                assert con.execute("SELECT released FROM library_upload_prepared").fetchall() == [(1,)]
