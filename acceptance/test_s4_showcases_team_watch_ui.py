"""Verify CuePorch 0.9.0 S4 Showcases card grid, Team hub, and 70/30 Watch page UI."""

from contextlib import ExitStack
import json
import os
from pathlib import Path
import secrets
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from axe_accessibility import scan, summary
from browser import chromium
from institution import create_app
from media_tools import LOCAL_FFMPEG, run_media
from test_drive_import import QuietHandler, service_worker


TEAM_MARKER = {"X-CuePorch-Team": "1"}
OWNER_EMAIL = "owner@studio.local"
OWNER_PASSWORD = "Studio-Owner-Password-2026!"
EDITOR_EMAIL = "editor@studio.local"


def _make_clip(path, color="0x1f5c6e"):
    converted = run_media(
        [*LOCAL_FFMPEG, "-v", "error", "-f", "lavfi",
         "-i", f"color=c={color}:s=320x180:r=4:d=2",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-threads", "1", str(path)],
        timeout=20,
    )
    assert converted.returncode == 0, converted.stderr


def _upload(client, auth, path, title, *, visibility="public", description=""):
    privacy = {"visibility": visibility, "embed": "anywhere", "domains": [], "download": True}
    with path.open("rb") as stream:
        res = client.post(
            "/api/library/uploads",
            headers=auth,
            data={
                "file": (stream, f"{title}.mp4"),
                "upload_id": secrets.token_hex(16),
                "privacy": json.dumps(privacy),
            },
        )
    assert res.status_code == 201, res.get_data(as_text=True)
    uid = res.get_json()["id"]
    details_url = f"/api/library/work/{uid}/details"
    details = client.get(details_url, headers=auth).get_json()
    saved = client.put(
        details_url,
        headers=auth,
        json=details | {"description": description, "categories": ["Government"], "tags": ["civic"]},
    )
    assert saved.status_code == 200, saved.get_data(as_text=True)
    return uid


def _create_showcase(client, auth, slug, title, *, visibility, videos, description=""):
    created = client.post("/api/showcases", headers=auth)
    assert created.status_code == 201, created.get_data(as_text=True)
    record = created.get_json()
    res = client.put(
        f"/api/showcases/{record['id']}",
        headers=auth,
        json={
            "revision": record["revision"],
            "slug": slug,
            "settings": record["settings"] | {
                "title": title,
                "description": description,
                "visibility": visibility,
                "videos": list(videos),
            },
        },
    )
    assert res.status_code == 200, res.get_data(as_text=True)
    return res.get_json()


def _create_owner_and_invite(app, operator_key):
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

    pending = operator.post(
        "/api/team/invitations",
        headers=headers,
        json={"email": EDITOR_EMAIL, "role": "contributor"},
    )
    assert pending.status_code == 201, pending.get_data(as_text=True)


def _sign_in_owner(page, base):
    page.goto(base + "/team/members")
    expect(page.locator("#teamOwnerSignIn")).to_be_visible()
    page.get_by_label("Email", exact=True).fill(OWNER_EMAIL)
    page.get_by_label("Password", exact=True).fill(OWNER_PASSWORD)
    page.locator("#teamOwnerSignIn button[type=submit]").first.click()
    expect(page.locator("#teamManagement")).to_be_visible()


def _maybe_shot(page, name):
    shot_dir = os.environ.get("CUEPORCH_S4_SCREENSHOT_DIR")
    if shot_dir:
        Path(shot_dir).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(shot_dir) / name), full_page=False)


def test_s4_showcases_team_and_watch_ui(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_AUTO_BACKFILL_POSTERS", "0")

    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text(
        json.dumps({"schema": 1, "institution": "Longmont Media", "works": []}),
        encoding="utf-8",
    )
    operator_key = secrets.token_urlsafe(32)
    auth = TEAM_MARKER | {"Authorization": "Bearer " + operator_key}

    with ExitStack() as cleanup:
        for worker in ("library_worker", "library_caption_jobs", "review_push"):
            cleanup.enter_context(patch(f"institution.{worker}.start", return_value=lambda: None))
        app = create_app(root, tmp_path / "station.sqlite", operator_key, "Longmont Media")
        for name, stop in list(app.extensions.items()):
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)

        client = app.test_client()
        _create_owner_and_invite(app, operator_key)

        clip_a = tmp_path / "a.mp4"
        clip_b = tmp_path / "b.mp4"
        _make_clip(clip_a, "0x1d5f70")
        _make_clip(clip_b, "0x6b3a2e")
        uid_1 = _upload(
            client, auth, clip_a, "City Council Recap",
            description="Full coverage of this week's municipal council hearing.",
        )
        uid_2 = _upload(
            client, auth, clip_b, "Community Weather Update",
            description="Weekly local forecast and storm preparation notes.",
        )
        civic = _create_showcase(
            client, auth, "civic-highlights", "Civic Highlights",
            visibility="public", videos=[uid_1, uid_2],
            description="Curated municipal briefings.",
        )
        draft = _create_showcase(
            client, auth, "draft-reel", "Draft Reel",
            visibility="private", videos=[],
            description="Work in progress.",
        )

        server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        cleanup.enter_context(service_worker(server))
        base = f"http://127.0.0.1:{server.server_port}"

        with sync_playwright() as playwright, chromium(playwright) as browser:
            axe_results = []

            # --- Desktop 1280x800 Light & Dark + Axe WCAG 2.2 AA ---
            ctx = browser.new_context(viewport={"width": 1280, "height": 800}, locale="en-US", color_scheme="light")
            page = ctx.new_page()
            console_errors = []
            page_errors = []
            page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
            page.on("pageerror", lambda err: page_errors.append(str(err)))

            # Logged-out sign-in card check
            assert page.goto(base + "/team/members").ok
            expect(page.locator("#teamOwnerSignIn")).to_be_visible()
            expect(page.locator("#teamOperatorRecoveryDisclosure")).not_to_have_js_property("open", True)
            axe_results.append(scan(page, "/team/members signed-out (light)"))

            # (b) Signed-in Team Members Hub
            _sign_in_owner(page, base)
            page.wait_for_load_state("networkidle")
            email_box = page.locator("#teamInvite input[name='email']").bounding_box()
            role_box = page.locator("#teamInvite select[name='role']").bounding_box()
            submit_box = page.locator("#teamInvite .team-invite-submit").bounding_box()
            assert abs(email_box["y"] - role_box["y"]) < 10, f"Invite role misaligned: {email_box} vs {role_box}"
            assert abs(role_box["y"] - submit_box["y"]) < 10, f"Invite submit misaligned: {role_box} vs {submit_box}"
            assert email_box["x"] < role_box["x"] < submit_box["x"], (
                f"Invite bar controls not left-to-right: {email_box}, {role_box}, {submit_box}"
            )
            expect(page.locator("#teamMemberList .team-member-row")).to_have_count(1)
            expect(page.locator("#teamMemberList .team-member-avatar").first).to_have_text("SO")
            expect(page.locator("#teamMemberList .team-role-pill--owner")).to_have_text("Owner")
            expect(page.locator("#teamInvitations .team-invite-row-item")).to_have_count(1)
            expect(page.locator("#teamInvitations .team-role-pill--contributor")).to_have_text("Contributor")
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), "Team light overflow"
            _maybe_shot(page, "s4-team-light-1280.png")
            axe_results.append(scan(page, "/team/members (light)"))

            # (a) Showcases visual 16:9 card grid
            assert page.goto(base + "/operator/showcases").ok
            page.wait_for_load_state("networkidle")
            expect(page.locator("#showcaseWorkspace")).to_be_visible()
            cards = page.locator("#showcaseCardGrid .showcase-card")
            expect(cards).to_have_count(2)

            civic_card = page.locator(f".showcase-card[data-showcase-id='{civic['id']}']")
            expect(civic_card.locator(".showcase-count-pill")).to_have_text("2 videos")
            expect(civic_card.locator(".showcase-visibility-pill")).to_have_text("Public")
            expect(civic_card.get_by_role("button", name=f"Copy link for Civic Highlights")).to_be_visible()
            civic_img = civic_card.locator(".showcase-card-thumb img")
            expect(civic_img).to_be_visible()
            natural_w = civic_img.evaluate("el => el.complete ? el.naturalWidth : 0")
            assert natural_w > 0, "Civic Highlights showcase cover image failed to load"
            img_box = civic_img.bounding_box()
            ratio = img_box["width"] / img_box["height"]
            assert 1.65 <= ratio <= 1.9, f"Expected 16:9 showcase card image, got {ratio}"

            draft_card = page.locator(f".showcase-card[data-showcase-id='{draft['id']}']")
            expect(draft_card.locator(".showcase-count-pill")).to_have_text("0 videos")
            expect(draft_card.locator(".showcase-visibility-pill")).to_have_text("Private")
            expect(draft_card.locator(".showcase-card-placeholder")).to_be_visible()

            _maybe_shot(page, "s4-showcases-light-1280.png")
            draft_card.locator(".showcase-card-edit").click()
            expect(page.locator("#showcaseList")).to_have_value(draft["id"])
            expect(page.locator("#showcaseSetup")).to_be_visible()
            expect(draft_card).to_have_class(r"showcase-card is-selected")
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), "Showcases light overflow"
            axe_results.append(scan(page, "/operator/showcases (light)"))

            # (c) Watch page 70/30 desktop split (light mode)
            assert page.goto(f"{base}/watch/work/{uid_1}").ok
            page.wait_for_load_state("networkidle")
            expect(page.locator("html")).to_have_css("background-color", "rgb(245, 245, 238)")
            expect(page.locator("body")).to_have_css("background-color", "rgba(0, 0, 0, 0)")
            primary_box = page.locator(".watch-primary-col").bounding_box()
            rail_box = page.locator(".watch-side-rail").bounding_box()
            assert rail_box["x"] >= primary_box["x"] + primary_box["width"] - 2, (
                f"Expected right rail beside primary column: primary={primary_box}, rail={rail_box}"
            )
            assert abs(rail_box["y"] - primary_box["y"]) < 16, (
                f"Expected right rail aligned to top of primary column: primary={primary_box}, rail={rail_box}"
            )
            split_ratio = primary_box["width"] / (primary_box["width"] + rail_box["width"])
            assert 0.62 <= split_ratio <= 0.76, f"Expected ~70/30 split ratio, got {split_ratio:.3f}"

            video_box = page.locator(".watch-stage video").bounding_box()
            assert video_box["height"] <= 540, f"Player height exceeded cap: {video_box}"
            h1_box = page.locator(".watch-meta-header h1").bounding_box()
            share_box = page.get_by_role("button", name="Share video").bounding_box()
            download_box = page.get_by_role("link", name="Download video").bounding_box()
            assert h1_box["y"] + h1_box["height"] <= 800, f"Title below fold: {h1_box}"
            assert share_box["y"] + share_box["height"] <= 800, f"Share below fold: {share_box}"
            assert download_box["y"] + download_box["height"] <= 800, f"Download below fold: {download_box}"
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), "Watch light overflow"
            _maybe_shot(page, "s4-watch-light-1280.png")
            axe_results.append(scan(page, "/watch/work/<uid> (light)"))

            # Switch to Dark Mode and scan all 3 pages
            toggle = page.locator("[data-interface-theme-toggle]")
            toggle.click()
            expect(page.locator("html")).to_have_attribute("data-interface-theme", "dark")
            expect(page.locator("html")).to_have_css("background-color", "rgb(20, 33, 36)")
            expect(page.locator(".watch-rail-links a").first).to_have_css("background-color", "rgb(34, 55, 60)")
            expect(page.locator(".watch-rail-links a").first).to_have_css("color", "rgb(155, 223, 210)")
            _maybe_shot(page, "s4-watch-dark-1280.png")
            axe_results.append(scan(page, "/watch/work/<uid> (dark)"))

            assert page.goto(base + "/operator/showcases").ok
            page.wait_for_load_state("networkidle")
            expect(page.locator("html")).to_have_attribute("data-interface-theme", "dark")
            expect(page.locator("html")).to_have_css("background-color", "rgb(13, 17, 23)")
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), "Showcases dark overflow"
            _maybe_shot(page, "s4-showcases-dark-1280.png")
            axe_results.append(scan(page, "/operator/showcases (dark)"))

            assert page.goto(base + "/team/members").ok
            page.wait_for_load_state("networkidle")
            expect(page.locator("html")).to_have_attribute("data-interface-theme", "dark")
            expect(page.locator("html")).to_have_css("background-color", "rgb(13, 17, 23)")
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), "Team dark overflow"
            _maybe_shot(page, "s4-team-dark-1280.png")
            axe_results.append(scan(page, "/team/members (dark)"))

            report = summary(axe_results)
            assert all(not item["violations"] for item in report), json.dumps(report, indent=2)
            non_favicon = [e for e in console_errors if "404 (NOT FOUND)" not in e]
            assert not non_favicon, f"Desktop console errors: {non_favicon}"
            assert not page_errors, f"Desktop page errors: {page_errors}"
            ctx.close()

            # --- Mobile 390x844 ---
            mctx = browser.new_context(viewport={"width": 390, "height": 844}, locale="en-US", color_scheme="light")
            mpage = mctx.new_page()
            m_console = []
            m_errors = []
            mpage.on("console", lambda msg: m_console.append(msg.text) if msg.type == "error" else None)
            mpage.on("pageerror", lambda err: m_errors.append(str(err)))

            _sign_in_owner(mpage, base)
            mpage.wait_for_load_state("networkidle")
            assert mpage.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), "Team mobile overflow"
            _maybe_shot(mpage, "s4-team-mobile-390.png")

            assert mpage.goto(base + "/operator/showcases").ok
            mpage.wait_for_load_state("networkidle")
            expect(mpage.locator("#showcaseCardGrid .showcase-card")).to_have_count(2)
            assert mpage.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), "Showcases mobile overflow"
            _maybe_shot(mpage, "s4-showcases-mobile-390.png")

            assert mpage.goto(f"{base}/watch/work/{uid_1}").ok
            mpage.wait_for_load_state("networkidle")
            assert mpage.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), "Watch mobile overflow"
            m_primary = mpage.locator(".watch-primary-col").bounding_box()
            m_rail = mpage.locator(".watch-side-rail").bounding_box()
            assert m_rail["y"] >= m_primary["y"] + m_primary["height"] - 4, (
                f"Expected right rail stacked below primary column on mobile: primary={m_primary}, rail={m_rail}"
            )
            _maybe_shot(mpage, "s4-watch-mobile-390.png")

            m_non_favicon = [e for e in m_console if "404 (NOT FOUND)" not in e]
            assert not m_non_favicon, f"Mobile console errors: {m_non_favicon}"
            assert not m_errors, f"Mobile page errors: {m_errors}"
            mctx.close()
