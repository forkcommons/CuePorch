"""Verify CuePorch 0.9.0 S2 unified 244px Studio shell and first-class dark/light mode."""

from contextlib import ExitStack
import json
import secrets
from threading import Thread
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from axe_accessibility import scan, summary
from browser import chromium
from institution import create_app


TEAM_MARKER = {"X-CuePorch-Team": "1"}
OWNER_EMAIL = "owner@studio.local"
OWNER_PASSWORD = "Studio-Owner-Password-2026!"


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


def _create_owner(app, operator_key):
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


def _assert_desktop_sidebar(page, route_label):
    sidebar = page.locator(".operator-navigation")
    expect(sidebar).to_be_visible()
    metrics = sidebar.evaluate(
        """el => {
            const rect = el.getBoundingClientRect();
            const style = getComputedStyle(el);
            return {width: rect.width, left: rect.left, height: rect.height, position: style.position};
        }"""
    )
    assert metrics["position"] == "fixed", f"{route_label}: expected fixed sidebar, got {metrics}"
    assert abs(metrics["width"] - 244) <= 1, f"{route_label}: expected 244px sidebar, got {metrics}"
    assert abs(metrics["left"]) <= 1, f"{route_label}: expected left=0 sidebar, got {metrics}"
    assert metrics["height"] >= 790, f"{route_label}: expected full-height sidebar, got {metrics}"
    for heading in ("Content", "Insights", "Workspace", "Public Watch"):
        expect(sidebar.locator(".studio-nav-heading", has_text=heading)).to_be_visible()
    expect(sidebar.locator("[data-studio-nav-more-toggle]")).to_have_attribute("aria-expanded", "false")
    expect(sidebar.locator(".studio-nav-group-links")).to_be_hidden()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), (
        f"{route_label}: desktop horizontal overflow"
    )


def _sign_in_owner(page, base):
    page.goto(base + "/team/members")
    expect(page.locator("#teamOwnerSignIn")).to_be_visible()
    page.get_by_label("Email", exact=True).fill(OWNER_EMAIL)
    page.get_by_label("Password", exact=True).fill(OWNER_PASSWORD)
    page.locator("#teamOwnerSignIn button[type=submit]").first.click()
    expect(page.locator("#teamManagement")).to_be_visible()


def test_s2_studio_shell_dark_mode_and_axe(tmp_path):
    with ExitStack() as cleanup:
        app, operator_key = _make_studio_app(tmp_path, cleanup)
        _create_owner(app, operator_key)
        server = make_server("127.0.0.1", 0, app, threaded=True)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        cleanup.callback(server.server_close)
        cleanup.callback(thread.join)
        cleanup.callback(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"

        with sync_playwright() as playwright, chromium(playwright) as browser:
            axe_results = []

            # --- Desktop 1280x800: Light + Dark Mode + Axe WCAG 2.2 AA ---
            ctx = browser.new_context(viewport={"width": 1280, "height": 800}, locale="en-US", color_scheme="light")
            page = ctx.new_page()
            console_errors = []
            page_errors = []
            page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            _sign_in_owner(page, base)
            _assert_desktop_sidebar(page, "/team/members (light)")
            expect(page.locator("#linkedWorkspaces")).to_be_hidden()
            expect(page.locator("html")).to_have_attribute("data-interface-theme", "light")
            expect(page.locator("html")).to_have_css("background-color", "rgb(247, 248, 250)")
            axe_results.append(scan(page, "/team/members (light)"))
            page.evaluate(f"sessionStorage.setItem('cueporchOperator', {json.dumps(operator_key)})")

            for path in ("/operator", "/operator/library", "/operator/showcases"):
                assert page.goto(base + path).ok, path
                page.wait_for_load_state("load")
                _assert_desktop_sidebar(page, f"{path} (light)")
                axe_results.append(scan(page, f"{path} (light)"))

            # Toggle to Dark Mode on /operator
            assert page.goto(base + "/operator").ok
            toggle = page.locator("[data-interface-theme-toggle]")
            expect(toggle).to_have_text("Dark mode")
            expect(toggle).to_have_attribute("aria-pressed", "false")
            toggle.click()
            expect(toggle).to_have_text("Light mode")
            expect(toggle).to_have_attribute("aria-pressed", "true")
            expect(page.locator("html")).to_have_attribute("data-interface-theme", "dark")
            expect(page.locator("html")).to_have_css("background-color", "rgb(13, 17, 23)")
            expect(page.locator(".operator-navigation")).to_have_css("background-color", "rgb(19, 25, 34)")
            assert page.evaluate("localStorage.getItem('cueporch.interface-theme')") == "dark"

            for path in ("/operator", "/operator/library", "/operator/showcases", "/team/members"):
                assert page.goto(base + path).ok, path
                page.wait_for_load_state("load")
                expect(page.locator("html")).to_have_attribute("data-interface-theme", "dark")
                expect(page.locator("[data-interface-theme-toggle]")).to_have_attribute("aria-pressed", "true")
                _assert_desktop_sidebar(page, f"{path} (dark)")
                axe_results.append(scan(page, f"{path} (dark)"))

            # Persists to Public Watch (/), which retains M3 Watch dark palette.
            assert page.goto(base + "/").ok
            page.wait_for_load_state("load")
            expect(page.locator("html")).to_have_attribute("data-interface-theme", "dark")
            expect(page.locator("[data-interface-theme-toggle]")).to_have_text("Light mode")
            expect(page.locator("html")).to_have_css("background-color", "rgb(20, 33, 36)")

            report = summary(axe_results)
            assert all(not item["violations"] for item in report), report
            non_favicon_errors = [e for e in console_errors if "404 (NOT FOUND)" not in e]
            assert not non_favicon_errors, f"Desktop console errors: {non_favicon_errors}"
            assert not page_errors, f"Desktop page errors: {page_errors}"
            ctx.close()

            # --- OS prefers-color-scheme: dark honored when no localStorage value exists ---
            dark_os_ctx = browser.new_context(
                viewport={"width": 1280, "height": 800},
                locale="en-US",
                color_scheme="dark",
            )
            dark_os_page = dark_os_ctx.new_page()
            assert dark_os_page.goto(base + "/operator").ok
            expect(dark_os_page.locator("html")).to_have_attribute("data-interface-theme", "dark")
            expect(dark_os_page.locator("html")).to_have_css("background-color", "rgb(13, 17, 23)")
            os_toggle = dark_os_page.locator("[data-interface-theme-toggle]")
            expect(os_toggle).to_have_attribute("aria-pressed", "true")
            expect(os_toggle).to_have_text("Light mode")
            os_toggle.click()
            expect(dark_os_page.locator("html")).to_have_attribute("data-interface-theme", "light")
            expect(dark_os_page.locator("html")).to_have_css("background-color", "rgb(247, 248, 250)")
            assert dark_os_page.evaluate("localStorage.getItem('cueporch.interface-theme')") == "light"
            dark_os_page.reload()
            expect(dark_os_page.locator("html")).to_have_attribute("data-interface-theme", "light")
            expect(dark_os_page.locator("html")).to_have_css("background-color", "rgb(247, 248, 250)")
            dark_os_ctx.close()

            # --- Mobile 390x844: collapsible drawer, zero horizontal overflow ---
            mobile_ctx = browser.new_context(viewport={"width": 390, "height": 844}, locale="en-US")
            mobile_page = mobile_ctx.new_page()
            mobile_console = []
            mobile_errors = []
            mobile_page.on("console", lambda msg: mobile_console.append(msg.text) if msg.type == "error" else None)
            mobile_page.on("pageerror", lambda err: mobile_errors.append(str(err)))
            _sign_in_owner(mobile_page, base)
            mobile_page.evaluate(f"sessionStorage.setItem('cueporchOperator', {json.dumps(operator_key)})")
            for path in ("/team/members", "/operator", "/operator/library", "/operator/showcases"):
                assert mobile_page.goto(base + path).ok, path
                mobile_page.wait_for_load_state("load")
                assert mobile_page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), (
                    f"{path}: mobile horizontal overflow"
                )
                pos = mobile_page.locator(".operator-navigation").evaluate("el => getComputedStyle(el).position")
                assert pos != "fixed", f"{path}: mobile drawer must not be fixed, got {pos}"

            # Drawer collapses and re-opens cleanly on mobile.
            mobile_summary = mobile_page.locator(".operator-navigation > summary")
            mobile_summary.click()
            expect(mobile_page.locator(".operator-navigation")).not_to_have_js_property("open", True)
            mobile_summary.click()
            expect(mobile_page.locator(".operator-navigation")).to_have_js_property("open", True)

            mobile_non_favicon = [e for e in mobile_console if "404 (NOT FOUND)" not in e]
            assert not mobile_non_favicon, f"Mobile console errors: {mobile_non_favicon}"
            assert not mobile_errors, f"Mobile page errors: {mobile_errors}"
            mobile_ctx.close()
