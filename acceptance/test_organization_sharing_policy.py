"""Exercise owner-approved, workspace-local organization sharing restrictions."""

from contextlib import ExitStack, closing
import json
import secrets
import sqlite3
from uuid import uuid4

import organization
import team_sharing_policy
from cueporch import dump
from institution import create_app
from organization import WorkspaceSharingPolicy
from playwright.sync_api import expect, sync_playwright
from browser import chromium
from test_desktop_worker_lifecycle import launch_desktop
from test_library_recording_audio import make_fixture
from test_organization_directory import _app, _headers, _workspace


OWNER = "primary-owner"
ORIGIN = "https://sharing.test"
PASSWORD = "Organization policy fixture password"
TEAM = {"X-CuePorch-Team": "1"}


def _manifest(root):
    (root / "objects").mkdir(parents=True)
    dump(root / "manifest.json", dict(institution="station", schema=1, works=[]))


def _request(client, method, path, status=200, headers=TEAM, origin=ORIGIN, **kwargs):
    response = client.open(path, method=method, base_url=origin, headers=headers, **kwargs)
    assert response.status_code == status, response.get_data(as_text=True)
    return response.get_json() if response.is_json else response


def _publish(org_client, revision, enabled=True):
    response = org_client.post(
        "/desktop/api/organization/policy",
        headers=_headers(OWNER),
        json={"enabled": enabled, "revision": revision},
    )
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.json


def _events(home):
    with sqlite3.connect(home / organization.DATABASE) as con:
        return con.execute("SELECT action FROM organization_event ORDER BY sequence").fetchall()


def _member(app, operator, auth, name, role="contributor"):
    invitation = _request(
        operator, "POST", "/api/team/invitations", 201, auth,
        json=dict(email=f"{name.lower()}@fixture.test", role=role, send_email=False),
    )
    client = app.test_client()
    _request(
        client, "POST", "/api/team/join", 201,
        json=dict(invitation=invitation["path"].split("#", 1)[1], name=name, password=PASSWORD),
    )
    return client


def _setup(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", ORIGIN)
    monkeypatch.setenv("CUEPORCH_SMTP_HOST", "mail.example.test")
    monkeypatch.setenv("CUEPORCH_SMTP_FROM", "archive@example.test")
    monkeypatch.setenv("CUEPORCH_SMTP_USER", "")
    monkeypatch.setenv("CUEPORCH_SMTP_PASSWORD", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *_: None)

    home = tmp_path / "primary"
    workspace = _workspace(home, "Primary station", OWNER)
    org_client = _app(home, OWNER).test_client()
    created = org_client.post(
        "/desktop/api/organization", headers=_headers(OWNER), json={"name": "North Shore"},
    )
    assert created.status_code == 201, created.get_data(as_text=True)

    collection = tmp_path / "collection"
    _manifest(collection)
    operator_key = secrets.token_urlsafe(32)
    app = create_app(
        collection, tmp_path / "station.sqlite", operator_key, "station",
        organization_policy=lambda: WorkspaceSharingPolicy(home, workspace["id"]),
    )
    operator = app.test_client()
    auth = TEAM | {"Authorization": "Bearer " + operator_key}
    return home, workspace, org_client, app, operator, auth


def _close(app, stack):
    for name, stop in app.extensions.items():
        if name.startswith("stop_") and callable(stop):
            stack.callback(stop)


def test_owner_accepts_one_exact_revision_and_removal_resets_it(tmp_path, monkeypatch):
    home, workspace, org_client, app, operator, auth = _setup(tmp_path, monkeypatch)
    with ExitStack() as cleanup:
        _close(app, cleanup)
        contributor = _member(app, operator, auth, "Contributor")
        admin = _member(app, operator, auth, "Administrator", "admin")

        assert _request(
            contributor, "GET", "/api/team/organization-policy", 403,
            TEAM | {"Authorization": "Bearer team-session"},
        )
        assert _request(
            admin, "GET", "/api/team/organization-policy", 403,
            TEAM | {"Authorization": "Bearer team-session"},
        )
        assert _request(
            contributor, "POST", "/api/team/organization-policy/accept", 403,
            TEAM | {"Authorization": "Bearer team-session"},
            json={"revision": "pending"},
        )
        assert _request(
            admin, "POST", "/api/team/organization-policy/accept", 403,
            TEAM | {"Authorization": "Bearer team-session"},
            json={"revision": "pending"},
        )
        assert org_client.post(
            "/desktop/api/organization/policy", headers=_headers("intruder"),
            json={"enabled": True, "revision": ""},
        ).status_code == 403

        assert _request(operator, "GET", "/api/team/organization-policy", headers=auth)["available"] is False
        published = _publish(org_client, "")
        revision = published["policy"]["revision"]
        current = _request(operator, "GET", "/api/team/organization-policy", headers=auth)
        assert current["available"] is True
        assert current["decision"] == "pending"
        assert current["revision"] == revision

        assert _request(
            operator, "POST", "/api/team/organization-policy/accept", 409, auth,
            json={"revision": "stale"},
        )
        accepted = _request(
            operator, "POST", "/api/team/organization-policy/accept", 200, auth,
            json={"revision": revision},
        )
        assert accepted["decision"] == "accepted"
        assert accepted["workspace_revision"]

        removed = org_client.delete(
            "/desktop/api/organization/workspaces/" + workspace["id"],
            headers=_headers(OWNER),
        )
        assert removed.status_code == 200, removed.get_data(as_text=True)
        assert removed.json["current"]["enrolled"] is False
        assert organization.sharing_policy(home, workspace["id"]) is None
        enrolled = org_client.post(
            "/desktop/api/organization/workspaces", headers=_headers(OWNER),
        )
        assert enrolled.status_code == 200, enrolled.get_data(as_text=True)
        assert enrolled.json["policy"]["decision"] == "pending"
        assert organization.sharing_policy(home, workspace["id"])["decision"] == "pending"

        _request(
            operator, "POST", "/api/team/organization-policy/accept", 200, auth,
            json={"revision": revision},
        )
        newer = _publish(org_client, revision)
        new_revision = newer["policy"]["revision"]
        assert new_revision != revision
        assert _request(operator, "GET", "/api/team/organization-policy", headers=auth)["decision"] == "pending"
        assert _request(
            operator, "POST", "/api/team/organization-policy/accept", 409, auth,
            json={"revision": revision},
        )
        declined = _request(
            operator, "POST", "/api/team/organization-policy/decline", 200, auth,
            json={"revision": new_revision},
        )
        assert declined["decision"] == "declined"
        withdrawn = _publish(org_client, new_revision, enabled=False)
        assert withdrawn["policy"]["decision"] is None
        assert organization.sharing_policy(home, workspace["id"]) is None

        actions = [row[0] for row in _events(home)]
        assert "policy_published" in actions
        assert "policy_accepted" in actions
        assert "policy_declined" in actions
        assert "policy_withdrawn" in actions


def test_accepted_policy_caps_contributors_without_rewriting_local_workspace_policy(tmp_path, monkeypatch):
    home, workspace, org_client, app, operator, auth = _setup(tmp_path, monkeypatch)
    fixture = tmp_path / "policy.mp4"
    make_fixture(fixture)
    with ExitStack() as cleanup:
        _close(app, cleanup)
        contributor = _member(app, operator, auth, "Contributor")
        admin = _member(app, operator, auth, "Administrator", "admin")
        session = TEAM | {"Authorization": "Bearer team-session"}

        current = _request(operator, "GET", "/api/team/sharing-policy", headers=auth)
        open_rules = {
            "modes": list(team_sharing_policy.MODES),
            "domains": True, "outbound": True, "file_links": True,
        }
        widened = _request(
            operator, "PUT", "/api/team/sharing-policy", 200, auth,
            json={"revision": current["revision"], "rules": {
                "admin": open_rules, "contributor": open_rules,
            }},
        )

        with fixture.open("rb") as stream:
            uploaded = contributor.post(
                "/api/team/uploads", base_url=ORIGIN, headers=session,
                data={"file": (stream, "Policy fixture.mp4"), "upload_id": str(uuid4())},
            )
        assert uploaded.status_code == 201, uploaded.get_data(as_text=True)
        uid = uploaded.json["id"]
        public = _request(
            contributor, "PUT", f"/api/library/work/{uid}/privacy", 200, session,
            json={"visibility": "public", "embed": "anywhere"},
        )
        assert public["visibility"] == "public"
        watch = public["watch"]
        assert watch
        assert contributor.get(
            f"/api/library/work/{uid}/file-links", base_url=ORIGIN, headers=session,
        ).status_code == 200

        database = tmp_path / "station.sqlite"
        before_members = _member_count(database)
        before_grants = _grant_count(database)
        workspace_bytes = (home / "workspace.json").read_bytes()
        credentials = (home / "operator.json").read_bytes()
        published = _publish(org_client, "")
        revision = published["policy"]["revision"]
        accepted = _request(
            operator, "POST", "/api/team/organization-policy/accept", 200, auth,
            json={"revision": revision},
        )
        assert accepted["decision"] == "accepted"

        restricted = _request(
            contributor, "GET", f"/api/library/work/{uid}/privacy", 403, session,
        )
        assert "managed by your workspace administrators" in restricted.get_data(as_text=True)
        unchanged = _request(operator, "GET", f"/api/library/work/{uid}/privacy", headers=auth)
        assert unchanged["visibility"] == "public"
        assert unchanged["watch"] == watch
        assert _request(
            contributor, "PUT", f"/api/library/work/{uid}/privacy", 403, session,
            json={"visibility": "unlisted", "embed": "anywhere"},
        )
        assert contributor.get(
            f"/api/library/work/{uid}/file-links", base_url=ORIGIN, headers=session,
        ).status_code == 403

        changed = _request(
            admin, "PUT", f"/api/library/work/{uid}/privacy", 200, session,
            json={"visibility": "unlisted", "embed": "anywhere"},
        )
        assert changed["visibility"] == "unlisted"
        _request(
            admin, "PUT", f"/api/library/work/{uid}/privacy", 200, session,
            json={"visibility": "public", "embed": "anywhere"},
        )

        preserved = _request(operator, "GET", "/api/team/sharing-policy", headers=auth)
        assert preserved["revision"] == widened["revision"]
        assert preserved["rules"] == {"admin": open_rules, "contributor": open_rules}
        assert _member_count(database) == before_members
        assert _grant_count(database) == before_grants
        assert (home / "workspace.json").read_bytes() == workspace_bytes
        assert (home / "operator.json").read_bytes() == credentials

        withdrawn = _publish(org_client, revision, enabled=False)
        assert withdrawn["policy"]["decision"] is None
        _request(contributor, "GET", "/api/team/account", headers=session)
        _request(
            contributor, "PUT", f"/api/library/work/{uid}/privacy", 200, session,
            json={"visibility": "public", "embed": "anywhere"},
        )

        second = _workspace(home / "workspaces" / uuid4().hex, "Second station", "second-owner")
        assert WorkspaceSharingPolicy(home, second["id"]).current() is None
        assert organization.sharing_policy(home, "not-enrolled") is None
        with closing(sqlite3.connect(home / organization.DATABASE)) as con:
            assert con.execute(
                "SELECT state FROM organization_policy_decision WHERE workspace=?",
                (workspace["id"],),
            ).fetchone() == ("accepted",)


def test_effective_sharing_is_the_intersection_of_local_and_organization_rules():
    local_private = {
        "modes": ["private"], "domains": False, "outbound": False, "file_links": False,
    }
    organization_open = {
        "modes": list(team_sharing_policy.MODES),
        "domains": True, "outbound": True, "file_links": True,
    }
    assert team_sharing_policy._stricter(local_private, organization_open) == local_private

    local_open = dict(organization_open)
    organization_private = dict(local_private)
    assert team_sharing_policy._stricter(local_open, organization_private) == local_private
    assert team_sharing_policy._stricter(
        local_open, {"modes": ["private", "unlisted"], "domains": False,
                     "outbound": True, "file_links": False},
    ) == {
        "modes": ["private", "unlisted"], "domains": False,
        "outbound": True, "file_links": False,
    }
    assert team_sharing_policy._stricter(local_open, None) == local_open
    assert team_sharing_policy._stricter(
        local_open, {"modes": ["private"], "domains": "invalid",
                     "outbound": False, "file_links": False},
    ) == team_sharing_policy.RESTRICTED
    assert team_sharing_policy._stricter(
        {"modes": ["unlisted"], "domains": True, "outbound": True, "file_links": True},
        organization_open,
    ) == team_sharing_policy.RESTRICTED


def test_owner_publishes_and_accepts_policy_through_browser(tmp_path):
    home = tmp_path / "desktop"
    with launch_desktop(home) as (base, url, _headers):
        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            page.goto(url)
            page.get_by_label("Institution name").fill("Primary station")
            page.get_by_role("button", name="Save setup").click()
            expect(page.get_by_role("status")).to_have_text("Setup saved.")
            credential = json.loads((home / "operator.json").read_text(encoding="utf8"))["operator"]
            page.get_by_text("Local organization", exact=True).click()
            page.get_by_label("Organization name").fill("North Shore")
            page.get_by_role("button", name="Create organization").click()
            expect(page.locator("#organizationName")).to_have_text("North Shore")

            expect(page.locator("#organizationPolicy")).to_be_visible()
            page.get_by_label("Publish the Contributor private-sharing policy").check()
            page.get_by_role("button", name="Save policy").click()
            expect(page.locator("#organizationPolicyStatus")).to_have_text(
                "Published. Each workspace Owner must accept this revision before it affects new sharing choices."
            )
            expect(page.locator("#organizationPolicyStates")).to_contain_text("Primary station: pending")

            team = browser.new_page()
            team.goto(base + "/team/sharing-policy")
            team.get_by_label("Operator credential").fill(credential)
            team.get_by_role("button", name="Open sharing restrictions").click()
            policy = team.locator("#organizationSharingPolicy")
            expect(policy).to_be_visible()
            expect(team.locator("#organizationSharingPolicyDescription")).to_contain_text(
                "Existing public links and current visibility are not changed."
            )
            team.get_by_role("button", name="Accept this policy").click()
            expect(team.locator("#organizationSharingPolicyDecision")).to_contain_text(
                "Accepted. This exact revision now restricts"
            )


def _member_count(database):
    with closing(sqlite3.connect(database)) as con:
        return con.execute("SELECT COUNT(*) FROM team_member").fetchone()[0]


def _grant_count(database):
    with closing(sqlite3.connect(database)) as con:
        return con.execute("SELECT COUNT(*) FROM team_work_grant").fetchone()[0]
