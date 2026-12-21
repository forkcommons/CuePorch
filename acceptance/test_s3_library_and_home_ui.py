"""Verify CuePorch 0.9.0 S3 Vimeo-grade Video Library & Studio Home Dashboard."""

from contextlib import ExitStack
import json
import secrets
import subprocess
from threading import Thread
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from axe_accessibility import scan, summary
from browser import chromium
from cueporch import checksum, work_id
from institution import create_app


INSTITUTION = "Studio Station"
TEAM_MARKER = {"X-CuePorch-Team": "1"}
OWNER_EMAIL = "owner@studio.local"
OWNER_PASSWORD = "Studio-Owner-Password-2026!"


def _make_jpeg_poster(path, color: str) -> tuple[str, int]:
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color={color}:s=320x180",
            "-frames:v",
            "1",
            "-update",
            "1",
            str(path),
        ],
        check=True,
    )
    return checksum(path), path.stat().st_size


def _make_studio_app(tmp_path, cleanup):
    for worker in ("library_worker", "library_caption_jobs", "review_push"):
        cleanup.enter_context(patch(f"institution.{worker}.start"))
    cleanup.enter_context(patch.dict("os.environ", {"CUEPORCH_PUBLIC_URL": ""}, clear=False))
    collection = tmp_path / "collection"
    objects = collection / "objects"
    objects.mkdir(parents=True)

    poster_a_tmp = tmp_path / "poster_a.jpg"
    poster_b_tmp = tmp_path / "poster_b.jpg"
    digest_a, bytes_a = _make_jpeg_poster(poster_a_tmp, "#0f5c63")
    digest_b, bytes_b = _make_jpeg_poster(poster_b_tmp, "#1d3557")
    poster_a_tmp.replace(objects / digest_a)
    poster_b_tmp.replace(objects / digest_b)

    uid_public = work_id(INSTITUTION, "cueporch-upload", "city-council-001")
    uid_private = work_id(INSTITUTION, "cueporch-upload", "studio-draft-002")

    works = [
        {
            "id": uid_public,
            "source_id": "city-council-001",
            "title": "City Council Meeting",
            "asset_type": "video",
            "provider": "cueporch-upload",
            "disposition": "playback copy only",
            "source_url": "",
            "source_privacy": "public",
            "source_embed_policy": "anywhere",
            "source_creator": "Scott Studio",
            "duration_seconds": 125,
            "library_added_at": "2026-12-20T18:00:00+00:00",
            "poster": digest_a,
            "files": [
                {"role": "poster", "format": "jpg", "sha256": digest_a, "bytes": bytes_a},
            ],
        },
        {
            "id": uid_private,
            "source_id": "studio-draft-002",
            "title": "Behind the Scenes Draft",
            "asset_type": "video",
            "provider": "cueporch-upload",
            "disposition": "owner file needed",
            "source_url": "",
            "source_privacy": "private",
            "source_embed_policy": "disabled",
            "source_creator": "Alex Producer",
            "duration_seconds": 42,
            "library_added_at": "2026-12-19T15:00:00+00:00",
            "poster": digest_b,
            "files": [
                {"role": "poster", "format": "jpg", "sha256": digest_b, "bytes": bytes_b},
            ],
        },
    ]

    (collection / "manifest.json").write_text(
        json.dumps({"schema": 1, "institution": INSTITUTION, "works": works}),
        encoding="utf-8",
    )
    operator_key = secrets.token_urlsafe(32)
    app = create_app(collection, tmp_path / "studio.sqlite", operator_key, INSTITUTION)
    for name, stop in list(app.extensions.items()):
        if name.startswith("stop_") and callable(stop):
            cleanup.callback(stop)
    return app, operator_key, uid_public, uid_private


def _seed_owner_and_routes(app, operator_key: str, uid_public: str):
    operator = app.test_client()
    headers = TEAM_MARKER | {"Authorization": "Bearer " + operator_key}
    invited = operator.post(
        "/api/team/invitations",
        headers=headers,
        json={"email": OWNER_EMAIL, "role": "admin"},
    )
    assert invited.status_code == 201, invited.get_data(as_text=True)
    token = invited.get_json()["path"].split("#", 1)[1]
    member_client = app.test_client()
    joined = member_client.post(
        "/api/team/join",
        headers=TEAM_MARKER,
        json={"invitation": token, "name": "Studio Owner", "password": OWNER_PASSWORD},
    )
    assert joined.status_code == 201, joined.get_data(as_text=True)
    member_id = joined.get_json()["id"]
    promoted = operator.put(
        f"/api/team/owner/{member_id}",
        headers=headers,
        json={"previous": None},
    )
    assert promoted.status_code == 204, promoted.get_data(as_text=True)

    # Seed a public route + privacy entry so the Watch URL & embed snippet populate in the inspector.
    routed = operator.put(
        f"/api/routes/meeting/{uid_public}",
        headers=headers,
        json={
            "revision": "s3-fixture",
            "destination": "https://media.example/videos/embed/s3-fixture",
            "public_authorized": True,
            "public_record": True,
        },
    )
    assert routed.status_code == 200, routed.get_data(as_text=True)

    # Seed one folder for rail visuals.
    folder = operator.post(
        "/api/library/folders",
        headers=headers,
        json={"name": "Civic Meetings", "color": "#0f5c63", "parent": None},
    )
    assert folder.status_code == 201, folder.get_data(as_text=True)


def _sign_in_owner(page, base: str):
    page.goto(base + "/team/members")
    expect(page.locator("#teamOwnerSignIn")).to_be_visible()
    page.get_by_label("Email", exact=True).fill(OWNER_EMAIL)
    page.get_by_label("Password", exact=True).fill(OWNER_PASSWORD)
    page.locator("#teamOwnerSignIn button[type=submit]").first.click()
    expect(page.locator("#teamManagement")).to_be_visible()


def _wait_images_loaded(page, selector: str, expected_count: int):
    imgs = page.locator(selector)
    expect(imgs).to_have_count(expected_count)
    page.wait_for_function(
        """sel => {
            const nodes = Array.from(document.querySelectorAll(sel));
            return nodes.length > 0 && nodes.every(img => img.complete && img.naturalWidth > 0);
        }""",
        arg=selector,
    )


def test_s3_library_grid_inspector_and_studio_home(tmp_path):
    with ExitStack() as cleanup:
        app, operator_key, uid_public, _uid_private = _make_studio_app(tmp_path, cleanup)
        _seed_owner_and_routes(app, operator_key, uid_public)
        server = make_server("127.0.0.1", 0, app, threaded=True)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        cleanup.callback(server.server_close)
        cleanup.callback(thread.join)
        cleanup.callback(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"

        with sync_playwright() as pw, chromium(pw) as browser:
            axe_results = []

            # --- Desktop 1280x800 Light & Dark ---
            ctx = browser.new_context(
                viewport={"width": 1280, "height": 800},
                locale="en-US",
                color_scheme="light",
            )
            page = ctx.new_page()
            console_errors = []
            page_errors = []
            page.on(
                "console",
                lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
            )
            page.on("pageerror", lambda err: page_errors.append(str(err)))

            _sign_in_owner(page, base)

            # (a) Studio Home (/operator) - Light Mode
            page.goto(base + "/operator", wait_until="networkidle")
            expect(page.locator("#workspaceHomeData")).to_be_visible()
            for label in ("+ Upload video", "Record", "Host an event", "Import from Vimeo", "Create showcase"):
                expect(page.locator(".workspace-home-actions")).to_contain_text(label)
            expect(page.locator("#homePlaybackSummary > div")).to_have_count(3)
            expect(page.locator("#homeRecentWorks .studio-home-work-card")).to_have_count(2)
            _wait_images_loaded(page, "#homeRecentWorks .studio-thumb-img", 2)
            expect(page.locator("#homeRecentWorks")).to_contain_text("2:05")
            expect(page.locator("#homeRecentWorks")).to_contain_text("0:42")
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), (
                "/operator light desktop overflow"
            )
            axe_results.append(scan(page, "/operator (light)"))

            # (b) Video Library (/operator/library) - Light Mode List & Grid + Inspector
            page.goto(base + "/operator/library", wait_until="networkidle")
            expect(page.locator("#library")).to_be_visible()
            expect(page.locator("#folderTree")).to_contain_text("Civic Meetings")
            expect(page.locator("#view")).to_have_value("list")
            expect(page.locator("#viewListBtn")).to_have_attribute("aria-pressed", "true")
            expect(page.locator("#viewGridBtn")).to_have_attribute("aria-pressed", "false")
            expect(page.locator("#items tr")).to_have_count(2)
            _wait_images_loaded(page, "#items .studio-thumb-img", 2)

            # Switch to Grid view via segmented toggle
            page.locator("#viewGridBtn").click()
            expect(page.locator("#view")).to_have_value("grid")
            expect(page.locator("#viewGridBtn")).to_have_attribute("aria-pressed", "true")
            expect(page.locator("#workTable")).to_have_attribute("data-view", "grid")
            _wait_images_loaded(page, "#items .studio-thumb-img", 2)
            expect(page.locator("#items")).to_contain_text("2:05")
            expect(page.locator("#items")).to_contain_text("0:42")
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), (
                "/operator/library grid light desktop overflow"
            )
            axe_results.append(scan(page, "/operator/library grid (light)"))

            # Bulk selection bar toggles state cleanly
            expect(page.locator("#libraryBulkBar")).to_have_attribute("data-has-selection", "false")
            expect(page.locator("#librarySelectedCount")).to_have_text("0 selected")
            page.get_by_label("Select City Council Meeting").check()
            expect(page.locator("#libraryBulkBar")).to_have_attribute("data-has-selection", "true")
            expect(page.locator("#librarySelectedCount")).to_have_text("1 selected")
            page.get_by_label("Select City Council Meeting").uncheck()
            expect(page.locator("#libraryBulkBar")).to_have_attribute("data-has-selection", "false")

            # Open right slide-over Video Detail Inspector
            page.get_by_role("button", name="Inspect City Council Meeting").click()
            inspector = page.locator("#libraryInspector")
            expect(inspector).to_be_visible()
            expect(page.locator("#inspectorTitle")).to_have_text("City Council Meeting")
            expect(page.locator("#inspectorDuration")).to_have_text("2:05")
            _wait_images_loaded(page, "#inspectorPoster", 1)
            expect(page.locator("#inspectorWatchUrl")).to_have_value(
                f"{base}/watch/meeting/{uid_public}"
            )
            expect(page.locator("#inspectorCopyWatch")).to_be_enabled()
            page.locator("#inspectorCopyWatch").click()
            expect(page.locator("#inspectorStatus")).not_to_be_empty()
            axe_results.append(scan(page, "/operator/library inspector (light)"))

            # Escape closes the inspector
            page.keyboard.press("Escape")
            expect(inspector).to_be_hidden()

            # Switch to Dark Mode and re-verify both surfaces + axe
            page.locator("[data-interface-theme-toggle]").click()
            expect(page.locator("html")).to_have_attribute("data-interface-theme", "dark")
            expect(page.locator("#workTable")).to_have_attribute("data-view", "grid")
            page.wait_for_timeout(300)
            axe_results.append(scan(page, "/operator/library grid (dark)"))

            page.get_by_role("button", name="Inspect City Council Meeting").click()
            expect(inspector).to_be_visible()
            axe_results.append(scan(page, "/operator/library inspector (dark)"))
            page.locator("#inspectorClose").click()
            expect(inspector).to_be_hidden()

            page.goto(base + "/operator", wait_until="networkidle")
            expect(page.locator("html")).to_have_attribute("data-interface-theme", "dark")
            expect(page.locator("#homeRecentWorks .studio-home-work-card")).to_have_count(2)
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), (
                "/operator dark desktop overflow"
            )
            axe_results.append(scan(page, "/operator (dark)"))

            # Verify List view toggle syncs back cleanly
            page.goto(base + "/operator/library", wait_until="networkidle")
            page.locator("#viewGridBtn").click()
            expect(page.locator("#workTable")).to_have_attribute("data-view", "grid")
            page.locator("#viewListBtn").click()
            expect(page.locator("#view")).to_have_value("list")
            expect(page.locator("#workTable")).to_have_attribute("data-view", "list")

            report = summary(axe_results)
            assert all(not item["violations"] for item in report), report
            non_favicon = [e for e in console_errors if "404 (NOT FOUND)" not in e]
            assert not non_favicon, f"Desktop console errors: {non_favicon}"
            assert not page_errors, f"Desktop page errors: {page_errors}"
            ctx.close()

            # --- Mobile 390x844: zero horizontal overflow on Home & Library ---
            mobile_ctx = browser.new_context(viewport={"width": 390, "height": 844}, locale="en-US")
            mobile_page = mobile_ctx.new_page()
            mobile_console = []
            mobile_errors = []
            mobile_page.on(
                "console",
                lambda msg: mobile_console.append(msg.text) if msg.type == "error" else None,
            )
            mobile_page.on("pageerror", lambda err: mobile_errors.append(str(err)))
            _sign_in_owner(mobile_page, base)
            for path in ("/operator", "/operator/library"):
                mobile_page.goto(base + path, wait_until="networkidle")
                assert mobile_page.evaluate(
                    "document.documentElement.scrollWidth <= window.innerWidth"
                ), f"{path}: mobile horizontal overflow"
            expect(mobile_page.locator("#library")).to_be_visible()
            mobile_page.locator("#viewGridBtn").click()
            expect(mobile_page.locator("#workTable")).to_have_attribute("data-view", "grid")
            assert mobile_page.evaluate(
                "document.documentElement.scrollWidth <= window.innerWidth"
            ), "/operator/library grid: mobile horizontal overflow"
            mobile_non_favicon = [e for e in mobile_console if "404 (NOT FOUND)" not in e]
            assert not mobile_non_favicon, f"Mobile console errors: {mobile_non_favicon}"
            assert not mobile_errors, f"Mobile page errors: {mobile_errors}"
            mobile_ctx.close()
