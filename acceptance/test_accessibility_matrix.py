"""Keyboard-only and screen-reader matrix across public, review and watch surfaces."""

from contextlib import ExitStack
import json
from secrets import token_hex, token_urlsafe

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from axe_accessibility import scan
from browser import chromium
from installed_accessibility import (
    _assert_semantic_scope,
    _assert_visible_focus,
    _scan_scope,
    _tab_until,
)
from installed_audio_tracks import make_media
from institution import create_app
from test_drive_import import QuietHandler, service_worker


def _build_app(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    media = make_media(tmp_path / "original.mp4", 440, video=True)
    dub = make_media(tmp_path / "dub.wav", 880)
    collection = tmp_path / "collection"
    (collection / "objects").mkdir(parents=True)
    (collection / "manifest.json").write_text(
        '{"institution":"station","schema":1,"works":[]}', encoding="utf8"
    )
    operator = token_urlsafe(32)
    auth = {"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1"}
    app = create_app(collection, tmp_path / "station.sqlite", operator, "station")
    client = app.test_client()
    privacy = {"visibility": "public", "embed": "anywhere", "domains": [], "download": False}
    with media.open("rb") as source:
        uploaded = client.post("/api/library/uploads", headers=auth, data={
            "file": (source, media.name), "upload_id": token_hex(16),
            "privacy": json.dumps(privacy),
        })
    assert uploaded.status_code == 201, uploaded.get_data(as_text=True)
    uid = uploaded.get_json()["id"]
    work = f"/api/library/work/{uid}"
    languages = work + "/languages"
    version = client.get(languages, headers=auth).get_json()["version"]
    captions = tmp_path / "captions.vtt"
    captions.write_bytes(
        b"WEBVTT\n\n00:00:00.200 --> 00:00:03.000\nAccessible caption fixture\n"
    )
    for path, endpoint, fields in (
        (captions, languages, {"language": "en", "kind": "captions"}),
        (dub, work + "/audio-tracks", {"language": "es", "kind": "dubbed"}),
    ):
        with path.open("rb") as stream:
            response = client.post(endpoint, headers=auth, data={
                "version": version, "track": (stream, path.name), **fields,
            })
        assert response.status_code in (200, 201), response.get_data(as_text=True)
    appearance = work + "/appearance/watch"
    settings = client.get(appearance, headers=auth).get_json()["settings"]
    saved = client.put(appearance, headers=auth, json=settings)
    assert saved.status_code == 200, saved.get_data(as_text=True)
    review = client.post(
        f"/api/library/work/{uid}/review-links", headers=auth,
        json={"name": "Keyboard review"},
    )
    assert review.status_code == 201, review.get_data(as_text=True)
    return app, operator, uid, review.get_json()["path"]


def _assert_skip_link(page, label):
    page.keyboard.press("Tab")
    focused = page.evaluate(
        """() => {
            const element = document.activeElement;
            return element ? {className: element.className, id: element.id} : null;
        }"""
    )
    assert focused and "skip-link" in focused["className"], (
        f"{label}: skip link is not the first keyboard stop: {focused}"
    )
    _assert_visible_focus(page, f"{label} skip link")
    page.keyboard.press("Enter")
    assert page.evaluate("document.activeElement.id") == "main-content", (
        f"{label}: skip link did not move keyboard focus to main content"
    )


def test_keyboard_and_screen_reader_matrix(tmp_path, monkeypatch):
    app, operator, uid, review_path = _build_app(tmp_path, monkeypatch)
    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        cleanup.enter_context(service_worker(server))
        base = f"http://127.0.0.1:{server.server_port}"
        with sync_playwright() as playwright, chromium(playwright) as browser:
            context = browser.new_context(locale="en-US")
            operator_page = context.new_page()
            operator_page.add_init_script(
                f"sessionStorage.setItem('cueporchOperator', {json.dumps(operator)})"
            )

            assert operator_page.goto(base + "/operator").ok
            operator_page.wait_for_load_state("load")
            _assert_skip_link(operator_page, "operator console")
            _assert_semantic_scope(operator_page, "main", "operator console")

            assert operator_page.goto(base + "/operator/migration").ok
            operator_page.wait_for_load_state("load")
            _assert_skip_link(operator_page, "Vimeo migration screen")
            _assert_semantic_scope(operator_page, "main", "Vimeo migration screen")

            catalog_page = context.new_page()
            assert catalog_page.goto(base + "/watch").ok
            catalog_page.wait_for_load_state("load")
            _assert_skip_link(catalog_page, "public catalog")
            _assert_semantic_scope(catalog_page, "main", "public catalog")

            review_page = context.new_page()
            assert review_page.goto(base + review_path).ok
            review_page.wait_for_load_state("load")
            expect(review_page.locator("main.review-page")).to_be_visible()
            _assert_semantic_scope(review_page, "main", "review page")
            review_page.keyboard.press("Tab")
            _assert_visible_focus(review_page, "review page first keyboard stop")

            watch_page = context.new_page()
            assert watch_page.goto(f"{base}/watch/work/{uid}").ok
            expect(watch_page.locator("video")).to_be_visible()
            watch_page.wait_for_load_state("load")
            semantics = _scan_scope(watch_page, "body")
            assert semantics["title"].strip()
            assert semantics["lang"].strip()
            assert semantics["h1Count"] == 1, semantics
            assert not semantics["unnamed"], semantics["unnamed"]
            assert not semantics["unlabeledFields"], semantics["unlabeledFields"]
            assert not semantics["duplicateIds"], semantics["duplicateIds"]

            video = watch_page.locator("video")
            assert video.get_attribute("aria-label"), "player video has no accessible name"
            play = watch_page.get_by_role("button", name="Play", exact=True)
            expect(play).to_be_visible()
            expect(watch_page.get_by_role("slider", name="Position")).to_be_visible()
            expect(watch_page.get_by_role("button", name="Mute", exact=True)).to_be_visible()
            expect(watch_page.get_by_role("slider", name="Volume")).to_be_visible()
            captions = watch_page.get_by_role("combobox", name="Captions", exact=True)
            audio = watch_page.get_by_role("combobox", name="Audio track", exact=True)
            expect(captions).to_be_visible()
            expect(audio).to_be_visible()
            expect(watch_page.get_by_role("combobox", name="Speed", exact=True)).to_be_visible()
            assert captions.locator("option").all_inner_texts() == ["Off", "en"]
            audio_options = audio.locator("option").all_inner_texts()
            assert audio_options[0] == "Original audio" and any(
                "es" in option for option in audio_options[1:]
            ), audio_options

            video.evaluate("video => { video.muted = true; }")
            _tab_until(
                watch_page,
                "() => document.activeElement.matches('[data-control=\"play\"]')",
                description="archive play button",
            )
            _assert_visible_focus(watch_page, "archive play button")
            watch_page.keyboard.press("Enter")
            watch_page.wait_for_function("document.querySelector('video').paused === false")
            watch_page.keyboard.press("Enter")
            watch_page.wait_for_function("document.querySelector('video').paused === true")

            _tab_until(
                watch_page,
                "() => document.activeElement.matches('[data-control=\"captions\"]')",
                description="captions menu",
            )
            watch_page.keyboard.press("ArrowDown")
            expect(captions).to_have_value("0")
            watch_page.wait_for_function("document.querySelector('video').textTracks[0].mode === 'showing'")
            watch_page.keyboard.press("Tab")
            assert watch_page.evaluate(
                "document.activeElement.matches('[data-archive-audio] select')"
            ), "audio track menu does not follow the captions menu in keyboard order"
            watch_page.keyboard.press("ArrowDown")
            expect(audio).to_have_value("dubbed:es")
            expect(audio).to_be_enabled()
            assert watch_page.evaluate(
                "document.activeElement.matches('[data-archive-audio] select')"
            )

            _tab_until(
                watch_page,
                "() => document.activeElement.matches('[data-share-open=\"shareDialog\"]')",
                description="share video button",
            )
            _assert_visible_focus(watch_page, "share video button")
            watch_page.keyboard.press("Enter")
            dialog = watch_page.locator("#shareDialog")
            expect(dialog).to_be_visible()
            assert watch_page.evaluate(
                "document.activeElement && document.activeElement.closest('#shareDialog') !== null"
            ), "share dialog did not move focus inside the dialog"
            share_dialog = watch_page.get_by_role("dialog", name="Share video")
            expect(share_dialog).to_be_visible()
            for name in ("Email", "Bluesky", "Threads", "Pinterest", "Reddit", "WhatsApp", "Text message"):
                expect(share_dialog.get_by_role("link", name=name, exact=True)).to_be_visible()
            email = share_dialog.get_by_role("link", name="Email", exact=True).get_attribute("href")
            assert email.startswith("mailto:?subject=original&body=original%20"), email
            assert f"/watch/work/{uid}" in email, email
            scan(watch_page, "share dialog")
            for index in range(12):
                watch_page.keyboard.press("Tab")
                state = watch_page.evaluate(
                    """() => {
                        const element = document.activeElement;
                        return {
                            tag: element ? element.tagName : null,
                            id: element ? element.id : null,
                            name: element ? element.getAttribute("aria-label") || element.textContent.trim().slice(0, 40) : null,
                            inDialog: Boolean(element && element.closest("#shareDialog")),
                        };
                    }"""
                )
                assert state["inDialog"], (
                    f"keyboard focus escaped the modal share dialog on Tab {index + 1}: {state}"
                )
            watch_page.keyboard.press("Shift+Tab")
            assert watch_page.evaluate(
                "document.activeElement && document.activeElement.closest('#shareDialog') !== null"
            )
            watch_page.keyboard.press("Escape")
            expect(dialog).not_to_be_visible()
            assert watch_page.evaluate(
                "document.activeElement.matches('[data-share-open=\"shareDialog\"]')"
            ), "closing the share dialog did not restore focus to its opener"
