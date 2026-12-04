"""Explicit organization account links on the operator's configured HTTPS server."""

from contextlib import closing
import sqlite3

from playwright.sync_api import expect, sync_playwright

from browser import chromium
import organization
from institution import create_app

from test_organization_server_access import (
    MEMBER_PASSWORD, ORIGIN, TEAM_PASSWORD, _app, _claim, _create_organization,
    _invite, _operator, _org_headers, _owner_client, _running, _sign_in,
    _team_headers, _workspace,
)
from test_organization_server_browser import (
    OPERATOR, _certificate, _port, _served, _stop, _owner_session,
)


def _member_account(app, home, origin=ORIGIN):
    client = app.test_client()
    invited = client.post(
        "/api/team/invitations", base_url=origin, headers=_team_headers(_operator(home)),
        json={"email": "sam@example.test", "role": "viewer", "send_email": False},
    )
    assert invited.status_code == 201, invited.get_data(as_text=True)
    joined = client.post(
        "/api/team/join", base_url=origin, headers={"X-CuePorch-Team": "1"},
        json={"invitation": invited.json["path"].split("#", 1)[1],
              "name": "Sam Workspace", "password": TEAM_PASSWORD},
    )
    assert joined.status_code == 201, joined.get_data(as_text=True)
    return joined.json, joined.headers["Set-Cookie"].split(";", 1)[0]


def _member_session(app, email="sam@example.test"):
    client = app.test_client()
    response = client.post(
        "/api/team/session", base_url=ORIGIN, headers={"X-CuePorch-Team": "1"},
        json={"email": email, "password": TEAM_PASSWORD},
    )
    assert response.status_code == 200, response.get_data(as_text=True)
    return client


def _link_states(home):
    with closing(sqlite3.connect(home / organization.DATABASE)) as con:
        return [
            row[0] for row in con.execute(
                "SELECT state FROM organization_link ORDER BY requested",
            )
        ]


def _team_role(home, email):
    with closing(sqlite3.connect(home / "institution.sqlite")) as con:
        row = con.execute(
            "SELECT role FROM team_member WHERE email=? AND removed IS NULL", (email,),
        ).fetchone()
    assert row is not None
    return row[0]


def test_server_link_requires_both_sessions_and_exact_owner_approval(tmp_path, monkeypatch):
    home = tmp_path / "server"
    _workspace(home)
    app = _app(monkeypatch, home)
    with _running(app):
        owner = _owner_client(app, home)
        _create_organization(owner)
        invitation = _invite(owner)
        member_id = invitation["member"]["id"]
        _claim(app, invitation["path"].split("#", 1)[1])
        account, _ = _member_account(app, home)

        member, signed = _sign_in(app, base=ORIGIN)
        assert signed.status_code == 200, signed.get_data(as_text=True)
        # The member browser holds both separate cookies: organization and
        # workspace account.
        team_login = member.post(
            "/api/team/session", base_url=ORIGIN,
            headers={"X-CuePorch-Team": "1"},
            json={"email": "sam@example.test", "password": TEAM_PASSWORD},
        )
        assert team_login.status_code == 200, team_login.get_data(as_text=True)
        assert member.get("/api/team/account-link", base_url=ORIGIN).status_code == 200

        # Neither cookie alone can read the other authority.
        org_only, _ = _sign_in(app, base=ORIGIN)
        assert org_only.get("/api/team/account-link", base_url=ORIGIN).status_code == 401
        team_only = _member_session(app)
        assert team_only.get("/api/organization/account-links", base_url=ORIGIN).status_code == 401
        assert owner.get("/api/organization/account-links", base_url=ORIGIN).status_code == 401

        # The old desktop link routes stay excluded. The separate grant
        # surface uses its own server path.
        assert org_only.get("/api/team/organization-link", base_url=ORIGIN).status_code == 404
        assert org_only.get("/api/organization/links", base_url=ORIGIN).status_code == 404
        assert owner.get("/api/team/organization-grants", base_url=ORIGIN).status_code == 404
        assert owner.get("/api/team/account-grants", base_url=ORIGIN).status_code == 200

        # The configured origin and Host are part of the authority check.
        assert member.get(
            "/api/team/account-link", base_url="https://other.example.test",
        ).status_code == 403
        assert member.post(
            "/api/team/account-link", base_url=ORIGIN,
            headers={"X-CuePorch-Team": "1", "Origin": "https://other.example.test"},
            json={"revision": "any", "confirm": True},
        ).status_code == 403

        status = member.get("/api/team/account-link", base_url=ORIGIN)
        assert status.status_code == 200, status.get_data(as_text=True)
        data = status.json
        assert data["organization"]["name"] == "North Shore"
        assert data["member"]["id"] == member_id
        assert data["account"]["email"] == "sam@example.test"
        assert data["owner"] is False
        assert data["link"] is None
        revision = data["workspace"]["revision"]
        assert revision

        # A stale workspace revision is refused.
        stale = member.post(
            "/api/team/account-link", base_url=ORIGIN,
            headers={"X-CuePorch-Team": "1"},
            json={"revision": revision + "-stale", "confirm": True},
        )
        assert stale.status_code == 409, stale.get_data(as_text=True)

        # Only the authenticated workspace account, with a current
        # organization member, can propose the exact link.
        proposed = member.post(
            "/api/team/account-link", base_url=ORIGIN,
            headers={"X-CuePorch-Team": "1"},
            json={"revision": revision, "confirm": True},
        )
        assert proposed.status_code == 201, proposed.get_data(as_text=True)
        link = proposed.json["link"]
        assert link["state"] == "proposed"

        # A non-Owner workspace account cannot approve or decline it.
        assert member.post(
            "/api/team/account-links/" + link["id"] + "/approve", base_url=ORIGIN,
            headers={"X-CuePorch-Team": "1"},
            json={"revision": link["revision"], "confirm": True},
        ).status_code == 403
        assert member.post(
            "/api/team/account-links/" + link["id"] + "/decline", base_url=ORIGIN,
            headers={"X-CuePorch-Team": "1"},
            json={"revision": link["revision"], "confirm": True},
        ).status_code == 403

        # The Owner must use the exact link revision.
        wrong = owner.post(
            "/api/team/account-links/" + link["id"] + "/approve", base_url=ORIGIN,
            headers=_org_headers(),
            json={"revision": "wrong", "confirm": True},
        )
        assert wrong.status_code == 409, wrong.get_data(as_text=True)
        approved = owner.post(
            "/api/team/account-links/" + link["id"] + "/approve", base_url=ORIGIN,
            headers=_org_headers(),
            json={"revision": link["revision"], "confirm": True},
        )
        assert approved.status_code == 200, approved.get_data(as_text=True)
        assert approved.json["link"]["state"] == "active"
        assert _team_role(home, "sam@example.test") == "viewer"

        # The link grants no role, session or separate derived grant.
        assert _link_states(home) == ["active"]
        assert member.get("/api/organization/account-links", base_url=ORIGIN).status_code == 200
        assert owner.get("/api/team/organization-grants", base_url=ORIGIN).status_code == 404
        assert owner.get("/api/team/account-grants", base_url=ORIGIN).status_code == 200

        # Suspending the real roster member revokes the active link. The
        # independent workspace session and role stay unchanged.
        suspended = owner.post(
            "/api/team/organization/members/" + member_id + "/suspend",
            base_url=ORIGIN, headers=_org_headers(), json={},
        )
        assert suspended.status_code == 200, suspended.get_data(as_text=True)
        assert _team_role(home, "sam@example.test") == "viewer"
        after_suspend = member.get("/api/team/account-link", base_url=ORIGIN)
        assert after_suspend.status_code == 200, after_suspend.get_data(as_text=True)
        assert after_suspend.json["member"] is None
        assert after_suspend.json["link"] is None
        assert _link_states(home) == ["revoked"]

        # Reactivation restores only the roster state; it does not restore the
        # old link.
        reactivated = owner.post(
            "/api/team/organization/members/" + member_id + "/reactivate",
            base_url=ORIGIN, headers=_org_headers(), json={},
        )
        assert reactivated.status_code == 200, reactivated.get_data(as_text=True)
        fresh, signed_again = _sign_in(app, base=ORIGIN)
        assert signed_again.status_code == 200
        team_again = fresh.post(
            "/api/team/session", base_url=ORIGIN,
            headers={"X-CuePorch-Team": "1"},
            json={"email": "sam@example.test", "password": TEAM_PASSWORD},
        )
        assert team_again.status_code == 200, team_again.get_data(as_text=True)
        assert fresh.get("/api/team/account-link", base_url=ORIGIN).status_code == 200
        assert fresh.get(
            "/api/team/account-link", base_url=ORIGIN,
        ).json["link"]["state"] == "revoked"
        links = fresh.get("/api/organization/account-links", base_url=ORIGIN)
        assert links.status_code == 200, links.get_data(as_text=True)
        assert [row["state"] for row in links.json["links"]] == ["revoked"]
        assert _link_states(home) == ["revoked"]


def test_server_account_link_routes_require_configured_origin(tmp_path, monkeypatch):
    home = tmp_path / "server"
    _workspace(home)
    for configured in (None, "http://studio.example.test"):
        app = _app(monkeypatch, home, origin=configured)
        with _running(app):
            client = app.test_client()
            for path in (
                "/team/account-link",
                "/api/team/account-link",
                "/api/organization/account-links",
                "/api/team/account-grants",
            ):
                assert client.get(path, base_url=ORIGIN).status_code == 404, path


def test_split_browser_member_and_owner_link_on_https_server(tmp_path, monkeypatch):
    home = tmp_path / "server"
    _workspace(home, operator=OPERATOR)
    proxy_port = _port()
    origin = f"https://studio.example.test:{proxy_port}"
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", origin)
    app = create_app(
        home / "collection", home / "institution.sqlite", OPERATOR, "Studio",
    )
    owner_name, owner_value = _owner_session(app, origin)
    member_name, member_value = _member_account(app, home, origin)[1].split("=", 1)
    app_port = _port()
    cert, cert_key = _certificate(home)

    try:
        with _served(app, app_port, proxy_port, cert, cert_key):
            with sync_playwright() as playwright:
                browser = chromium(
                    playwright,
                    args=["--host-resolver-rules=MAP studio.example.test 127.0.0.1"],
                )
                owner = browser.new_context(ignore_https_errors=True)
                owner.add_cookies([{
                    "name": owner_name, "value": owner_value, "url": origin,
                    "secure": True, "httpOnly": True, "sameSite": "Lax",
                }])
                page = owner.new_page()
                page.set_default_timeout(20000)
                page.goto(origin + "/team/organization")
                expect(page.locator("#organizationCreate")).to_be_visible()
                page.locator("#organizationCreateForm input[name=name]").fill("North Shore")
                page.get_by_role("button", name="Create organization").click()
                expect(page.locator("#organizationAdmin")).to_be_visible(timeout=20000)
                page.locator("#organizationInviteForm input[name=name]").fill("Sam")
                page.get_by_role("button", name="Create single-use invitation").click()
                expect(page.locator("#organizationInvitation")).to_be_visible()
                invitation = page.locator("#organizationInvitation input").input_value()

                member = browser.new_context(ignore_https_errors=True)
                member.add_cookies([{
                    "name": member_name, "value": member_value, "url": origin,
                    "secure": True, "httpOnly": True, "sameSite": "Lax",
                }])
                remote = member.new_page()
                remote.set_default_timeout(20000)
                remote.goto(invitation)
                remote.locator("#joinName").fill("Sam")
                remote.locator("#joinLogin").fill("sam")
                remote.locator("#joinPassword").fill(MEMBER_PASSWORD)
                remote.locator("#joinConfirm").fill(MEMBER_PASSWORD)
                remote.get_by_role("button", name="Claim organization membership").click()
                expect(remote.locator("#joinDone")).to_be_visible()

                remote.goto(origin + "/organization")
                remote.locator("#organizationLogin").fill("sam")
                remote.locator("#organizationPassword").fill(MEMBER_PASSWORD)
                remote.get_by_role("button", name="Sign in to the organization").click()
                expect(remote.locator("#organizationMemberView")).to_be_visible()

                # The member sees the explicit server page, not the desktop
                # link path, and proposes from this split browser. The server
                # page must not request the desktop grant API at all.
                grant_requests = []
                remote.on("request", lambda request: grant_requests.append(request.url)
                          if request.url.endswith("/api/team/organization-grants") else None)
                remote.goto(origin + "/team/account-link")
                expect(remote.locator("#organizationLinkReady")).to_be_visible()
                expect(remote.locator("#organizationLinkAccount")).to_contain_text(
                    "sam@example.test"
                )
                expect(remote.locator("#organizationLinkOrganization")).to_have_text(
                    "North Shore"
                )
                assert grant_requests == []
                remote.get_by_role("button", name="Link this workspace account").click()
                expect(remote.locator("#organizationLinkState")).to_contain_text(
                    "Waiting for the workspace Owner to approve it."
                )

                # The Owner's separate browser sees and approves that exact
                # request.
                page.goto(origin + "/team/account-link")
                expect(page.locator("#organizationLinkApprovals")).to_contain_text("Sam")
                page.get_by_role("button", name="Approve").click()
                expect(page.locator("#organizationLinkApprovals")).to_contain_text(
                    "Active since"
                )

                remote.reload()
                expect(remote.locator("#organizationLinkState")).to_contain_text(
                    "active"
                )
                expect(remote.locator("#organizationLinkState")).to_contain_text(
                    "No workspace access was granted or changed."
                )
                assert _link_states(home) == ["active"]

                # The navigation uses the server page, while the desktop link
                # path remains excluded.
                remote.goto(origin + "/team")
                expect(remote.get_by_role(
                    "link", name="Organization account link",
                )).to_be_visible()
                missing = remote.goto(origin + "/team/organization-link")
                assert missing is not None and missing.status == 404

                # A different Host is not the configured origin.
                wrong_host = remote.goto(
                    f"https://127.0.0.1:{proxy_port}/team/account-link"
                )
                assert wrong_host is not None and wrong_host.status == 403

                # The desktop grant interface is not mounted on the server;
                # the server page and API use the separate account-grant path.
                assert remote.goto(origin + "/api/team/organization-grants").status == 404
                assert remote.goto(origin + "/api/team/account-grants").status == 200

                # Suspending the real roster member revokes the active link.
                page.goto(origin + "/team/organization")
                sam = page.locator("#organizationRoster li", has_text="Sam")
                page.once("dialog", lambda dialog: dialog.accept())
                sam.get_by_role("button", name="Suspend").click()
                expect(page.locator("#organizationAdminMessage")).to_have_text(
                    "Member suspended."
                )
                assert _link_states(home) == ["revoked"]
                assert _team_role(home, "sam@example.test") == "viewer"

                remote.goto(origin + "/team/account-link")
                expect(remote.locator("#organizationLinkNoOrganization")).to_be_visible()

                # Reactivation does not restore the old link.
                page.reload()
                sam = page.locator("#organizationRoster li", has_text="Sam")
                page.once("dialog", lambda dialog: dialog.accept())
                sam.get_by_role("button", name="Reactivate").click()
                expect(page.locator("#organizationAdminMessage")).to_have_text(
                    "Member reactivated."
                )
                remote.goto(origin + "/organization")
                remote.locator("#organizationLogin").fill("sam")
                remote.locator("#organizationPassword").fill(MEMBER_PASSWORD)
                remote.get_by_role("button", name="Sign in to the organization").click()
                expect(remote.locator("#organizationMemberView")).to_be_visible()
                remote.goto(origin + "/team/account-link")
                expect(remote.locator("#organizationLinkState")).to_contain_text("revoked")
                expect(remote.get_by_role(
                    "button", name="Link this workspace account",
                )).to_be_visible()
                browser.close()
    finally:
        _stop(app)
