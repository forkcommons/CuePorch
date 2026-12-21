"""Verify CuePorch 1.0.0 M3 secondary Studio & Team pages visual polish,
Light & Dark Mode consistency, responsive overflow, and WCAG 2.2 AA compliance.
"""

from contextlib import ExitStack
import json
import secrets
import subprocess
from threading import Thread
from unittest.mock import patch
import uuid

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from axe_accessibility import scan, summary
from browser import chromium
from institution import create_app


TEAM_MARKER = {"X-CuePorch-Team": "1"}
OWNER_EMAIL = "owner@studio.local"
OWNER_PASSWORD = "Studio-Owner-Password-2026!"
SECONDARY_STATIC_ROUTES = (
    "/operator/live-events",
    "/operator/analytics",
    "/operator/migration",
    "/operator/record",
    "/team/settings",
    "/team/presets",
    "/team/sharing-policy",
    "/team/ai",
)


def _make_studio_app(tmp_path, cleanup):
    for worker in ("library_worker", "library_caption_jobs", "review_push"):
        cleanup.enter_context(patch(f"institution.{worker}.start"))
    cleanup.enter_context(patch.dict("os.environ", {"CUEPORCH_PUBLIC_URL": ""}, clear=False))
    collection = tmp_path / "collection"
    (collection / "objects").mkdir(parents=True)
    (collection / "manifest.json").write_text(
        json.dumps({"schema": 1, "institution": "Studio Station", "works": []}),
        encoding="utf-8",
    )
    operator_key = secrets.token_urlsafe(32)
    app = create_app(collection, tmp_path / "studio.sqlite", operator_key, "Studio Station")
    for name, stop in list(app.extensions.items()):
        if name.startswith("stop_") and callable(stop):
            cleanup.callback(stop)
    return app, operator_key


def _seed_studio_data(app, operator_key, tmp_path):
    operator = app.test_client()
    team_headers = TEAM_MARKER | {"Authorization": "Bearer " + operator_key}
    auth_headers = {"Authorization": "Bearer " + operator_key}

    invited = operator.post(
        "/api/team/invitations",
        headers=team_headers,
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
        headers=team_headers,
        json={"previous": None},
    )
    assert promoted.status_code == 204, promoted.get_data(as_text=True)

    sample = tmp_path / "sample.mp4"
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi", "-i", "color=c=0x164e5a:s=320x180:d=1",
            "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono", "-shortest",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(sample),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    with sample.open("rb") as fh:
        uploaded = operator.post(
            "/api/library/uploads",
            headers=auth_headers,
            data={
                "file": (fh, "sample.mp4", "video/mp4"),
                "upload_id": str(uuid.uuid4()),
                "folder": "",
                "privacy": json.dumps({"visibility": "public", "embed": "anywhere"}),
            },
            content_type="multipart/form-data",
        )
    assert uploaded.status_code == 201, uploaded.get_data(as_text=True)
    work_uid = uploaded.get_json()["id"]

    event = operator.post(
        "/api/live-events",
        headers=auth_headers,
        json={
            "title": "Evening Town Hall",
            "visibility": "public",
            "type": "live",
            "latency": "standard",
            "schedule": {
                "start": "2026-12-25T19:00",
                "end": "2026-12-25T20:00",
                "timezone": "UTC",
                "repeat": "none",
            },
        },
    )
    assert event.status_code == 201, event.get_data(as_text=True)
    return work_uid, auth_headers


def _sign_in_owner(page, base, operator_key, theme=None):
    page.goto(base + "/team/members")
    expect(page.locator("#teamOwnerSignIn")).to_be_visible()
    page.get_by_label("Email", exact=True).fill(OWNER_EMAIL)
    page.get_by_label("Password", exact=True).fill(OWNER_PASSWORD)
    page.locator("#teamOwnerSignIn button[type=submit]").first.click()
    expect(page.locator("#teamManagement")).to_be_visible()
    page.evaluate(f"sessionStorage.setItem('cueporchOperator', {json.dumps(operator_key)})")
    if theme is not None:
        page.evaluate(f"localStorage.setItem('cueporch.interface-theme', {json.dumps(theme)})")


def _check_route(page, base, path, theme_label, expected_bg, axe_results):
    resp = page.goto(base + path)
    assert resp and resp.ok, f"{path}: unexpected status {resp.status if resp else None}"
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(150)

    loaded_css = page.evaluate(
        "Array.from(document.styleSheets).some(s => (s.href || '').includes('studio_secondary.css'))"
    )
    assert loaded_css, f"{path}: studio_secondary.css not loaded"
    expect(page.locator("html")).to_have_attribute("data-interface-theme", theme_label)
    expect(page.locator("body")).to_have_css("background-color", expected_bg)

    overflow = page.evaluate(
        "({sw: document.documentElement.scrollWidth, iw: window.innerWidth})"
    )
    assert overflow["sw"] <= overflow["iw"], (
        f"{path} ({theme_label}): horizontal overflow {overflow['sw']} > {overflow['iw']}"
    )

    wide_buttons = page.evaluate(
        """() => Array.from(document.querySelectorAll('button[type="submit"], form > button'))
            .filter(el => el.offsetParent !== null && !el.closest('.operator-navigation'))
            .map(el => ({text: el.textContent.trim(), width: Math.round(el.getBoundingClientRect().width)}))
            .filter(b => b.width > 420)"""
    )
    assert not wide_buttons, f"{path} ({theme_label}): oversized submit button(s): {wide_buttons}"

    axe_results.append(scan(page, f"{path} ({theme_label})"))


def test_m3_secondary_studio_pages_theme_layout_and_axe(tmp_path):
    with ExitStack() as cleanup:
        app, operator_key = _make_studio_app(tmp_path, cleanup)
        work_uid, auth_headers = _seed_studio_data(app, operator_key, tmp_path)
        routes = (f"/operator/videos/{work_uid}",) + SECONDARY_STATIC_ROUTES

        server = make_server("127.0.0.1", 0, app, threaded=True)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        cleanup.callback(server.server_close)
        cleanup.callback(thread.join)
        cleanup.callback(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"

        with sync_playwright() as playwright, chromium(playwright) as browser:
            axe_results = []

            # 1. Desktop 1280x800 Light Mode (including empty /team/presets)
            light_ctx = browser.new_context(
                viewport={"width": 1280, "height": 800},
                locale="en-US",
                color_scheme="light",
            )
            page = light_ctx.new_page()
            console_errors = []
            page_errors = []
            page.on(
                "console",
                lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
            )
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            _sign_in_owner(page, base, operator_key, theme="light")
            for path in routes:
                _check_route(page, base, path, "light", "rgb(247, 248, 250)", axe_results)

            # Verify floating teleprompter retains fixed positioning & z-index >= 30 on /operator/record
            page.goto(base + "/operator/record")
            page.wait_for_load_state("networkidle")
            prompter_style = page.evaluate(
                """() => {
                    const win = document.querySelector('#recordPrompterWindow');
                    win.hidden = false;
                    win.classList.add('floating');
                    const s = getComputedStyle(win);
                    return {position: s.position, zIndex: Number(s.zIndex)};
                }"""
            )
            assert prompter_style["position"] == "fixed", prompter_style
            assert prompter_style["zIndex"] >= 30, prompter_style
            light_ctx.close()

            # Seed one preset so we also verify populated /team/presets cards
            preset = app.test_client().post(
                "/api/presets",
                headers=auth_headers | TEAM_MARKER,
                json={
                    "kind": "embed",
                    "name": "Standard Responsive Embed",
                    "settings": {
                        "theme": "dark",
                        "background": "#101820",
                        "text": "#f5f5ee",
                        "show_title": False,
                    },
                },
            )
            assert preset.status_code in (200, 201), preset.get_data(as_text=True)

            # 2. Desktop 1280x800 Dark Mode (all 9 pages including populated /team/presets)
            dark_ctx = browser.new_context(
                viewport={"width": 1280, "height": 800},
                locale="en-US",
                color_scheme="dark",
            )
            dpage = dark_ctx.new_page()
            d_console = []
            d_errors = []
            dpage.on(
                "console",
                lambda msg: d_console.append(msg.text) if msg.type == "error" else None,
            )
            dpage.on("pageerror", lambda err: d_errors.append(str(err)))
            _sign_in_owner(dpage, base, operator_key, theme="dark")
            for path in routes:
                _check_route(dpage, base, path, "dark", "rgb(13, 17, 23)", axe_results)
                if path == "/team/presets":
                    expect(dpage.locator("#presetList article").first).to_be_visible()
            dark_ctx.close()

            # 3. OS prefers-color-scheme: dark honored automatically when no localStorage value exists
            os_dark_ctx = browser.new_context(
                viewport={"width": 1280, "height": 800},
                locale="en-US",
                color_scheme="dark",
            )
            opage = os_dark_ctx.new_page()
            _sign_in_owner(opage, base, operator_key, theme=None)
            for path in ("/operator/analytics", "/team/settings"):
                opage.goto(base + path)
                opage.wait_for_load_state("networkidle")
                expect(opage.locator("html")).to_have_attribute("data-interface-theme", "dark")
                expect(opage.locator("body")).to_have_css("background-color", "rgb(13, 17, 23)")
            os_dark_ctx.close()

            # 4. Mobile 390x844: zero horizontal overflow across all 9 pages
            mobile_ctx = browser.new_context(
                viewport={"width": 390, "height": 844},
                locale="en-US",
                color_scheme="light",
            )
            mpage = mobile_ctx.new_page()
            m_console = []
            m_errors = []
            mpage.on(
                "console",
                lambda msg: m_console.append(msg.text) if msg.type == "error" else None,
            )
            mpage.on("pageerror", lambda err: m_errors.append(str(err)))
            _sign_in_owner(mpage, base, operator_key, theme="light")
            for path in routes:
                resp = mpage.goto(base + path)
                assert resp and resp.ok, path
                mpage.wait_for_load_state("networkidle")
                mpage.wait_for_timeout(150)
                overflow = mpage.evaluate(
                    "({sw: document.documentElement.scrollWidth, iw: window.innerWidth})"
                )
                assert overflow["sw"] <= overflow["iw"], (
                    f"{path} (mobile 390x844): horizontal overflow {overflow['sw']} > {overflow['iw']}"
                )
            mobile_ctx.close()

            report = summary(axe_results)
            for item in report:
                severe = [v for v in item["violations"] if v.get("impact") in ("critical", "serious")]
                assert not severe, f"{item['label']}: {severe}"

            from pathlib import Path
            missing_hls = not (Path(__file__).resolve().parent.parent / "static" / "vendor" / "hls.min.js").is_file()

            def _filter_console(msgs):
                return [
                    m for m in msgs
                    if "404 (NOT FOUND)" not in m
                    and not (missing_hls and "static/vendor/hls.min.js" in m)
                ]

            assert not _filter_console(console_errors), f"Light console errors: {console_errors}"
            assert not page_errors, f"Light page errors: {page_errors}"
            assert not _filter_console(d_console), f"Dark console errors: {d_console}"
            assert not d_errors, f"Dark page errors: {d_errors}"
            assert not _filter_console(m_console), f"Mobile console errors: {m_console}"
            assert not m_errors, f"Mobile page errors: {m_errors}"
