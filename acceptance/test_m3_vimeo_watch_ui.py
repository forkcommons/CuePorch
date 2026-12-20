"""Verify CuePorch 0.9.0 M3 Vimeo-grade public watch, showcases, and theater player UI."""

from contextlib import ExitStack
import json
import secrets

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from institution import create_app
from media_tools import LOCAL_FFMPEG, run_media
from test_drive_import import QuietHandler, service_worker


def _make_clip(path, color="0x1f5c6e"):
    converted = run_media(
        [*LOCAL_FFMPEG, "-v", "error", "-f", "lavfi",
         "-i", f"color=c={color}:s=320x180:r=4:d=2",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-threads", "1", str(path)],
        timeout=20,
    )
    assert converted.returncode == 0, converted.stderr


def _upload(client, auth, path, title, *, visibility="public", categories=(), tags=(), description="", download=True):
    privacy = {"visibility": visibility, "embed": "anywhere", "domains": [], "download": download}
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
        json=details | {
            "description": description,
            "categories": list(categories),
            "tags": list(tags),
        },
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


def test_m3_vimeo_watch_and_theater_player_ui(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_AUTO_BACKFILL_POSTERS", "0")
    monkeypatch.setattr("institution.library_worker.start", lambda *a, **kw: None)

    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text(
        json.dumps(dict(schema=1, institution="Longmont Media", works=[])),
        encoding="utf-8",
    )
    operator = secrets.token_urlsafe(32)
    auth = {"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1"}
    app = create_app(root, tmp_path / "station.sqlite", operator, "Longmont Media")

    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        client = app.test_client()

        clip_a = tmp_path / "a.mp4"
        clip_b = tmp_path / "b.mp4"
        clip_c = tmp_path / "c.mp4"
        _make_clip(clip_a, "0x1d5f70")
        _make_clip(clip_b, "0x6b3a2e")
        _make_clip(clip_c, "0x2e6b4f")

        uid_1 = _upload(
            client, auth, clip_a, "City Council Brief",
            categories=["Government"], tags=["council", "budget"],
            description="Highlights from this week's municipal budget hearing.",
        )
        uid_2 = _upload(
            client, auth, clip_b, "Autumn Art Walk",
            categories=["Arts"], tags=["downtown", "festival"],
            description="Local galleries open their doors for the evening walk.",
        )
        uid_3 = _upload(
            client, auth, clip_c, "Solar Microgrid Tour",
            categories=["Science"], tags=["energy", "council"],
            description="Inside the community solar and battery facility.",
        )
        uid_private = _upload(
            client, auth, clip_a, "Confidential Draft",
            visibility="private", categories=["SecretCat"], tags=["secrettag"],
        )

        # Public showcase contains 2 public videos + 1 private video (count must be 2, not 3).
        _create_showcase(
            client, auth, "civic-highlights", "Civic Highlights",
            visibility="public",
            videos=[uid_1, uid_2, uid_private],
            description="Curated public meetings and arts coverage.",
        )
        _create_showcase(
            client, auth, "internal-review", "Internal Review Reel",
            visibility="private",
            videos=[uid_private],
            description="Private only.",
        )

        server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        cleanup.enter_context(service_worker(server))
        base = f"http://127.0.0.1:{server.server_port}"

        with sync_playwright() as playwright, chromium(playwright) as browser:
            # --- Desktop 1280x800 ---
            ctx = browser.new_context(viewport={"width": 1280, "height": 800}, locale="en-US")
            page = ctx.new_page()
            console_errors = []
            page_errors = []
            failed_responses = []
            page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.on("response", lambda resp: failed_responses.append((resp.status, resp.url)) if resp.status >= 400 else None)

            assert page.goto(base + "/").ok
            page.wait_for_load_state("networkidle")

            # Real 16:9 poster images rendered & decoded, never blank gray boxes.
            video_cards = page.locator("section.watch-results .watch-card")
            expect(video_cards).to_have_count(3)
            imgs = video_cards.locator("img")
            expect(imgs).to_have_count(3)
            for idx in range(3):
                natural_w = imgs.nth(idx).evaluate("el => el.complete ? el.naturalWidth : 0")
                assert natural_w > 0, f"Card image {idx} did not load"
                box = imgs.nth(idx).bounding_box()
                ratio = box["width"] / box["height"]
                assert 1.65 <= ratio <= 1.9, f"Expected ~16:9 poster ratio, got {ratio}"

            # Duration pill present with dark scrim.
            expect(page.locator("section.watch-results .watch-duration")).to_have_count(3)
            expect(page.locator("section.watch-results .watch-duration").first).to_contain_text(":")

            # 3-column desktop grid: all 3 cards sit on the same row.
            card_tops = [video_cards.nth(i).bounding_box()["y"] for i in range(3)]
            assert max(card_tops) - min(card_tops) < 8, f"Expected 3-column single row on 1280x800, got y={card_tops}"

            # Inline search: input and button sit on one horizontal row.
            search_input_box = page.locator("#watchSearch").bounding_box()
            search_btn_box = page.locator(".watch-topbar-search button[type='submit']").bounding_box()
            assert abs(search_input_box["y"] - search_btn_box["y"]) < 12, (
                f"Search button stacked below input: input={search_input_box}, btn={search_btn_box}"
            )
            assert search_btn_box["x"] > search_input_box["x"]

            # Public showcase surfaced on / with real cover & privacy-safe count (2 videos, not 3).
            showcases = page.locator("section.watch-showcases")
            expect(showcases).to_be_visible()
            showcase_link = showcases.get_by_role("link", name="Civic Highlights")
            expect(showcase_link).to_have_attribute("href", "/showcases/civic-highlights")
            expect(showcases.locator(".watch-showcase-badge")).to_have_text("2 videos")
            expect(showcases.locator("img").first).to_be_visible()
            assert "Internal Review Reel" not in page.content()
            assert "Confidential Draft" not in page.content()

            # Institutional footer present on /.
            footer = page.locator("footer.site-footer")
            expect(footer).to_be_visible()
            expect(footer).to_contain_text("Longmont Media")
            expect(footer.get_by_role("link", name="Help")).to_have_attribute("href", "/help")

            # No horizontal overflow on desktop.
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

            # /watch/showcases route works cleanly and excludes private showcases.
            page.locator("header .watch-nav-primary").get_by_role("link", name="Showcases", exact=True).click()
            expect(page.get_by_role("link", name="Civic Highlights")).to_be_visible()
            assert "Internal Review Reel" not in page.content()

            # /watch/categories shows clickable category AND tag pills that filter results.
            page.locator("header .watch-nav-primary").get_by_role("link", name="Categories", exact=True).click()
            cats = page.get_by_role("navigation", name="Video categories")
            expect(cats.get_by_role("link", name="Arts", exact=True)).to_be_visible()
            assert "SecretCat" not in page.content()
            assert "secrettag" not in page.content()
            cats.get_by_role("link", name="Arts", exact=True).click()
            expect(page.locator("section.watch-results .watch-card")).to_have_count(1)
            expect(page.locator("section.watch-results .watch-card strong")).to_have_text(["Autumn Art Walk"])
            tags = page.get_by_role("navigation", name="Tags")
            tags.get_by_role("link", name="#council", exact=True).click()
            expect(page.locator("section.watch-results .watch-card")).to_have_count(2)

            # Dark mode toggle updates visible label Dark mode <-> Light mode & persists.
            toggle = page.locator("[data-interface-theme-toggle]")
            expect(toggle).to_have_text("Dark mode")
            expect(toggle).to_have_attribute("aria-pressed", "false")
            expect(page.locator("html")).to_have_css("background-color", "rgb(245, 245, 238)")
            toggle.click()
            expect(toggle).to_have_text("Light mode")
            expect(toggle).to_have_attribute("aria-pressed", "true")
            expect(page.locator("html")).to_have_css("background-color", "rgb(20, 33, 36)")

            # Navigate to watch page -> persistent header, respects dark mode, then switch back to light!
            page.goto(f"{base}/watch/work/{uid_1}")
            page.wait_for_load_state("networkidle")
            expect(page.locator("header.watch-topbar")).to_be_visible()
            expect(page.get_by_role("link", name="← Back to Watch")).to_be_visible()
            w_btn = page.locator(".watch-topbar-search button[type='submit']").bounding_box()
            w_explore = page.locator("header .watch-nav-primary a").first.bounding_box()
            assert w_btn["x"] + w_btn["width"] <= w_explore["x"] - 4, (
                f"Watch topbar search overlaps primary nav: btn={w_btn}, explore={w_explore}"
            )
            expect(page.locator("html")).to_have_css("background-color", "rgb(20, 33, 36)")
            watch_toggle = page.locator("[data-interface-theme-toggle]")
            expect(watch_toggle).to_have_text("Light mode")
            watch_toggle.click()
            expect(watch_toggle).to_have_text("Dark mode")
            expect(page.locator("html")).to_have_css("background-color", "rgb(245, 245, 238)")
            expect(page.locator("body")).to_have_css("background-color", "rgba(0, 0, 0, 0)")

            # Theater-framed player width & height + title/actions above the fold on 1280x800!
            video_box = page.locator(".watch-stage video").bounding_box()
            assert video_box["width"] <= 1185, f"Player should be theater-framed, got width={video_box['width']}"
            assert video_box["height"] <= 540, f"Player height should be capped, got height={video_box['height']}"
            h1_box = page.locator(".watch-meta-header h1").bounding_box()
            share_box = page.get_by_role("button", name="Share video").bounding_box()
            download_box = page.get_by_role("link", name="Download video").bounding_box()
            assert h1_box["y"] + h1_box["height"] <= 800, f"Title pushed below fold: {h1_box}"
            assert share_box["y"] + share_box["height"] <= 800, f"Share button pushed below fold: {share_box}"
            assert download_box["y"] + download_box["height"] <= 800, f"Download pushed below fold: {download_box}"

            # Footer present on watch page with support link for this work.
            watch_footer = page.locator("footer.site-footer")
            expect(watch_footer).to_be_visible()
            expect(watch_footer.get_by_role("link", name="Report an issue or appeal")).to_have_attribute(
                "href", f"/support?work={uid_1}"
            )
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

            # Share dialog opens and closes cleanly.
            page.get_by_role("button", name="Share video").click()
            expect(page.locator("#shareDialog")).to_be_visible()
            page.keyboard.press("Escape")
            expect(page.locator("#shareDialog")).not_to_be_visible()

            assert not failed_responses, f"Desktop HTTP >=400 responses: {failed_responses}"
            non_favicon_errors = [e for e in console_errors if "404 (NOT FOUND)" not in e]
            assert not non_favicon_errors, f"Desktop console errors: {non_favicon_errors} failed={failed_responses}"
            assert not page_errors, f"Desktop page errors: {page_errors}"
            ctx.close()

            # --- Mobile 390x844 ---
            mctx = browser.new_context(viewport={"width": 390, "height": 844}, locale="en-US")
            mpage = mctx.new_page()
            m_console_errors = []
            m_page_errors = []
            mpage.on("console", lambda msg: m_console_errors.append(msg.text) if msg.type == "error" else None)
            mpage.on("pageerror", lambda err: m_page_errors.append(str(err)))

            assert mpage.goto(base + "/").ok
            mpage.wait_for_load_state("networkidle")
            assert mpage.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), "Mobile catalog overflow"
            m_cards = mpage.locator("section.watch-results .watch-card")
            assert m_cards.nth(1).bounding_box()["y"] > m_cards.nth(0).bounding_box()["y"] + m_cards.nth(0).bounding_box()["height"] - 4
            m_in = mpage.locator("#watchSearch").bounding_box()
            m_btn = mpage.locator(".watch-topbar-search button[type='submit']").bounding_box()
            assert abs(m_in["y"] - m_btn["y"]) < 12, f"Mobile search button stacked: {m_in} vs {m_btn}"

            assert mpage.goto(f"{base}/watch/work/{uid_1}").ok
            mpage.wait_for_load_state("networkidle")
            assert mpage.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), "Mobile watch page overflow"
            expect(mpage.locator("header.watch-topbar")).to_be_visible()
            expect(mpage.locator("footer.site-footer")).to_be_visible()

            m_non_favicon = [e for e in m_console_errors if "404 (NOT FOUND)" not in e]
            assert not m_non_favicon, f"Mobile console errors: {m_non_favicon}"
            assert not m_page_errors, f"Mobile page errors: {m_page_errors}"
            mctx.close()
