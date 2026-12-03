import json
import shutil
import sqlite3
from pathlib import Path
from uuid import uuid4

import requests
from flask import Flask, request

from playwright.sync_api import expect, sync_playwright

import desktop_workspaces
import organization
from browser import chromium
from test_desktop_worker_lifecycle import launch_desktop


def _save(path, values):
    path.write_text(json.dumps(values), encoding="utf8")


def _workspace(directory, name, operator):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "operator.json").write_text(json.dumps({
        "institution": name,
        "operator": operator,
        "creator": "creator-" + operator,
        "station": "station-" + operator,
        "publisher": "publisher-" + operator,
    }), encoding="utf8")
    identity = desktop_workspaces.workspace_identity(directory, _save, create=True)
    assert identity is not None
    return identity


def _app(home, operator):
    app = Flask(
        "organization-" + operator,
        template_folder=str(Path(__file__).resolve().parent.parent / "templates"),
    )
    app.testing = True

    def owner():
        return request.headers.get("X-CuePorch-Operator") == operator

    desktop_workspaces.register(app, home, lambda: True, owner, _save, lambda secure: None)
    root = home.parent.parent if desktop_workspaces.nested(home) else home
    organization.register(app, root, home, lambda: True, owner, _save, lambda secure: None)
    organization.register_claim(app, root, lambda secure: None, home)
    return app


def _client(home, operator):
    return _app(home, operator).test_client()


def _headers(operator):
    return {"X-CuePorch-Operator": operator}


def _events(home):
    with sqlite3.connect(home / organization.DATABASE) as con:
        return con.execute(
            "SELECT action,workspace,actor FROM organization_event ORDER BY sequence"
        ).fetchall()


def test_local_organization_is_opt_in_authenticated_and_audited(tmp_path):
    home = tmp_path / "primary"
    identity = _workspace(home, "Primary station", "primary-owner")
    client = _client(home, "primary-owner")

    assert client.get("/desktop/api/organization").status_code == 403
    assert client.get("/desktop/api/organization",
                     headers=_headers("wrong")).status_code == 403
    # The create endpoint is guarded by the desktop setup state.
    app = Flask("organization-setup-guard")
    app.testing = True
    organization.register(
        app, home, home, lambda: False,
        lambda: request.headers.get("X-CuePorch-Operator") == "primary-owner",
        _save, lambda secure: None,
    )
    assert app.test_client().post(
        "/desktop/api/organization", headers=_headers("primary-owner"),
        json={"name": "North Shore"},
    ).status_code == 409

    created = client.post("/desktop/api/organization",
                          headers=_headers("primary-owner"),
                          json={"name": " North Shore "})
    assert created.status_code == 201
    data = created.json
    assert data["organization"]["name"] == "North Shore"
    assert data["owner_view"] is True
    assert data["current"]["workspace"] == identity["id"]
    assert data["current"]["enrolled"] is True
    assert data["workspaces"] == [{
        "workspace": identity["id"],
        "name": "Primary station",
        "state": "active",
        "enrolled": data["workspaces"][0]["enrolled"],
        "revision": data["workspaces"][0]["revision"],
        "can_unenroll": True,
    }]
    assert data["events"][0]["action"] == "owner_registered"
    assert data["events"][1]["action"] == "workspace_enrolled"
    assert data["events"][2]["action"] == "organization_created"
    assert "path" not in json.dumps(data).lower()

    assert client.post("/desktop/api/organization",
                       headers=_headers("primary-owner"),
                       json={"name": "Second"}).status_code == 409
    assert _events(home) == [
        ("organization_created", identity["id"], "workspace:" + identity["id"]),
        ("workspace_enrolled", identity["id"], "workspace:" + identity["id"]),
        ("owner_registered", None, "workspace:" + identity["id"]),
    ]


def test_child_enrollment_is_explicit_and_does_not_grant_content(tmp_path):
    home = tmp_path / "primary"
    primary = _workspace(home, "Primary station", "primary-owner")
    assert _client(home, "primary-owner").post(
        "/desktop/api/organization", headers=_headers("primary-owner"),
        json={"name": "North Shore"},
    ).status_code == 201

    child = home / "workspaces" / uuid4().hex
    child_identity = _workspace(child, "Arts collective", "child-owner")
    child_client = _client(child, "child-owner")
    primary_client = _client(home, "primary-owner")

    before = primary_client.get("/desktop/api/organization",
                                headers=_headers("primary-owner")).json
    assert [row["workspace"] for row in before["workspaces"]] == [primary["id"]]

    child_view = child_client.get("/desktop/api/organization",
                                  headers=_headers("child-owner"))
    assert child_view.status_code == 200
    assert child_view.json["owner_view"] is False
    assert child_view.json["workspaces"] == []
    assert child_view.json["current"]["enrolled"] is False
    assert child_view.json["current"]["can_enroll"] is True

    assert child_client.delete(
        "/desktop/api/organization/workspaces/" + primary["id"],
        headers=_headers("child-owner"),
    ).status_code == 403
    assert child_client.get("/desktop/api/organization",
                            headers=_headers("primary-owner")).status_code == 403

    enrolled = child_client.post("/desktop/api/organization/workspaces",
                                 headers=_headers("child-owner"))
    assert enrolled.status_code == 200
    assert enrolled.json["current"]["enrolled"] is True
    assert enrolled.json["workspaces"] == []
    after = primary_client.get("/desktop/api/organization",
                               headers=_headers("primary-owner")).json
    entries = {row["workspace"]: row for row in after["workspaces"]}
    assert set(entries) == {primary["id"], child_identity["id"]}
    assert entries[child_identity["id"]]["name"] == "Arts collective"
    assert entries[child_identity["id"]]["state"] == "active"
    assert "path" not in json.dumps(after).lower()

    credentials = (child / "operator.json").read_bytes()
    identity = (child / "workspace.json").read_bytes()
    removed = primary_client.delete(
        "/desktop/api/organization/workspaces/" + child_identity["id"],
        headers=_headers("primary-owner"),
    )
    assert removed.status_code == 200
    assert (child / "operator.json").read_bytes() == credentials
    assert (child / "workspace.json").read_bytes() == identity
    assert child_client.get("/desktop/api/organization",
                            headers=_headers("child-owner")).json["current"]["enrolled"] is False
    assert [row[0] for row in _events(home)] == [
        "organization_created", "workspace_enrolled", "owner_registered",
        "workspace_enrolled", "workspace_unenrolled",
    ]


def test_identity_survives_rename_restart_backup_and_remapped_path(tmp_path):
    home = tmp_path / "primary"
    primary = _workspace(home, "Primary station", "primary-owner")
    client = _client(home, "primary-owner")
    assert client.post("/desktop/api/organization", headers=_headers("primary-owner"),
                       json={"name": "North Shore"}).status_code == 201

    child = home / "workspaces" / uuid4().hex
    child_identity = _workspace(child, "Archive", "child-owner")
    assert _client(child, "child-owner").post(
        "/desktop/api/organization/workspaces", headers=_headers("child-owner"),
    ).status_code == 200

    # A display rename does not change the stable identity.
    (child / "operator.json").write_text(json.dumps({
        "institution": "Archive renamed", "operator": "child-owner",
        "creator": "creator-child-owner", "station": "station-child-owner",
        "publisher": "publisher-child-owner",
    }), encoding="utf8")
    listed = client.get("/desktop/api/organization", headers=_headers("primary-owner")).json
    entries = {row["workspace"]: row for row in listed["workspaces"]}
    assert set(entries) == {primary["id"], child_identity["id"]}
    assert entries[child_identity["id"]]["name"] == "Archive renamed"

    # A path remap keeps the same enrolled identity.
    moved = home / "workspaces" / uuid4().hex
    child.rename(moved)
    listed = client.get("/desktop/api/organization", headers=_headers("primary-owner")).json
    assert {row["workspace"]: row for row in listed["workspaces"]}[child_identity["id"]]["state"] == "active"

    # A missing workspace stays visible as missing, and a restore brings it back.
    parked = tmp_path / "parked"
    moved.rename(parked)
    listed = client.get("/desktop/api/organization", headers=_headers("primary-owner")).json
    assert {row["workspace"]: row for row in listed["workspaces"]}[child_identity["id"]]["state"] == "missing"
    parked.rename(moved)
    listed = client.get("/desktop/api/organization", headers=_headers("primary-owner")).json
    assert {row["workspace"]: row for row in listed["workspaces"]}[child_identity["id"]]["state"] == "active"

    # Restarting the shell with a new child workspace does not enroll it.
    new_child = home / "workspaces" / uuid4().hex
    _workspace(new_child, "Later", "later-owner")
    listed = _client(home, "primary-owner").get(
        "/desktop/api/organization", headers=_headers("primary-owner"),
    ).json
    assert {row["name"] for row in listed["workspaces"]} == {"Primary station", "Archive renamed"}

    # A full data-directory backup preserves the organization and enrollment.
    backup = tmp_path / "backup"
    shutil.copytree(home, backup)
    restored = _client(backup, "primary-owner").get(
        "/desktop/api/organization", headers=_headers("primary-owner"),
    )
    assert restored.status_code == 200
    restored_entries = {row["workspace"]: row for row in restored.json["workspaces"]}
    assert set(restored_entries) == {primary["id"], child_identity["id"]}
    assert restored_entries[child_identity["id"]]["name"] == "Archive renamed"


def test_workspace_identity_is_not_replaced_and_duplicate_ids_are_visible(tmp_path):
    home = tmp_path / "primary"
    identity = _workspace(home, "Primary station", "primary-owner")
    client = _client(home, "primary-owner")
    assert client.post("/desktop/api/organization", headers=_headers("primary-owner"),
                       json={"name": "North Shore"}).status_code == 201

    child = home / "workspaces" / uuid4().hex
    child_identity = _workspace(child, "Archive", "child-owner")
    assert child_identity["id"] != identity["id"]
    assert _client(child, "child-owner").post(
        "/desktop/api/organization/workspaces", headers=_headers("child-owner"),
    ).status_code == 200

    # A copied identity is a conflict, not a second active workspace.
    copy = home / "workspaces" / uuid4().hex
    shutil.copytree(child, copy)
    listed = client.get("/desktop/api/organization", headers=_headers("primary-owner")).json
    state = {row["workspace"]: row["state"] for row in listed["workspaces"]}
    assert state[child_identity["id"]] == "conflict"

    # A malformed identity is not silently replaced.
    malformed = home / "workspaces" / uuid4().hex
    malformed.mkdir()
    (malformed / "operator.json").write_text(
        json.dumps({"institution": "Malformed"}), encoding="utf8")
    (malformed / "workspace.json").write_text("{", encoding="utf8")
    assert desktop_workspaces.workspace_identity(malformed, _save, create=True) is None
    assert (malformed / "workspace.json").read_text(encoding="utf8") == "{"


def test_unenroll_keeps_workspace_database_and_accounts(tmp_path):
    home = tmp_path / "primary"
    identity = _workspace(home, "Primary station", "primary-owner")
    client = _client(home, "primary-owner")
    assert client.post("/desktop/api/organization", headers=_headers("primary-owner"),
                       json={"name": "North Shore"}).status_code == 201

    database = home / "institution.sqlite"
    database.write_bytes(b"workspace-database")
    credentials = (home / "operator.json").read_bytes()
    workspace_identity = (home / "workspace.json").read_bytes()
    removed = client.delete(
        "/desktop/api/organization/workspaces/" + identity["id"],
        headers=_headers("primary-owner"),
    )
    assert removed.status_code == 200
    assert removed.json["current"]["enrolled"] is False
    assert database.read_bytes() == b"workspace-database"
    assert (home / "operator.json").read_bytes() == credentials
    assert (home / "workspace.json").read_bytes() == workspace_identity
    assert _events(home)[-1][0] == "workspace_unenrolled"


def test_existing_workspace_gains_identity_on_restart_without_enrollment(tmp_path):
    home = tmp_path / "desktop"
    owner = "o" * 43
    _workspace(home, "Existing station", owner)
    (home / "workspace.json").unlink()
    with launch_desktop(home) as (base, _url, headers):
        record = json.loads((home / "workspace.json").read_text(encoding="utf8"))
        assert record["schema"] == 1
        assert desktop_workspaces.WORKSPACE_ID.fullmatch(record["id"])
        response = requests.get(
            base + "/desktop/api/organization",
            headers={**headers, "X-CuePorch-Operator": owner},
            timeout=5,
        )
        assert response.status_code == 200
        data = response.json()
        assert data["organization"] is None
        assert data["current"] == {
            "workspace": record["id"],
            "enrolled": False,
            "state": "not_enrolled",
            "can_enroll": False,
            "can_unenroll": False,
        }
        assert not (home / "organization.sqlite").exists()


def test_local_organization_browser_workflow(tmp_path):
    home = tmp_path / "desktop"
    with launch_desktop(home) as (_base, url, _headers):
        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            page.goto(url)
            page.get_by_label("Institution name").fill("Primary station")
            page.get_by_role("button", name="Save setup").click()
            expect(page.get_by_role("status")).to_have_text("Setup saved.")

            page.get_by_text("Local organization", exact=True).click()
            expect(page.get_by_role("button", name="Create organization")).to_be_visible()
            page.get_by_label("Organization name").fill("North Shore")
            page.get_by_role("button", name="Create organization").click()
            expect(page.locator("#organizationName")).to_have_text("North Shore")
            expect(page.get_by_text("Primary station (available)")).to_be_visible()

            page.get_by_text("Organization history", exact=True).click()
            expect(page.get_by_text("Created organization")).to_be_visible()
            page.get_by_role("button", name="Remove from directory").click()
            expect(page.locator("#organizationCurrent")).to_have_text(
                "This workspace is not enrolled.")
            expect(page.get_by_text("Primary station (available)")).to_have_count(0)
