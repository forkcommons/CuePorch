"""Regression tests for M4: clean /team/members login gate and unified Owner session auth."""

from contextlib import ExitStack
import json
import os
from pathlib import Path
import secrets
from threading import Thread
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright
import pytest
from werkzeug.serving import make_server

from browser import chromium
from institution import create_app


TEAM_MARKER = {"X-CuePorch-Team": "1"}
TEAM_SESSION = TEAM_MARKER | {"Authorization": "Bearer team-session"}
OWNER_CONSOLE_GET_PATHS = (
    "/api/team/members",
    "/api/presets",
    "/api/ai/usage",
    "/api/ai/usage.csv?range=30d",
    "/api/team/sharing-policy",
    "/api/showcases",
    "/api/library/folders",
)
OWNER_EMAIL = "scott@pilot.local"
OWNER_PASSWORD = "Pilot-Owner-Password-2026!"
MEMBER_PASSWORD = "Pilot-Member-Password-2026!"


def _make_workspace(tmp_path: Path, cleanup: ExitStack, *, public_url: str = ""):
    for worker in ("library_worker", "library_caption_jobs", "review_push"):
        cleanup.enter_context(patch(f"institution.{worker}.start"))
    env = {"CUEPORCH_PUBLIC_URL": public_url} if public_url else {}
    cleanup.enter_context(patch.dict(os.environ, env, clear=False))
    if not public_url:
        cleanup.enter_context(patch.dict(os.environ, {"CUEPORCH_PUBLIC_URL": ""}))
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


def test_owner_cookie_reads_owner_console_apis_and_enforces_roles_and_csrf(tmp_path):
    with ExitStack() as cleanup:
        app, operator_key = _make_workspace(tmp_path, cleanup)
        _, _owner_id = _invite_and_join(
            app, operator_key, OWNER_EMAIL, "Scott Owner", "admin", OWNER_PASSWORD, make_owner=True,
        )
        admin_client, _ = _invite_and_join(
            app, operator_key, "admin@pilot.local", "Alex Admin", "admin", MEMBER_PASSWORD,
        )
        contrib_client, _ = _invite_and_join(
            app, operator_key, "contrib@pilot.local", "Casey Contrib", "contributor", MEMBER_PASSWORD,
        )
        viewer_client, _ = _invite_and_join(
            app, operator_key, "viewer@pilot.local", "Val Viewer", "viewer", MEMBER_PASSWORD,
        )

        # Fresh sign-in as Owner via POST /api/team/session (cookie only, no Bearer header).
        owner_client = app.test_client()
        signed_in = owner_client.post(
            "/api/team/session",
            headers=TEAM_MARKER,
            json={"email": OWNER_EMAIL, "password": OWNER_PASSWORD},
        )
        assert signed_in.status_code == 200, signed_in.get_data(as_text=True)
        assert signed_in.get_json()["role"] == "owner"

        account = owner_client.get("/api/team/account")
        assert account.status_code == 200
        assert account.get_json()["role"] == "owner"

        # All 7 Owner console GET endpoints succeed with Owner session cookie alone.
        for path in OWNER_CONSOLE_GET_PATHS:
            response = owner_client.get(path)
            assert response.status_code == 200, f"{path} returned {response.status_code}: {response.get_data(as_text=True)}"

        # Cross-site Sec-Fetch-Site or mismatched Origin still gets 403 even with Owner cookie.
        for path in OWNER_CONSOLE_GET_PATHS:
            assert owner_client.get(path, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403, path
            assert owner_client.get(path, headers={"Origin": "https://evil.example"}).status_code == 403, path
            assert owner_client.get(path, headers={"Authorization": "Bearer wrong-key"}).status_code == 403, path

        # Mutations still require X-CuePorch-Team: 1 and Authorization: Bearer team-session.
        assert owner_client.post(
            "/api/presets",
            json={"kind": "watch", "name": "No header", "settings": {}},
        ).status_code == 403
        assert owner_client.post(
            "/api/presets",
            headers=TEAM_MARKER,
            json={"kind": "watch", "name": "Missing bearer", "settings": {}},
        ).status_code == 403
        assert owner_client.post(
            "/api/presets",
            headers={"Authorization": "Bearer team-session"},
            json={"kind": "watch", "name": "Missing CSRF header", "settings": {}},
        ).status_code == 403
        assert owner_client.put(
            "/api/team/sharing-policy",
            headers=TEAM_MARKER,
            json={"revision": "", "rules": {}},
        ).status_code == 403
        assert owner_client.post(
            "/api/showcases",
            headers=TEAM_MARKER,
            json={},
        ).status_code == 403

        # Unauthenticated, viewer, contributor, and admin (without Bearer team-session) still get 403.
        anon = app.test_client()
        for path in OWNER_CONSOLE_GET_PATHS:
            assert anon.get(path).status_code == 403, f"anon {path}"
            assert admin_client.get(path).status_code == 403, f"admin cookie-only {path}"
            assert contrib_client.get(path).status_code == 403, f"contrib cookie-only {path}"
            assert contrib_client.get(path, headers=TEAM_SESSION).status_code == 403, f"contrib marker {path}"
            assert viewer_client.get(path).status_code == 403, f"viewer cookie-only {path}"
            assert viewer_client.get(path, headers=TEAM_SESSION).status_code == 403, f"viewer marker {path}"

        # Admin without Bearer team-session still gets 403 on /api/library (existing invariant).
        assert admin_client.get("/api/library").status_code == 403
        assert admin_client.get("/api/library", headers=TEAM_SESSION).status_code == 200


def test_unauthenticated_nav_hidden_on_team_and_https_operator_pages(tmp_path):
    with ExitStack() as cleanup:
        https_origin = "https://station.example.org"
        app, operator_key = _make_workspace(tmp_path, cleanup, public_url=https_origin)
        owner_client, _ = _invite_and_join(
            app, operator_key, OWNER_EMAIL, "Scott Owner", "admin", OWNER_PASSWORD, make_owner=True,
        )

        # Unauthenticated /team/members keeps nav hidden and recovery key collapsed.
        anon = app.test_client()
        resp = anon.get("/team/members", base_url=https_origin)
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert 'data-team-authenticated="false" hidden>' in html
        assert 'id="teamOwnerSignIn"' in html
        assert '<details id="teamOperatorRecoveryDisclosure">' in html
        assert 'id="teamManagementAccess"' in html
        assert 'id="teamManagementKey"' in html

        # Unauthenticated /operator on HTTPS hides operator navigation.
        op_anon = anon.get("/operator", base_url=https_origin)
        assert op_anon.status_code == 200
        assert '<details class="operator-navigation" open hidden>' in op_anon.get_data(as_text=True)

        # Authenticated Owner gets visible nav on both /team/members and /operator.
        # Set cookie via loopback? Test client over HTTPS sends Secure cookies automatically.
        signed_in = owner_client.post(
            "/api/team/session",
            base_url=https_origin,
            headers=TEAM_MARKER | {"Origin": https_origin},
            json={"email": OWNER_EMAIL, "password": OWNER_PASSWORD},
        )
        assert signed_in.status_code == 200
        authed_members = owner_client.get("/team/members", base_url=https_origin)
        assert authed_members.status_code == 200
        assert 'data-team-authenticated="true">' in authed_members.get_data(as_text=True)
        authed_operator = owner_client.get("/operator", base_url=https_origin)
        assert authed_operator.status_code == 200
        assert '<details class="operator-navigation" open>' in authed_operator.get_data(as_text=True)


def test_team_members_browser_gate_and_owner_email_login(tmp_path):
    with ExitStack() as cleanup:
        app, operator_key = _make_workspace(tmp_path, cleanup)
        _invite_and_join(
            app, operator_key, OWNER_EMAIL, "Scott Owner", "admin", OWNER_PASSWORD, make_owner=True,
        )
        _invite_and_join(
            app, operator_key, "viewer@pilot.local", "Val Viewer", "viewer", MEMBER_PASSWORD,
        )
        service = make_server("127.0.0.1", 0, app, threaded=True)
        runner = Thread(target=service.serve_forever, daemon=True)
        runner.start()
        cleanup.callback(service.server_close)
        cleanup.callback(runner.join)
        cleanup.callback(service.shutdown)
        base = f"http://127.0.0.1:{service.server_port}"

        with sync_playwright() as pw, chromium(pw) as browser:
            # 1. Signed-out visitor sees clean Owner/Team Email+Password sign-in, no nav leak, collapsed recovery key.
            with browser.new_context() as context:
                page = context.new_page()
                console_errors = []
                page.on("response", lambda r: console_errors.append(f"{r.status} {r.url}") if r.status == 401 else None)
                page.goto(base + "/team/members")

                expect(page.locator("#teamOwnerSignIn")).to_be_visible()
                expect(page.get_by_label("Email", exact=True)).to_be_visible()
                expect(page.get_by_label("Password", exact=True)).to_be_visible()
                expect(page.locator(".operator-navigation")).to_be_hidden()
                expect(page.get_by_role("link", name="Team settings")).to_be_hidden()
                expect(page.get_by_label("Operator credential")).to_be_hidden()
                assert console_errors == [], f"Unexpected 401 probes while signed out: {console_errors}"

                # Recovery disclosure reveals Operator credential when opened.
                page.get_by_text("Emergency operator recovery key").click()
                expect(page.get_by_label("Operator credential")).to_be_visible()
                page.get_by_text("Emergency operator recovery key").click()
                expect(page.get_by_label("Operator credential")).to_be_hidden()

                # 2. Owner signs in via Email + Password -> management opens and Owner nav appears.
                page.get_by_label("Email", exact=True).fill(OWNER_EMAIL)
                page.get_by_label("Password", exact=True).fill(OWNER_PASSWORD)
                page.locator("#teamOwnerSignIn button[type=submit]").first.click()

                expect(page.locator("#teamManagement")).to_be_visible()
                expect(page.locator("#teamMembersSignInGate")).to_be_hidden()
                expect(page.locator(".operator-navigation")).to_be_visible()
                expect(page.get_by_role("link", name="Sharing restrictions")).to_be_visible()
                expect(page.locator("#teamMemberList")).to_contain_text(OWNER_EMAIL)

                # 3. Signed-in Owner session cookie directly reads all 7 APIs with HTTP 200 (no Bearer header).
                for path in OWNER_CONSOLE_GET_PATHS:
                    res = context.request.get(base + path)
                    assert res.status == 200, f"Browser Owner cookie GET {path} -> {res.status}"

            # 4. Viewer signing in via Email + Password does NOT unlock team management.
            with browser.new_context() as viewer_ctx:
                viewer_page = viewer_ctx.new_page()
                viewer_page.goto(base + "/team/members")
                viewer_page.get_by_label("Email", exact=True).fill("viewer@pilot.local")
                viewer_page.get_by_label("Password", exact=True).fill(MEMBER_PASSWORD)
                viewer_page.locator("#teamOwnerSignIn button[type=submit]").first.click()
                expect(viewer_page.locator("#teamMembersStatus")).to_contain_text("requires Owner or Administrator access")
                expect(viewer_page.locator("#teamManagement")).to_be_hidden()
                expect(viewer_page.locator(".operator-navigation")).to_be_visible()
                expect(viewer_page.get_by_role("link", name="Manage team members")).to_be_hidden()
