"""Explicit local organization membership to workspace account links."""

from contextlib import ExitStack, closing
import hashlib
import json
import sqlite3
import time
from urllib.parse import urlsplit
from uuid import uuid4

import requests
from browser import chromium
from playwright.sync_api import expect, sync_playwright

from cueporch import dump
from institution import create_app
import organization
from test_desktop_worker_lifecycle import launch_desktop
from test_organization_directory import _app, _headers, _workspace


OWNER = "primary-owner-account-link-00000000000"
CHILD_OWNER = "child-owner-account-link-000000000000"
MEMBER_PASSWORD = "synthetic organization member password"
TEAM_PASSWORD = "synthetic workspace account password"


def _create_organization(home):
    client = _app(home, OWNER).test_client()
    created = client.post(
        "/desktop/api/organization", headers=_headers(OWNER),
        json={"name": "North Shore"},
    )
    assert created.status_code == 201, created.get_data(as_text=True)
    return client


def _invite_and_claim(home, client, name="Sam", login="sam"):
    invited = client.post(
        "/desktop/api/organization/members", headers=_headers(OWNER),
        json={"name": name},
    )
    assert invited.status_code == 201, invited.get_data(as_text=True)
    token = invited.json["path"].split("#", 1)[1]
    claimed = _app(home, OWNER).test_client().post(
        "/api/organization/join",
        json={"token": token, "name": name, "login": login,
              "password": MEMBER_PASSWORD},
    )
    assert claimed.status_code == 200, claimed.get_data(as_text=True)
    return invited.json["member"]["id"], login


def _organization_cookie(home, login="sam"):
    response = _app(home, OWNER).test_client().post(
        "/api/organization/session",
        headers={"X-CuePorch-Organization": "1"},
        json={"login": login, "password": MEMBER_PASSWORD},
    )
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.headers["Set-Cookie"].split(";", 1)[0].split("=", 1)[1]


def _session_cookie(response):
    value = response.headers.get("Set-Cookie", "")
    assert value
    name, token = value.split(";", 1)[0].split("=", 1)
    return name, token


def _workspace_app(home, directory, operator):
    (directory / "collection" / "objects").mkdir(parents=True, exist_ok=True)
    dump(
        directory / "collection" / "manifest.json",
        {"schema": 1, "institution": "Studio", "works": []},
    )
    app = create_app(
        directory / "collection", directory / "institution.sqlite", operator, "Studio",
    )
    organization.register_claim(app, home, lambda secure: None, directory)
    return app


def _browser_private_work(directory, title):
    media = b"organization-derived browser fixture"
    digest = hashlib.sha256(media).hexdigest()
    (directory / "collection" / "objects" / digest).write_bytes(media)
    manifest_path = directory / "collection" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf8"))
    uid = str(uuid4())
    manifest["works"].append(dict(
        id=uid, title=title, provider="fixture", source_id=title, source_url="",
        files=[dict(role="playback", format="mp4", sha256=digest, bytes=len(media))],
    ))
    dump(manifest_path, manifest)
    return uid


def _team_invite(client, operator, email, role):
    return client.post(
        "/api/team/invitations",
        headers={"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1"},
        json={"email": email, "role": role, "send_email": False},
    )


def _team_join(client, token, name):
    return client.post(
        "/api/team/join",
        headers={"X-CuePorch-Team": "1"},
        json={"invitation": token, "name": name, "password": TEAM_PASSWORD},
    )


def _make_owner(client, operator, email="owner@example.test"):
    invited = _team_invite(client, operator, email, "admin")
    assert invited.status_code == 201, invited.get_data(as_text=True)
    joined = _team_join(client, invited.json["path"].split("#", 1)[1], "Workspace Owner")
    assert joined.status_code == 201, joined.get_data(as_text=True)
    response = client.put(
        "/api/team/owner/" + joined.json["id"],
        headers={"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1"},
        json={"previous": None},
    )
    assert response.status_code == 204, response.get_data(as_text=True)
    return joined


def _make_member(client, operator, email="sam@example.test"):
    invited = _team_invite(client, operator, email, "viewer")
    assert invited.status_code == 201, invited.get_data(as_text=True)
    joined = _team_join(client, invited.json["path"].split("#", 1)[1], "Sam")
    assert joined.status_code == 201, joined.get_data(as_text=True)
    return joined


def _enroll(home, directory, operator):
    shell = _app(directory, operator).test_client()
    response = shell.post(
        "/desktop/api/organization/workspaces", headers=_headers(operator),
    )
    assert response.status_code == 200, response.get_data(as_text=True)
    return shell


def _link_status(client):
    response = client.get("/api/team/organization-link")
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.json


def _team_snapshot(directory):
    with closing(sqlite3.connect(directory / "institution.sqlite")) as con:
        members = con.execute(
            "SELECT id,email,name,role,password_hash FROM team_member ORDER BY id"
        ).fetchall()
        sessions = con.execute(
            "SELECT token_hash,member,expires FROM team_session ORDER BY token_hash"
        ).fetchall()
    manifest = (directory / "collection" / "manifest.json").read_bytes()
    return members, sessions, manifest


def test_link_requires_both_sessions_and_owner_approval(tmp_path):
    home = tmp_path / "primary"
    primary = _workspace(home, "Primary station", OWNER)
    client = _create_organization(home)
    member_id, _login = _invite_and_claim(home, client)
    org_cookie = _organization_cookie(home)

    child = home / "workspaces" / uuid4().hex
    child_identity = _workspace(child, "Studio", CHILD_OWNER)
    _enroll(home, child, CHILD_OWNER)
    app = _workspace_app(home, child, CHILD_OWNER)
    with ExitStack() as cleanup:
        for key, stop in list(app.extensions.items()):
            if key.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        owner = app.test_client()
        owner_join = _make_owner(owner, CHILD_OWNER)
        owner_name, owner_token = _session_cookie(owner_join)

        member = app.test_client()
        member_join = _make_member(member, CHILD_OWNER)
        member_name, member_token = _session_cookie(member_join)
        member.set_cookie("cueporch-org", org_cookie)

        assert _link_status(member)["member"]["id"] == member_id
        assert _link_status(member)["workspace"]["enrolled"] is True
        before = _team_snapshot(child)

        without_team = app.test_client()
        without_team.set_cookie("cueporch-org", org_cookie)
        assert without_team.get("/api/team/organization-link").status_code == 401
        response = without_team.post(
            "/api/team/organization-link",
            headers={"X-CuePorch-Team": "1"},
            json={"revision": _link_status(member)["workspace"]["revision"], "confirm": True},
        )
        assert response.status_code == 401

        without_org = app.test_client()
        without_org.set_cookie(member_name, member_token)
        assert without_org.get("/api/team/organization-link").json["member"] is None
        response = without_org.post(
            "/api/team/organization-link",
            headers={"X-CuePorch-Team": "1"},
            json={"revision": _link_status(member)["workspace"]["revision"], "confirm": True},
        )
        assert response.status_code == 401

        status = _link_status(member)
        response = member.post(
            "/api/team/organization-link",
            headers={"X-CuePorch-Team": "1"},
            json={"revision": "stale", "confirm": True},
        )
        assert response.status_code == 409
        proposed = member.post(
            "/api/team/organization-link",
            headers={"X-CuePorch-Team": "1"},
            json={"revision": status["workspace"]["revision"], "confirm": True},
        )
        assert proposed.status_code == 201, proposed.get_data(as_text=True)
        link = proposed.json["link"]
        assert link["state"] == "proposed"
        assert "login" not in json.dumps(proposed.json)
        assert "member" not in proposed.json

        # A member cannot approve, and an owner cannot approve with a stale revision.
        denial = member.post(
            "/api/team/organization-links/" + link["id"] + "/approve",
            headers={"X-CuePorch-Team": "1"},
            json={"revision": link["revision"], "confirm": True},
        )
        assert denial.status_code == 403
        stale = owner.post(
            "/api/team/organization-links/" + link["id"] + "/approve",
            headers={"X-CuePorch-Team": "1"},
            json={"revision": "stale", "confirm": True},
        )
        assert stale.status_code == 409

        approved = owner.post(
            "/api/team/organization-links/" + link["id"] + "/approve",
            headers={"X-CuePorch-Team": "1"},
            json={"revision": link["revision"], "confirm": True},
        )
        assert approved.status_code == 200, approved.get_data(as_text=True)
        assert approved.json["link"]["state"] == "active"
        assert _link_status(member)["link"]["state"] == "active"
        assert _link_status(owner)["approvals"][0]["state"] == "active"
        org_links = _app(home, OWNER).test_client()
        org_links.set_cookie("cueporch-org", org_cookie)
        links = org_links.get("/api/organization/links")
        assert links.status_code == 200, links.get_data(as_text=True)
        assert links.json["links"][0]["workspace"]["name"] == "Studio"
        assert links.json["links"][0]["state"] == "active"
        assert links.json["links"][0]["workspace"]["id"] == child_identity["id"]
        assert "account" not in links.json["links"][0]
        assert "login" not in json.dumps(links.json)

        # The link changes no workspace role, session or library content.
        assert _team_snapshot(child) == before
        assert member.get("/api/team/account").json["role"] == "viewer"
        assert member.get("/api/team/members").status_code == 403
        assert (child / "collection" / "manifest.json").read_bytes() == before[2]
        assert child_identity["id"] == links.json["links"][0]["workspace"]["id"]

        # The link is durable and a member can unlink only through the same proof.
        durable = app.test_client()
        durable.set_cookie(member_name, member_token)
        durable.set_cookie("cueporch-org", org_cookie)
        assert _link_status(durable)["link"]["state"] == "active"
        unlink = durable.post(
            "/api/team/organization-links/" + link["id"] + "/unlink",
            headers={"X-CuePorch-Team": "1"},
            json={"revision": approved.json["link"]["revision"], "confirm": True},
        )
        assert unlink.status_code == 204
        assert _link_status(durable)["link"]["state"] == "unlinked"
        assert _team_snapshot(child) == before


def test_removed_workspace_account_revokes_active_link(tmp_path):
    home = tmp_path / "primary"
    _workspace(home, "Primary station", OWNER)
    client = _create_organization(home)
    _invite_and_claim(home, client)
    org_cookie = _organization_cookie(home)

    child = home / "workspaces" / uuid4().hex
    _workspace(child, "Studio", CHILD_OWNER)
    _enroll(home, child, CHILD_OWNER)
    app = _workspace_app(home, child, CHILD_OWNER)
    with ExitStack() as cleanup:
        for key, stop in list(app.extensions.items()):
            if key.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        owner = app.test_client()
        _make_owner(owner, CHILD_OWNER)
        member = app.test_client()
        joined = _make_member(member, CHILD_OWNER)
        member.set_cookie("cueporch-org", org_cookie)
        proposed = member.post(
            "/api/team/organization-link",
            headers={"X-CuePorch-Team": "1"},
            json={"revision": _link_status(member)["workspace"]["revision"], "confirm": True},
        )
        assert proposed.status_code == 201, proposed.get_data(as_text=True)
        link = proposed.json["link"]
        approved = owner.post(
            "/api/team/organization-links/" + link["id"] + "/approve",
            headers={"X-CuePorch-Team": "1"},
            json={"revision": link["revision"], "confirm": True},
        )
        assert approved.status_code == 200, approved.get_data(as_text=True)
        assert _link_status(member)["link"]["state"] == "active"

        removed = owner.delete(
            "/api/team/members/" + joined.json["id"],
            headers={
                "Authorization": "Bearer " + CHILD_OWNER,
                "X-CuePorch-Team": "1",
            },
            json={},
        )
        assert removed.status_code == 204, removed.get_data(as_text=True)
        linked = _app(home, OWNER).test_client()
        linked.set_cookie("cueporch-org", org_cookie)
        payload = linked.get("/api/organization/links")
        assert payload.status_code == 200, payload.get_data(as_text=True)
        assert payload.json["links"][0]["state"] == "revoked"


def test_link_decline_cancel_expiry_scope_and_revocation(tmp_path):
    home = tmp_path / "primary"
    _workspace(home, "Primary station", OWNER)
    client = _create_organization(home)
    member_id, _login = _invite_and_claim(home, client)
    org_cookie = _organization_cookie(home)

    child = home / "workspaces" / uuid4().hex
    other = home / "workspaces" / uuid4().hex
    _workspace(child, "Studio", CHILD_OWNER)
    _workspace(other, "Annex", "annex-owner-account-link-000000000")
    _enroll(home, child, CHILD_OWNER)
    _enroll(home, other, "annex-owner-account-link-000000000")
    app = _workspace_app(home, child, CHILD_OWNER)
    other_app = _workspace_app(home, other, "annex-owner-account-link-000000000")
    with ExitStack() as cleanup:
        for current in (app, other_app):
            for key, stop in list(current.extensions.items()):
                if key.startswith("stop_") and callable(stop):
                    cleanup.callback(stop)
        owner = app.test_client()
        _make_owner(owner, CHILD_OWNER)
        member = app.test_client()
        joined = _make_member(member, CHILD_OWNER)
        name, token = _session_cookie(joined)
        member.set_cookie("cueporch-org", org_cookie)
        revision = _link_status(member)["workspace"]["revision"]
        proposed = member.post(
            "/api/team/organization-link",
            headers={"X-CuePorch-Team": "1"},
            json={"revision": revision, "confirm": True},
        )
        assert proposed.status_code == 201, proposed.get_data(as_text=True)
        link = proposed.json["link"]

        # A different workspace owner cannot approve or decline this destination's request.
        other_owner = other_app.test_client()
        _make_owner(other_owner, "annex-owner-account-link-000000000", "annex@example.test")
        assert other_owner.post(
            "/api/team/organization-links/" + link["id"] + "/approve",
            headers={"X-CuePorch-Team": "1"},
            json={"revision": link["revision"], "confirm": True},
        ).status_code == 403

        declined = owner.post(
            "/api/team/organization-links/" + link["id"] + "/decline",
            headers={"X-CuePorch-Team": "1"},
            json={"revision": link["revision"], "confirm": True},
        )
        assert declined.status_code == 204
        assert _link_status(member)["link"]["state"] == "declined"

        # A canceled request cannot be approved later.
        proposed = member.post(
            "/api/team/organization-link",
            headers={"X-CuePorch-Team": "1"},
            json={"revision": revision, "confirm": True},
        )
        link = proposed.json["link"]
        canceled = member.post(
            "/api/team/organization-links/" + link["id"] + "/cancel",
            headers={"X-CuePorch-Team": "1"},
            json={"revision": link["revision"], "confirm": True},
        )
        assert canceled.status_code == 204
        assert owner.post(
            "/api/team/organization-links/" + link["id"] + "/approve",
            headers={"X-CuePorch-Team": "1"},
            json={"revision": link["revision"], "confirm": True},
        ).status_code == 409

        # Expired requests are refused and shown as expired.
        proposed = member.post(
            "/api/team/organization-link",
            headers={"X-CuePorch-Team": "1"},
            json={"revision": revision, "confirm": True},
        )
        link = proposed.json["link"]
        with closing(sqlite3.connect(home / organization.DATABASE)) as con, con:
            con.execute(
                "UPDATE organization_link SET expires=? WHERE id=?",
                (time.time() - 1, link["id"]),
            )
        assert _link_status(member)["link"]["state"] == "expired"
        assert owner.post(
            "/api/team/organization-links/" + link["id"] + "/approve",
            headers={"X-CuePorch-Team": "1"},
            json={"revision": link["revision"], "confirm": True},
        ).status_code == 409

        # Suspension revokes an active link and the member can no longer sign in.
        proposed = member.post(
            "/api/team/organization-link",
            headers={"X-CuePorch-Team": "1"},
            json={"revision": revision, "confirm": True},
        )
        link = proposed.json["link"]
        approved = owner.post(
            "/api/team/organization-links/" + link["id"] + "/approve",
            headers={"X-CuePorch-Team": "1"},
            json={"revision": link["revision"], "confirm": True},
        )
        assert approved.status_code == 200, approved.get_data(as_text=True)
        with closing(sqlite3.connect(home / organization.DATABASE)) as con:
            assert con.execute(
                "SELECT state FROM organization_link WHERE id=?", (link["id"],)
            ).fetchone()[0] == "active"
        assert client.post(
            "/desktop/api/organization/members/" + member_id + "/suspend",
            headers=_headers(OWNER),
        ).status_code == 200
        with closing(sqlite3.connect(home / organization.DATABASE)) as con:
            state, actor = con.execute(
                "SELECT state,decided_by FROM organization_link WHERE id=?",
                (link["id"],),
            ).fetchone()
            assert state == "revoked"
            assert actor.startswith("member:")
        suspended = _app(home, OWNER).test_client()
        suspended.set_cookie("cueporch-org", org_cookie)
        assert suspended.get("/api/organization/links").status_code == 401
        assert member.get("/api/team/account").status_code == 200

        # Re-enrollment changes the workspace revision, so an old request cannot be approved.
        assert client.post(
            "/desktop/api/organization/members/" + member_id + "/reactivate",
            headers=_headers(OWNER),
        ).status_code == 200
        org_cookie = _organization_cookie(home)
        member.set_cookie("cueporch-org", org_cookie)
        revision = _link_status(member)["workspace"]["revision"]
        proposed = member.post(
            "/api/team/organization-link",
            headers={"X-CuePorch-Team": "1"},
            json={"revision": revision, "confirm": True},
        )
        link = proposed.json["link"]
        shell = _app(child, CHILD_OWNER).test_client()
        assert shell.delete(
            "/desktop/api/organization/workspaces/" + _workspace_id(child),
            headers=_headers(CHILD_OWNER),
        ).status_code == 200
        assert owner.post(
            "/api/team/organization-links/" + link["id"] + "/approve",
            headers={"X-CuePorch-Team": "1"},
            json={"revision": link["revision"], "confirm": True},
        ).status_code in (409, 403)
        with closing(sqlite3.connect(home / organization.DATABASE)) as con:
            assert con.execute(
                "SELECT state FROM organization_link WHERE id=?", (link["id"],)
            ).fetchone()[0] in ("canceled", "revoked")


def _workspace_id(directory):
    return json.loads((directory / "workspace.json").read_text(encoding="utf8"))["id"]


def test_link_page_and_missing_organization_are_closed(tmp_path):
    home = tmp_path / "primary"
    _workspace(home, "Primary station", OWNER)
    assert _app(home, OWNER).test_client().get("/team/organization-link").status_code == 404
    _create_organization(home)
    assert _app(home, OWNER).test_client().get("/team/organization-link").status_code == 404

    child = home / "workspaces" / uuid4().hex
    _workspace(child, "Studio", CHILD_OWNER)
    _enroll(home, child, CHILD_OWNER)
    app = _workspace_app(home, child, CHILD_OWNER)
    with ExitStack() as cleanup:
        for key, stop in list(app.extensions.items()):
            if key.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        page = app.test_client().get("/team/organization-link")
        assert page.status_code == 200
        assert b"Organization identity" in page.data
        assert b"does not grant workspace access" in page.data


def _team_account(base, headers, email, name, role, owner=False):
    invited = requests.post(
        base + "/api/team/invitations",
        headers=headers | {"X-CuePorch-Team": "1"},
        json={"email": email, "role": role, "send_email": False},
        timeout=10,
    )
    assert invited.status_code == 201, invited.text
    joined = requests.post(
        base + "/api/team/join",
        headers=headers | {"X-CuePorch-Team": "1"},
        json={
            "invitation": invited.json()["path"].split("#", 1)[1],
            "name": name,
            "password": TEAM_PASSWORD,
        },
        timeout=10,
    )
    assert joined.status_code == 201, joined.text
    if owner:
        promoted = requests.put(
            base + "/api/team/owner/" + joined.json()["id"],
            headers=headers | {"X-CuePorch-Team": "1"},
            json={"previous": None},
            timeout=10,
        )
        assert promoted.status_code == 204, promoted.text
    return joined.json()


def _sign_in_team(page, base, email):
    page.goto(base + "/team")
    expect(page.get_by_role("button", name="Sign in to team")).to_be_visible()
    page.get_by_label("Team email").fill(email)
    page.get_by_label("Password", exact=True).fill(TEAM_PASSWORD)
    page.get_by_role("button", name="Sign in to team").click()
    expect(page.get_by_text("Team account details", exact=True)).to_be_visible()


def test_desktop_journey_links_organization_member_to_workspace_account(tmp_path):
    home = tmp_path / "primary"
    with sync_playwright() as playwright, chromium(playwright) as browser:
        with launch_desktop(home) as (base, url, headers):
            page = browser.new_page()
            page.set_default_timeout(15000)
            assert page.goto(url).ok
            page.get_by_label("Institution name").fill("Primary station")
            page.get_by_role("button", name="Save setup").click()
            expect(page.get_by_role("status")).to_have_text("Setup saved.")
            page.wait_for_function("sessionStorage.getItem('cueporchOperator')")

            owner = json.loads((home / "operator.json").read_text(encoding="utf8"))["operator"]
            owner_headers = headers | {"X-CuePorch-Operator": owner}
            organization_response = requests.post(
                base + "/desktop/api/organization",
                headers=owner_headers,
                json={"name": "North Shore"},
                timeout=10,
            )
            assert organization_response.status_code == 201, organization_response.text
            invitation = requests.post(
                base + "/desktop/api/organization/members",
                headers=owner_headers,
                json={"name": "Sam"},
                timeout=10,
            )
            assert invitation.status_code == 201, invitation.text
            claimed = requests.post(
                base + "/api/organization/join",
                json={
                    "token": invitation.json()["path"].split("#", 1)[1],
                    "name": "Sam",
                    "login": "sam",
                    "password": MEMBER_PASSWORD,
                },
                timeout=10,
            )
            assert claimed.status_code == 200, claimed.text

            child_id = uuid4()
            created = requests.put(
                base + "/desktop/api/workspaces/" + str(child_id),
                headers=owner_headers,
                json={"name": "Studio"},
                timeout=10,
            )
            assert created.status_code == 201, created.text
            child_directory = home / "workspaces" / child_id.hex
            child_operator = json.loads(
                (child_directory / "operator.json").read_text(encoding="utf8")
            )["operator"]
            opened = requests.post(
                base + "/desktop/api/workspaces/" + str(child_id) + "/open",
                headers=owner_headers,
                timeout=60,
            )
            assert opened.status_code == 200, opened.text
            child_parts = urlsplit(opened.json()["url"])
            child_base = child_parts.scheme + "://" + child_parts.netloc
            child_headers = {
                "Authorization": "Bearer " + child_parts.fragment,
                "X-CuePorch-Operator": child_operator,
            }
            enrolled = requests.post(
                child_base + "/desktop/api/organization/workspaces",
                headers=child_headers,
                timeout=10,
            )
            assert enrolled.status_code == 200, enrolled.text
            team_headers = {
                "Authorization": "Bearer " + child_operator,
                "X-CuePorch-Operator": child_operator,
            }
            _team_account(
                child_base, team_headers, "owner@example.test", "Workspace Owner", "admin",
                owner=True,
            )
            _team_account(
                child_base, team_headers, "sam@example.test", "Sam", "viewer",
            )

            # The member signs in to the organization, then to the destination workspace
            # account. Neither sign-in alone can create the link.
            page.goto(base + "/organization")
            page.get_by_label("Sign-in name").fill("sam")
            page.get_by_label("Password", exact=True).fill(MEMBER_PASSWORD)
            page.get_by_role("button", name="Sign in to the organization").click()
            expect(page.locator("#organizationMemberView")).to_be_visible()
            _sign_in_team(page, child_base, "sam@example.test")
            page.goto(child_base + "/team/organization-link")
            expect(page.locator("#organizationLinkReady")).to_be_visible()
            expect(page.locator("#organizationLinkWorkspace")).to_have_text("Studio")
            expect(page.locator("#organizationLinkAccount")).to_contain_text("Sam")
            expect(page.locator("#organizationLinkOrganization")).to_have_text("North Shore")
            expect(page.locator("#organizationLinkMember")).to_have_text("Sam")
            expect(page.locator("#organizationLinkOwner")).to_be_hidden()
            expect(page.locator("#organizationLinkState")).to_contain_text("No link exists")
            page.get_by_role("button", name="Link this workspace account").click()
            expect(page.locator("#organizationLinkState")).to_contain_text(
                "Waiting for the workspace Owner to approve it."
            )

            # The Owner proves control in a separate browser context, with no
            # organization session, and approves the exact pending request.
            owner_page = browser.new_context().new_page()
            owner_page.set_default_timeout(15000)
            owner_page.goto(child_base + "/team/organization-link")
            expect(owner_page.locator("#organizationLinkSignIn")).to_be_visible()
            _sign_in_team(owner_page, child_base, "owner@example.test")
            owner_page.goto(child_base + "/team/organization-link")
            expect(owner_page.locator("#organizationLinkOwner")).to_be_visible()
            expect(owner_page.locator("#organizationLinkNoOrganization")).to_be_visible()
            expect(owner_page.locator("#organizationLinkApprovals")).to_contain_text("Sam")
            owner_page.get_by_role("button", name="Approve").click()
            expect(owner_page.locator("#organizationLinkMessage")).to_contain_text("updated")
            expect(owner_page.locator("#organizationLinkApprovals")).to_contain_text("Active since")
            expect(owner_page.get_by_role("button", name="Approve")).to_have_count(0)

            # The Owner can separately grant one private video to the active link.
            private_work = _browser_private_work(child_directory, "Owner journey private")
            owner_page.reload()
            expect(owner_page.locator("#organizationGrant")).to_be_visible()
            owner_page.select_option("#organizationGrantLink", index=0)
            owner_page.select_option("#organizationGrantWork", label="Owner journey private")
            owner_page.get_by_role("button", name="Grant view access").click()
            expect(owner_page.locator("#organizationLinkMessage")).to_contain_text("created")
            expect(owner_page.locator("#organizationGrantList")).to_contain_text("Owner journey private")

            # The member sees the durable active link, and their workspace role and
            # session are unchanged. They still cannot use the Owner approvals view.
            page.reload()
            expect(page.locator("#organizationLinkState")).to_contain_text("active")
            expect(page.locator("#organizationLinkUnlink")).to_be_visible()
            expect(page.locator("#organizationLinkOwner")).to_be_hidden()
            account = page.request.get(child_base + "/api/team/account")
            assert account.ok, account.text()
            assert account.json()["role"] == "viewer"
            assert page.request.get(child_base + "/api/team/members").status == 403
            library = page.request.get(child_base + "/api/team/library")
            assert library.ok, library.text()
            assert private_work in {item["id"] for item in library.json()["works"]}

            # Withdrawal removes only the derived read; the link and role remain.
            owner_page.get_by_role("button", name="Withdraw").click()
            expect(owner_page.locator("#organizationLinkMessage")).to_contain_text("withdrawn")
            expect(owner_page.get_by_role("button", name="Withdraw")).to_have_count(0)
            library = page.request.get(child_base + "/api/team/library")
            assert library.ok, library.text()
            assert private_work not in {item["id"] for item in library.json()["works"]}
            account = page.request.get(child_base + "/api/team/account")
            assert account.ok, account.text()
            assert account.json()["role"] == "viewer"

            # A real suspension revokes the link. The inert grant remains on
            # the Owner page with a truthful reason and an explicit Withdraw.
            owner_page.select_option("#organizationGrantLink", index=0)
            owner_page.select_option("#organizationGrantWork", label="Owner journey private")
            owner_page.get_by_role("button", name="Grant view access").click()
            expect(owner_page.locator("#organizationLinkMessage")).to_contain_text("created")
            suspended = requests.post(
                base + "/desktop/api/organization/members/"
                + invitation.json()["member"]["id"] + "/suspend",
                headers=owner_headers,
                timeout=10,
            )
            assert suspended.status_code == 200, suspended.text
            owner_page.reload()
            expect(owner_page.locator("#organizationGrant")).to_be_visible()
            expect(owner_page.locator("#organizationGrantList")).to_contain_text("No access")
            expect(owner_page.locator("#organizationGrantList")).to_contain_text(
                "organization member is no longer active"
            )
            owner_page.get_by_role("button", name="Withdraw").click()
            expect(owner_page.locator("#organizationLinkMessage")).to_contain_text("withdrawn")
            expect(owner_page.get_by_role("button", name="Withdraw")).to_have_count(0)
