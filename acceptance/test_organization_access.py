"""Exercise organization access requests and destination-owner approval."""

import json
import re
import sqlite3
from contextlib import closing
from urllib.parse import urlsplit
from uuid import uuid4

import requests
from browser import chromium
from playwright.sync_api import expect, sync_playwright

from institution import create_app
import organization
from test_desktop_worker_lifecycle import launch_desktop
from test_organization_directory import _app, _headers, _workspace


OWNER = "primary-owner-synthetic-000000000000000000"
CHILD_OWNER = "child-owner-synthetic-000000000000000000"
MEMBER_EMAIL = "sam@example.test"
PASSWORD = "Synthetic organization access password!"
TEAM = {"X-CuePorch-Team": "1"}


def _collection(directory, name):
    (directory / "manifest.json").write_text(
        json.dumps({"schema": 1, "institution": name, "works": []}),
        encoding="utf8",
    )


def _create_organization(home):
    client = _app(home, OWNER).test_client()
    created = client.post(
        "/desktop/api/organization",
        headers=_headers(OWNER),
        json={"name": "North Shore"},
    )
    assert created.status_code == 201, created.get_data(as_text=True)
    return client, created.json


def _invite_and_claim(home, client, name="Sam"):
    invitation = client.post(
        "/desktop/api/organization/members",
        headers=_headers(OWNER),
        json={"name": name},
    )
    assert invitation.status_code == 201, invitation.get_data(as_text=True)
    token = invitation.json["path"].split("#", 1)[1]
    claimed = _app(home, OWNER).test_client().post(
        "/api/organization/join",
        json={"token": token, "name": name, "login": "sam", "password": PASSWORD},
    )
    assert claimed.status_code == 200, claimed.get_data(as_text=True)
    return claimed.json["member"]["id"]


def _stop_app(app):
    for key, stop in list(app.extensions.items()):
        if key.startswith("stop_") and callable(stop):
            stop()


def _child(home):
    child = home / "workspaces" / uuid4().hex
    identity = _workspace(child, "Studio", CHILD_OWNER)
    _collection(child, "Studio")
    app = create_app(child, child / "institution.sqlite", CHILD_OWNER, "Studio")
    shell = _app(child, CHILD_OWNER).test_client()
    enrolled = shell.post(
        "/desktop/api/organization/workspaces",
        headers=_headers(CHILD_OWNER),
    )
    assert enrolled.status_code == 200, enrolled.get_data(as_text=True)
    return child, identity, app, shell


def _invitation(app, role="viewer", email=MEMBER_EMAIL):
    response = app.test_client().post(
        "/api/team/invitations",
        headers={"Authorization": "Bearer " + CHILD_OWNER, **TEAM},
        json={"email": email, "role": role},
    )
    assert response.status_code == 201, response.get_data(as_text=True)
    return response.json


def _propose(client, member, workspace, role="viewer"):
    return client.post(
        "/desktop/api/organization/access",
        headers=_headers(OWNER),
        json={"member": member, "workspace": workspace, "role": role},
    )


def test_owner_approval_creates_a_normal_workspace_account_without_linking(tmp_path, request):
    home = tmp_path / "primary"
    _workspace(home, "Primary station", OWNER)
    _collection(home, "Primary station")
    primary, created = _create_organization(home)
    member = _invite_and_claim(home, primary)
    child_dir, child_identity, child_app, child_shell = _child(home)
    request.addfinalizer(lambda: _stop_app(child_app))

    proposed = _propose(primary, member, child_identity["id"])
    assert proposed.status_code == 201, proposed.get_data(as_text=True)
    request = proposed.json["access"][0]
    assert request["member"] == member
    assert request["workspace"] == child_identity["id"]
    assert request["role"] == "viewer"
    assert request["state"] == "proposed"

    child_view = child_shell.get(
        "/desktop/api/organization", headers=_headers(CHILD_OWNER),
    )
    assert child_view.status_code == 200
    data = child_view.json
    assert data["owner_view"] is False
    assert data["members"] == []
    assert data["events"] == []
    assert [row["id"] for row in data["access"]] == [request["id"]]
    assert data["access"][0]["member_name"] == "Sam"
    assert data["access"][0]["workspace"] == child_identity["id"]
    assert child_shell.get(
        "/desktop/api/organization", headers=_headers("wrong"),
    ).status_code == 403

    with closing(sqlite3.connect(child_dir / "institution.sqlite")) as con:
        assert con.execute("SELECT COUNT(*) FROM team_member").fetchone()[0] == 0

    assert primary.post(
        "/desktop/api/organization/access/" + request["id"] + "/approve",
        headers=_headers(OWNER),
        json={"invitation": _invitation(child_app)["id"]},
    ).status_code == 403
    wrong_role = _invitation(child_app, role="admin", email="wrong-role@example.test")
    assert child_shell.post(
        "/desktop/api/organization/access/" + request["id"] + "/approve",
        headers=_headers(CHILD_OWNER),
        json={"invitation": wrong_role["id"]},
    ).status_code == 409
    with closing(sqlite3.connect(child_dir / "institution.sqlite")) as con:
        assert con.execute("SELECT COUNT(*) FROM team_member").fetchone()[0] == 0

    invitation = _invitation(child_app)
    approved = child_shell.post(
        "/desktop/api/organization/access/" + request["id"] + "/approve",
        headers=_headers(CHILD_OWNER),
        json={"invitation": invitation["id"]},
    )
    assert approved.status_code == 200, approved.get_data(as_text=True)
    assert approved.json["access"][0]["state"] == "invited"
    assert approved.json["access"][0]["invitation"] == invitation["id"]

    with closing(sqlite3.connect(child_dir / "institution.sqlite")) as con:
        assert con.execute("SELECT COUNT(*) FROM team_member").fetchone()[0] == 0

    member_client = child_app.test_client()
    joined = member_client.post(
        "/api/team/join",
        headers=TEAM,
        json={
            "invitation": invitation["path"].split("#", 1)[1],
            "name": "Sam",
            "password": PASSWORD,
        },
    )
    assert joined.status_code == 201, joined.get_data(as_text=True)
    account = member_client.get("/api/team/account")
    assert account.status_code == 200
    account_id = account.json["id"]
    assert account.json["role"] == "viewer"

    removed = primary.delete(
        "/desktop/api/organization/members/" + member,
        headers=_headers(OWNER),
    )
    assert removed.status_code == 200, removed.get_data(as_text=True)
    assert removed.json["access"][0]["state"] == "invited"
    assert member_client.get("/api/team/account").status_code == 200
    assert member_client.get("/api/team/account").json["id"] == account_id
    with closing(sqlite3.connect(child_dir / "institution.sqlite")) as con:
        assert con.execute(
            "SELECT removed FROM team_member WHERE id=?", (account_id,)
        ).fetchone()[0] is None

    organization_database = (home / organization.DATABASE).read_bytes()
    assert MEMBER_EMAIL.encode() not in organization_database
    assert invitation["path"].split("#", 1)[1].encode() not in organization_database


def test_scope_rejections_and_cancellation_are_metadata_only(tmp_path, request):
    home = tmp_path / "primary"
    _workspace(home, "Primary station", OWNER)
    _collection(home, "Primary station")
    primary, created = _create_organization(home)
    owner = created["members"][0]["id"]
    member = _invite_and_claim(home, primary)
    child = home / "workspaces" / uuid4().hex
    child_identity = _workspace(child, "Studio", CHILD_OWNER)

    assert _propose(primary, member, child_identity["id"]).status_code == 409
    child_shell = _app(child, CHILD_OWNER).test_client()
    assert child_shell.post(
        "/desktop/api/organization/workspaces", headers=_headers(CHILD_OWNER),
    ).status_code == 200

    assert _propose(primary, member, child_identity["id"], role="owner").status_code == 400
    assert _propose(primary, member, child_identity["id"], role="admin").status_code == 400
    assert _propose(primary, owner, child_identity["id"]).status_code == 409
    assert _propose(primary, member, "0" * 32).status_code == 409

    proposed = _propose(primary, member, child_identity["id"])
    assert proposed.status_code == 201, proposed.get_data(as_text=True)
    access = proposed.json["access"][0]
    assert child_shell.post(
        "/desktop/api/organization/access/" + access["id"] + "/decline",
        headers=_headers(CHILD_OWNER),
    ).status_code == 200
    assert primary.get(
        "/desktop/api/organization", headers=_headers(OWNER),
    ).json["access"][0]["state"] == "declined"
    assert child_shell.post(
        "/desktop/api/organization/access/" + access["id"] + "/cancel",
        headers=_headers(OWNER),
    ).status_code == 403

    second = _propose(primary, member, child_identity["id"])
    assert second.status_code == 201, second.get_data(as_text=True)
    second_id = second.json["access"][0]["id"]
    assert child_shell.post(
        "/desktop/api/organization/access/" + second_id + "/cancel",
        headers=_headers(CHILD_OWNER),
    ).status_code == 403
    assert primary.post(
        "/desktop/api/organization/access/" + second_id + "/cancel",
        headers=_headers(OWNER),
    ).status_code == 200
    assert primary.get(
        "/desktop/api/organization", headers=_headers(OWNER),
    ).json["access"][0]["state"] == "canceled"

    public = create_app(home, home / "institution.sqlite", OWNER, "Primary station")
    request.addfinalizer(lambda: _stop_app(public))
    assert public.test_client().post(
        "/desktop/api/organization/access",
        headers=_headers(OWNER),
        json={"member": member, "workspace": child_identity["id"], "role": "viewer"},
    ).status_code == 404


def test_desktop_journey_proposes_approves_and_preserves_the_account(tmp_path):
    home = tmp_path / "primary"
    with sync_playwright() as playwright, chromium(playwright) as browser:
        with launch_desktop(home) as (base, url, headers):
            page = browser.new_page()
            page.set_default_timeout(10000)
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
            token = invitation.json()["path"].split("#", 1)[1]
            claimed = requests.post(
                base + "/api/organization/join",
                json={
                    "token": token,
                    "name": "Sam",
                    "login": "sam",
                    "password": PASSWORD,
                },
                timeout=10,
            )
            assert claimed.status_code == 200, claimed.text
            member_id = claimed.json()["member"]["id"]

            child_id = uuid4()
            created = requests.put(
                base + "/desktop/api/workspaces/" + str(child_id),
                headers=owner_headers,
                json={"name": "Studio"},
                timeout=10,
            )
            assert created.status_code == 201, created.text
            child_operator = json.loads(
                (home / "workspaces" / child_id.hex / "operator.json").read_text(encoding="utf8")
            )["operator"]
            child_identity = json.loads(
                (home / "workspaces" / child_id.hex / "workspace.json").read_text(encoding="utf8")
            )["id"]
            opened = requests.post(
                base + "/desktop/api/workspaces/" + str(child_id) + "/open",
                headers=owner_headers,
                timeout=60,
            )
            assert opened.status_code == 200, opened.text
            child_url = opened.json()["url"]
            child_parts = urlsplit(child_url)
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

            page.reload()
            page.locator("#localOrganization > summary").click()
            page.locator("#organizationAccessMember").select_option(member_id)
            page.locator("#organizationAccessWorkspace").select_option(child_identity)
            page.locator("#proposeOrganizationAccess select[name=role]").select_option("viewer")
            page.get_by_role("button", name="Propose access").click()
            expect(page.locator("#organizationAccessStatus")).to_have_text(
                "Access request sent to the destination workspace owner."
            )

            child = browser.new_page()
            child.set_default_timeout(10000)
            assert child.goto(child_url).ok
            child.locator("#localOrganization > summary").click()
            expect(child.locator("#organizationAccessList")).to_contain_text("Sam")
            child.get_by_label("Workspace invitation email").fill(MEMBER_EMAIL)
            child.get_by_role("button", name="Approve and create invitation").click()
            expect(child.locator("#organizationAccessInvitation")).to_be_visible()
            link = child.locator("#organizationAccessInvitationLink").input_value()
            assert re.fullmatch(re.escape(child_base) + r"/team/join#[A-Za-z0-9_-]{43}", link)

            member = browser.new_page()
            member.set_default_timeout(10000)
            assert member.goto(link).ok
            member.get_by_label("Display name").fill("Sam")
            member.get_by_label("Choose a password").fill(PASSWORD)
            member.get_by_role("button", name="Join team").click()
            expect(member.locator("#teamIdentity")).to_have_text("Sam · Viewer")
            account = member.request.get(child_base + "/api/team/account").json()
            assert account["role"] == "viewer"

            removed = requests.delete(
                base + "/desktop/api/organization/members/" + member_id,
                headers=owner_headers,
                timeout=10,
            )
            assert removed.status_code == 200, removed.text
            preserved = member.request.get(child_base + "/api/team/account")
            assert preserved.status == 200
            assert preserved.json()["id"] == account["id"]
