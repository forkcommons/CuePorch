"""Exercise the copied organization invitation and owner-managed member roster."""

from contextlib import ExitStack, closing
import json
import sqlite3
import time
from uuid import uuid4

from cueporch import dump
from institution import create_app
import organization
from browser import chromium
from playwright.sync_api import expect, sync_playwright
from test_desktop_worker_lifecycle import launch_desktop
from test_organization_directory import _app, _events, _headers, _workspace


OWNER = "primary-owner"


def _create_organization(home, name="North Shore"):
    client = _app(home, OWNER).test_client()
    created = client.post(
        "/desktop/api/organization",
        headers=_headers(OWNER),
        json={"name": name},
    )
    assert created.status_code == 201, created.get_data(as_text=True)
    return client, created.json


def _invite(client, name):
    return client.post(
        "/desktop/api/organization/members",
        headers=_headers(OWNER),
        json={"name": name},
    )


def _token(response):
    return response.json["path"].split("#", 1)[1]


def _claim(home, token, name, login="sam", password="correct horse battery staple"):
    return _app(home, OWNER).test_client().post(
        "/api/organization/join",
        json={"token": token, "name": name, "login": login, "password": password},
    )


def test_owner_invites_and_claim_changes_only_the_roster(tmp_path):
    home = tmp_path / "primary"
    identity = _workspace(home, "Primary station", OWNER)
    client, created = _create_organization(home)

    assert created["members"] == [{
        "id": created["members"][0]["id"],
        "name": "Primary station",
        "login": "",
        "sign_in_ready": False,
        "role": "owner",
        "state": "active",
        "joined": created["members"][0]["joined"],
        "invite_expires": None,
        "reset_pending": False,
    }]
    assert created["members"][0]["joined"] is not None
    assert created["members"][0]["id"] != identity["id"]

    assert client.get(
        "/desktop/api/organization/members", headers=_headers("wrong")
    ).status_code == 403
    assert client.post(
        "/desktop/api/organization/members",
        headers=_headers(OWNER),
        json={"name": "Sam", "role": "admin"},
    ).status_code == 400

    invitation = _invite(client, " Sam ")
    assert invitation.status_code == 201, invitation.get_data(as_text=True)
    invited = invitation.json["member"]
    assert invited["name"] == "Sam"
    assert invited["role"] == "member"
    assert invited["state"] == "invited"
    token = _token(invitation)
    assert organization.TOKEN.fullmatch(token)
    assert invitation.json["path"] == "/organization/join#" + token
    assert invitation.json["url"].endswith("/organization/join#" + token)
    assert "operator" not in invitation.json["url"].lower()
    assert "authorization" not in invitation.json["url"].lower()

    events = json.dumps(_events(home))
    assert token not in events
    with closing(sqlite3.connect(home / organization.DATABASE)) as con:
        stored = con.execute(
            "SELECT token_hash FROM organization_invitation"
        ).fetchone()[0]
    assert stored == organization._token_hash(token)
    assert token not in stored

    page = client.get("/organization/join")
    assert page.status_code == 200
    assert page.headers["Referrer-Policy"] == "no-referrer"
    assert page.headers["Cache-Control"] == "no-store"
    assert page.headers["Content-Security-Policy"] == "frame-ancestors 'none'"
    assert page.headers["X-Frame-Options"] == "DENY"
    assert b"member roster" in page.data

    claimed = _claim(home, token, "Sam")
    assert claimed.status_code == 200, claimed.get_data(as_text=True)
    assert claimed.headers.getlist("Set-Cookie") == []
    assert claimed.json == {
        "organization": "North Shore",
        "member": dict(id=invited["id"], name="Sam", role="member", state="active"),
    }
    assert _claim(home, token, "Sam again").status_code == 404

    members = client.get(
        "/desktop/api/organization/members", headers=_headers(OWNER)
    ).json["members"]
    member = next(row for row in members if row["id"] == invited["id"])
    assert member["state"] == "active"
    assert member["joined"] is not None
    assert member["invite_expires"] is None
    with closing(sqlite3.connect(home / organization.DATABASE)) as con:
        assert con.execute("SELECT COUNT(*) FROM organization_invitation").fetchone()[0] == 0
        assert token.encode() not in (home / organization.DATABASE).read_bytes()


def test_resend_expiry_cancel_and_owner_protection(tmp_path):
    home = tmp_path / "primary"
    _workspace(home, "Primary station", OWNER)
    client, created = _create_organization(home)
    owner_id = created["members"][0]["id"]

    assert client.delete(
        "/desktop/api/organization/members/" + owner_id, headers=_headers(OWNER)
    ).status_code == 409
    assert client.post(
        "/desktop/api/organization/members/" + owner_id + "/suspend",
        headers=_headers(OWNER),
    ).status_code == 409
    assert client.post(
        "/desktop/api/organization/members/" + owner_id + "/invite",
        headers=_headers(OWNER),
    ).status_code == 409

    first = _invite(client, "Sam")
    first_token = _token(first)
    member_id = first.json["member"]["id"]

    replaced = client.post(
        "/desktop/api/organization/members/" + member_id + "/invite",
        headers=_headers(OWNER),
    )
    assert replaced.status_code == 200, replaced.get_data(as_text=True)
    second_token = _token(replaced)
    assert second_token != first_token
    assert _claim(home, first_token, "Sam").status_code == 404
    assert _claim(home, second_token, "Sam").status_code == 200
    assert client.post(
        "/desktop/api/organization/members/" + member_id + "/invite",
        headers=_headers(OWNER),
    ).status_code == 409
    assert client.post(
        "/desktop/api/organization/members/" + member_id + "/suspend",
        headers=_headers(OWNER),
    ).status_code == 200
    assert client.post(
        "/desktop/api/organization/members/" + member_id + "/reactivate",
        headers=_headers(OWNER),
    ).status_code == 200
    assert _events(home)[-1] == (
        "member_reactivated", None, "member:" + owner_id
    )

    canceled = _invite(client, "Alex")
    assert canceled.status_code == 201
    cancelled_id = canceled.json["member"]["id"]
    canceled_token = _token(canceled)
    assert client.delete(
        "/desktop/api/organization/members/" + cancelled_id, headers=_headers(OWNER)
    ).status_code == 200
    assert _claim(home, canceled_token, "Alex").status_code == 404

    expired = _invite(client, "Rae")
    assert expired.status_code == 201
    expired_id = expired.json["member"]["id"]
    expired_token = _token(expired)
    with closing(sqlite3.connect(home / organization.DATABASE)) as con, con:
        con.execute(
            "UPDATE organization_invitation SET expires=? WHERE member=?",
            (time.time() - 1, expired_id),
        )
    assert _claim(home, expired_token, "Rae").status_code == 404
    members = client.get(
        "/desktop/api/organization/members", headers=_headers(OWNER)
    ).json["members"]
    assert next(row for row in members if row["id"] == expired_id)["state"] == "invited"
    assert client.delete(
        "/desktop/api/organization/members/" + expired_id, headers=_headers(OWNER)
    ).status_code == 200

    assert _claim(home, "x" * 43, "Nobody").status_code == 404
    assert _claim(home, "not-a-token", "Nobody").status_code == 400
    unclaimed = _invite(client, "Nobody")
    assert _claim(home, _token(unclaimed), "").status_code == 400


def test_removing_roster_member_does_not_touch_independent_child_account(tmp_path):
    home = tmp_path / "primary"
    _workspace(home, "Primary station", OWNER)
    child = home / "workspaces" / uuid4().hex
    child_operator = "child-owner-" + "c" * 24
    _workspace(child, "Child station", child_operator)
    collection = child / "collection"
    (collection / "objects").mkdir(parents=True)
    dump(
        collection / "manifest.json",
        {"schema": 1, "institution": "Child station", "works": []},
    )
    sentinel = child / "sentinel.txt"
    sentinel.write_text("child workspace data", encoding="utf8")

    child_app = create_app(
        collection, child / "institution.sqlite", child_operator, "Child station"
    )
    with ExitStack() as cleanup:
        for key, stop in list(child_app.extensions.items()):
            if key.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        child_client = child_app.test_client()
        admin = {
            "Authorization": "Bearer " + child_operator,
            "X-CuePorch-Team": "1",
        }
        invited = child_client.post(
            "/api/team/invitations",
            headers=admin,
            json={"email": "sam@example.test", "role": "viewer", "send_email": False},
        )
        assert invited.status_code == 201, invited.get_data(as_text=True)
        joined = child_client.post(
            "/api/team/join",
            headers={"X-CuePorch-Team": "1"},
            json={
                "invitation": invited.json["path"].split("#", 1)[1],
                "name": "Sam",
                "password": "correct horse battery staple",
            },
        )
        assert joined.status_code == 201, joined.get_data(as_text=True)
        assert child_client.get("/api/team/account").status_code == 200

        with closing(sqlite3.connect(child / "institution.sqlite")) as con:
            accounts = con.execute(
                "SELECT id,email,name,role FROM team_member ORDER BY id"
            ).fetchall()
            sessions = con.execute(
                "SELECT token_hash,member,expires FROM team_session ORDER BY token_hash"
            ).fetchall()
        assert accounts and sessions

        client, created = _create_organization(home)
        parent_member = _invite(client, "Sam")
        assert parent_member.status_code == 201
        assert _claim(home, _token(parent_member), "Sam").status_code == 200

        assert _app(child, child_operator).test_client().post(
            "/desktop/api/organization/members",
            headers=_headers(child_operator),
            json={"name": "Sam"},
        ).status_code == 403

        removed = client.delete(
            "/desktop/api/organization/members/" + parent_member.json["member"]["id"],
            headers=_headers(OWNER),
        )
        assert removed.status_code == 200
        assert child_client.get("/api/team/account").status_code == 200
        with closing(sqlite3.connect(child / "institution.sqlite")) as con:
            assert con.execute(
                "SELECT id,email,name,role FROM team_member ORDER BY id"
            ).fetchall() == accounts
            assert con.execute(
                "SELECT token_hash,member,expires FROM team_session ORDER BY token_hash"
            ).fetchall() == sessions
        assert sentinel.read_text(encoding="utf8") == "child workspace data"
        assert (child / "workspace.json").is_file()


def test_public_institution_app_does_not_mount_desktop_roster_routes(tmp_path):
    collection = tmp_path / "server"
    (collection / "objects").mkdir(parents=True)
    dump(
        collection / "manifest.json",
        {"schema": 1, "institution": "Server station", "works": []},
    )
    operator = "server-operator-" + "s" * 24
    app = create_app(collection, tmp_path / "server.sqlite", operator, "Server station")
    with ExitStack() as cleanup:
        for key, stop in list(app.extensions.items()):
            if key.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        client = app.test_client()
        assert client.get("/desktop/api/organization").status_code == 404
        assert client.get("/desktop/api/organization/members").status_code == 404
        assert client.post(
            "/desktop/api/organization/members", json={"name": "Sam"}
        ).status_code == 404
        assert client.get("/organization/join").status_code == 404
        assert client.post(
            "/api/organization/join", json={"token": "x" * 43, "name": "Sam"}
        ).status_code == 404


def test_owner_creates_and_opens_copied_invitation_in_browser(tmp_path):
    home = tmp_path / "desktop"
    with launch_desktop(home) as (_base, url, _headers):
        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            page.goto(url)
            page.get_by_label("Institution name").fill("Primary station")
            page.get_by_role("button", name="Save setup").click()
            expect(page.get_by_role("status")).to_have_text("Setup saved.")

            page.get_by_text("Local organization", exact=True).click()
            page.get_by_label("Organization name").fill("North Shore")
            page.get_by_role("button", name="Create organization").click()
            expect(page.locator("#organizationName")).to_have_text("North Shore")
            expect(page.get_by_text(
                "Primary station (owner, organization sign-in not set up)", exact=True
            )).to_be_visible()

            page.get_by_label("Member name").fill("Sam")
            page.get_by_role("button", name="Create invitation").click()
            expect(page.locator("#organizationInvitation")).to_be_visible()
            invitation = page.locator("#organizationInvitationLink").input_value()
            assert "/organization/join#" in invitation
            assert "owner" in page.locator("#organizationMembers").inner_text()

            claim = browser.new_page()
            claim.goto(invitation)
            claim.get_by_label("Your name").fill("Sam")
            claim.get_by_label("Sign-in name").fill("sam")
            claim.get_by_label("Password", exact=True).fill("correct horse battery staple")
            claim.get_by_label("Confirm password").fill("correct horse battery staple")
            claim.get_by_role("button", name="Claim on this device").click()
            expect(claim.get_by_text("You are on the member roster.")).to_be_visible()
            expect(claim.locator("#joinOrganization")).to_have_text("North Shore")

            claim.get_by_role("link", name="Open organization sign-in").click()
            claim.get_by_label("Sign-in name").fill("sam")
            claim.get_by_label("Password").fill("correct horse battery staple")
            claim.get_by_role("button", name="Sign in to the organization").click()
            expect(claim.locator("#organizationMemberName")).to_have_text("Sam")
            expect(claim.locator("#organizationMemberOrganization")).to_have_text("North Shore")
            expect(claim.locator("#organizationMemberLogin")).to_have_text("sam")
            claim.get_by_role("button", name="Sign out of the organization").click()
            expect(claim.get_by_role("button", name="Sign in to the organization")).to_be_visible()

            page.reload()
            page.get_by_text("Local organization", exact=True).click()
            expect(page.get_by_text("Sam (member, organization sign-in ready)", exact=True)).to_be_visible()


def test_owner_resets_member_sign_in_in_browser(tmp_path):
    home = tmp_path / "desktop"
    owner = "primary-owner-reset-0000000000000000"
    _workspace(home, "Primary station", owner)
    client = _app(home, owner).test_client()
    created = client.post(
        "/desktop/api/organization",
        headers=_headers(owner),
        json={"name": "North Shore"},
    )
    assert created.status_code == 201, created.get_data(as_text=True)
    invited = client.post(
        "/desktop/api/organization/members",
        headers=_headers(owner),
        json={"name": "Sam"},
    )
    assert invited.status_code == 201, invited.get_data(as_text=True)
    assert _claim(home, _token(invited), "Sam").status_code == 200

    with launch_desktop(home) as (_base, url, _desktop_headers):
        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            page.set_default_timeout(15000)
            page.goto(url)
            page.get_by_text("Local organization", exact=True).click()
            expect(page.get_by_text(
                "Sam (member, organization sign-in ready)", exact=True
            )).to_be_visible()
            owner_row = page.locator("#organizationMembers li").filter(
                has_text="Primary station (owner"
            )
            assert owner_row.get_by_role(
                "button", name="Reset organization sign-in"
            ).count() == 0
            page.get_by_role("button", name="Reset organization sign-in").click()
            expect(page.locator("#message")).to_contain_text(
                "Current organization sessions stay signed in until the member redeems it"
            )
            expect(page.locator("#organizationInvitationLabel")).to_have_text(
                "Organization sign-in reset link"
            )
            expect(page.locator("#organizationInvitationHelp")).to_contain_text(
                "ends all of that member's organization sessions"
            )
            reset_url = page.locator("#organizationInvitationLink").input_value()
            assert "?setup=1&reset=1#" in reset_url

            member = browser.new_page()
            member.set_default_timeout(15000)
            member.goto(reset_url)
            expect(member.locator("#joinHeading")).to_have_text("Reset organization sign-in")
            expect(member.locator("#joinIntro")).to_contain_text(
                "ends every organization session for this member"
            )
            expect(member.get_by_label("Your name")).to_be_hidden()
            member.get_by_label("Sign-in name").fill("sam.new")
            member.get_by_label("Password", exact=True).fill("new browser reset password")
            member.get_by_label("Confirm password").fill("new browser reset password")
            member.get_by_role("button", name="Save new organization sign-in").click()
            expect(member.locator("#joinDoneText")).to_contain_text(
                "Every previous organization session for this member was ended."
            )
            expect(member.locator("#joinOrganization")).to_have_text("North Shore")
            member.get_by_role("link", name="Open organization sign-in").click()
            member.get_by_label("Sign-in name").fill("sam.new")
            member.get_by_label("Password").fill("new browser reset password")
            member.get_by_role("button", name="Sign in to the organization").click()
            expect(member.locator("#organizationMemberName")).to_have_text("Sam")
            expect(member.locator("#organizationMemberLogin")).to_have_text("sam.new")

            page.reload()
            page.get_by_text("Local organization", exact=True).click()
            expect(page.get_by_text(
                "Sam (member, organization sign-in ready)", exact=True
            )).to_be_visible()
            expect(page.get_by_role(
                "button", name="Reset organization sign-in"
            )).to_have_count(1)


def test_owner_cancels_pending_reset_in_browser(tmp_path):
    home = tmp_path / "desktop"
    owner = "primary-owner-cancel-0000000000000000"
    _workspace(home, "Primary station", owner)
    client = _app(home, owner).test_client()
    created = client.post(
        "/desktop/api/organization",
        headers=_headers(owner),
        json={"name": "North Shore"},
    )
    assert created.status_code == 201, created.get_data(as_text=True)
    invited = client.post(
        "/desktop/api/organization/members",
        headers=_headers(owner),
        json={"name": "Sam"},
    )
    assert invited.status_code == 201, invited.get_data(as_text=True)
    assert _claim(home, _token(invited), "Sam").status_code == 200

    with launch_desktop(home) as (_base, url, _desktop_headers):
        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            page.set_default_timeout(15000)
            page.goto(url)
            page.get_by_text("Local organization", exact=True).click()
            expect(page.get_by_text(
                "Sam (member, organization sign-in ready)", exact=True
            )).to_be_visible()
            assert page.get_by_role(
                "button", name="Cancel reset link"
            ).count() == 0

            page.get_by_role("button", name="Reset organization sign-in").click()
            expect(page.locator("#organizationInvitationLabel")).to_have_text(
                "Organization sign-in reset link"
            )
            expect(page.get_by_role(
                "button", name="Cancel reset link"
            )).to_be_visible()
            page.get_by_role("button", name="Cancel reset link").click()
            expect(page.locator("#message")).to_have_text(
                "Reset link canceled. The older link no longer works."
            )
            expect(page.get_by_role(
                "button", name="Cancel reset link"
            )).to_have_count(0)
