"""Recover unsaved Live Studio scene and brand drafts only in the same tab."""

from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import json
import secrets
import sys
from pathlib import Path
from threading import Thread
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from institution import create_app


def serve(cleanup, app):
    server = cleanup.enter_context(make_server("127.0.0.1", 0, app))
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    cleanup.callback(thread.join, 4)
    cleanup.callback(server.shutdown)
    return f"http://127.0.0.1:{server.server_port}"


def create_event(page, origin, auth, title):
    now = datetime.now(timezone.utc)
    schedule = {
        name: (now + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M")
        for name, minutes in (("start", -1), ("end", 15))
    }
    response = page.request.post(origin + "/api/live-events", headers=auth, data={
        "title": title,
        "visibility": "private",
        "type": "live",
        "latency": "standard",
        "schedule": schedule | {"timezone": "UTC", "repeat": "none"},
        "save_replay": False,
    })
    assert response.status == 201, response.text()
    event = response.json()
    suffix = f"{event['id']}/{event['occurrences'][0]['id']}"
    return (
        origin + f"/operator/live-events/{suffix}/studio",
        origin + f"/api/live-events/{suffix}/scenes",
    )


def open_scenes(page):
    page.get_by_text("Scenes and graphics", exact=True).click()
    scenes = page.locator("#studioScenes")
    expect(scenes.get_by_role("button", name="Add scene", exact=True)).to_be_enabled()
    return scenes


def draft_keys(page):
    return page.evaluate(
        "() => Object.keys(sessionStorage).filter(key => key.startsWith('cueporch.studio:'))"
    )


def test_unsaved_scene_and_brand_drafts_recover_only_in_same_tab(tmp_path):
    root = tmp_path
    (root / "manifest.json").write_text(
        json.dumps({"institution": "station", "schema": 1, "works": []}), encoding="utf8"
    )
    operator = secrets.token_urlsafe(32)
    auth = {"Authorization": "Bearer " + operator}
    with ExitStack() as cleanup:
        for service in ("library_worker", "review_push"):
            cleanup.enter_context(patch(f"institution.{service}.start"))
        app = create_app(root, root / "workspace.sqlite", operator, "station")
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        origin = serve(cleanup, app)

        with sync_playwright() as playwright, chromium(playwright) as browser:
            context = browser.new_context()
            context.add_init_script(
                "sessionStorage.setItem('cueporchOperator', " + json.dumps(operator) + ");"
            )
            page = context.new_page()
            page.set_default_timeout(15000)
            studio_first, deck_first = create_event(page, origin, auth, "First recovery")
            studio_second, _deck_second = create_event(page, origin, auth, "Second recovery")

            page.goto(studio_first)
            scenes = open_scenes(page)
            status = scenes.locator("#studioSceneStatus")
            notice = scenes.locator("#studioDraftNotice")
            scenes.get_by_label("Scene template").select_option(label="Opening title")
            scenes.get_by_role("button", name="Add scene", exact=True).click()
            expect(status).to_have_text("Scenes saved.")
            expect(scenes.get_by_role("button", name="Opening title", exact=True)).to_be_visible()

            scenes.get_by_label("Title subtitle").fill("Rehearsal notes")
            scenes.get_by_label("Graphic color", exact=True).fill("#ab2424")
            expect(notice).to_be_visible()
            published = page.request.get(deck_first, headers=auth).json()
            assert published["scenes"][0]["subtitle"] != "Rehearsal notes"
            assert published["brand"]["primary"] != "#ab2424"

            page.reload()
            scenes = open_scenes(page)
            notice = scenes.locator("#studioDraftNotice")
            expect(scenes.get_by_label("Title subtitle")).to_have_value("Rehearsal notes")
            expect(scenes.get_by_label("Graphic color", exact=True)).to_have_value("#ab2424")
            expect(notice).to_be_visible()
            expect(notice).to_contain_text("restored in this tab")
            keys = draft_keys(page)
            assert len(keys) == 1
            draft_key = keys[0]
            assert deck_first.removeprefix(origin) in draft_key

            # A separate tab on the same event must not inherit the first tab's draft.
            other = context.new_page()
            other.set_default_timeout(15000)
            try:
                other.goto(studio_first)
                other_scenes = open_scenes(other)
                expect(other_scenes.locator("#studioDraftNotice")).to_be_hidden()
                other_scenes.get_by_role("button", name="Opening title", exact=True).click()
                expect(other_scenes.get_by_label("Title subtitle")).to_have_value("")
                expect(other_scenes.get_by_label("Graphic color", exact=True)).not_to_have_value("#ab2424")
            finally:
                other.close()

            # Another event in the same tab must not see the first event's draft.
            page.goto(studio_second)
            scenes = open_scenes(page)
            notice = scenes.locator("#studioDraftNotice")
            expect(notice).to_be_hidden()
            scenes.get_by_label("Scene template").select_option(label="Opening title")
            scenes.get_by_role("button", name="Add scene", exact=True).click()
            expect(scenes.get_by_role("button", name="Opening title", exact=True)).to_be_visible()
            expect(scenes.get_by_label("Title subtitle")).to_have_value("")
            expect(scenes.get_by_label("Graphic color", exact=True)).not_to_have_value("#ab2424")

            # Browser navigation back in the same tab restores the first event's draft.
            page.go_back(wait_until="load")
            scenes = open_scenes(page)
            notice = scenes.locator("#studioDraftNotice")
            expect(scenes.get_by_label("Title subtitle")).to_have_value("Rehearsal notes")
            expect(scenes.get_by_label("Graphic color", exact=True)).to_have_value("#ab2424")
            expect(notice).to_contain_text("restored in this tab")

            # Saving the brand clears only the brand draft; the scene draft remains.
            with page.expect_response(lambda response: response.url == deck_first
                                      and response.request.method == "PUT") as saved_brand:
                scenes.get_by_role("button", name="Save brand", exact=True).click()
            assert saved_brand.value.ok
            page.wait_for_function(
                "key => !('brand' in JSON.parse(sessionStorage.getItem(key) || '{}'))",
                arg=draft_key,
            )
            stored = page.evaluate("key => JSON.parse(sessionStorage.getItem(key) || '{}')", draft_key)
            assert len(stored) == 1 and "brand" not in stored
            expect(notice).to_be_visible()
            expect(scenes.get_by_label("Title subtitle")).to_have_value("Rehearsal notes")

            # Saving the scene clears the remaining draft and removes the storage key.
            with page.expect_response(lambda response: response.url == deck_first
                                      and response.request.method == "PUT") as saved_scene:
                scenes.get_by_role("button", name="Save scene", exact=True).click()
            assert saved_scene.value.ok
            page.wait_for_function("key => sessionStorage.getItem(key) === null", arg=draft_key)
            expect(notice).to_be_hidden()
            expect(scenes.locator("#studioSceneStatus")).to_have_text("Scenes saved.")
            published = page.request.get(deck_first, headers=auth).json()
            assert published["scenes"][0]["subtitle"] == "Rehearsal notes"
            assert published["brand"]["primary"] == "#ab2424"

            page.reload()
            scenes = open_scenes(page)
            notice = scenes.locator("#studioDraftNotice")
            scenes.get_by_role("button", name="Opening title", exact=True).click()
            expect(scenes.get_by_label("Title subtitle")).to_have_value("Rehearsal notes")
            expect(scenes.get_by_label("Graphic color", exact=True)).to_have_value("#ab2424")
            expect(notice).to_be_hidden()

            # An explicit discard clears the draft and resets the form to the server deck.
            scenes.get_by_label("Title subtitle").fill("Discard this draft")
            expect(notice).to_be_visible()
            page.reload()
            scenes = open_scenes(page)
            notice = scenes.locator("#studioDraftNotice")
            expect(scenes.get_by_label("Title subtitle")).to_have_value("Discard this draft")
            expect(notice).to_contain_text("restored in this tab")
            scenes.get_by_role("button", name="Discard unsaved edits", exact=True).click()
            expect(notice).to_be_hidden()
            expect(scenes.get_by_label("Title subtitle")).to_have_value("Rehearsal notes")
            assert draft_keys(page) == []
            published = page.request.get(deck_first, headers=auth).json()
            assert published["scenes"][0]["subtitle"] == "Rehearsal notes"
