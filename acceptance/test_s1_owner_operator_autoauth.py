"""Acceptance tests for S1: seamless Owner/Admin operator console auto-auth."""

from contextlib import ExitStack
import json
import os
from pathlib import Path
import secrets
from threading import Thread
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from institution import create_app


TEAM_MARKER = {"X-CuePorch-Team": "1"}
TEAM_SESSION = TEAM_MARKER | {"Authorization": "Bearer team-session"}

OWNER_EMAIL = "scott@pilot.local"
OWNER_PASSWORD = "Pilot-Owner-Password-2026!"
ADMIN_EMAIL = "admin@pilot.local"
CONTRIB_EMAIL = "contrib@pilot.local"
VIEWER_EMAIL = "viewer@pilot.local"
MEMBER_PASSWORD = "Pilot-Member-Password-2026!"

OPERATOR_PAGES = (
    ("/operator", "#workspaceHomeData", "#workspaceHomeIdentity"),
    ("/operator/library", "#library", "#key"),
    ("/operator/showcases", "#showcaseWorkspace", "#showcaseIdentify"),
    ("/operator/live-events", "#eventsWorkspace", "#eventsIdentify"),
    ("/operator/analytics", "#analyticsDashboard", "#reportIdentity"),
    ("/operator/migration", "#migrationSummary", "#key"),
    ("/operator/brand-kits", "#brandKitsWorkspace", "#brandKitAccess"),
    ("/operator/record", "#recordStudio", "#recordIdentity"),
)

MANAGER_API_GET_PATHS = (
    "/api/library",
    "/api/library/folders",
    "/api/library/header",
    "/api/showcases",
    "/api/live-events",
    "/api/analytics/videos",
    "/api/policy",
    "/api/actions",
    "/api/operator/public-comments",
    "/api/migration",
    "/api/library/brand-kits",
    "/api/event-series",
)


def _make_workspace(tmp_path: Path, cleanup: ExitStack):
    for worker in ("library_worker", "library_caption_jobs", "review_push"):
        cleanup.enter_context(patch(f"institution.{worker}.start"))
    cleanup.enter_context(patch.dict(os.environ, {"CUEPORCH_PUBLIC_URL": ""}, clear=False))
    collection = tmp_path / "collection"
    (collection / "objects").mkdir(parents=True)
    (collection / "manifest.json").write_text(
        json.dumps({"schema": 1, "institution": "Pilot Station", "works": []}),
        encoding="utf-8",
    )
    operator_key = secrets.token_urlsafe(32)
    app = create_app(collection, tmp_path / "institution.sqlite", operator_key, "Pilot Station")
    for name, stop in list(app.extensions.items()):
        if name.startswith("stop_") and callable(stop):
            cleanup.callback(stop)
    return app, operator_key


def _invite_and_join(app, operator_key: str, email: str, name: str, role: str, password: str, *, make_owner=False):
    operator = app.test_client()
    op_headers = TEAM_MARKER | {"Authorization": "Bearer " + operator_key}
    invited = operator.post("/api/team/invitations", headers=op_headers, json={"email": email, "role": role})
    assert invited.status_code == 201, invited.get_data(as_text=True)
    token = invited.get_json()["path"].split("#", 1)[1]

    member_client = app.test_client()
    joined = member_client.post(
        "/api/team/join",
        headers=TEAM_MARKER,
        json={"invitation": token, "name": name, "password": password},
    )
    assert joined.status_code == 201, joined.get_data(as_text=True)
    member_id = joined.get_json()["id"]

    if make_owner:
        promoted = operator.put(
            f"/api/team/owner/{member_id}",
            headers=op_headers,
            json={"previous": None},
        )
        assert promoted.status_code == 204, promoted.get_data(as_text=True)
    return member_client, member_id


def _sign_in_browser(page, base: str, email: str, password: str):
    page.goto(base + "/team/members")
    page.get_by_label("Email", exact=True).fill(email)
    page.get_by_label("Password", exact=True).fill(password)
    page.locator("#teamOwnerSignIn button[type=submit]").first.click()


def test_owner_autoauth_across_operator_pages_and_mutations(tmp_path):
    with ExitStack() as cleanup:
        app, operator_key = _make_workspace(tmp_path, cleanup)
        _invite_and_join(app, operator_key, OWNER_EMAIL, "Scott Owner", "admin", OWNER_PASSWORD, make_owner=True)
        _invite_and_join(app, operator_key, ADMIN_EMAIL, "Alex Admin", "admin", MEMBER_PASSWORD)
        _invite_and_join(app, operator_key, CONTRIB_EMAIL, "Casey Contrib", "contributor", MEMBER_PASSWORD)
        _invite_and_join(app, operator_key, VIEWER_EMAIL, "Val Viewer", "viewer", MEMBER_PASSWORD)

        service = make_server("127.0.0.1", 0, app, threaded=True)
        runner = Thread(target=service.serve_forever, daemon=True)
        runner.start()
        cleanup.callback(service.server_close)
        cleanup.callback(runner.join)
        cleanup.callback(service.shutdown)
        base = f"http://127.0.0.1:{service.server_port}"

        with sync_playwright() as pw, chromium(pw) as browser:
            # (a) Owner signs in ONCE on /team/members, then navigates to every operator page with zero key entry.
            with browser.new_context() as owner_ctx:
                page = owner_ctx.new_page()
                auth_errors = []
                bad_responses = []
                console_errors = []
                page.on(
                    "response",
                    lambda r: (
                        auth_errors.append(f"{r.status} {r.url}")
                        if r.status in (401, 403)
                        else (
                            bad_responses.append(f"{r.status} {r.url}")
                            if r.status >= 400 and not r.url.endswith("/favicon.ico")
                            else None
                        )
                    ),
                )
                page.on("pageerror", lambda err: console_errors.append(f"pageerror: {err}"))
                page.on(
                    "console",
                    lambda m: (
                        console_errors.append(m.text)
                        if m.type == "error" and "404 (NOT FOUND)" not in m.text
                        else None
                    ),
                )

                _sign_in_browser(page, base, OWNER_EMAIL, OWNER_PASSWORD)
                expect(page.locator("#teamManagement")).to_be_visible()

                for route, ready_selector, legacy_selector in OPERATOR_PAGES:
                    page.goto(base + route, wait_until="networkidle")
                    assert page.locator("body").get_attribute("data-team-signed-in") == "true", route
                    assert page.locator("body").get_attribute("data-team-manager") == "true", route
                    disclosure = page.locator("details.operator-recovery-key")
                    assert disclosure.count() == 1, f"{route} missing recovery key disclosure"
                    assert disclosure.get_attribute("open") is None, f"{route} disclosure should start collapsed"
                    assert page.locator(legacy_selector).count() == 1, f"{route} missing {legacy_selector}"
                    if route == "/operator/migration":
                        # Migration screen starts idle without an active transfer; confirm no auth error and key collapsed.
                        assert page.locator("#inventory").is_enabled()
                    else:
                        expect(page.locator(ready_selector)).to_be_visible()
                    if route == "/operator":
                        expect(page.locator("#settings input[type=checkbox]").first).to_be_visible()
                        assert page.locator("#load").count() == 1
                        assert page.locator("#key").count() == 1
                    assert page.evaluate("sessionStorage.getItem('cueporchOperator')") is None, (
                        f"{route} must not persist session marker into sessionStorage"
                    )

                assert auth_errors == [], f"Unexpected 401/403 responses for Owner: {auth_errors}"
                assert bad_responses == [], f"Unexpected >=400 responses for Owner: {bad_responses}"
                assert console_errors == [], f"Unexpected console errors for Owner: {console_errors}"

                # (b) Owner creates a folder on /operator/library using session cookie only.
                page.goto(base + "/operator/library", wait_until="networkidle")
                expect(page.locator("#library")).to_be_visible()
                page.locator("#newFolder").click()
                page.locator("#folderName").fill("Owner Session Folder")
                page.locator("#saveFolder").click()
                expect(page.locator("#folderTree")).to_contain_text("Owner Session Folder")
                folders = owner_ctx.request.get(base + "/api/library/folders", headers=TEAM_SESSION)
                assert folders.status == 200
                assert any(item["name"] == "Owner Session Folder" for item in folders.json())

                # (b) Owner creates a showcase on /operator/showcases using session cookie only.
                page.goto(base + "/operator/showcases", wait_until="networkidle")
                expect(page.locator("#showcaseWorkspace")).to_be_visible()
                page.locator("#showcaseNew").click()
                expect(page.locator("#showcaseStatus")).to_contain_text("Showcase created.")
                showcases = owner_ctx.request.get(base + "/api/showcases", headers=TEAM_SESSION)
                assert showcases.status == 200
                assert len(showcases.json()) == 1

                # Signing out immediately clears data-team-manager on reload.
                signed_out = owner_ctx.request.delete(base + "/api/team/session", headers=TEAM_MARKER, data={})
                assert signed_out.status == 204
                page.goto(base + "/operator", wait_until="networkidle")
                assert page.locator("body").get_attribute("data-team-signed-in") == "false"
                assert page.locator("body").get_attribute("data-team-manager") == "false"
                assert page.locator("details.operator-recovery-key").count() == 0
                expect(page.locator("#workspaceHomeIdentity")).to_be_visible()

            # Admin also auto-loads /operator/library and /operator/showcases with zero key entry.
            with browser.new_context() as admin_ctx:
                admin_page = admin_ctx.new_page()
                admin_auth_errors = []
                admin_page.on(
                    "response",
                    lambda r: admin_auth_errors.append(f"{r.status} {r.url}") if r.status in (401, 403) else None,
                )
                _sign_in_browser(admin_page, base, ADMIN_EMAIL, MEMBER_PASSWORD)
                expect(admin_page.locator("#teamManagement")).to_be_visible()
                for route, ready_selector in (
                    ("/operator/library", "#library"),
                    ("/operator/showcases", "#showcaseWorkspace"),
                    ("/operator/live-events", "#eventsWorkspace"),
                    ("/operator/analytics", "#analyticsDashboard"),
                ):
                    admin_page.goto(base + route, wait_until="networkidle")
                    assert admin_page.locator("body").get_attribute("data-team-manager") == "true", route
                    expect(admin_page.locator(ready_selector)).to_be_visible()
                assert admin_auth_errors == [], f"Unexpected 401/403 responses for Admin: {admin_auth_errors}"
                # Owner-only capacity endpoint remains 403 for Admin.
                assert admin_ctx.request.get(base + "/api/workspace/capacity", headers=TEAM_SESSION).status == 403

            # (c) Unauthenticated visitor sees credential forms and triggers zero 401/403 probes.
            with browser.new_context() as anon_ctx:
                anon_page = anon_ctx.new_page()
                anon_auth_errors = []
                anon_page.on(
                    "response",
                    lambda r: anon_auth_errors.append(f"{r.status} {r.url}") if r.status in (401, 403) else None,
                )
                for route, _ready, legacy_selector in OPERATOR_PAGES[:5]:
                    anon_page.goto(base + route, wait_until="networkidle")
                    assert anon_page.locator("body").get_attribute("data-team-signed-in") == "false", route
                    assert anon_page.locator("body").get_attribute("data-team-manager") == "false", route
                    assert anon_page.locator("details.operator-recovery-key").count() == 0, route
                    expect(anon_page.locator(legacy_selector)).to_be_visible()
                assert anon_auth_errors == [], f"Unexpected 401/403 probes while signed out: {anon_auth_errors}"

            # (c) Viewer and Contributor do NOT auto-auth and trigger zero 401/403 probes on page load.
            for email in (VIEWER_EMAIL, CONTRIB_EMAIL):
                with browser.new_context() as member_ctx:
                    member_page = member_ctx.new_page()
                    member_auth_errors = []
                    member_page.on(
                        "response",
                        lambda r: member_auth_errors.append(f"{r.status} {r.url}") if r.status in (401, 403) else None,
                    )
                    _sign_in_browser(member_page, base, email, MEMBER_PASSWORD)
                    expect(member_page.locator("#teamMembersStatus")).to_contain_text(
                        "requires Owner or Administrator access"
                    )
                    for route, _ready, legacy_selector in OPERATOR_PAGES[:5]:
                        member_page.goto(base + route, wait_until="networkidle")
                        assert member_page.locator("body").get_attribute("data-team-signed-in") == "true", route
                        assert member_page.locator("body").get_attribute("data-team-manager") == "false", route
                        assert member_page.locator("details.operator-recovery-key").count() == 0, route
                        expect(member_page.locator(legacy_selector)).to_be_visible()
                    assert member_auth_errors == [], f"Unexpected 401/403 probes for {email}: {member_auth_errors}"

            # (d) Legacy Operator credential login still works identically.
            with browser.new_context() as legacy_ctx:
                legacy_page = legacy_ctx.new_page()
                legacy_page.goto(base + "/operator/library", wait_until="networkidle")
                expect(legacy_page.locator("#key")).to_be_visible()
                legacy_page.locator("#key").fill(operator_key)
                legacy_page.locator("#load").click()
                expect(legacy_page.locator("#library")).to_be_visible()
                assert legacy_page.evaluate("sessionStorage.getItem('cueporchOperator')") == operator_key


def test_manager_operator_endpoints_fail_closed_for_anon_viewer_contributor_and_csrf(tmp_path):
    with ExitStack() as cleanup:
        app, operator_key = _make_workspace(tmp_path, cleanup)
        owner_client, _ = _invite_and_join(
            app, operator_key, OWNER_EMAIL, "Scott Owner", "admin", OWNER_PASSWORD, make_owner=True,
        )
        contrib_client, _ = _invite_and_join(
            app, operator_key, CONTRIB_EMAIL, "Casey Contrib", "contributor", MEMBER_PASSWORD,
        )
        viewer_client, _ = _invite_and_join(
            app, operator_key, VIEWER_EMAIL, "Val Viewer", "viewer", MEMBER_PASSWORD,
        )
        anon = app.test_client()

        for path in MANAGER_API_GET_PATHS:
            assert anon.get(path).status_code == 403, f"anon GET {path}"
            assert anon.get(path, headers=TEAM_SESSION).status_code == 403, f"anon marker GET {path}"
            assert viewer_client.get(path).status_code == 403, f"viewer GET {path}"
            assert viewer_client.get(path, headers=TEAM_SESSION).status_code == 403, f"viewer marker GET {path}"
            assert contrib_client.get(path).status_code == 403, f"contrib GET {path}"
            assert contrib_client.get(path, headers=TEAM_SESSION).status_code == 403, f"contrib marker GET {path}"

        # Viewer/Contributor cannot create folders or showcases.
        for label, client in (("anon", anon), ("viewer", viewer_client), ("contrib", contrib_client)):
            assert client.post(
                "/api/library/folders",
                headers=TEAM_SESSION,
                json={"name": f"{label}-folder", "color": "#164e5a", "parent": None},
            ).status_code == 403
            assert client.post("/api/showcases", headers=TEAM_SESSION, json={}).status_code == 403

        # Cross-origin mutations from Owner are rejected.
        assert owner_client.post(
            "/api/library/folders",
            headers=TEAM_SESSION | {"Origin": "https://evil.example"},
            json={"name": "evil", "color": "#164e5a", "parent": None},
        ).status_code == 403
        assert owner_client.post(
            "/api/showcases",
            headers=TEAM_SESSION | {"Sec-Fetch-Site": "cross-site"},
            json={},
        ).status_code == 403

        # Same-origin Owner with marker succeeds on all manager GET endpoints.
        for path in MANAGER_API_GET_PATHS:
            res = owner_client.get(path, headers=TEAM_SESSION)
            assert res.status_code == 200, f"owner GET {path} -> {res.status_code}: {res.get_data(as_text=True)}"
